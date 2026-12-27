"""Intégration : flux HEVC brut encodé (Dolby Vision reconnu dans ses RPU, chapitres et balises demandés)."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from core.dovi_profile_detector import DoviSubProfile
from core.inspector import FileInspector, HDRType
from core.runner import TaskCancelledError, TaskSignals
from core.subprocess_utils import ProbeCancelledError
from core.workflows.encode import AudioTrackSettings, EncodeConfig, EncodeWorkflow, QualityMode, VideoEncodeSettings
from tests.integration._synth import wait_task

FRAMES = 36
_TOOLS = ("ffmpeg", "ffprobe", "mediainfo", "dovi_tool")
_HDR = "colorprim=bt2020:colormatrix=bt2020nc:transfer="
_SDR = "colorprim=bt709:colormatrix=bt709:transfer=bt709:"

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in _TOOLS), reason="FFmpeg, MediaInfo et dovi_tool requis")


@pytest.fixture(autouse=True)
def _qt_app(qt_app):
    return qt_app


def _run(*cmd: object) -> str:
    return subprocess.run([str(part) for part in cmd], check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL).stdout


@pytest.fixture(scope="module")
def raw(tmp_path_factory) -> dict[str, Path]:
    """Flux bruts à 24000/1001 : SDR (avec et sans images B), Dolby Vision P7, P8 sur PQ, HLG ou courbe inconnue."""
    work = tmp_path_factory.mktemp("brut")

    def x265(name: str, params: str, size: str = "320x192") -> Path:
        _run("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=24000/1001", "-frames:v", FRAMES,
             "-pix_fmt", "yuv420p10le", "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
             f"log-level=0:keyint=12:{params}", work / f"{name}.hevc")
        return work / f"{name}.hevc"

    built = {"sdr": x265("sdr", "bframes=3"), "sans_b": x265("sans_b", "bframes=0")}
    (work / "p8.json").write_text(json.dumps({"cm_version": "V40", "profile": "8.1", "length": FRAMES}))
    (work / "mel.json").write_text(json.dumps({"mode": 1}))
    _run("dovi_tool", "generate", "-j", work / "p8.json", "-o", work / "p8.bin")
    _run("dovi_tool", "editor", "-i", work / "p8.bin", "-j", work / "mel.json", "-o", work / "mel.bin")
    for name, params in (("pq", _HDR + "smpte2084"), ("hlg", _HDR + "arib-std-b67"), ("inconnu", "bframes=3"),
                         ("hlg_sans_b", _HDR + "arib-std-b67:bframes=0"), ("sdr", _SDR + "bframes=3")):
        built[f"p8_{name}"] = work / f"p8_{name}.hevc"
        _run("dovi_tool", "inject-rpu", "-i", x265(name, params), "-r", work / "p8.bin", "-o", built[f"p8_{name}"])
    _run("dovi_tool", "inject-rpu", "-i", x265("el", _HDR + "smpte2084", "160x96"), "-r", work / "mel.bin", "-o",
         work / "el_rpu.hevc")
    built["p8_sans_b"] = work / "p8_sans_b.hevc"
    _run("dovi_tool", "inject-rpu", "-i", x265("base_sans_b", _HDR + "smpte2084:bframes=0"), "-r", work / "p8.bin", "-o",
         built["p8_sans_b"])
    built["p7"] = work / "p7.hevc"
    _run("dovi_tool", "mux", "--bl", work / "pq.hevc", "--el", work / "el_rpu.hevc", "-o", built["p7"])
    # TS sans descripteur Dolby Vision, en seconde piste (sans images B, FFmpeg n'écrit pas l'autre) : MediaInfo n'y
    # voit que le HDR10.
    _run("dovi_tool", "mux", "--bl", x265("pq_sans_b", _HDR + "smpte2084:bframes=0"), "--el", work / "el_rpu.hevc",
         "-o", work / "p7_sans_b.hevc")
    for name in ("sans_b", "p7_sans_b"):
        _run("ffmpeg", "-y", "-v", "error", "-r", "24000/1001", "-i", work / f"{name}.hevc", "-c", "copy",
             work / f"{name}.ts")
    built["ts"] = work / "deux.ts"
    _run("ffmpeg", "-y", "-v", "error", "-i", work / "sans_b.ts", "-i", work / "p7_sans_b.ts", "-map", "0:v",
         "-map", "1:v", "-c", "copy", built["ts"])
    # TS seul en base SDR (P8.2) : son RPU ne dit pas la compatibilité.
    _run("dovi_tool", "inject-rpu", "-i", x265("base_sdr", _SDR + "bframes=0"), "-r", work / "p8.bin", "-o",
         work / "p82.hevc")
    built["ts_sdr"] = work / "p82.ts"
    _run("ffmpeg", "-y", "-v", "error", "-r", "24000/1001", "-i", work / "p82.hevc", "-c", "copy", built["ts_sdr"])
    return built


def _workflow() -> EncodeWorkflow:
    return EncodeWorkflow(ffmpeg_bin="ffmpeg", dovi_tool_bin="dovi_tool", hdr10plus_bin="hdr10plus_tool",
                          mediainfo_bin="mediainfo", generate_nfo=False)


def _times(path: Path, stream: str = "v:0") -> list[float]:
    out = _run("ffprobe", "-v", "error", "-select_streams", stream, "-show_entries", "packet=pts_time", "-of", "csv=p=0",
               path)
    return sorted(float(line.strip(",")) for line in out.splitlines() if line.strip(","))


def _assert_source_cadence(path: Path, stream: str = "v:0") -> None:
    times = _times(path, stream)
    assert len(times) == FRAMES
    assert all(abs(time - times[0] - rank * 1001 / 24000) <= 0.0015 for rank, time in enumerate(times))


@pytest.mark.parametrize(("name", "hdr", "profile", "compat"), [
    ("sdr", HDRType.NONE, None, None), ("p7", HDRType.DOLBY_VISION, 7, None),
    ("p8_pq", HDRType.DOLBY_VISION, 8, 1), ("p8_hlg", HDRType.DOLBY_VISION, 8, 4),
    ("p8_inconnu", HDRType.DOLBY_VISION, 8, None), ("p8_sdr", HDRType.DOLBY_VISION, 8, 2),
])
def test_dolby_vision_of_a_raw_stream_is_inspected(raw, name, hdr, profile, compat):
    video = FileInspector().inspect(raw[name]).video_tracks[0]
    assert (video.hdr_type, video.dovi_profile, video.dovi_compat_id) == (hdr, profile, compat)
    assert video.dovi_el_type == ("MEL" if name == "p7" else None)


def test_dolby_vision_of_a_transport_stream_without_descriptor(raw, tmp_path):
    tracks = FileInspector().inspect(raw["ts"]).video_tracks
    assert [(t.hdr_type, t.dovi_profile) for t in tracks] == [(HDRType.NONE, None), (HDRType.DOLBY_VISION, 7)]
    video = VideoEncodeSettings(codec="libx265", quality_mode=QualityMode.CRF, crf=30, preset="ultrafast", copy_dv=True,
                                source_path=raw["ts"], stream_index=tracks[1].index)
    config = EncodeConfig(source=raw["ts"], output=tmp_path / "sortie.mkv", video=video, video_tracks=[video],
                          copy_subtitles=False, duration_s=1.5, work_dir=tmp_path / "work", mux_backend="auto")
    state = wait_task(_workflow().run(config), timeout=120.0)
    assert state["failed"] is None, state["failed"]
    assert '"dv_profile": 8' in _run("ffprobe", "-v", "error", "-show_streams", "-of", "json", config.output)


@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
@pytest.mark.parametrize(("name", "record"), [("sdr", None), ("p7", (8, 1)), ("p8_pq", (8, 1)), ("p8_hlg", (8, 4)),
                                              ("p8_sdr", (8, 2))])
def test_raw_stream_reencoded_with_both_muxers(raw, tmp_path, name, record, backend):
    source = raw[name]
    video = VideoEncodeSettings(codec="libx265", quality_mode=QualityMode.CRF, crf=30, preset="ultrafast",
                                copy_dv=record is not None, source_path=source)
    config = EncodeConfig(source=source, output=tmp_path / "sortie.mkv", video=video, video_tracks=[video],
                          tag_sources=[source], copy_subtitles=False, duration_s=1.5, work_dir=tmp_path / "work",
                          mux_backend=backend)
    workflow = _workflow()
    assert workflow.validate(config) == []
    state = wait_task(workflow.run(config), timeout=120.0)
    assert state["failed"] is None, state["failed"]
    _assert_source_cadence(config.output)
    stream = json.loads(_run("ffprobe", "-v", "error", "-show_streams", "-of", "json", config.output))["streams"][0]
    found = next((side for side in stream.get("side_data_list", ()) if "dv_profile" in side), None)
    assert (found and (found["dv_profile"], found["dv_bl_signal_compatibility_id"])) == record


@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_two_raw_streams_reencoded_together(raw, tmp_path, backend):
    videos = [VideoEncodeSettings(codec="libx265", quality_mode=QualityMode.CRF, crf=30, preset="ultrafast",
                                  source_path=raw[name]) for name in ("sdr", "sans_b")]
    config = EncodeConfig(source=raw["sdr"], output=tmp_path / "sortie.mkv", video=videos[0], video_tracks=videos,
                          copy_subtitles=False, duration_s=1.5, work_dir=tmp_path / "work", mux_backend=backend)
    state = wait_task(_workflow().run(config), timeout=120.0)
    assert state["failed"] is None, state["failed"]
    _assert_source_cadence(config.output, "v:0")
    _assert_source_cadence(config.output, "v:1")


@pytest.mark.parametrize("backend", ["auto", "ffmpeg"])
def test_raw_stream_without_b_frames_is_copied_at_its_own_rate(raw, tmp_path, backend):
    """Copie à côté d'une piste réencodée : cadence du flux, pas les 25 i/s supposés par FFmpeg."""
    videos = [VideoEncodeSettings(codec="libx265", quality_mode=QualityMode.CRF, crf=30, preset="ultrafast",
                                  source_path=raw["sdr"]),
              VideoEncodeSettings(codec="copy", source_path=raw["sans_b"])]
    config = EncodeConfig(source=raw["sdr"], output=tmp_path / "sortie.mkv", video=videos[0], video_tracks=videos,
                          copy_subtitles=False, duration_s=1.5, work_dir=tmp_path / "work", mux_backend=backend)
    state = wait_task(_workflow().run(config), timeout=120.0)
    assert state["failed"] is None, state["failed"]
    _assert_source_cadence(config.output, "v:0")
    _assert_source_cadence(config.output, "v:1")
    assert "24000/1001" in _run("ffprobe", "-v", "error", "-select_streams", "v:1", "-show_entries",
                                "stream=r_frame_rate", "-of", "csv=p=0", config.output)


@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_copied_raw_dolby_vision_gets_its_container_record(raw, tmp_path, backend):
    """Audio réencodé à côté : la copie d'un P8.1 brut écrit le record absent du flux, image et RPU inchangés."""
    _run("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=d=1.5", "-c:a", "flac", tmp_path / "son.mkv")
    video = VideoEncodeSettings(codec="copy", copy_dv=True, source_path=raw["p8_sans_b"])
    config = EncodeConfig(source=raw["p8_sans_b"], output=tmp_path / "sortie.mkv", video=video, video_tracks=[video],
                          audio_tracks=[AudioTrackSettings(stream_index=0, codec="aac", bitrate_kbps=96,
                                                           source_path=tmp_path / "son.mkv")],
                          copy_subtitles=False, duration_s=1.5, work_dir=tmp_path / "work", mux_backend=backend)
    workflow = _workflow()
    assert workflow.validate(config) == []
    state = wait_task(workflow.run(config), timeout=120.0)
    assert state["failed"] is None, state["failed"]
    _assert_source_cadence(config.output)
    stream = json.loads(_run("ffprobe", "-v", "error", "-show_streams", "-of", "json", config.output))["streams"][0]
    found = next(side for side in stream["side_data_list"] if "dv_profile" in side)
    assert (found["dv_profile"], found["dv_bl_signal_compatibility_id"]) == (8, 1)

    images = [[line.split(",")[-1] for line in _run("ffmpeg", "-v", "error", "-i", path, "-map", "0:v:0", "-f",
                                                    "framemd5", "-").splitlines() if not line.startswith("#")]
              for path in (raw["p8_sans_b"], config.output)]
    assert images[0] == images[1] and len(images[0]) == FRAMES
    _run("dovi_tool", "extract-rpu", "-i", config.output, "-o", tmp_path / "sortie.bin")
    assert (tmp_path / "sortie.bin").read_bytes() == (raw["p8_sans_b"].parent / "p8.bin").read_bytes()


@pytest.mark.parametrize("backend", ["auto", "ffmpeg"])
def test_copied_dolby_vision_is_signalled_next_to_another_video(raw, tmp_path, backend):
    """P8.4 brut et P7 d'un TS sans descripteur copiés à côté d'une vidéo réencodée : chacun son record."""
    second = FileInspector().inspect(raw["ts"]).video_tracks[1].index
    videos = [VideoEncodeSettings(codec="libx265", quality_mode=QualityMode.CRF, crf=30, preset="ultrafast",
                                  source_path=raw["sdr"]),
              VideoEncodeSettings(codec="copy", copy_dv=True, source_path=raw["p8_hlg_sans_b"]),
              VideoEncodeSettings(codec="copy", copy_dv=True, source_path=raw["ts"], stream_index=second)]
    config = EncodeConfig(source=raw["sdr"], output=tmp_path / "sortie.mkv", video=videos[0], video_tracks=videos,
                          copy_subtitles=False, duration_s=1.5, work_dir=tmp_path / "work", mux_backend=backend)
    workflow = _workflow()
    assert workflow.validate(config) == []
    state = wait_task(workflow.run(config), timeout=120.0)
    assert state["failed"] is None, state["failed"]
    streams = json.loads(_run("ffprobe", "-v", "error", "-show_streams", "-of", "json", config.output))["streams"]
    found = [next(((side["dv_profile"], side["dv_bl_signal_compatibility_id"], side["el_present_flag"])
                   for side in stream.get("side_data_list", ()) if "dv_profile" in side), None) for stream in streams]
    assert found == [None, (8, 4, 0), (7, 6, 1)]


def test_raw_stream_is_never_a_variable_rate(raw, tmp_path):
    """FFprobe annonce 24000/1001 et 25 i/s de moyenne pour un flux sans horodatage."""
    source = _workflow()._interpolation_source(VideoEncodeSettings(codec="libx265", copy_dv=True), raw["p8_pq"])
    assert not source.is_vfr and source.decode_rate == "24000/1001"


def test_copy_of_a_raw_stream_with_b_frames_is_refused_before_the_job(raw, tmp_path):
    video = VideoEncodeSettings(codec="copy", source_path=raw["p7"])
    config = EncodeConfig(source=raw["p7"], output=tmp_path / "sortie.mkv", video=video, video_tracks=[video])
    assert any("flux brut sans horodatage" in error for error in _workflow().validate(config))


def test_undetermined_base_layer_is_reported(raw, tmp_path):
    video = VideoEncodeSettings(codec="libx265", copy_dv=True, source_path=raw["p8_inconnu"])
    config = EncodeConfig(source=raw["p8_inconnu"], output=tmp_path / "sortie.mkv", video=video, video_tracks=[video])
    workflow = _workflow()
    assert any("traitée en PQ" in line
               for line in workflow.config_warnings(workflow.resolve_dovi_sources(config)))


def test_sdr_base_of_a_transport_stream_is_p82(raw):
    """Descripteur absent, base SDR : la compatibilité vient du transfert, jamais P8.0 supposé."""
    assert _workflow()._dovi_sub_profile(raw["ts_sdr"], 0, allow_tool_fallback=True) is DoviSubProfile.P8_2


def test_probe_of_a_transport_stream_is_cancellable(raw):
    workflow, cancel = _workflow(), threading.Event()
    cancel.set()
    workflow.set_probe_cancel_event(cancel)
    with pytest.raises(ProbeCancelledError):
        workflow._dovi_sub_profile(raw["ts"], 1, allow_tool_fallback=True)


def test_cancelling_the_job_stops_the_probe_without_freezing_its_result(raw):
    """Jeton du job (interface : aucun jeton de sonde posé) ; une sonde annulée est refaite au lancement suivant."""
    workflow, signals = _workflow(), TaskSignals()
    video = VideoEncodeSettings(codec="copy", copy_dv=True, stream_index=1, source_path=raw["ts"])
    config = EncodeConfig(source=raw["ts"], output=raw["ts"].with_suffix(".mkv"), video=video, video_tracks=[video])
    signals._cancel_event.set()
    with pytest.raises(TaskCancelledError):
        workflow.resolve_dovi_sources(config, allow_tool_fallback=True, signals=signals)
    resolved = workflow.resolve_dovi_sources(config, allow_tool_fallback=True, signals=TaskSignals())
    assert resolved.video.copied_dovi_record is not None


def test_level_of_a_copied_stream_stays_decodable(raw):
    """UHD à 120 i/s : niveau plafonné comme par l'éditeur du muxage FFmpeg, quel que soit l'assembleur."""
    workflow = _workflow()
    video = VideoEncodeSettings(codec="copy", copy_dv=True, stream_index=0, source_path=raw["p8_sans_b"])
    config = EncodeConfig(source=raw["p8_sans_b"], output=raw["p8_sans_b"].with_suffix(".mkv"), video=video,
                          video_tracks=[video])
    stream = {**workflow._stream_info(raw["p8_sans_b"], 0), "width": 3840, "height": 2160,
              "r_frame_rate": "120/1", "avg_frame_rate": "120/1"}
    with patch.object(workflow, "_stream_info", return_value=stream):
        resolved = workflow.resolve_dovi_sources(config, allow_tool_fallback=True)
    assert resolved.video.copied_dovi_record is not None and resolved.video.copied_dovi_record.level == 9
