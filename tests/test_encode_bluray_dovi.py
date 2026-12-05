from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import bluray_dovi
from core.bluray_dovi import BluRayDolbyVision
from core.subprocess_utils import ProbeCancelledError
from core.workflows.common.track_types import TrackOffset
from core.workflows.encode import EncodeConfig, EncodeWorkflow, VideoEncodeSettings
from core.workflows.encode.models import AudioTrackSettings, EncodeError
from core.workflows.encode.runtime.multi_video import MultiVideoPipelineRunner
from tests.integration._synth import wait_task


@pytest.fixture
def bluray_encode(tmp_path, monkeypatch):
    source = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    source.parent.mkdir(parents=True)
    source.touch()
    workflow = EncodeWorkflow(generate_nfo=False)
    monkeypatch.setattr(workflow._hdr_metadata_service, "ffprobe_streams_payload", lambda _, **_kwargs: {
        "format": {"start_time": "4199.000000"},
        "streams": [{"index": 3, "codec_type": "video", "start_time": "4200.000000"}],
    })
    pair = BluRayDolbyVision(3, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    detect = Mock(return_value=pair)
    prepare = Mock(return_value=tmp_path / "p7.mkv")
    monkeypatch.setattr(bluray_dovi, "detect_bluray_dolby_vision", detect)
    monkeypatch.setattr(bluray_dovi, "prepare_bluray_dolby_vision", prepare)
    config = EncodeConfig(
        source, tmp_path / "out.mkv", work_dir=tmp_path,
        video=VideoEncodeSettings(codec="copy", stream_index=3),
        audio_tracks=[AudioTrackSettings(2, source_path=source)],
        track_time_offsets=[TrackOffset("video", source, 3, 125), TrackOffset("audio", source, 2, 250)],
        keep_chapters=False, copy_subtitles=False,
    )
    return workflow, config, detect, prepare


def test_prepared_p7_retains_playlist_relative_offset_and_remaps_only_video(bluray_encode):
    workflow, config, _, prepare = bluray_encode
    actual = workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    prepared_source = prepare.return_value
    assert actual.video.source_path == prepared_source
    assert actual.video.stream_index == 0
    assert actual.video.bluray_dovi_start_offset_s == 1.0
    assert actual.source == config.source
    assert actual.audio_tracks == config.audio_tracks
    assert actual.track_time_offsets == [
        TrackOffset("video", prepared_source, 0, 125),
        TrackOffset("audio", config.source, 2, 250),
    ]
    assert prepare.call_args.kwargs["ffprobe"] == workflow._ffprobe_path()


def test_hdr10plus_only_gets_an_aligned_rpu_source(bluray_encode):
    workflow, config, _, prepare = bluray_encode
    video = replace(config.video, codec="libx265", generate_hdr10plus=True, copy_dv=False, bake_dovi_fel=False)
    config = replace(config, video_tracks=[video])
    actual = workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    assert actual.video.source_path == prepare.return_value
    assert actual.video.dovi_source_profile == "p7_fel"
    assert actual.video.generate_hdr10plus and not actual.video.copy_dv and not actual.video.bake_dovi_fel


def test_signalled_p7_with_unknown_layer_type_stops_before_transcoding(bluray_encode):
    workflow, config, detect, prepare = bluray_encode
    detect.return_value = replace(detect.return_value, el_type=None)
    with pytest.raises(EncodeError, match="identification FEL/MEL impossible"):
        workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    prepare.assert_not_called()


def test_bluray_base_only_copy_bypasses_p7_detection(bluray_encode):
    workflow, config, detect, prepare = bluray_encode
    config = replace(config, video_tracks=[replace(config.video, bluray_base_only=True)])
    assert workflow._prepare_bluray_dolby_vision(config, config.work_dir, None) is config
    detect.assert_not_called()
    prepare.assert_not_called()


@pytest.mark.parametrize("initial_probe", [False, True])
def test_cancelled_p7_probe_emits_cancelled(bluray_encode, qt_app, monkeypatch, initial_probe):
    workflow, config, detect, prepare = bluray_encode

    def cancel_probe(*_args, cancel_event, **_kwargs):
        cancel_event.set()
        raise ProbeCancelledError("Sonde annulée.")

    if initial_probe:
        monkeypatch.setattr(workflow._hdr_metadata_service, "ffprobe_streams_payload", cancel_probe)
    else:
        detect.side_effect = cancel_probe
    result = wait_task(workflow.run(config, validate=False), timeout=5)
    assert result["cancelled"]
    assert result["failed"] is None
    prepare.assert_not_called()


def test_ffmpeg_copy_combines_user_delay_and_p7_start_on_video_input(bluray_encode):
    workflow, config, _, prepare = bluray_encode
    actual = workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    command, _, _ = workflow._build_runtime_single_pass_with_sync(actual)
    source = str(prepare.return_value)
    video_input = next(i for i, value in enumerate(command) if value == source and command[i - 1] == "-i"
                       and command[i - 3] == "-itsoffset")
    assert float(command[video_input - 2]) == pytest.approx(1.125)


def test_multipiste_p7_copy_preserves_seek_separately_from_source_delay():
    runner = MultiVideoPipelineRunner(SimpleNamespace(offset_input_args=EncodeWorkflow._offset_input_args))
    spec = SimpleNamespace(video=VideoEncodeSettings(bluray_dovi_start_offset_s=1.0), offset_ms=-240)
    assert runner._bluray_copy_input_args(spec) == ["-itsoffset", "1.000000", "-ss", "0.240"]


def test_encode_job_preserves_base_only_and_refuses_explicit_dolby_vision(tmp_path):
    from core.config import AppConfig
    from core.inspector import HDRType
    from core.jobs.encode import resolve_encode
    from core.jobs.errors import JobError
    from core.service.schemas.encode import DolbyVisionSpec, EncodeBlock, VideoBlock, VideoEncodeSpec
    from core.workflows.remux_models import RemuxConfig, SourceInput
    from tests.test_encode_panel_widgets import _file_info, _video_entry, _video_track

    source = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    video = _video_track(0, HDRType.DOLBY_VISION)
    video.dovi_profile = 7
    video.dovi_el_type = "FEL"
    info = _file_info(source, [video], hdr_type=HDRType.DOLBY_VISION)
    track = _video_entry()
    track.bluray_base_only = True
    remux = RemuxConfig([SourceInput(source, 0, [track])], tmp_path / "out.mkv", [(0, 0)])
    kwargs = {"infos": {str(source): info}, "config": AppConfig()}

    block = EncodeBlock(video=VideoBlock(default=VideoEncodeSpec(codec="libx265")))
    result = resolve_encode(block, remux, **kwargs)
    assert result.config.video.bluray_base_only
    assert not result.config.video.copy_dv and not result.config.video.dovi_source_profile

    incompatible = EncodeBlock(video=VideoBlock(default=VideoEncodeSpec(
        codec="libx265", dolby_vision=DolbyVisionSpec(mode="copy"),
    )))
    with pytest.raises(JobError, match="piste P7 complète"):
        resolve_encode(incompatible, remux, **kwargs)


def test_p7_and_base_only_clones_keep_the_video_delay(bluray_encode):
    workflow, config, _, prepare = bluray_encode
    base_only = replace(config.video, bluray_base_only=True)
    config = replace(config, video_tracks=[config.video, base_only])
    actual = workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    assert actual.video_tracks[1] is base_only
    assert actual.track_time_offsets == [
        TrackOffset("video", config.source, 3, 125),
        TrackOffset("video", prepare.return_value, 0, 125),
        TrackOffset("audio", config.source, 2, 250),
    ]
