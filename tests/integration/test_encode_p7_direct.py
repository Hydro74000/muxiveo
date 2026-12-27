"""Intégration : réencodage et copie normalisée d'un Dolby Vision P7 lus dans la source, sans copie intermédiaire.

Horodatages de la source gardés (trou, cadence variable, piste vidéo non première), sortie P8.1 sans couche
d'amélioration, avec les deux assembleurs.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from core.matroska.editors.dovi import DolbyVisionConfigRecord
from core.matroska.hevc.access_units import iter_hevc_access_units
from core.matroska.hevc.payload_rewriter import rewrite_file_video_payloads
from core.matroska.reader import MatroskaReader
from core.workflows.encode.runtime.storage_guard import WriteSpace
from core.workflows.encode import AudioTrackSettings, EncodeConfig, EncodeWorkflow, QualityMode, VideoEncodeSettings
from tests.integration._synth import wait_task

FRAMES = 48
_TOOLS = ("ffmpeg", "ffprobe", "mediainfo", "dovi_tool")

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in _TOOLS), reason="FFmpeg, MediaInfo et dovi_tool requis")

_TIMES = {
    "regulier": "PTS",
    "trou": "PTS+gte(N\\,24)/TB",
    "variable": "PTS+pow(N/40\\,2)/TB",
}


@pytest.fixture(autouse=True)
def _qt_app(qt_app):
    return qt_app


def _run(*cmd: object) -> str:
    return subprocess.run([str(part) for part in cmd], check=True, capture_output=True, text=True).stdout


def _x265(source: list[str], filters: str, output: Path) -> None:
    _run("ffmpeg", "-y", "-v", "error", *source, "-vf", filters, "-fps_mode", "passthrough", "-enc_time_base", "1:1000",
         "-pix_fmt", "yuv420p10le", "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
         "log-level=0:keyint=12:min-keyint=12:scenecut=0:bframes=2:open-gop=0:colorprim=bt2020:transfer=smpte2084:"
         "colormatrix=bt2020nc", output)


@pytest.fixture(scope="module")
def sources(tmp_path_factory) -> dict[str, Path]:
    """MKV P7 (image de base, couche d'amélioration, RPU MEL) à trois chronologies, et une variante audio d'abord."""
    work = tmp_path_factory.mktemp("p7")
    (work / "p8.json").write_text(json.dumps({"cm_version": "V40", "profile": "8.1", "length": FRAMES}))
    (work / "mel.json").write_text(json.dumps({"mode": 1}))
    _run("dovi_tool", "generate", "-j", work / "p8.json", "-o", work / "p8.bin")
    _run("dovi_tool", "editor", "-i", work / "p8.bin", "-j", work / "mel.json", "-o", work / "mel.bin")
    picture = ["-f", "lavfi", "-i", "testsrc2=s=320x192:r=24000/1001", "-frames:v", str(FRAMES)]
    _x265([*picture, "-an"], "scale=160:96", work / "el.hevc")
    _run("dovi_tool", "inject-rpu", "-i", work / "el.hevc", "-r", work / "mel.bin", "-o", work / "el_rpu.hevc")
    built: dict[str, Path] = {}
    for name, expression in _TIMES.items():
        base, layers, output = work / f"{name}_bl.mkv", work / f"{name}.hevc", work / f"{name}.mkv"
        _x265([*picture], f"setpts={expression}", work / f"{name}_v.mkv")
        _run("ffmpeg", "-y", "-v", "error", "-i", work / f"{name}_v.mkv", "-f", "lavfi", "-i", "sine=r=48000", "-t", "6",
             "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "flac", base)
        _run("ffmpeg", "-y", "-v", "error", "-i", base, "-map", "0:v", "-c", "copy", "-bsf:v", "hevc_mp4toannexb",
             "-f", "hevc", work / "bl.hevc")
        _run("dovi_tool", "mux", "--bl", work / "bl.hevc", "--el", work / "el_rpu.hevc", "-o", layers)
        rewrite_file_video_payloads(
            source=base, track_index=0, injected_hevc=layers, output=output,
            dovi_record=DolbyVisionConfigRecord(profile=7, level=6, rpu_present=True, el_present=True,
                                                bl_present=True, bl_signal_compat_id=6))
        built[name] = output
        # Même image de base en P8.1.
        _run("dovi_tool", "inject-rpu", "-i", work / "bl.hevc", "-r", work / "p8.bin", "-o", layers)
        built[f"p8_{name}"] = work / f"p8_{name}.mkv"
        rewrite_file_video_payloads(
            source=base, track_index=0, injected_hevc=layers, output=built[f"p8_{name}"],
            dovi_record=DolbyVisionConfigRecord(profile=8, level=6, rpu_present=True, el_present=False,
                                                bl_present=True, bl_signal_compat_id=1))
    built["audio_premier"] = work / "audio_premier.mkv"
    _run("ffmpeg", "-y", "-v", "error", "-i", built["trou"], "-map", "0:a", "-map", "0:v", "-c", "copy",
         built["audio_premier"])
    # Étiquette Dolby Vision des MP4, refusée telle quelle en Matroska.
    built["mp4"] = work / "p7.mp4"
    _run("ffmpeg", "-y", "-v", "error", "-i", built["regulier"], "-map", "0", "-c", "copy", "-tag:v", "dvh1", "-strict",
         "unofficial", built["mp4"])
    return built


def _times(path: Path, stream: str) -> list[float]:
    out = _run("ffprobe", "-v", "error", "-select_streams", stream, "-show_entries", "packet=pts_time", "-of", "csv=p=0",
               path)
    return sorted(float(line.strip(",")) for line in out.splitlines() if line.strip(","))


def _streams(path: Path) -> list[dict]:
    return json.loads(_run("ffprobe", "-v", "error", "-show_streams", "-of", "json", path))["streams"]


def _is_picture(nal: bytes) -> bool:
    """Tranche, RPU ou couche d'amélioration : hors jeux de paramètres et SEI, que FFmpeg répète."""
    return nal[0] >> 1 < 32 or nal[0] >> 1 in (62, 63)


def _picture_nals(mkv: Path, index: int) -> list[list[bytes]]:
    """Tranches et RPU de chaque image de la piste vidéo ``index``."""
    reader = MatroskaReader(mkv)
    number = [track.number for track in reader.tracks() if track.track_type == 1][index]
    pictures = []
    for block in reader.blocks(track_numbers={number}):
        nals, cursor = [], 0
        while cursor < len(block.payload):
            size = int.from_bytes(block.payload[cursor:cursor + 4], "big")
            nals.append(block.payload[cursor + 4:cursor + 4 + size])
            cursor += 4 + size
        pictures.append([nal for nal in nals if _is_picture(nal)])
    return pictures


@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
@pytest.mark.parametrize("name", ["regulier", "trou", "variable", "audio_premier"])
def test_p7_reencode_follows_the_source_clock(sources, tmp_path, name, backend):
    source = sources[name]
    index = {stream["codec_type"]: int(stream["index"]) for stream in _streams(source)}
    video = VideoEncodeSettings(codec="libx265", quality_mode=QualityMode.CRF, crf=30, preset="ultrafast",
                                copy_dv=True, stream_index=index["video"], source_path=source)
    config = EncodeConfig(
        source=source, output=tmp_path / "sortie.mkv", video=video, video_tracks=[video],
        audio_tracks=[AudioTrackSettings(stream_index=index["audio"], codec="copy", source_path=source)],
        copy_subtitles=False, duration_s=6.0, work_dir=tmp_path / "work", mux_backend=backend)
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", dovi_tool_bin="dovi_tool", hdr10plus_bin="hdr10plus_tool",
                              mediainfo_bin="mediainfo", generate_nfo=False)
    commands: list[list[str]] = []
    run_cmd = workflow._runner._run_cmd

    def record(cmd, *args, **kwargs):
        commands.append([str(part) for part in cmd])
        return run_cmd(cmd, *args, **kwargs)

    workflow._runner._run_cmd = record  # type: ignore[method-assign]
    state = wait_task(workflow.run(config), timeout=120.0)
    assert state["failed"] is None, state["failed"]

    assert not any(name in part for cmd in commands for part in cmd for name in ("source_annexb", "source_p8"))
    before, after = _times(source, f"{index['video']}"), _times(config.output, "v:0")
    assert len(before) == len(after) == FRAMES
    allowed = 0.045 if name == "variable" else 0.0021  # cadence variable : grille d'une image de l'encodeur
    assert max(abs(a - b) for a, b in zip(before, after)) <= allowed
    assert _times(config.output, "a:0")[0] == pytest.approx(_times(source, "a:0")[0], abs=0.002)
    record_out = next(side for side in next(s for s in _streams(config.output) if s["codec_type"] == "video")
                      ["side_data_list"] if side["side_data_type"] == "DOVI configuration record")
    assert (record_out["dv_profile"], record_out["dv_bl_signal_compatibility_id"], record_out["el_present_flag"]) == (
        8, 1, 0)
    # RPU de sortie : une entrée P8 par image.
    _run("dovi_tool", "extract-rpu", "-i", config.output, "-o", tmp_path / "sortie.bin")
    summary = _run("dovi_tool", "info", "-i", tmp_path / "sortie.bin", "--summary")
    assert f"Frames: {FRAMES}" in summary and "Profile: 8" in summary


@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
@pytest.mark.parametrize("name", ["trou", "audio_premier", "mp4"])
def test_p7_copy_normalized_without_an_intermediate_copy(sources, tmp_path, monkeypatch, name, backend):
    """Copie en P8.1 : même flux que ``dovi_tool convert`` sur la vidéo entière, jamais écrite ; horodatages gardés."""
    source = sources[name]
    index = {stream["codec_type"]: int(stream["index"]) for stream in _streams(source)}
    _run("ffmpeg", "-y", "-v", "error", "-i", source, "-map", f"0:{index['video']}", "-c", "copy", "-bsf:v",
         "hevc_mp4toannexb", "-f", "hevc", tmp_path / "avant.hevc")
    _run("dovi_tool", "-m", "2", "convert", "--discard", "-i", tmp_path / "avant.hevc", "-o", tmp_path / "attendu.hevc")
    video = VideoEncodeSettings(codec="copy", copy_dv=True, dovi_profile="2", stream_index=index["video"],
                                source_path=source)
    config = EncodeConfig(
        source=source, output=tmp_path / "sortie.mkv", video=video, video_tracks=[video],
        audio_tracks=[AudioTrackSettings(stream_index=index["audio"], codec="copy", source_path=source)],
        copy_subtitles=False, duration_s=6.0, work_dir=tmp_path / "work", mux_backend=backend)
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", dovi_tool_bin="dovi_tool", hdr10plus_bin="hdr10plus_tool",
                              mediainfo_bin="mediainfo", generate_nfo=False)
    converted: list[int] = []
    commands: list[list[str]] = []
    run_cmd = workflow._runner._run_cmd

    def record(cmd, *args, **kwargs):
        result = run_cmd(cmd, *args, **kwargs)
        commands.append([str(part) for part in cmd])
        if "convert" in cmd:
            converted.append(Path(cmd[-1]).stat().st_size)
        return result

    # Place prévue pour la vidéo complétée : couche d'amélioration retirée, sans quoi un disque suffisant est refusé.
    written: dict[str, int] = {}
    writing = WriteSpace.writing

    def watch(self, target, size, *, estimated=False):
        if not estimated:
            written[Path(target).name] = size
        return writing(self, target, size, estimated=estimated)

    monkeypatch.setattr(WriteSpace, "writing", watch)
    workflow._runner._run_cmd = record  # type: ignore[method-assign]
    state = wait_task(workflow.run(config), timeout=120.0)
    assert state["failed"] is None, state["failed"]

    expected_size = (tmp_path / "attendu.hevc").stat().st_size
    assert written["sortie.mkv" if backend == "native" else "enc_wrapped.mkv"] == pytest.approx(expected_size, rel=0.05)
    assert len(converted) == 1 and converted[0] < (tmp_path / "attendu.hevc").stat().st_size
    assert _picture_nals(config.output, 0) == [
        [nal.payload for nal in unit.nal_units if _is_picture(nal.payload)]
        for unit in iter_hevc_access_units(tmp_path / "attendu.hevc")]
    assert not any("source_annexb" in part for cmd in commands for part in cmd)
    before, after = _times(source, f"{index['video']}"), _times(config.output, "v:0")
    assert len(before) == len(after) == FRAMES
    assert max(abs(a - b) for a, b in zip(before, after)) <= 0.0021
    out = next(s for s in _streams(config.output) if s["codec_type"] == "video")
    dovi = next(side for side in out["side_data_list"] if side["side_data_type"] == "DOVI configuration record")
    assert (dovi["dv_profile"], dovi["dv_bl_signal_compatibility_id"], dovi["el_present_flag"]) == (8, 1, 0)
    # Image de base intacte.
    assert _run("ffmpeg", "-v", "error", "-i", source, "-map", f"0:{index['video']}", "-f", "md5", "-") == _run(
        "ffmpeg", "-v", "error", "-i", config.output, "-map", "0:v:0", "-f", "md5", "-")


@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_two_dolby_vision_tracks_keep_their_own_clock_and_metadata(sources, tmp_path, backend):
    names = ("p8_trou", "p8_variable")
    videos = [VideoEncodeSettings(codec="libx265", quality_mode=QualityMode.CRF, crf=30, preset="ultrafast",
                                  copy_dv=True, stream_index=0, source_path=sources[name]) for name in names]
    config = EncodeConfig(
        source=sources[names[0]], output=tmp_path / "sortie.mkv", video=videos[0], video_tracks=videos,
        copy_subtitles=False, duration_s=6.0, work_dir=tmp_path / "work", mux_backend=backend)
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", dovi_tool_bin="dovi_tool", hdr10plus_bin="hdr10plus_tool",
                              mediainfo_bin="mediainfo", generate_nfo=False)
    state = wait_task(workflow.run(config), timeout=120.0)
    assert state["failed"] is None, state["failed"]
    videos_out = [s for s in _streams(config.output) if s["codec_type"] == "video"]
    assert len(videos_out) == 2
    for number, (name, stream) in enumerate(zip(names, videos_out)):
        before, after = _times(sources[name], "v:0"), _times(config.output, f"v:{number}")
        assert len(before) == len(after) == FRAMES
        assert max(abs(a - b) for a, b in zip(before, after)) <= 0.045
        dovi = next(side for side in stream["side_data_list"] if side["side_data_type"] == "DOVI configuration record")
        assert (dovi["dv_profile"], dovi["el_present_flag"]) == (8, 0)
        # Un RPU par image, aucune couche d'amélioration.
        assert [[nal[0] >> 1 for nal in picture if nal[0] >> 1 > 31] for picture in _picture_nals(
            config.output, number)] == [[62]] * FRAMES


@pytest.mark.parametrize("backend", ["auto", "ffmpeg"])
@pytest.mark.parametrize("tracks", [1, 2])
def test_dolby_vision_mp4_tag_never_blocks_a_plain_copy(sources, tmp_path, tracks, backend):
    """MP4 étiqueté ``dvh1`` copié tel quel : étiquette refusée par le muxer Matroska de FFmpeg."""
    source = sources["mp4"]
    copied = VideoEncodeSettings(codec="copy", copy_dv=True, stream_index=0, source_path=source)
    encoded = VideoEncodeSettings(codec="libx265", quality_mode=QualityMode.CRF, crf=40, preset="ultrafast",
                                  stream_index=0, source_path=source)
    videos = [encoded, copied][-tracks:]
    config = EncodeConfig(
        source=source, output=tmp_path / "sortie.mkv", video=videos[0], video_tracks=videos, copy_subtitles=False,
        duration_s=6.0, work_dir=tmp_path / "work", mux_backend=backend)
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", dovi_tool_bin="dovi_tool", hdr10plus_bin="hdr10plus_tool",
                              mediainfo_bin="mediainfo", generate_nfo=False)
    state = wait_task(workflow.run(config), timeout=120.0)
    assert state["failed"] is None, state["failed"]
    assert sum(s["codec_type"] == "video" for s in _streams(config.output)) == tracks
    assert _run("ffmpeg", "-v", "error", "-i", source, "-map", "0:v:0", "-c", "copy", "-bsf:v", "hevc_mp4toannexb",
                "-f", "md5", "-") == _run("ffmpeg", "-v", "error", "-i", config.output, "-map", f"0:v:{tracks - 1}",
                                          "-c", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "md5", "-")
