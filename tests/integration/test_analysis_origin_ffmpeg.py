"""Origine d'une analyse restreinte à une piste sur une entrée MPEG-TS (``bluray:`` en est une).

FFmpeg recale l'origine d'une entrée à discontinuités sur le premier des flux décodés : une piste qui démarre après
la vidéo, décodée seule, serait mesurée sur son propre départ. ``origin_shift_s`` doit rendre exactement la
chronologie du fichier (celle de toutes ses pistes), avec ou sans recherche.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from core.workflows.audio_sync_scan import origin_shift_s

pytestmark = pytest.mark.skipif(not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
                                reason="FFmpeg et ffprobe requis")


def _run(*args: str) -> str:
    return subprocess.run(list(args), check=True, capture_output=True, text=True, timeout=120).stdout


@pytest.fixture(scope="module")
def delayed_ts(tmp_path_factory) -> Path:
    """Vidéo à 0,5 s, audio à 1,0 s."""
    folder = tmp_path_factory.mktemp("origin")
    base, delayed = folder / "base.ts", folder / "delayed.ts"
    _run("ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=160x120:r=24:d=4",
         "-f", "lavfi", "-i", "sine=f=440:d=4", "-map", "0", "-map", "1", "-c:v", "libx264", "-c:a", "ac3",
         "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", str(base))
    _run("ffmpeg", "-nostdin", "-v", "error", "-y", "-itsoffset", "0.5", "-i", str(base), "-itsoffset", "1.0",
         "-i", str(base), "-map", "0:v", "-map", "1:a", "-c", "copy", "-muxdelay", "0", "-muxpreload", "0",
         "-f", "mpegts", str(delayed))
    return delayed


def _first_audio_pts(*args: str) -> int:
    lines = [line for line in _run("ffmpeg", "-nostdin", "-v", "error", *args, "-c", "copy", "-f", "framecrc",
                                   "-").splitlines() if line and not line.startswith("#")]
    audio = 1 if "0:v" in args else 0
    return int(next(line for line in lines if line.split(",")[0].strip() == str(audio)).split(",")[2])


@pytest.mark.parametrize("seek", [None, 0.3, 1.2])
def test_audio_alone_gets_the_file_origin_back(delayed_ts: Path, seek: float | None) -> None:
    probe = json.loads(_run("ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                            "stream=start_time:format=start_time", "-of", "json", str(delayed_ts)))
    shift = origin_shift_s(float(probe["streams"][0]["start_time"]), float(probe["format"]["start_time"]),
                           seek or 0.0)
    seek_args = ["-ss", str(seek)] if seek is not None else []
    # Référence : vidéo et audio décodés ensemble (la vidéo, première, fixe l'origine du fichier).
    expected = _first_audio_pts(*seek_args, "-i", str(delayed_ts), "-map", "0:v", "-map", "0:a")
    alone = _first_audio_pts(*seek_args, *(["-itsoffset", f"{shift:.6f}"] if shift > 0 else []),
                             "-i", str(delayed_ts), "-map", "0:a")
    assert alone == expected
    assert shift == pytest.approx(max(0.0, 0.5 - (seek or 0.0)), abs=1e-6)
