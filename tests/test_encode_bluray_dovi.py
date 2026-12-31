from dataclasses import replace
from pathlib import Path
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
        "streams": [{"index": 3, "codec_type": "video", "start_time": "4200.000000"},
                    {"index": 0, "codec_type": "video", "start_time": "0.000000"}],  # vidéo P7 en tête de p7.mkv
    })
    pair = BluRayDolbyVision(3, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    detect = Mock(return_value=pair)
    monkeypatch.setattr(bluray_dovi, "detect_bluray_dolby_vision", detect)
    from core.bluray_p7 import prepare as prepare_module

    def prepared(_source, _pair, _folder, *, retained, raw_base, **_kwargs):
        """Lecture unique simulée : P7, BL brute éventuelle, puis flux retenus dans l'ordre."""
        first = 2 if raw_base else 1
        return SimpleNamespace(path=tmp_path / "p7.mkv", tracks={index: first + rank for rank, index in enumerate(retained)},
                               raw_base_track=1 if raw_base else None, advance_ms=0, signatures={})

    prepare = Mock(side_effect=prepared)
    prepare.return_value = tmp_path / "p7.mkv"  # chemin de l'artefact (assertions)
    monkeypatch.setattr(prepare_module, "inspect_playlist", lambda *_a, **_k: {})
    monkeypatch.setattr(prepare_module, "prepare_bluray_playlist", prepare)
    config = EncodeConfig(
        source, tmp_path / "out.mkv", work_dir=tmp_path,
        video=VideoEncodeSettings(codec="copy", stream_index=3),
        audio_tracks=[AudioTrackSettings(2, source_path=source)],
        track_time_offsets=[TrackOffset("video", source, 3, 125), TrackOffset("audio", source, 2, 250)],
        keep_chapters=False, copy_subtitles=False, mux_backend="auto",
    )
    return workflow, config, detect, prepare


def _offsets_of(offsets):
    return [(offset.track_type, Path(offset.source_path), offset.stream_index, offset.offset_ms) for offset in offsets]


def _offsets(config):
    return _offsets_of(config.track_time_offsets)


def test_every_playlist_track_is_read_from_the_single_pass_artifact(bluray_encode):
    """Vidéo P7, audio et décalages lus dans ``p7.mkv`` (même chronologie : plus de compensation du départ des
    couches) ; la source principale, la playlist, devient l'artefact."""
    workflow, config, _, prepare = bluray_encode
    actual = workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    prepared_source = prepare.return_value
    assert (actual.video.source_path, actual.video.stream_index) == (prepared_source, 0)
    assert actual.video.bluray_dovi_start_offset_s is None
    assert actual.source == prepared_source
    assert [(audio.source_path, audio.stream_index) for audio in actual.audio_tracks] == [(prepared_source, 1)]
    assert _offsets(actual) == _offsets_of([
        TrackOffset("video", prepared_source, 0, 125),
        TrackOffset("audio", prepared_source, 1, 250),
    ])
    assert prepare.call_args.kwargs["retained"] == (2,) and prepare.call_args.kwargs["raw_base"] is False
    assert prepare.call_args.kwargs["ffprobe"] == workflow._ffprobe_path()


def test_hdr10plus_only_gets_an_aligned_rpu_source(bluray_encode):
    workflow, config, _, prepare = bluray_encode
    video = replace(config.video, codec="libx265", generate_hdr10plus=True, copy_dv=False, bake_dovi_fel=False)
    config = replace(config, video_tracks=[video])
    actual = workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    assert actual.video.source_path == prepare.return_value
    assert actual.video.dovi_source_profile == "p7_fel"
    assert actual.video.generate_hdr10plus and not actual.video.copy_dv and not actual.video.bake_dovi_fel


@pytest.mark.parametrize("found,expected", [
    (SimpleNamespace(profile=7, el_type="MEL"), "MEL"),
    (SimpleNamespace(profile=None, el_type=None), None),
])
def test_unknown_layer_type_is_read_on_the_rebuilt_p7(bluray_encode, monkeypatch, found, expected):
    from core.dovi_profile_detector import DoviProfileDetector

    workflow, config, detect, prepare = bluray_encode
    detect.return_value = replace(detect.return_value, el_type=None)
    read = Mock(return_value=found)
    monkeypatch.setattr(DoviProfileDetector, "detect_from_dovi_tool", read)
    if expected is None:
        with pytest.raises(EncodeError, match="FEL/MEL"):
            workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    else:
        actual = workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
        assert actual.video.bluray_dovi_el_type == expected
        assert actual.video.dovi_source_profile == f"p7_{expected.lower()}"
    prepare.assert_called_once()
    assert read.call_args.args[0] == prepare.return_value


def test_preview_cuts_both_layers_at_the_same_keyframe_and_rebuilds_p7(bluray_encode, monkeypatch):
    import json
    from fractions import Fraction

    from core.runner import TaskSignals

    workflow, config, detect, _ = bluray_encode
    pair = detect.return_value
    video = replace(config.video, codec="libx265", copy_dv=True)
    assert workflow._preview_bluray_layers(config.source, 3, video, TaskSignals()) == pair
    assert workflow._preview_bluray_layers(config.source, 3, replace(video, bluray_base_only=True,
                                                                     copy_dv=False), TaskSignals()) is None
    assert workflow._preview_bluray_layers(config.source, 3, replace(video, copy_dv=False), TaskSignals()) is None
    cuts = []

    def run_cmd(cmd, **_kwargs):
        cuts.append(cmd)
        Path(cmd[-1]).write_bytes(b"layer")

    def combine(base, enhancement, layers, work, **_kwargs):
        assert base.read_bytes() == enhancement.read_bytes() == b"layer" and layers == pair
        (work / "p7.mkv").write_bytes(b"p7")
        return work / "p7.mkv"

    monkeypatch.setattr(workflow._runner, "_run_cmd", run_cmd)
    monkeypatch.setattr(bluray_dovi, "combine_dolby_vision_layers", combine)
    monkeypatch.setattr(workflow, "_preview_probe", lambda *_a, **_k: json.dumps(
        {"packets": [{"pts_time": "0.000000", "flags": "K__"}]}))
    output = config.work_dir / "token_source.mkv"
    start = workflow._cut_preview_segment(config.source, output, stream_index=3, keyframe_s=Fraction(12),
                                          duration_s=2.0, signals=TaskSignals(), layers=pair)
    assert start == 12.0 and output.read_bytes() == b"p7"
    assert [cmd[cmd.index("-map") + 1] for cmd in cuts] == ["0:3", "0:4"]
    assert len({cmd[cmd.index("-ss") + 1] for cmd in cuts}) == 1
    # BL depuis son image clé ; EL dès la même image, même hors image clé de sa couche.
    assert ["-copyinkf" in cmd for cmd in cuts] == [False, True]
    assert not (config.work_dir / "token_source.dovi").exists()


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


def test_ffmpeg_copy_applies_only_the_user_delay_on_the_artifact_video(bluray_encode):
    workflow, config, _, prepare = bluray_encode
    actual = workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    command = workflow._build_runtime_single_pass_with_sync(actual)
    assert "bluray:" not in " ".join(command)
    source = str(prepare.return_value)
    shifts = sorted(float(command[i - 2]) for i, value in enumerate(command)
                    if value == source and command[i - 1] == "-i" and command[i - 3] == "-itsoffset")
    assert shifts == [pytest.approx(0.125), pytest.approx(0.25)]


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


def test_p7_and_base_only_clones_read_the_artifact_and_keep_the_video_delay(bluray_encode):
    """P7 + BL seule du même couple (D6) : BL brute en seconde piste de l'artefact, chacune garde le délai vidéo."""
    workflow, config, _, prepare = bluray_encode
    base_only = replace(config.video, bluray_base_only=True)
    config = replace(config, video_tracks=[config.video, base_only])
    actual = workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    artifact = prepare.return_value
    assert [(video.source_path, video.stream_index) for video in actual.video_tracks] == [(artifact, 0), (artifact, 1)]
    assert prepare.call_args.kwargs["raw_base"] is True
    assert _offsets(actual) == _offsets_of([
        TrackOffset("video", artifact, 0, 125),
        TrackOffset("video", artifact, 1, 125),
        TrackOffset("audio", artifact, 2, 250),
    ])


def test_layer_type_relecture_is_cancellable(bluray_encode, monkeypatch):
    from core.dovi_profile_detector import DoviProfileDetector
    from core.runner import TaskCancelledError, TaskSignals

    workflow, config, detect, _ = bluray_encode
    pair = replace(detect.return_value, el_type=None)
    calls = []

    def cancelled_probe(command, *, timeout, cancel_event):
        calls.append(command)
        cancel_event.set()
        raise ProbeCancelledError("Sonde annulée.")

    monkeypatch.setattr("core.dovi_profile_detector.run_probe", cancelled_probe)
    artifact = config.work_dir / "p7.mkv"
    artifact.write_bytes(b"")
    with pytest.raises(TaskCancelledError):
        workflow._prepared_p7_el_type(artifact, pair, TaskSignals())
    assert calls and calls[0][1:3] == ["extract-rpu", "-i"]
    assert DoviProfileDetector._run_tool(["true"], None).returncode == 0  # sans jeton : comportement inchangé


def test_p7_encode_reads_every_playlist_track_it_needs_in_one_pass(bluray_encode, monkeypatch):
    """Audio et sous-titres lus dans la playlist retenus dans la passe ; refus motivé de la préparation traduit."""
    from core.bluray_p7.confirm import PassCheckError

    workflow, config, _, prepare = bluray_encode
    config = replace(config, subtitle_tracks=[(config.source, 6)], copy_subtitles=False)
    actual = workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    assert prepare.call_args.kwargs["retained"] == (2, 6)
    assert actual.subtitle_tracks == [(prepare.return_value, 2)]
    prepare.side_effect = PassCheckError("piste 6 refusée ; base seule")
    with pytest.raises(EncodeError, match="base seule"):
        workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)


def test_p7_encode_also_runs_with_ffmpeg_muxing(bluray_encode):
    # Pistes de la playlist lues dans l'artefact Matroska : muxage FFmpeg admis.
    workflow, config, _, prepare = bluray_encode
    for variant in (replace(config, mux_backend="ffmpeg"), replace(config, output=config.output.with_suffix(".mp4"))):
        prepare.reset_mock()
        actual = workflow._prepare_bluray_dolby_vision(variant, config.work_dir, None)
        assert actual.video.source_path == prepare.return_value


@pytest.mark.parametrize("inspected_pair", [True, False])
def test_pair_lost_between_inspection_and_preparation_is_refused(bluray_encode, inspected_pair):
    workflow, config, detect, prepare = bluray_encode
    detect.return_value = None  # dovi_tool en échec à la préparation, aucun groupe Dolby Vision signalé
    video = replace(config.video, bluray_dolby_vision_pair=inspected_pair)
    config = replace(config, video=video, video_tracks=[video])
    if inspected_pair:
        with pytest.raises(EncodeError, match="reconnu à l'inspection mais introuvable"):
            workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
        with pytest.raises(EncodeError, match="reconnu à l'inspection mais introuvable"):
            workflow._preview_bluray_layers(config.source, 3, video, None)  # type: ignore[arg-type]
    else:
        assert workflow._prepare_bluray_dolby_vision(config, config.work_dir, None) is config
        assert workflow._preview_bluray_layers(config.source, 3, video, None) is None  # type: ignore[arg-type]
    prepare.assert_not_called()


def test_strict_native_validation_plans_the_rebuilt_p7_inputs(bluray_encode):
    workflow, config, _, _ = bluray_encode
    # Deux vidéos P7 en Copy, sans piste annexe copiée de la playlist (scénario de la relecture).
    p7 = replace(config.video, bluray_dolby_vision_pair=True)
    strict = replace(config, mux_backend="native", video=p7, video_tracks=[p7, replace(p7)],
                     audio_tracks=[], track_time_offsets=[])
    assert not workflow.select_mux_backend(strict).diagnostics  # playlists vues dans leur P7 Matroska
    auto = replace(strict, mux_backend="auto")
    assert workflow.execution_preview(auto)["selected_mux_backend"] == "native"  # même choix qu'au lancement
    assert not any("Backend natif indisponible" in error for error in workflow.validate(strict))
    # Playlist sans couple signalé par l'inspection : rien n'est reconstitué, l'incompatibilité reste signalée.
    plain = replace(strict, video=config.video, video_tracks=[config.video, replace(config.video)])
    assert any("Backend natif indisponible" in error for error in workflow.validate(plain))


def test_implicit_subtitle_copy_from_the_playlist_is_checked_even_when_another_file_is_the_main_source(
        bluray_encode, monkeypatch, tmp_path):
    workflow, config, _, prepare = bluray_encode
    playlist = config.source
    main = tmp_path / "main.mkv"
    main.touch()
    monkeypatch.setattr(workflow._hdr_metadata_service, "ffprobe_streams_payload", lambda _source, **_k: {
        "format": {"start_time": "0"},
        "streams": [{"index": 0, "codec_type": "video", "start_time": "0"},
                    {"index": 3, "codec_type": "video"}, {"index": 2, "codec_type": "audio"},
                    {"index": 6, "codec_type": "subtitle"}, {"index": 7, "codec_type": "subtitle"}],
    })
    # Source principale MKV ; vidéo P7 et audio lus dans la playlist ; sous-titres copiés sans sélection.
    video = replace(config.video, source_path=playlist)
    config = replace(config, source=main, video=video, video_tracks=[video], copy_subtitles=True, subtitle_tracks=[])
    actual = workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    # Copie générique résolue en liste explicite (ordre conservé), tous les sous-titres de la playlist retenus.
    assert prepare.call_args.kwargs["retained"] == (2, 6, 7)
    artifact = prepare.return_value
    assert actual.source == main and actual.subtitle_tracks[-2:] == [(artifact, 2), (artifact, 3)]


def test_encode_never_writes_into_the_disc_tree(bluray_encode, tmp_path):
    """Sortie d'encodage dans ``BDMV/STREAM`` d'une playlist lue : refusée à la validation."""
    workflow, config, _, _ = bluray_encode
    (tmp_path / "BDMV" / "index.bdmv").write_bytes(b"x")
    (tmp_path / "BDMV" / "STREAM").mkdir(exist_ok=True)
    errors = workflow.validate(replace(config, output=tmp_path / "BDMV" / "STREAM" / "film.mkv"))
    assert any("Blu-ray" in error for error in errors), errors


def test_physical_enhancement_line_selected_with_its_p7_is_refused_before_the_pass(bluray_encode):
    """EL physique retenue avec sa P7 : la P7 la contient déjà (D6) ; refus avant toute lecture du disque."""
    workflow, config, _, prepare = bluray_encode
    el = replace(config.video, stream_index=4)
    config = replace(config, video_tracks=[config.video, el])
    with pytest.raises(EncodeError, match="Vidéo supplémentaire"):
        workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    prepare.assert_not_called()
    p7 = replace(config.video, bluray_dolby_vision_pair=True)
    assert workflow._planned_p7_errors(replace(config, video=p7, video_tracks=[p7, el]))  # dès la validation


def test_command_preview_reads_the_planned_artifact(bluray_encode):
    """Aperçu de commande (repris par le CLI et l'API) sur le plan de lancement : vidéo P7 et audio lus dans
    l'artefact prévu, aucune lecture ``bluray:`` annoncée."""
    workflow, config, _, _ = bluray_encode
    video = replace(config.video, bluray_dolby_vision_pair=True)
    preview = workflow.preview_command(replace(config, video=video, video_tracks=[video]))
    assert "bluray:" not in preview and "p7.mkv" in preview


def test_encode_refuses_a_p7_video_that_does_not_open_the_artifact(bluray_encode, monkeypatch):
    """Piste de la playlist antérieure à la vidéo P7 (vidéo à 600 ms dans l'artefact) : encodage refusé, le remux
    étant indiqué (décision de l'utilisateur)."""
    workflow, config, _, _ = bluray_encode
    monkeypatch.setattr(workflow._hdr_metadata_service, "ffprobe_streams_payload", lambda _source, **_k: {
        "format": {"start_time": "4199.000000"},
        "streams": [{"index": 3, "codec_type": "video", "start_time": "4199.000000"},
                    {"index": 0, "codec_type": "video", "start_time": "0.600000"}]})
    with pytest.raises(EncodeError, match="600 ms"):
        workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)


def test_duplicate_lines_of_one_stream_keep_their_own_delays(tmp_path):
    """Deux lignes audio et deux lignes de sous-titres du même flux, délais distincts par ligne : chacune son chemin
    (alias), son délai, sa place ; délai sans ligne désignée appliqué aux deux."""
    from core.workflows.encode.line_aliases import split_duplicate_lines

    source = tmp_path / "film.mkv"
    source.write_bytes(b"x")
    config = EncodeConfig(
        source, tmp_path / "out.mkv", video=VideoEncodeSettings(codec="copy", stream_index=0),
        audio_tracks=[AudioTrackSettings(1, source_path=source, track_entry_id="a1"),
                      AudioTrackSettings(1, source_path=source, track_entry_id="a2")],
        subtitle_tracks=[(source, 2), (source, 2)], subtitle_entry_ids=["s1", "s2"], copy_subtitles=False,
        track_time_offsets=[TrackOffset("audio", source, 1, 100, track_entry_id="a1"),
                            TrackOffset("audio", source, 1, 450, track_entry_id="a2"),
                            TrackOffset("subtitle", source, 2, -50)],
    )
    actual = split_duplicate_lines(config, lambda path, count: tmp_path / f"alias{count}" / path.name)
    second = tmp_path / "alias1" / "film.mkv"
    assert [track.source_path for track in actual.audio_tracks] == [source, second]
    assert actual.subtitle_tracks == [(source, 2), (second, 2)]
    assert sorted((str(offset.source_path), offset.track_type, offset.offset_ms)
                  for offset in actual.track_time_offsets) == sorted([
        (str(source), "audio", 100), (str(second), "audio", 450),
        (str(source), "subtitle", -50), (str(second), "subtitle", -50)])


def test_aliases_never_mix_two_sources_of_the_same_name(tmp_path):
    """Deux fichiers de même nom, deux lignes chacun : chaque doublon lit son propre fichier."""
    import os

    from core.workflows.encode.line_aliases import split_duplicate_lines, work_dir_alias

    first, second = tmp_path / "A" / "film.mkv", tmp_path / "B" / "film.mkv"
    for path, content in ((first, b"A"), (second, b"B")):
        path.parent.mkdir()
        path.write_bytes(content)
    config = EncodeConfig(first, tmp_path / "out.mkv", video=VideoEncodeSettings(codec="copy", stream_index=0),
                          audio_tracks=[AudioTrackSettings(1, source_path=path) for path in (first, first, second, second)],
                          copy_subtitles=False)
    actual = split_duplicate_lines(config, work_dir_alias(tmp_path / "work"))
    assert [Path(track.source_path).read_bytes() for track in actual.audio_tracks] == [b"A", b"A", b"B", b"B"]
    paths = [track.source_path for track in actual.audio_tracks]
    assert os.path.samefile(paths[1], first) and os.path.samefile(paths[3], second)
    assert len({str(track.source_path) for track in actual.audio_tracks}) == 4


def test_explicit_subtitle_list_keeps_its_duplicates_through_the_p7_preparation(bluray_encode):
    """Liste explicite [S1, clone de S1, S2] : gardée telle quelle avec ses identifiants (aucune déduplication)."""
    workflow, config, _, prepare = bluray_encode
    config = replace(config, subtitle_tracks=[(config.source, 6), (config.source, 6), (config.source, 7)],
                     subtitle_entry_ids=["s1", "clone", "s2"], copy_subtitles=False)
    actual = workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    artifact = prepare.return_value
    assert actual.subtitle_tracks == [(artifact, 2), (artifact, 2), (artifact, 3)]
    assert actual.subtitle_entry_ids == ["s1", "clone", "s2"]


def test_retouched_line_of_a_p7_playlist_follows_the_advance_of_the_artifact(bluray_encode):
    """Clone retouché d'une ligne copiée : préparation acceptée, retouches ramenées à la chronologie de l'artefact."""
    from core.subtitles.cue_edits import CueEdits, CueGroup, CueKey, CueOrigin

    workflow, config, _, prepare = bluray_encode
    simulated = prepare.side_effect

    def ahead(*args, **kwargs):
        found = simulated(*args, **kwargs)
        found.advance_ms = 40
        return found

    prepare.side_effect = ahead
    edits = CueEdits((CueGroup((CueOrigin(CueKey("image:a", (1000.0,))),)),))
    config = replace(config, subtitle_tracks=[(config.source, 6), (config.source, 6)], subtitle_entry_ids=["s1", "clone"],
                     subtitle_edits={"clone": edits}, copy_subtitles=False, mux_backend="ffmpeg", track_time_offsets=[
                         TrackOffset("subtitle", config.source, 6, -500, track_entry_id="clone")])
    actual = workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    assert actual.subtitle_tracks == [(prepare.return_value, 2)] * 2
    assert actual.subtitle_edits == {"clone": edits.translated(40)}


def test_line_delay_wins_over_a_generic_delay_of_the_same_stream(tmp_path):
    """Délai propre à une ligne (+100 ms) et délai générique du flux (+500 ms) : la ligne garde le sien, l'autre
    ligne reçoit le générique ; un seul délai par chemin."""
    from core.workflows.encode.line_aliases import split_duplicate_lines

    source = tmp_path / "film.mkv"
    source.write_bytes(b"x")
    config = EncodeConfig(
        source, tmp_path / "out.mkv", video=VideoEncodeSettings(codec="copy", stream_index=0), copy_subtitles=False,
        audio_tracks=[AudioTrackSettings(1, source_path=source, track_entry_id="a1"),
                      AudioTrackSettings(1, source_path=source, track_entry_id="a2")],
        track_time_offsets=[TrackOffset("audio", source, 1, 500), TrackOffset("audio", source, 1, 100,
                                                                             track_entry_id="a1")])
    actual = split_duplicate_lines(config, lambda path, count: tmp_path / f"alias{count}" / path.name)
    second = tmp_path / "alias1" / "film.mkv"
    assert sorted((str(offset.source_path), offset.offset_ms) for offset in actual.track_time_offsets) == sorted(
        [(str(source), 100), (str(second), 500)])


def test_duplicate_lines_of_a_directly_read_playlist_get_a_disc_alias(tmp_path):
    """Playlist lue directement (base seule) en deux lignes : la seconde lit le même disque par un lien de sa racine,
    toujours reconnu comme playlist Blu-ray."""
    from core.bluray import is_bluray_playlist
    from core.workflows.encode.line_aliases import work_dir_alias

    playlist = tmp_path / "disc" / "BDMV" / "PLAYLIST" / "00800.mpls"
    playlist.parent.mkdir(parents=True)
    playlist.write_bytes(b"MPLS")
    (tmp_path / "disc" / "BDMV" / "index.bdmv").write_bytes(b"x")
    alias = work_dir_alias(tmp_path / "work")(playlist, 1)
    assert alias != playlist and alias.name == "00800.mpls" and is_bluray_playlist(alias)
    assert alias.read_bytes() == b"MPLS"


def test_stream_changed_since_selection_is_refused_before_the_pass(bluray_encode, monkeypatch):
    """PID relevé à la sélection différent de celui du lancement pour le même index : refus avant la passe."""
    from core.bluray_p7 import prepare as prepare_module

    workflow, config, _, prepare = bluray_encode
    monkeypatch.setattr(prepare_module, "inspect_playlist", lambda *_a, **_k: {
        2: SimpleNamespace(signature=(0x1105, None, "ac3"))})
    config = replace(config, inspected_streams={f"{config.source}|2": (0x1102, "AC3")})
    with pytest.raises(EncodeError, match="0x1102"):
        workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    prepare.assert_not_called()
    workflow._prepare_bluray_dolby_vision(replace(config, inspected_streams={f"{config.source}|2": (0x1105, "AC3")}),
                                          config.work_dir, None)
    prepare.assert_called_once()


def test_previews_never_write_into_the_disc_tree(bluray_encode, tmp_path):
    """Sortie proposée à côté de la MPLS, sans dossier de travail : aperçus hors du disque."""
    workflow, config, _, _ = bluray_encode
    (tmp_path / "BDMV" / "index.bdmv").write_bytes(b"x")
    folder = workflow._preview_output_dir(replace(config, work_dir=None, output=config.source.with_suffix(".mkv")))
    assert "BDMV" not in folder.parts


def test_historic_positional_encode_config_keeps_its_fields(tmp_path):
    """Appel positionnel historique (source, sortie, vidéo, vidéos, audio, copie des sous-titres, sous-titres,
    chapitres) : les champs ajoutés en fin ne décalent rien."""
    config = EncodeConfig(tmp_path / "a.mkv", tmp_path / "b.mkv", VideoEncodeSettings(), [], [], True, [], False)
    assert config.keep_chapters is False and config.subtitle_entry_ids == []


def test_impossible_alias_keeps_the_job_running_with_merged_lines(tmp_path):
    """Alias impossible (autre volume sans lien symbolique) : avertissement, lignes fusionnées comme avant."""
    from core.workflows.encode.line_aliases import split_duplicate_lines

    source = tmp_path / "film.mkv"
    source.write_bytes(b"x")
    config = EncodeConfig(source, tmp_path / "out.mkv", video=VideoEncodeSettings(codec="copy", stream_index=0),
                          audio_tracks=[AudioTrackSettings(1, source_path=source), AudioTrackSettings(1, source_path=source)],
                          copy_subtitles=False)
    actual = split_duplicate_lines(config, lambda _path, _count: None)
    assert [track.source_path for track in actual.audio_tracks] == [source, source]


def test_bridge_keeps_each_occurrence_delay_in_the_historic_track_order(tmp_path):
    """Deux occurrences du même fichier (ancien ``track_order`` sans identifiant), audio à +100 et +450 ms : chaque
    ligne d'encodage reçoit l'identifiant et le délai de son occurrence."""
    from core.workflows.encode.remux_bridge import merge_remux_into_encode_config
    from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry

    source = tmp_path / "film.mkv"
    first = TrackEntry(1, "audio", "AC3", "", "fra", "", time_shift_ms=100)
    second = TrackEntry(1, "audio", "AC3", "", "fra", "", time_shift_ms=450)
    remux = RemuxConfig([SourceInput(source, 0, [first]), SourceInput(source, 1, [second])], tmp_path / "out.mkv",
                        [(0, 1), (1, 1)])
    encode = EncodeConfig(source, tmp_path / "out.mkv", video=VideoEncodeSettings(codec="copy", stream_index=0),
                          audio_tracks=[AudioTrackSettings(1, source_path=source), AudioTrackSettings(1, source_path=source)])
    merged = merge_remux_into_encode_config(encode, remux)
    assert [track.track_entry_id for track in merged.audio_tracks] == [first.entry_id, second.entry_id]
    assert sorted((offset.track_entry_id, offset.offset_ms) for offset in merged.track_time_offsets
                  if offset.track_type == "audio") == sorted([(first.entry_id, 100), (second.entry_id, 450)])


def test_playlist_and_backup_lines_without_ids_keep_their_own_delays(bluray_encode, tmp_path):
    """Même flux audio lu par ``BDMV/PLAYLIST`` (+100 ms) et par sa copie ``BACKUP`` (+450 ms), sans identifiant de
    ligne : une seule passe, chaque ligne garde son délai (alias de la seconde au lancement)."""
    from core.workflows.encode.line_aliases import split_duplicate_lines

    workflow, config, _, prepare = bluray_encode
    (tmp_path / "BDMV" / "index.bdmv").write_bytes(b"x")
    backup = tmp_path / "BDMV" / "BACKUP" / "PLAYLIST" / "00800.mpls"
    backup.parent.mkdir(parents=True)
    backup.touch()
    config = replace(config, audio_tracks=[AudioTrackSettings(2, source_path=config.source),
                                           AudioTrackSettings(2, source_path=backup)],
                     track_time_offsets=[TrackOffset("audio", config.source, 2, 100), TrackOffset("audio", backup, 2, 450)])
    actual = workflow._prepare_bluray_dolby_vision(config, config.work_dir, None)
    assert prepare.call_count == 1 and prepare.call_args.kwargs["retained"] == (2,)
    split = split_duplicate_lines(actual, lambda path, count: tmp_path / f"alias{count}" / path.name)
    second = tmp_path / "alias1" / "p7.mkv"
    assert sorted((str(offset.source_path), offset.offset_ms) for offset in split.track_time_offsets
                  if offset.track_type == "audio") == sorted([(str(prepare.return_value), 100), (str(second), 450)])


def test_bridge_never_gives_an_explicit_line_to_an_anonymous_one(tmp_path):
    """Ligne audio désignée (+100 ms) et ligne anonyme du même flux (+450 ms) : chacune son occurrence, son délai."""
    from core.workflows.encode.remux_bridge import merge_remux_into_encode_config
    from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry

    source = tmp_path / "film.mkv"
    first = TrackEntry(1, "audio", "AC3", "", "fra", "", time_shift_ms=100)
    second = TrackEntry(1, "audio", "AC3", "", "eng", "", time_shift_ms=450)
    remux = RemuxConfig([SourceInput(source, 0, [first, second])], tmp_path / "out.mkv",
                        [(0, 1, first.entry_id), (0, 1, second.entry_id)])
    encode = EncodeConfig(source, tmp_path / "out.mkv", video=VideoEncodeSettings(codec="copy", stream_index=0),
                          audio_tracks=[AudioTrackSettings(1, source_path=source, track_entry_id=first.entry_id),
                                        AudioTrackSettings(1, source_path=source)])
    merged = merge_remux_into_encode_config(encode, remux)
    assert [track.track_entry_id for track in merged.audio_tracks] == [first.entry_id, second.entry_id]
    assert sorted(offset.offset_ms for offset in merged.track_time_offsets if offset.track_type == "audio") == [100, 450]
