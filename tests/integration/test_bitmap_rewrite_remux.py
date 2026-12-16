"""Sous-titres image calibrés (coupes, silence) réécrits en mode container : remux FFmpeg et natif, images relues
dans le MKV final aux instants projetés, départ tardif compris."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from core.inspector import FileInspector
from core.matroska.reader import MatroskaReader
from core.subtitles import pgs, vobsub
from core.workflows.remux import RemuxWorkflow
from core.workflows.remux_models import RemuxConfig, SourceInput, tracks_from_file_info
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests.test_subtitles_pgs import clear, show, sup
from tests.test_subtitles_vobsub import PRIVATE, shown
from tests.test_subtitles_vobsub import _mkv as vobsub_mks

from ._synth import wait_task

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                       reason="ffmpeg/ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

SILENCE = SyncCalibration((SyncSegment(0, 0), SyncSegment(2_000, 3_000)))  # 3 s de silence ajoutées à 2 s


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _source(tmp_path: Path, codec: str, first_s: float) -> Path:
    """Vidéo FFV1 + sous-titre image : une image de ``first_s`` à ``first_s`` + 2 s (instants gardés)."""
    subtitle = tmp_path / ("in.sup" if codec == "pgs" else "in.mks")
    if codec == "pgs":
        subtitle.write_bytes(sup((first_s, show()), (first_s + 2, clear())))
    else:
        vobsub_mks(subtitle, [(round(first_s * 1000), None, shown(176))])  # 176 unités ≈ 2,003 s
    source = tmp_path / f"{codec}.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-copyts", "-i", str(subtitle),
            "-map", "0:v", "-map", "1:s", "-c:v", "ffv1", "-c:s", "copy", str(source))
    return source


def _remux(tmp_path: Path, source: Path, backend: str, sync_mode: str = "container",
           calibration: SyncCalibration = SILENCE) -> Path:
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="src")
    output = tmp_path / f"out_{backend}_{sync_mode}.mkv"
    config = RemuxConfig(sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
                         track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
                         mux_backend=backend, work_dir=tmp_path / f"work_{backend}_{sync_mode}",
                         sync_mode=sync_mode, sync_calibrations={"0": calibration.to_dict()})
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True)
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    return output


def _states(path: Path, codec: str) -> list[tuple[int, int | None, str]]:
    """Images de la piste de sous-titres du MKV, relues par B2 / B3 (instants en ms)."""
    reader = MatroskaReader(path)
    track = next(item for item in reader.tracks() if item.track_type == 0x11)
    blocks = [(block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000,
               block.duration_ns if block.duration_ns is not None else (
                   None if block.duration_ms is None else block.duration_ms * 1_000_000), block.payload)
              for block in reader.blocks(track_numbers={track.number})]
    read = pgs.track_from_blocks(blocks) if codec == "pgs" else vobsub.track_from_blocks(blocks, PRIVATE)
    return [(round(state.start_ns / 1e6), None if state.end_ns is None else round(state.end_ns / 1e6), state.key)
            for state in read.states]


@pytest.mark.parametrize("codec", ["pgs", "vobsub"])
@pytest.mark.parametrize("first_s", [1.0, 300.0])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("sync_mode", ["container", "physical"])
def test_a_calibrated_bitmap_track_is_rewritten_at_its_projected_instants(tmp_path, codec, first_s, backend,
                                                                          sync_mode) -> None:
    source = _source(tmp_path, codec, first_s)
    ((start, end, key),) = _states(source, codec)
    output = _remux(tmp_path, source, backend, sync_mode)
    states = _states(output, codec)
    if first_s < 2:  # image coupée par le silence : [1 s, 2 s) puis [5 s, 6 s)
        expected = [(1000, 2000), (5000, 3000 + end)]
    else:  # après le silence : déplacée de 3 s, départ tardif conservé
        expected = [(start + 3000, end + 3000)]
    assert len(states) == len(expected)
    for (got_start, got_end, _key), (want_start, want_end) in zip(states, expected):  # une unité SPU au plus (VobSub)
        assert got_end is not None and abs(got_start - want_start) <= 12 and abs(got_end - want_end) <= 12
    assert {item[2] for item in states} == {key}


@pytest.mark.parametrize("codec", ["pgs", "vobsub"])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_a_calibrated_bitmap_track_is_rewritten_by_the_encode_routes(tmp_path, qt_app, codec, backend) -> None:
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.encode import EncodeConfig, EncodeWorkflow, VideoEncodeSettings

    source = _source(tmp_path, codec, 1.0)
    ((_start, end, key),) = _states(source, codec)
    config = EncodeConfig(
        source=source, output=tmp_path / f"encode_{backend}.mkv", work_dir=tmp_path / f"encode_work_{backend}",
        video=VideoEncodeSettings(codec="copy"), audio_tracks=[], copy_subtitles=False,
        subtitle_tracks=[(source, 1)], keep_chapters=False, mux_backend=backend,
        track_time_offsets=[TrackOffset("subtitle", source, 1, calibration=SILENCE.to_dict())])
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", sync_rewrite_enabled=True, generate_nfo=False)
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    states = _states(config.output, codec)
    assert len(states) == 2 and {item[2] for item in states} == {key}
    for (got_start, got_end, _key), (want_start, want_end) in zip(states, [(1000, 2000), (5000, 3000 + end)]):
        assert got_end is not None and abs(got_start - want_start) <= 12 and abs(got_end - want_end) <= 12


@pytest.mark.parametrize("codec", ["pgs", "vobsub"])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_a_constant_bitmap_shift_in_physical_mode_is_placed_by_every_backend(tmp_path, codec, backend) -> None:
    """Décalage constant en mode physique : assemblage natif d'un PGS (décalage d'assemblage), sinon images
    recalées (FFmpeg, qui perdait l'image chevauchant zéro, et VobSub) ; mêmes instants partout."""
    source = _source(tmp_path, codec, 1.0)
    ((start, end, key),) = _states(source, codec)
    output = _remux(tmp_path, source, backend, "physical", SyncCalibration.linear(2_500))
    ((got_start, got_end, got_key),) = _states(output, codec)
    assert got_key == key and abs(got_start - start - 2500) <= 1 and abs(got_end - end - 2500) <= 12


@pytest.mark.parametrize("codec", ["pgs", "vobsub"])
def test_shift_subs_writes_the_bitmap_track_of_a_media_as_mks(tmp_path, codec) -> None:
    import json

    from cli.logging import Logger
    from cli.parser import build_parser
    from core.config import AppConfig

    source = _source(tmp_path, codec, 1.0)
    ((_start, end, key),) = _states(source, codec)
    calibration = tmp_path / "calib.json"
    calibration.write_text(json.dumps(SILENCE.to_dict()))
    output = tmp_path / "shifted.mks"
    args = build_parser().parse_args(["shift-subs", "-i", str(source), "--stream", "0:s:0", "-o", str(output),
                                      "--calibration", str(calibration)])
    assert args.func(args, AppConfig(), Logger(fmt="text")) == 0
    states = _states(output, codec)
    assert {item[2] for item in states} == {key} and len(states) == 2
    for (got_start, got_end, _key), (want_start, want_end) in zip(states, [(1000, 2000), (5000, 3000 + end)]):
        assert got_end is not None and abs(got_start - want_start) <= 12 and abs(got_end - want_end) <= 12
