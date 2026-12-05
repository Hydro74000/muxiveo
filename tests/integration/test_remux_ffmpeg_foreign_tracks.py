"""Muxage FFmpeg multi-source : TrueHD et sous-titre tardif d'une autre source que la vidéo.

Remux complet (pistes étrangères lues depuis leur source, entrelacement strict) et normalisation de
``FfmpegTimelineSync`` appelée directement : TrueHD par une FIFO Matroska (NUT le refuse depuis FFmpeg 9),
sous-titre extrait dans un fichier Matroska puis relu à sa place.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from core.inspector import FileInspector
from core.workflows.remux import RemuxWorkflow
from core.workflows.remux_models import RemuxConfig, SourceInput, tracks_from_file_info
from tests.integration._synth import ffprobe_json, streams_of_type, wait_task

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe requis",
)


@pytest.fixture(autouse=True)
def _qt_app(qt_app):
    return qt_app


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _first_packet_s(path: Path, selector: str) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", selector, "-show_entries", "packet=pts_time",
         "-read_intervals", "%+#1", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    )
    return float(result.stdout.strip())


def _sources(tmp_path: Path) -> tuple[Path, Path]:
    video = tmp_path / "video.mkv"
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=30", "-c:v", "libx264",
            "-pix_fmt", "yuv420p", str(video))
    srt = tmp_path / "late.srt"
    srt.write_text("1\n00:00:25,000 --> 00:00:27,000\nBonjour\n", encoding="utf-8")
    audio = tmp_path / "audio.mkv"
    try:
        _ffmpeg("-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:duration=30", "-i", str(srt),
                "-map", "0", "-map", "1", "-c:a", "truehd", "-strict", "experimental", "-c:s", "srt", str(audio))
    except subprocess.CalledProcessError:
        pytest.skip("encodeur TrueHD indisponible dans ce FFmpeg")
    return video, audio


def test_ffmpeg_backend_keeps_foreign_truehd_and_late_subtitle(tmp_path: Path) -> None:
    video, audio = _sources(tmp_path)
    video_tracks = tracks_from_file_info(FileInspector().inspect(video), file_id="src-0")
    audio_tracks = tracks_from_file_info(FileInspector().inspect(audio), file_id="src-1")
    output = tmp_path / "out.mkv"
    config = RemuxConfig(
        sources=[SourceInput(path=video, file_index=0, tracks=video_tracks),
                 SourceInput(path=audio, file_index=1, tracks=audio_tracks)],
        output=output,
        track_order=[(0, track.mkv_tid, track.entry_id) for track in video_tracks]
        + [(1, track.mkv_tid, track.entry_id) for track in audio_tracks],
        keep_chapters=False,
        mux_backend="ffmpeg",
    )
    state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").run(config), timeout=120.0)

    assert state["failed"] is None, state["failed"]
    probe = ffprobe_json(output)
    assert [stream.get("codec_name") for stream in streams_of_type(probe, "audio")] == ["truehd"]
    assert _first_packet_s(output, "s:0") == pytest.approx(25.0, abs=0.01)


def test_timeline_sync_carries_truehd_and_restores_the_subtitle_origin(tmp_path: Path) -> None:
    import os

    from core.workflows.remux_mapping import resolve_mapped_tracks
    from core.workflows.remux_timeline_sync import FfmpegTimelineSync

    if not hasattr(os, "mkfifo"):
        pytest.skip("mkfifo indisponible")
    video, audio = _sources(tmp_path)
    video_tracks = tracks_from_file_info(FileInspector().inspect(video), file_id="src-0")
    audio_tracks = tracks_from_file_info(FileInspector().inspect(audio), file_id="src-1")
    sources = [SourceInput(path=video, file_index=0, tracks=video_tracks),
               SourceInput(path=audio, file_index=1, tracks=audio_tracks)]
    config = RemuxConfig(sources=sources, output=tmp_path / "out.mkv",
                         track_order=[(0, video_tracks[0].mkv_tid, video_tracks[0].entry_id)]
                         + [(1, track.mkv_tid, track.entry_id) for track in audio_tracks])
    mapped = resolve_mapped_tracks(config)
    truehd = [track for track in mapped if track.track.track_type != "subtitle"]
    subtitle = [track for track in mapped if track.track.track_type != "audio"]
    syncer = FfmpegTimelineSync(ffmpeg_bin="ffmpeg")

    session = syncer.start_live_demux_session(mapped_tracks=truehd, sources=sources, tmp_dir=tmp_path,
                                              base_input_idx=2)
    try:
        (live,) = session.inputs
        copied = tmp_path / "live.mka"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", live.container_format, "-i", str(live.path),
                        "-map", "0", "-c", "copy", str(copied)], check=True, timeout=60)
    finally:
        session.close()
    assert [stream.get("codec_name") for stream in streams_of_type(ffprobe_json(copied), "audio")] == ["truehd"]

    (prepared,) = syncer.prepare_from_mapped_tracks(mapped_tracks=subtitle, sources=sources, tmp_dir=tmp_path,
                                                     base_input_idx=2)
    remuxed = tmp_path / "subtitle.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video),
                    *(["-itsoffset", f"{prepared.input_offset_s:.9f}"] if prepared.input_offset_s else []),
                    "-f", prepared.container_format, "-i", str(prepared.path),
                    "-map", "0:v", "-map", "1:s", "-c", "copy", str(remuxed)], check=True, timeout=60)
    assert _first_packet_s(remuxed, "s:0") == pytest.approx(25.0, abs=0.01)
