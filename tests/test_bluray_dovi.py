from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import bluray_dovi
from core.bluray_dovi import BluRayDolbyVision
from core.dovi_profile_detector import DoviProfileDetector
from core.workflows import remux_bluray_dovi
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry


PAIR = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")


def _video(index, pid, *, width=3840, height=2160):
    return {
        "index": index, "id": hex(pid), "codec_type": "video", "codec_name": "hevc",
        "width": width, "height": height, "color_transfer": "smpte2084",
        "time_base": "1/90000", "start_pts": 378000, "r_frame_rate": "24000/1001",
    }


@pytest.mark.parametrize("secondary_declared,group,expected", [
    (False, [], True),
    (True, [], False),
    (True, [(PAIR.base_pid, PAIR.enhancement_pid)], True),
])
def test_identifies_blu_ray_pair_with_rpu_and_stream_evidence(monkeypatch, secondary_declared, group, expected):
    declared = [SimpleNamespace(kind="video", pid=PAIR.base_pid)]
    if secondary_declared:
        declared.append(SimpleNamespace(kind="secondary_video", pid=PAIR.enhancement_pid))
    monkeypatch.setattr(bluray_dovi, "title_for_playlist", lambda _path: SimpleNamespace(streams=declared))
    monkeypatch.setattr(bluray_dovi, "_dolby_vision_groups", lambda *_args: group)
    detector = Mock(spec=DoviProfileDetector)
    detector.detect_from_dovi_tool.return_value = SimpleNamespace(profile=7, el_type="FEL")
    streams = [_video(0, PAIR.base_pid), _video(4, PAIR.enhancement_pid, width=1920, height=1080)]
    result = bluray_dovi.detect_bluray_dolby_vision(Path("00800.mpls"), streams, detector)
    assert result == (PAIR if expected else None)
    assert detector.detect_from_dovi_tool.call_count == int(expected)
    if expected:
        assert detector.detect_from_dovi_tool.call_args.kwargs["stream_index"] == 4


def test_remux_routes_a_shared_p7_artifact_only_for_selected_logical_video(tmp_path, monkeypatch):
    source = tmp_path / "00800.mpls"
    source.touch()
    base = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    alternate = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    audio = TrackEntry(2, "audio", "DTS", "", "", "")
    config = RemuxConfig(
        [SourceInput(source, 0, [base, alternate, audio])], tmp_path / "output.mkv",
        [(0, 0, base.entry_id), (0, 2, audio.entry_id), (0, 0, alternate.entry_id)],
    )
    artifact = tmp_path / "p7.mkv"
    prepare = Mock(return_value=artifact)
    monkeypatch.setattr(remux_bluray_dovi, "prepare_bluray_dolby_vision", prepare)
    kwargs = {"ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "dovi_tool": "dovi_tool",
              "run": Mock(), "cancelled": lambda: False, "native": True}
    assert remux_bluray_dovi.bluray_dovi_video_positions(config) == (0, 1)
    result = remux_bluray_dovi.prepare_remux_bluray_dovi(config, tmp_path, **kwargs)
    assert result.track_order == [(1, 0, base.entry_id), (0, 2, audio.entry_id), (2, 0, alternate.entry_id)]
    assert result.sources[0].path == source
    assert result.sources[1].path == result.sources[2].path == artifact
    prepare.assert_called_once()
    base.bluray_base_only = alternate.bluray_base_only = True
    assert remux_bluray_dovi.bluray_dovi_video_positions(config) == ()


def test_equal_picture_counts_do_not_allow_timestamp_shift():
    base = SimpleNamespace(timestamp_ns=0)
    enhancement = SimpleNamespace(timestamp_ns=41_708_333)
    assert not bluray_dovi._matching_picture((base, enhancement), (((0, 1), {1}), ((0, 1), {1, 62})))


@pytest.mark.parametrize("has_stream_group", [False, True])
def test_pair_is_retained_when_the_rpu_tool_is_unavailable(monkeypatch, has_stream_group):
    declared = [SimpleNamespace(kind="video", pid=PAIR.base_pid)]
    monkeypatch.setattr(bluray_dovi, "title_for_playlist", lambda _path: SimpleNamespace(streams=declared))
    monkeypatch.setattr(bluray_dovi, "_dolby_vision_groups",
                        lambda *_args: [(PAIR.base_pid, PAIR.enhancement_pid)] if has_stream_group else [])
    detector = Mock(spec=DoviProfileDetector)
    detector.detect_from_dovi_tool.return_value = SimpleNamespace(profile=None, el_type=None, raw_source="none")
    pair = bluray_dovi.detect_bluray_dolby_vision(
        Path("00800.mpls"), [_video(0, PAIR.base_pid), _video(4, PAIR.enhancement_pid)], detector,
    )
    assert pair == replace(PAIR, el_type=None)


def test_bluray_timeline_uses_playlist_origin_before_video_mapping(tmp_path, monkeypatch):
    from core.workflows.common import audio_timestamps

    source = tmp_path / "00800.mpls"
    monkeypatch.setattr(bluray_dovi, "title_for_playlist", lambda _path: SimpleNamespace(segments=()))
    monkeypatch.setattr(audio_timestamps, "probe_timestamp_payload",
                        lambda *_args, **_kwargs: {"format": {"start_time": "4199"}})

    class StopAfterCommand(Exception):
        pass

    def run(command, label):
        assert command[command.index("-itsoffset") + 1] == "-4199.000000000"
        assert command.index("-copyts") < command.index("-i") < command.index("-map")
        assert "-start_at_zero" not in command
        raise StopAfterCommand

    with pytest.raises(StopAfterCommand):
        bluray_dovi.prepare_bluray_dolby_vision(
            source, PAIR, tmp_path / "work", ffmpeg="ffmpeg", dovi_tool="dovi_tool", run=run, cancelled=None,
        )


def _m2ts(path, pids):
    packets = bytearray()
    for pid in pids:
        packet = bytearray(192)
        packet[4], packet[5], packet[6] = 0x47, (pid >> 8) & 0x1F, pid & 0xFF
        packets += packet
    path.write_bytes(bytes(packets))
    return path


def test_layer_size_is_estimated_from_sampled_m2ts_packets(tmp_path):
    clip = _m2ts(tmp_path / "00001.m2ts", [PAIR.base_pid, PAIR.enhancement_pid, 0x1100, 0x1200] * 64)
    segment = SimpleNamespace(path=clip)
    title = SimpleNamespace(segments=(segment, segment))
    assert bluray_dovi.estimated_layer_bytes(title, {PAIR.base_pid, PAIR.enhancement_pid}) == clip.stat().st_size // 2


def test_insufficient_space_stops_before_demuxing_the_layers(tmp_path, monkeypatch):
    clip = _m2ts(tmp_path / "00001.m2ts", [PAIR.base_pid] * 32)
    monkeypatch.setattr(bluray_dovi, "title_for_playlist",
                        lambda _path: SimpleNamespace(segments=(SimpleNamespace(path=clip),)))
    monkeypatch.setattr(bluray_dovi, "disk_usage", lambda _path: SimpleNamespace(free=clip.stat().st_size - 1))
    run = Mock()
    with pytest.raises(RuntimeError, match="Espace de travail insuffisant"):
        bluray_dovi.prepare_bluray_dolby_vision(
            tmp_path / "00800.mpls", PAIR, tmp_path / "work", ffmpeg="ffmpeg", dovi_tool="dovi_tool",
            run=run, cancelled=None,
        )
    run.assert_not_called()


@pytest.mark.parametrize("enhancement_nals,message", [
    ({1}, "sans RPU Dolby Vision à l'image 1"),
    ({1, 62}, None),
])
def test_layers_are_combined_only_when_every_el_picture_carries_an_rpu(tmp_path, monkeypatch, enhancement_nals,
                                                                      message):
    from core.matroska import reader
    from core.matroska.hevc import payload_rewriter, poc

    timed, timed_enhancement = tmp_path / "base.mkv", tmp_path / "enhancement.mkv"
    timed.write_bytes(b"bl")
    timed_enhancement.write_bytes(b"el")
    packet = SimpleNamespace(timestamp_ns=0)
    monkeypatch.setattr(reader, "MatroskaReader", lambda _path: SimpleNamespace(blocks=lambda: iter([packet])))
    monkeypatch.setattr(poc, "iter_pictures", lambda path, **_k: iter(
        [((0, 0), frozenset(enhancement_nals if path.name == "enhancement.hevc" else {1}))]))
    rewrite = Mock(side_effect=lambda **kw: kw["output"].write_bytes(b"p7"))
    monkeypatch.setattr(payload_rewriter.MatroskaHevcPayloadRewriter, "rewrite", lambda _self, **kw: rewrite(**kw))
    commands = []

    def run(command, _label):
        commands.append(command)
        for output in (Path(arg) for arg in command if arg.endswith(".hevc")):
            if output.parent == tmp_path and not output.exists():
                output.write_bytes(b"x")

    kwargs = {"ffmpeg": "ffmpeg", "dovi_tool": "dovi_tool", "run": run, "cancelled": None, "name": "00800.mpls"}
    if message:
        with pytest.raises(RuntimeError, match=message):
            bluray_dovi.combine_dolby_vision_layers(timed, timed_enhancement, PAIR, tmp_path, **kwargs)
        assert not any("mux" in command for command in commands)
        return
    output = bluray_dovi.combine_dolby_vision_layers(timed, timed_enhancement, PAIR, tmp_path, **kwargs)
    assert output.read_bytes() == b"p7"
    assert commands[-1][:2] == ["dovi_tool", "mux"]
    record = rewrite.call_args.kwargs["dovi_record"]
    assert (record.profile, record.el_present, record.bl_signal_compat_id) == (7, True, 6)
    assert not timed.exists() and not timed_enhancement.exists()


def test_p7_remux_requires_dovi_tool_but_not_a_known_layer_type(tmp_path):
    from core.workflows.remux import RemuxWorkflow

    source = tmp_path / "00800.mpls"
    source.touch()
    base = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=replace(PAIR, el_type=None))
    audio = TrackEntry(2, "audio", "DTS", "", "", "")
    config = RemuxConfig([SourceInput(source, 0, [base, audio])], tmp_path / "out.mkv",
                         [(0, 0, base.entry_id), (0, 2, audio.entry_id)])
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", dovi_tool_bin="missing-dovi-tool-test")
    plan = workflow.compile_plan(config)
    assert "dovi_tool" in plan.required_tools
    errors = workflow.validate(config, plan=plan)
    assert "Outil requis indisponible : dovi_tool (missing-dovi-tool-test)" in errors
    assert not any("FEL/MEL" in error for error in errors)
    base.bluray_base_only = True
    assert "dovi_tool" not in workflow.compile_plan(config).required_tools
