"""Matroska qui démarre après zéro : l'assemblage natif recale chaque source sur son départ, comme FFmpeg recale
chaque entrée et comme l'analyse de synchro lit les pistes (remux et encodage, avec et sans synchro)."""
from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from core.inspector import FileInspector
from core.workflows.encode.models import AudioTrackSettings, EncodeConfig, VideoEncodeSettings
from core.workflows.encode.workflow import EncodeWorkflow
from core.workflows.remux import RemuxWorkflow
from core.workflows.remux_models import RemuxConfig, SourceInput, tracks_from_file_info

from ._synth import wait_task

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                       reason="ffmpeg/ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

_CHAPTERS = """;FFMETADATA1
[CHAPTER]
TIMEBASE=1/1000
START=1000
END=2000
title=Un
[CHAPTER]
TIMEBASE=1/1000
START=2000
END=6000
title=Deux
"""


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _source(path: Path, video_s: float, audio_s: float, *, chapters: bool = False) -> Path:
    """Vidéo à ``video_s``, AC-3 à ``audio_s`` portant un bip de 100 ms à 0,5 s de son début (horodatages gardés)."""
    base = path.with_name(f"{path.stem}.base.mkv")
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=6",
            "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:duration=0.1",
            "-filter_complex", "[1:a]adelay=500:all=1,apad=whole_dur=5[a]",
            "-map", "0:v", "-map", "[a]", "-c:v", "ffv1", "-c:a", "ac3", str(base))
    args = ["-itsoffset", str(video_s), "-i", str(base), "-itsoffset", str(audio_s), "-i", str(base)]
    if chapters:
        meta = path.with_suffix(".txt")
        meta.write_text(_CHAPTERS, encoding="utf-8")
        args += ["-i", str(meta), "-map_chapters", "2"]
    _ffmpeg(*args, "-map", "0:v", "-map", "1:a", "-c", "copy", "-copyts", str(path))
    return path


def _starts(path: Path) -> tuple[float, list[float]]:
    """Départ de la vidéo et débuts des chapitres (s)."""
    payload = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=start_time",
         "-show_chapters", "-of", "json", str(path)], check=True, capture_output=True, text=True).stdout)
    return (float(payload["streams"][0]["start_time"]),
            [float(chapter["start_time"]) for chapter in payload.get("chapters", [])])


def _beep_from_video(path: Path) -> float:
    """Instant du bip (fin du premier silence) moins le départ de la vidéo, dans la chronologie du fichier."""
    log = subprocess.run(["ffmpeg", "-hide_banner", "-copyts", "-i", str(path), "-map", "0:a:0",
                          "-af", "silencedetect=n=-30dB:d=0.05", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    ends = [float(line.split("silence_end: ")[1].split()[0]) for line in log.splitlines() if "silence_end" in line]
    assert ends, log[-2000:]
    return ends[0] - _starts(path)[0]


def _remux(tmp_path: Path, output: Path, sources: list[Path], *, backend: str, audio_shift_ms: int = 0,
           rewrite: bool = False, mode: str = "container", chapters: bool = False) -> Path:
    """Vidéo de la première source, audio de la dernière (décalé de ``audio_shift_ms``)."""
    inputs: list[SourceInput] = []
    order: list[tuple[int, int, str]] = []
    for index, path in enumerate(sources):
        tracks = tracks_from_file_info(FileInspector().inspect(path), file_id=f"src-{index}")
        if len(sources) > 1:
            kept = "video" if index == 0 else "audio"
            tracks = [track for track in tracks if track.track_type == kept]
        tracks = [replace(track, time_shift_ms=audio_shift_ms) if track.track_type == "audio" else track
                  for track in tracks]
        inputs.append(SourceInput(path=path, file_index=index, tracks=tracks, has_chapters=chapters and index == 0))
        order.extend((index, track.mkv_tid, track.entry_id) for track in tracks)
    config = RemuxConfig(sources=inputs, output=output, track_order=order, keep_chapters=chapters,
                         mux_backend=backend, work_dir=tmp_path / "work", sync_mode=mode)
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=rewrite)
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    return output


@pytest.mark.parametrize(("audio_shift_ms", "rewrite", "mode"), [
    (0, False, "container"), (-300, False, "container"), (-300, True, "container"), (-300, False, "physical"),
    (400, True, "container"),
])
def test_foreign_matroska_starting_late_is_placed_like_ffmpeg(
        tmp_path: Path, audio_shift_ms: int, rewrite: bool, mode: str) -> None:
    """Audio d'un Matroska dont toutes les pistes démarrent à 2 s, vidéo d'une source à 0 : bip à 0,5 s de la vidéo
    (+ décalage) avec les deux backends ; sans recalage, le natif le plaçait 2 s plus tard."""
    video = _source(tmp_path / "video.mkv", 0.0, 0.0)
    foreign = _source(tmp_path / "foreign.mkv", 2.0, 2.0)
    expected = 0.5 + audio_shift_ms / 1000
    for backend in ("ffmpeg", "native"):
        output = _remux(tmp_path, tmp_path / f"{backend}.mkv", [video, foreign], backend=backend,
                        audio_shift_ms=audio_shift_ms, rewrite=rewrite, mode=mode)
        assert _beep_from_video(output) == pytest.approx(expected, abs=0.005), backend


@pytest.mark.parametrize(("audio_shift_ms", "rewrite"), [(0, False), (-300, False), (-300, True)])
def test_single_matroska_starting_late_is_placed_like_ffmpeg(
        tmp_path: Path, audio_shift_ms: int, rewrite: bool) -> None:
    """Vidéo à 1 s, audio à 0,7 s (départ du fichier) : sortie recalée sur ce départ par les deux backends, bip à
    0,2 s de la vidéo (+ décalage)."""
    source = _source(tmp_path / "late.mkv", 1.0, 0.7)
    for backend in ("ffmpeg", "native"):
        output = _remux(tmp_path, tmp_path / f"{backend}.mkv", [source], backend=backend,
                        audio_shift_ms=audio_shift_ms, rewrite=rewrite)
        assert _starts(output)[0] == pytest.approx(0.3, abs=0.002), backend
        assert _beep_from_video(output) == pytest.approx(0.2 + audio_shift_ms / 1000, abs=0.005), backend


def test_chapters_of_a_matroska_starting_late_follow_its_tracks(tmp_path: Path) -> None:
    """Chapitres à 1 s et 2 s d'un fichier qui démarre à 0,7 s : 0,3 s et 1,3 s dans les deux sorties."""
    source = _source(tmp_path / "late.mkv", 1.0, 0.7, chapters=True)
    for backend in ("ffmpeg", "native"):
        output = _remux(tmp_path, tmp_path / f"{backend}.mkv", [source], backend=backend, chapters=True)
        assert _starts(output)[1] == pytest.approx([0.3, 1.3], abs=0.002), backend


def _encode(tmp_path: Path, output: Path, *, video_source: Path, audio_source: Path, video_codec: str,
            audio_codec: str, backend: str, extra_video: Path | None = None) -> Path:
    videos = [VideoEncodeSettings(codec=video_codec, crf=30, preset="ultrafast", source_path=video_source,
                                  stream_index=0)]
    if extra_video is not None:
        videos.append(VideoEncodeSettings(codec=video_codec, crf=30, preset="ultrafast", source_path=extra_video,
                                          stream_index=0))
    config = EncodeConfig(
        video_source, output, work_dir=tmp_path / f"work-{output.stem}", video=videos[0],
        video_tracks=videos if extra_video is not None else [],
        audio_tracks=[AudioTrackSettings(1, codec=audio_codec, source_path=audio_source)],
        copy_subtitles=False, keep_chapters=False, mux_backend=backend,
    )
    state = wait_task(EncodeWorkflow(ffmpeg_bin="ffmpeg", generate_nfo=False).run(config), timeout=300.0)
    assert state["failed"] is None, state["failed"]
    return output


@pytest.mark.parametrize(("video_codec", "audio_codec", "foreign", "multi"), [
    ("libx264", "copy", False, False),   # vidéo réencodée, audio copié de la même source
    ("libx264", "copy", True, False),    # audio copié d'un Matroska étranger qui démarre à 2,5 s
    ("copy", "aac", False, False),       # vidéo copiée, audio réencodé
    ("libx264", "copy", False, True),    # deux vidéos (assemblage multi-pistes)
])
def test_encode_tracks_of_a_matroska_starting_late_are_placed_like_ffmpeg(
        tmp_path: Path, video_codec: str, audio_codec: str, foreign: bool, multi: bool) -> None:
    """Source à 0,7 s (vidéo à 1 s) : bip à 0,2 s de la vidéo quel que soit le chemin, comme FFmpeg ; sans recalage,
    la vidéo réencodée partait recalée et l'audio copié gardait son horodatage brut (0,7 s d'écart)."""
    source = _source(tmp_path / "late.mkv", 1.0, 0.7)
    other = _source(tmp_path / "other.mkv", 3.0, 2.5)
    audio_source = other if foreign else source
    # Bip à 0,5 s du début de son audio ; chaque source recalée sur son départ (0,7 s ou 2,5 s) : 0,2 s de la vidéo.
    expected = 0.2
    for backend in ("ffmpeg", "native"):
        output = _encode(tmp_path, tmp_path / f"{backend}.mkv", video_source=source, audio_source=audio_source,
                         video_codec=video_codec, audio_codec=audio_codec, backend=backend,
                         extra_video=other if multi else None)
        # Tolérance : FFmpeg retarde parfois la vidéo d'une trame AC-3 (32 ms) au muxage direct.
        assert _beep_from_video(output) == pytest.approx(expected, abs=0.035), backend
