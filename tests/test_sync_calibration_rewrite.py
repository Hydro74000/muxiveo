"""Non-régression : seek du scanner et application des calibrations multi-segments."""
from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from core.workflows.audio_sync import AudioSyncTrack
from core.workflows.audio_sync_scan import AudioSyncScanner, _seek_args
from core.workflows.common.sync_rewrite import SyncRewriteService
from core.workflows.remux_models import RemuxError
from core.workflows.sync_calibration import SyncCalibration, SyncSegment, effective_calibration

_CUT = SyncCalibration((SyncSegment(0, 256.0), SyncSegment(90_000, 0.0)))
_EAC3_PROBE = {"codec_name": "eac3", "codec_long_name": "E-AC-3", "profile": "", "channels": 6,
               "bit_rate": "640000", "tags": {}}


def test_seek_args_preroll_before_window():
    # Pas de seek d'entrée près du début : un seek MKV peut perdre les premiers paquets audio.
    # Découpage toujours sur la chronologie de lecture (départ tardif ou trou comblé avant atrim).
    origin = "aresample=async=1:first_pts=0"
    assert _seek_args(0) == ([], [origin])
    assert _seek_args(0.1) == ([], [origin, "atrim=start=0.100000", "asetpts=PTS-STARTPTS"])
    assert _seek_args(197.0) == (["-ss", "192.000000"], [origin, "atrim=start=5.000000", "asetpts=PTS-STARTPTS"])


def test_scanner_samples_trim_after_input(monkeypatch):
    scanner = AudioSyncScanner("ffmpeg", "ffprobe")
    seen: dict[str, list[str]] = {}

    class _Done:
        returncode = 0
        stdout = b""

    def fake_run(command, **_kwargs):
        seen["cmd"] = command
        return _Done()

    monkeypatch.setattr(scanner, "_run", fake_run)
    scanner.samples(AudioSyncTrack(Path("in.mkv"), 2), 0.0, 10)
    assert "-ss" not in seen["cmd"]
    scanner.samples(AudioSyncTrack(Path("in.mkv"), 2), 30.0, 10)
    cmd = seen["cmd"]
    assert cmd.index("-ss") < cmd.index("-i")
    assert cmd.count("-ss") == 1
    assert cmd[cmd.index("-af") + 1].startswith(
        "aresample=async=1:first_pts=0,atrim=start=5.000000,asetpts=PTS-STARTPTS,")


@pytest.mark.parametrize("method", ["samples", "pitch_samples"])
@pytest.mark.parametrize("start", [4, 8])
def test_scanner_trims_source_window_before_cadence(tmp_path, method, start):
    import shutil
    import wave
    import numpy as np

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg requis")
    sr = 16000
    samples = np.zeros(sr * (start + 4), dtype="<i2")
    samples[start * sr:(start + 1) * sr] = (
        12000 * np.sin(2 * np.pi * 1000 * np.arange(sr) / sr)
    ).astype("<i2")
    path = tmp_path / "cadence.wav"
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, sr, 0, "NONE", "not compressed"))
        output.writeframes(samples.tobytes())
    scanner = AudioSyncScanner(ffmpeg)
    audio = getattr(scanner, method)(AudioSyncTrack(path, 0), start, 1, cadence_filter="atempo=0.5")
    assert len(audio) == sr
    assert np.sqrt(np.mean(audio ** 2)) > 0.1


def test_effective_calibration_ignores_linear():
    assert effective_calibration(SyncCalibration.linear(256)) is None
    assert effective_calibration(_CUT.to_dict()) == _CUT
    assert effective_calibration({"bad": 1}) is None


def _service(monkeypatch, probe=_EAC3_PROBE):
    service = SyncRewriteService(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe")
    monkeypatch.setattr(service, "_probe_stream", lambda _source, _stream_index, **_kwargs: dict(probe))
    # Ce service écrit des octets factices : sa sonde de sortie est simulée
    # comme sa sonde d'entrée. Les horodatages réels sont testés en intégration.
    monkeypatch.setattr(service, "_output_timestamp_offset", lambda *_args: 0.0)
    seen: dict[str, object] = {}

    def fake_run(cmd, destination, _error_prefix, **_kwargs):
        seen["cmd"] = cmd
        destination.write_bytes(b"x")

    monkeypatch.setattr(service, "_run_checked", fake_run)
    return service, seen


def test_audio_rewrite_applies_segments_not_global_delay(tmp_path, monkeypatch):
    service, seen = _service(monkeypatch)
    prepared = service.maybe_materialize(
        source_path=tmp_path / "in.mkv", stream_index=1, track_type="audio", codec="eac3",
        offset_ms=256, tmp_dir=tmp_path, input_idx=2, calibration=_CUT.to_dict(),
    )
    assert prepared is not None
    cmd = cast(list[str], seen["cmd"])
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "[0:1]" in graph and "concat=n=2" in graph
    assert "-af" not in cmd and cmd[cmd.index("-map") + 1] == "[out]"


def test_audio_rewrite_runs_when_first_segment_is_zero(tmp_path, monkeypatch):
    service, seen = _service(monkeypatch)
    calibration = SyncCalibration((SyncSegment(0, 0.0), SyncSegment(60_000, -500.0)))
    prepared = service.maybe_materialize(
        source_path=tmp_path / "in.mkv", stream_index=1, track_type="audio", codec="eac3",
        offset_ms=0, tmp_dir=tmp_path, input_idx=2, calibration=calibration,
    )
    assert prepared is not None and "-filter_complex" in cast(list[str], seen["cmd"])


def test_object_audio_calibration_refused(tmp_path, monkeypatch):
    service, _seen = _service(monkeypatch)
    with pytest.raises(RemuxError, match="multi-segments"):
        service.maybe_materialize(
            source_path=tmp_path / "in.mkv", stream_index=1, track_type="audio", codec="eac3",
            title="English Atmos", offset_ms=256, tmp_dir=tmp_path, input_idx=2, calibration=_CUT,
        )


def test_subtitle_rewrite_uses_calibration(tmp_path, monkeypatch):
    service, _seen = _service(monkeypatch)
    captured: dict[str, object] = {}

    def fake_shift(_src, dst, calibration, **_edits):
        captured["calibration"] = calibration
        Path(dst).write_text("1\n00:00:01,000 --> 00:00:02,000\nx\n", encoding="utf-8")

    monkeypatch.setattr("core.workflows.subtitle_sync.shift_file", fake_shift)
    # Réplique à 0,1 s relevée dans les blocs, départ à 1,5 s, départ de piste annoncé à tort à 1,5 s : extraction en
    # -copyts sur la base 0,1 s, reste de l'origine (1,4 s) intégré au recalage.
    monkeypatch.setattr("core.workflows.common.sync_rewrite.probe_origin_payload",
                        lambda *_a, **_k: {"format": {"start_time": "1.500000", "format_name": "matroska,webm"},
                                           "streams": [{"index": 3, "start_time": "1.500000"}]})
    monkeypatch.setattr("core.workflows.common.sync_rewrite.matroska_early_cue_s", lambda *_a, **_k: 0.1)
    prepared = service.maybe_materialize(
        source_path=tmp_path / "in.mkv", stream_index=3, track_type="subtitle", codec="subrip",
        offset_ms=256, tmp_dir=tmp_path, input_idx=2, calibration=_CUT,
    )
    assert prepared is not None
    expected = [(0.0, _CUT.segments[0].shift_ms - 1400),
                *((s.start_ms + 1400, s.shift_ms - 1400) for s in _CUT.segments[1:])]
    got = [(s.start_ms, s.shift_ms) for s in captured["calibration"].segments]
    assert [value for pair in got for value in pair] == pytest.approx([value for pair in expected for value in pair])
    assert len(got) == len(expected)


def test_bridge_carries_calibration_to_encode(tmp_path):
    from core.workflows.encode.models import AudioTrackSettings, EncodeConfig, VideoEncodeSettings
    from core.workflows.encode.mux_backend import PIPELINE_FFMPEG_DIRECT, encode_native_mux_blockers
    from core.workflows.encode.remux_bridge import merge_remux_into_encode_config
    from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry

    src1, src2, out = tmp_path / "a.mkv", tmp_path / "b.mkv", tmp_path / "out.mkv"
    src1.touch()
    src2.touch()
    video = TrackEntry(mkv_tid=0, track_type="video", codec="HEVC", display_info="", language="und", title="")
    audio = TrackEntry(mkv_tid=1, track_type="audio", codec="EAC3", display_info="", language="fre", title="",
                       time_shift_ms=0, sync_calibration=SyncCalibration(
                           (SyncSegment(0, 0.0), SyncSegment(60_000, -500.0))).to_dict())
    rmx = RemuxConfig(
        sources=[SourceInput(path=src1, file_index=0, tracks=[video]),
                 SourceInput(path=src2, file_index=1, tracks=[audio])],
        output=out, track_order=[(0, 0), (1, 1)],
    )
    enc = EncodeConfig(source=src1, output=out, video=VideoEncodeSettings(),
                       audio_tracks=[AudioTrackSettings(stream_index=1, codec="copy", source_path=src2)])
    merged = merge_remux_into_encode_config(enc, rmx)
    offsets = [o for o in merged.track_time_offsets if o.track_type == "audio"]
    assert len(offsets) == 1 and offsets[0].calibration == audio.sync_calibration
    # L'assemblage natif matérialise la calibration (rewrite_native_sync_tracks) : aucun blocage.
    assert not any("multi-segments" in r for r in encode_native_mux_blockers(merged, pipeline=PIPELINE_FFMPEG_DIRECT))


def test_physical_applies_track_calibration_once(tmp_path, monkeypatch):
    from core.workflows.physical_sync import prepare_physical, preparation_commands
    from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry

    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(1500, 256)))
    track = TrackEntry(0, "audio", "EAC3", "", "fra", "", sync_calibration=calibration.to_dict())
    config = RemuxConfig(
        [SourceInput(tmp_path / "in.mkv", 0, [track])], tmp_path / "out.mkv",
        [(0, 0, track.entry_id)], sync_mode="physical",
    )
    commands = []
    monkeypatch.setattr("core.workflows.physical_sync.probe_timestamp_payload", lambda *_a, **_kw: {})
    prepared = prepare_physical(config, tmp_path, "ffmpeg", lambda cmd, _label: commands.append(cmd))
    assert len(commands) == 1
    assert "concat=n=2" in commands[0][commands[0].index("-filter_complex") + 1]
    assert prepared.sources[-1].tracks[0].sync_calibration is None
    assert prepared.sync_calibrations == {}
    assert track.sync_calibration == calibration.to_dict()
    prepared.sync_mode = "physical"
    assert preparation_commands(prepared, tmp_path, "ffmpeg") == []


def test_pitch_only_calibration_leaves_bitmap_subtitles_untouched(tmp_path):
    """Hauteur seule (synchro chaînée) : audio réécrit, PGS en miroir intact (instants inchangés)."""
    from core.workflows.physical_sync import preparation_commands
    from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry

    pitch = SyncCalibration((SyncSegment(0, 0.0),), cadence_pitch_factor=24000 / 25025)
    audio = TrackEntry(0, "audio", "EAC3", "", "fra", "")
    pgs = TrackEntry(1, "subtitle", "hdmv_pgs_subtitle", "", "fra", "")
    config = RemuxConfig(
        [SourceInput(tmp_path / "in.mkv", 0, [audio, pgs])], tmp_path / "out.mkv",
        [(0, 0, audio.entry_id), (0, 1, pgs.entry_id)], sync_mode="physical", sync_subtitles="mirror",
        sync_calibrations={"0": pitch.to_dict()},
    )
    commands = preparation_commands(config, tmp_path, "ffmpeg", sample_rates={(tmp_path / "in.mkv", 0): 48000})
    assert [mapped.track.track_type for mapped, *_rest in commands] == ["audio"]
    assert effective_calibration(pitch.to_dict(), "subtitle") is None
    assert effective_calibration(pitch.to_dict()) == pitch


# ── Sous-titres image (lot B8) ──────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("codec", ["hdmv_pgs_subtitle", "dvd_subtitle", "S_HDMV/PGS", "VobSub"])
def test_bitmap_subtitles_are_rewritten_only_under_an_effective_calibration(codec):
    from core.workflows.common.sync_rewrite import REWRITE_BITMAP, normalized_rewrite_codec

    service = SyncRewriteService(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe")
    request = {"source_path": "in.mkv", "stream_index": 1, "track_type": "subtitle", "codec": codec}
    assert service.decide(**request, offset_ms=256) is None  # retard constant : conteneur
    decision = service.decide(**request, offset_ms=0, calibration=_CUT)
    assert decision is not None and decision.strategy == REWRITE_BITMAP
    assert decision.codec_key == normalized_rewrite_codec(codec) in {"hdmv_pgs_subtitle", "dvd_subtitle"}
    # Avance constante : l'image à cheval sur zéro n'est reprise que par l'assemblage natif d'un PGS.
    pgs = decision.codec_key == "hdmv_pgs_subtitle"
    assert (service.decide(**request, offset_ms=-256, native=True) is None) is pgs
    assert service.decide(**request, offset_ms=-256, native=False).strategy == REWRITE_BITMAP


def test_bitmap_rewrite_refusals_and_empty_tracks_are_reported(tmp_path, monkeypatch):
    from core.subtitles import bitmap_artifact
    from core.subtitles.bitmap_retime import PgsRetimeError
    from core.workflows.common.sync_rewrite import EmptySubtitleRewrite

    service = SyncRewriteService(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe")
    request = {"source_path": tmp_path / "in.mkv", "stream_index": 1, "track_type": "subtitle",
               "codec": "hdmv_pgs_subtitle", "offset_ms": 0, "calibration": _CUT, "tmp_dir": tmp_path, "input_idx": 3}
    logged: list[str] = []
    service = SyncRewriteService(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", log_cb=logged.append)
    monkeypatch.setattr(bitmap_artifact, "write_retimed_bitmap", lambda *_args, **_kwargs: bitmap_artifact.BitmapArtifact(
        None, 0, ("VobSub : morceau omis.",)))
    with pytest.raises(EmptySubtitleRewrite):
        service.maybe_materialize(**request)
    assert "VobSub : morceau omis." in logged  # avertissements gardés même sans artefact

    def refused(*_args, **_kwargs):
        raise PgsRetimeError("PGS : image incomplète à 12.000 s")

    monkeypatch.setattr(bitmap_artifact, "write_retimed_bitmap", refused)
    with pytest.raises(RemuxError, match="12.000 s"):
        service.maybe_materialize(**request)


def test_validation_accepts_a_calibrated_bitmap_in_both_sync_modes(tmp_path):
    from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
    from core.workflows.remux_validation import track_order_errors

    pgs = TrackEntry(0, "subtitle", "hdmv_pgs_subtitle", "", "fra", "")
    errors = {}
    for mode in ("container", "physical"):
        config = RemuxConfig([SourceInput(tmp_path / "in.mkv", 0, [pgs])], tmp_path / "out.mkv",
                             [(0, 0, pgs.entry_id)], sync_mode=mode, sync_calibrations={"0": _CUT.to_dict()})
        errors[mode] = track_order_errors(config, track_order_parts=lambda item: (item[0], item[1], item[2]))
    assert not any("incompatible" in error for error in errors["container"] + errors["physical"])
    dvb = TrackEntry(0, "subtitle", "dvb_subtitle", "", "fra", "")
    config = RemuxConfig([SourceInput(tmp_path / "in.mkv", 0, [dvb])], tmp_path / "out.mkv", [(0, 0, dvb.entry_id)],
                         sync_calibrations={"0": _CUT.to_dict()})
    assert any("incompatible" in error
               for error in track_order_errors(config, track_order_parts=lambda item: (item[0], item[1], item[2])))


def test_callback_event_waits_are_ended_by_the_callback():
    import threading
    import time

    from core.workflows.common.sync_rewrite import CallbackEvent

    cancelled = threading.Event()
    event = CallbackEvent(cancelled.is_set)
    assert event.wait(0.1) is False
    threading.Timer(0.1, cancelled.set).start()
    started = time.monotonic()
    assert event.wait(5) is True and time.monotonic() - started < 1


def test_retimed_track_with_only_a_composition_invisible_for_b2_is_not_empty():
    from core.subtitles.bitmap_retime import retime_pgs
    from core.workflows.cadence import CadenceMismatch, CadenceType
    from tests.test_bitmap_retime_pgs import HIDDEN, track
    from tests.test_subtitles_pgs import clear

    source = track((2.4, HIDDEN), (4.8, clear()))
    assert source.states == ()
    cadence = SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=CadenceMismatch(CadenceType.CUSTOM, 24, 30, 0.8))
    assert retime_pgs(source, cadence).has_images
    assert not retime_pgs(track((2.4, clear())), cadence).has_images


def test_preview_of_bitmap_rewrites_needs_no_ffmpeg_for_a_matroska_source(tmp_path):
    from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
    from core.workflows.remux_plan import plan_remux
    from core.workflows.remux_sync_rewrite import SyncRewriteSettings

    video = TrackEntry(0, "video", "ffv1", "", "und", "")
    for mode, calibration, shift, rewrites in (("container", _CUT, 0, 1), ("container", None, 500, 0),
                                               ("physical", _CUT, 0, 0)):
        pgs = TrackEntry(1, "subtitle", "hdmv_pgs_subtitle", "", "fra", "", time_shift_ms=shift)
        config = RemuxConfig([SourceInput(tmp_path / "in.mkv", 0, [video, pgs])], tmp_path / "out.mkv",
                             [(0, 0, video.entry_id), (0, 1, pgs.entry_id)], mux_backend="native", sync_mode=mode,
                             sync_calibrations={"0": calibration.to_dict()} if calibration else {})
        plan = plan_remux(config, ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe",
                          sync_rewrite=SyncRewriteSettings(enabled=True))
        kinds = [action.kind for action in plan.preparation_actions]
        assert kinds.count("sync_rewrite") == rewrites, (mode, kinds)
        assert "ffmpeg" not in plan.required_tools, (mode, plan.required_tools)


def test_preview_describes_native_bitmap_steps_and_their_tools(tmp_path):
    from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
    from core.workflows.remux_plan import plan_remux
    from core.workflows.remux_sync_rewrite import SyncRewriteSettings

    video = TrackEntry(0, "video", "mpeg2video", "", "und", "")
    pgs = TrackEntry(1, "subtitle", "hdmv_pgs_subtitle", "", "fra", "")
    for suffix, needs_ffmpeg in ((".mkv", False), (".m2ts", True)):
        config = RemuxConfig([SourceInput(tmp_path / f"in{suffix}", 0, [video, pgs])], tmp_path / "out.mkv",
                             [(0, 0, video.entry_id), (0, 1, pgs.entry_id)], mux_backend="native",
                             sync_mode="physical", sync_calibrations={"0": _CUT.to_dict()})
        plan = plan_remux(config, ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe")
        steps = [action for action in plan.preparation_actions if action.kind == "physical_sync"]
        assert len(steps) == 1 and steps[0].command == () and "natif" in steps[0].description
        if suffix == ".mkv":
            assert "ffmpeg" not in plan.required_tools
        elif needs_ffmpeg:
            assert "ffmpeg" in plan.required_tools
    container = RemuxConfig([SourceInput(tmp_path / "in.mkv", 0, [video, pgs])], tmp_path / "out.mkv",
                            [(0, 0, video.entry_id), (0, 1, pgs.entry_id)], mux_backend="native",
                            sync_calibrations={"0": _CUT.to_dict()})
    disabled = plan_remux(container, ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe",
                          sync_rewrite=SyncRewriteSettings(enabled=False))
    assert any("rewrite_enabled" in error for error in disabled.mapping_errors)


def test_ui_label_of_an_advanced_vobsub_follows_its_forced_offset_mode():
    from types import SimpleNamespace

    from core.workflows.common.sync_rewrite import SYNC_REWRITE_OFFSET_LABEL, ui_sync_rewrite_label_for_track

    def label(shift: int, mode: str = "") -> str:
        track = SimpleNamespace(track_type="subtitle", codec="dvd_subtitle", time_shift_ms=shift, sync_rewrite_mode=mode,
                                sync_calibration=None, title="", display_info="")
        return ui_sync_rewrite_label_for_track(track, enabled=True)

    assert label(-800) == "Sync réelle"
    assert label(-800, "offset") == SYNC_REWRITE_OFFSET_LABEL  # décalage conteneur forcé (A3)
    assert label(800) == SYNC_REWRITE_OFFSET_LABEL
