"""Sous-titre texte copié et avancé (décalage conteneur) : mêmes répliques avec les deux backends, quel que soit le
découpage de la source en Clusters (FFmpeg master : 0,33 s ; ici forcé à 100 ms)."""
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

_SRT = ("1\n00:00:00,300 --> 00:00:00,800\nAvant\n\n2\n00:00:00,900 --> 00:00:02,000\nBonjour\n\n"
        "3\n00:00:02,400 --> 00:00:03,400\nSuite\n")


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-nostdin", *args], check=True, capture_output=True, timeout=120)


@pytest.fixture(scope="module")
def sources(tmp_path_factory) -> tuple[Path, Path]:
    folder = tmp_path_factory.mktemp("text-negative-offset")
    srt = folder / "cues.srt"
    srt.write_text(_SRT, encoding="utf-8")
    master, donor = folder / "master.mkv", folder / "donor.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=5", "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
            "-map", "0:v", "-map", "1:a", "-c:v", "ffv1", "-c:a", "flac", str(master))
    # Clusters de 100 ms : la recherche à 1,007 s tomberait après le début de la réplique en cours.
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=880:duration=5", "-i", str(srt), "-map", "0:a", "-map", "1:s",
            "-c:a", "flac", "-c:s", "srt", "-cluster_time_limit", "100", str(donor))
    return master, donor


def _config(tmp_path: Path, master: Path, donor: Path, backend: str) -> RemuxConfig:
    sources, order = [], []
    for index, path in enumerate((master, donor)):
        tracks = tracks_from_file_info(FileInspector().inspect(path), file_id=f"src-{index}")
        if index:
            tracks = [replace(track, time_shift_ms=-1_007, sync_rewrite_mode="offset")
                      if track.track_type == "subtitle" else track for track in tracks]
        sources.append(SourceInput(path, index, tracks))
        order += [(index, track.mkv_tid, track.entry_id) for track in tracks
                  if track.track_type == "subtitle" or not index]
    return RemuxConfig(sources=sources, output=tmp_path / f"out-{backend}.mkv", track_order=order,
                       keep_chapters=False, mux_backend=backend, work_dir=tmp_path / "work")


@pytest.mark.parametrize("rewrite", [True, False], ids=["réécriture active", "réécriture désactivée"])
@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_current_cue_survives_and_earlier_cues_are_dropped(sources, tmp_path, backend, rewrite) -> None:
    config = _config(tmp_path, *sources, backend)
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=rewrite)
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    reader = MatroskaReader(config.output)
    number = next(track.number for track in reader.tracks() if track.codec_id == "S_TEXT/UTF8")
    # « Avant » fini avant zéro : écarté ; « Bonjour » (−107 → 993 ms) : à zéro, raccourci ; « Suite » décalée.
    assert [(block.timestamp_ms, block.duration_ms) for block in reader.blocks(track_numbers={number})] == [
        (0, 993), (1393, 1000)]
