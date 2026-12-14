"""Muxage FFmpeg d'une piste audio copiée et avancée : rien d'antérieur à l'instant demandé dans la sortie."""
from __future__ import annotations

import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from core.inspector import FileInspector
from core.matroska.reader import MatroskaReader
from core.workflows.remux import RemuxWorkflow
from core.workflows.remux_models import RemuxConfig, SourceInput, tracks_from_file_info

from ._synth import wait_task

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                       reason="ffmpeg/ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]


@pytest.mark.parametrize("codec", ["eac3", "dca", "truehd", "flac"])
def test_advanced_copy_has_no_packet_before_the_requested_instant(tmp_path: Path, codec: str) -> None:
    """Image clé toutes les 5 s, piste avancée de 3 007 ms : le point d'accès le plus proche est 3 s plus tôt."""
    source = tmp_path / "film.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=160x120:r=24:d=8", "-f", "lavfi", "-i",
                    "anoisesrc=d=8:r=48000", "-map", "0", "-map", "1", "-ac", "2", "-c:v", "libx264", "-g", "120",
                    "-c:a", codec, "-strict", "-2", str(source)], check=True, timeout=120)
    info = FileInspector().inspect(source)
    tracks = [replace(track, time_shift_ms=-3_007, sync_rewrite_mode="offset") if track.track_type == "audio" else track
              for track in tracks_from_file_info(info, file_id="src-0")]
    config = RemuxConfig(sources=[SourceInput(source, 0, tracks)], output=tmp_path / "sortie.mkv",
                         track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
                         mux_backend="ffmpeg", work_dir=tmp_path / "work")
    state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").run(config), timeout=120.0)
    assert state["failed"] is None, state["failed"]

    def times(path: Path) -> list[float]:
        reader = MatroskaReader(path)
        number = next(track.number for track in reader.tracks() if track.track_type == 2)
        return [block.timestamp_ms for block in reader.blocks(track_numbers={number})]

    written, read = times(config.output), times(source)
    first = written[0]
    assert 0 <= first <= 110 and written == sorted(written)
    # Chaque paquet gardé est à sa place : source moins 3 007 ms (trames TrueHD de 0,8 ms : deux dans la même).
    assert abs(len(written) - sum(time - 3_007 >= first for time in read)) <= 1
