"""Aperçu vidéo des sous-titres image (lot B10) : l'extrait montre, à chaque instant, l'image que la sortie placera là."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from core.inspector import FileInspector
from core.workflows.listen_placement import ListenPlan, ListenResolver
from core.workflows.listen_video import video_excerpt_command
from core.workflows.remux_models import RemuxConfig, SourceInput, tracks_from_file_info

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                       reason="ffmpeg/ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

_RATE = 5  # images/s : image n affichée de n/5 à (n + 1)/5 s, luminance 60 + 4 × (n mod 40)


def _source(path: Path, *, start_s: float = 0.0) -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-nostdin", "-f", "lavfi", "-i",
                    f"color=c=black:s=64x36:r={_RATE}:d=20,geq=lum='60+4*mod(N,40)':cb=128:cr=128",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=20", "-output_ts_offset", str(start_s),
                    "-c:v", "ffv1", "-c:a", "flac", str(path)], check=True, timeout=120)
    return path


def _plan(path: Path, shift_ms: int = 0) -> ListenPlan:
    tracks = tracks_from_file_info(FileInspector().inspect(path), file_id="src")
    for track in tracks:
        if track.track_type == "video":
            track.time_shift_ms = shift_ms
    config = RemuxConfig([SourceInput(path, 0, tracks)], path.with_name("out.mkv"),
                         [(0, track.mkv_tid, track.entry_id) for track in tracks], mux_backend="native")
    return ListenPlan(config)


def _luma(path: Path, at_s: float, *, absolute: bool = False) -> float:
    """Luminance moyenne de l'image affichée à ``at_s`` (depuis le départ du fichier, ou horodatage absolu)."""
    frame = subprocess.run(["ffmpeg", "-v", "error", *(["-copyts"] if absolute else []), "-i", str(path), "-ss",
                            f"{at_s:.3f}", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"], check=True,
                           capture_output=True, timeout=60).stdout
    return float(np.frombuffer(frame, np.uint8).mean())


@pytest.mark.parametrize(("shift_ms", "start_s"), [(0, 0.0), (2000, 0.0), (0, 1.5)])
def test_excerpt_shows_the_picture_the_output_places_at_each_moment(tmp_path, shift_ms, start_s) -> None:
    source = _source(tmp_path / "film.mkv", start_s=start_s)
    video = ListenResolver("ffmpeg", "ffprobe").video(_plan(source, shift_ms))
    assert video is not None and (video.width, video.height, video.hdr) == (64, 36, "")
    output = tmp_path / "excerpt.mkv"
    command = video_excerpt_command("ffmpeg", video, 3000, 4000, output)
    assert command is not None
    subprocess.run(command, check=True, timeout=120)
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=width,height",
                                       "-of", "json", str(output)], check=True, capture_output=True, text=True,
                                      timeout=60).stdout)
    assert abs(float(probe["format"]["duration"]) - 4.0) < 0.25
    assert (probe["streams"][0]["width"], probe["streams"][0]["height"]) == (64, 36)
    for elapsed in (0.1, 1.5, 3.3):  # centres d'images
        # Sortie à 3 s + écart : image de l'instant (sortie − décalage) de la vidéo, sur sa chronologie propre.
        moment = 3.0 + elapsed - shift_ms / 1000
        assert abs(_luma(output, elapsed) - _luma(source, moment)) <= 1.5, (elapsed, moment)


def test_excerpt_before_a_delayed_video_starts_black_then_shows_its_first_picture(tmp_path) -> None:
    source = _source(tmp_path / "film.mkv")
    video = ListenResolver("ffmpeg", "ffprobe").video(_plan(source, 1500))
    output = tmp_path / "excerpt.mkv"
    command = video_excerpt_command("ffmpeg", video, 0, 3000, output)
    assert command is not None
    subprocess.run(command, check=True, timeout=120)
    first = json.loads(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
                                       "-show_entries", "packet=pts_time", "-of", "json", str(output)],
                                      check=True, capture_output=True, text=True, timeout=60).stdout)["packets"]
    assert abs(float(first[0]["pts_time"]) - 1.5) < 1e-3  # rien avant le départ de la vidéo dans la sortie
    assert abs(_luma(output, 1.8, absolute=True) - _luma(source, 0.3)) <= 1.5 and _luma(source, 0.3) > 40
