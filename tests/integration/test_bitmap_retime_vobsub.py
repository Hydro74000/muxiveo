"""Recalage VobSub rendu par FFmpeg (``dvdsubdec`` + ``overlay``) : sortie à l'instant recalé = source à l'instant
d'origine, écrans vides égaux au fond seul. Paquets à une seule image : ``dvdsubdec`` garde l'image décodée lors d'un
changement de couleur sans nouvelles adresses et ignore CHG_COLCON (modèle DVD suivi par B3, oracle du lot)."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from core.subtitles.bitmap_retime import edited_spans, retime_vobsub
from core.subtitles.vobsub import track_from_blocks
from core.workflows.cadence import CadenceMismatch, CadenceType
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests.test_subtitles_vobsub import COLORS, OPAQUE, PRIVATE, STA, STP, _mkv, colcon, shown, spu

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg requis")

PLANE = (720, 576)


def _frame(path: Path, time_s: float, background: str) -> np.ndarray:
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-copyts", "-f", "lavfi", "-i", f"color=c={background}:s={PLANE[0]}x{PLANE[1]}:r=10",
         "-canvas_size", f"{PLANE[0]}x{PLANE[1]}", "-i", str(path), "-filter_complex", "[0:v][1:s]overlay",
         "-ss", f"{time_s:.3f}", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        check=True, capture_output=True, timeout=120)
    return np.frombuffer(result.stdout, np.uint8).reshape(PLANE[1], PLANE[0], 3)


def _check(tmp_path: Path, blocks, calibration: SyncCalibration, pairs, blanks, asked=None) -> None:
    """``blocks`` : ``(instant ms, durée ms ou None, paquet)``."""
    source = tmp_path / "source.mks"
    _mkv(source, blocks)
    track = track_from_blocks([(time_ms * 1_000_000, None if duration is None else duration * 1_000_000, payload)
                               for time_ms, duration, payload in blocks], PRIVATE)
    result = retime_vobsub(track, calibration, spans=edited_spans(track.states, asked or {}))
    output = tmp_path / "output.mks"
    _mkv(output, [(packet.time_ns // 1_000_000,
                   None if packet.duration_ns is None else round(packet.duration_ns / 1_000_000), packet.payload())
                  for packet in result.packets])
    for before, after in pairs:
        for background in ("black", "0x406080"):
            expected = _frame(source, before, background)
            assert (expected != expected[0, 0]).any(), before
            assert np.array_equal(_frame(output, after, background), expected), (before, after, background)
    for instant in blanks:
        for background in ("black", "0x406080"):
            assert np.array_equal(_frame(output, instant, background), _frame(source, 0.0, background)), instant


def test_a_cut_and_a_silence_render_like_the_source(tmp_path) -> None:
    blocks = [(1000, None, shown(180)), (5000, None, shown(180, x=300))]
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(1_500, -1_000), SyncSegment(6_000, 4_000)))
    _check(tmp_path, blocks, calibration, pairs=((1.2, 1.2), (2.8, 1.8), (5.5, 4.5), (6.5, 10.5)),
           blanks=(2.3, 5.5, 12.5))


def test_edited_and_deleted_images_render_like_the_source(tmp_path) -> None:
    blocks = [(1000, None, shown(180)), (5000, None, shown(180, x=300)), (9000, None, shown(180, x=200))]
    _check(tmp_path, blocks, SyncCalibration.linear(500), asked={0: (500_000_000, 4_000_000_000), 1: None},
           pairs=((1.5, 1.2), (1.5, 4.3), (9.5, 10.0)), blanks=(4.8, 6.0, 12.5))


def test_chg_colcon_under_a_cadence_renders_like_the_source(tmp_path) -> None:
    rows = [[1] * 8 for _ in range(4)]
    bands = colcon([(501, 502, [(103, (0, 3, 3, 3), (0, 15, 15, 15)), (106, (0, 1, 1, 1), (0, 0, 0, 0))])])
    payload = spu([(0, STA + COLORS + OPAQUE + bands), (180, STP)], rows)
    cadence = CadenceMismatch(CadenceType.CUSTOM, 24.0, 30.0, 0.8)
    _check(tmp_path, [(2400, None, payload)], SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=cadence),
           pairs=((2.8, 3.5), (4.0, 5.0)), blanks=(2.9, 6.4))


def test_registers_of_a_previous_packet_render_like_the_source(tmp_path) -> None:
    first = shown(180)
    second = spu([(0, STA), (90, STP)], x=300)
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(4_000, 2_000)))
    _check(tmp_path, [(1000, None, first), (5000, None, second)], calibration, pairs=((1.5, 1.5), (5.5, 7.5)),
           blanks=(3.5, 9.0))


def test_a_packet_without_stop_ended_by_its_block_duration_renders_like_the_source(tmp_path) -> None:
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(1_500, 3_000)))
    _check(tmp_path, [(1000, 1200, shown(None))], calibration, pairs=((1.2, 1.2), (2.0, 5.0)), blanks=(2.5, 6.0))


def test_a_packet_without_stop_nor_duration_is_written_as_the_dvd_model_shows_it(tmp_path) -> None:
    """``dvdsubdec`` n'affiche pas un paquet sans arrêt ni durée ; le modèle DVD (B3) l'affiche jusqu'au paquet
    suivant : la sortie, arrêtée ou remplacée explicitement, se rend comme ce paquet muni d'un arrêt."""
    blocks = [(1000, None, shown(None)), (3000, None, shown(180, x=300))]
    source, reference, output = tmp_path / "source.mks", tmp_path / "reference.mks", tmp_path / "output.mks"
    _mkv(source, blocks)
    _mkv(reference, [(1000, None, shown(170)), (3000, None, shown(180, x=300))])
    track = track_from_blocks([(time_ms * 1_000_000, None, payload) for time_ms, _duration, payload in blocks], PRIVATE)
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(2_000, 3_000)))
    result = retime_vobsub(track, calibration)
    _mkv(output, [(packet.time_ns // 1_000_000,
                   None if packet.duration_ns is None else round(packet.duration_ns / 1_000_000), packet.payload())
                  for packet in result.packets])
    assert np.array_equal(_frame(source, 1.5, "black"), _frame(source, 0.0, "black"))  # constat dvdsubdec
    for before, after in ((1.5, 1.5), (1.5, 5.5), (4.0, 7.0)):
        for background in ("black", "0x406080"):
            expected = _frame(reference, before, background)
            assert (expected != expected[0, 0]).any(), before
            assert np.array_equal(_frame(output, after, background), expected), (before, after, background)
    for background in ("black", "0x406080"):
        assert np.array_equal(_frame(output, 3.5, background), _frame(source, 0.0, background))
