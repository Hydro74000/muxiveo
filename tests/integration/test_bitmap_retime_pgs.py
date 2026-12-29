"""Recalage PGS rendu par FFmpeg (``overlay``) : piste recalée à l'instant de sortie = source à l'instant d'origine."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from core.subtitles.bitmap_retime import edited_spans, retime_pgs
from core.workflows.cadence import CadenceMismatch, CadenceType
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests.test_subtitles_pgs import GLYPH, WHITE, YELLOW, S, clear, end, ods, pcs, pds, show, stamped, sup, wds
from core.subtitles.pgs import track_from_segments

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg requis")

PLANE = (720, 480)


def _show(rows=GLYPH, **kwargs) -> list[bytes]:
    """Jeu de ``show`` dont la palette définit aussi l'index 0 (noir transparent) : aucune entrée utilisée indéfinie."""
    segments = show(rows, **kwargs)
    return [*segments[:2], pds([(0, 16, 128, 128, 0), (1, *WHITE)]), *segments[3:]]


def _frame(path: Path, time_s: float, background: str = "black") -> np.ndarray:
    """Image RGB du sous-titre incrusté sur ``background`` à ``time_s`` (instants du fichier conservés)."""
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-copyts", "-f", "lavfi", "-i", f"color=c={background}:s={PLANE[0]}x{PLANE[1]}:r=10",
         "-canvas_size", f"{PLANE[0]}x{PLANE[1]}", "-i", str(path), "-filter_complex", "[0:v][1:s]overlay",
         "-ss", f"{time_s:.3f}", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        check=True, capture_output=True, timeout=120)
    return np.frombuffer(result.stdout, np.uint8).reshape(PLANE[1], PLANE[0], 3)


def _check(tmp_path: Path, sets, calibration: SyncCalibration, pairs, blanks, asked=None) -> None:
    source = tmp_path / "source.sup"
    source.write_bytes(sup(*sets))
    track = track_from_segments(stamped(*sets))
    result = retime_pgs(track, calibration, spans=edited_spans(track.states, asked or {}))
    output = tmp_path / "output.sup"
    output.write_bytes(sup(*((item.time_ns / S, item.segments()) for item in result.display_sets)))
    for before, after in pairs:  # deux fonds : un pixel transparent n'y prend pas la même valeur qu'un pixel opaque
        for background in ("black", "0x406080"):
            expected = _frame(source, before, background)
            assert (expected != expected[0, 0]).any(), before
            assert np.array_equal(_frame(output, after, background), expected), (before, after, background)
    for instant in blanks:  # référence : le fond seul (source avant son premier jeu)
        for background in ("black", "0x406080"):
            assert np.array_equal(_frame(output, instant, background), _frame(source, 0.0, background)), instant


def test_silence_and_cut_render_like_the_source(tmp_path) -> None:
    big = [[(column + row) % 3 for column in range(8)] for row in range(4)]
    two = [pcs([(0, 0, True, 200, 100, (2, 1, 4, 2)), (1, 1, False, 300, 400)], plane=PLANE),
           wds([(0, 200, 100, 4, 2), (1, 300, 400, 4, 2)]),
           pds([(0, 16, 128, 128, 0), (1, *WHITE), (2, *YELLOW)]), *ods(0, big),
           *ods(1, GLYPH[::-1]), end()]
    sets = ((9.0, _show(plane=PLANE, x=100, y=400)), (12.0, clear(plane=PLANE)), (13.0, two),
            (14.0, clear(plane=PLANE)))
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, 5_000), SyncSegment(13_500, 3_000)))
    _check(tmp_path, sets, calibration, pairs=((9.5, 9.5), (11.0, 16.0), (13.2, 18.2)), blanks=(12.5, 17.5, 18.7))


def test_edited_and_deleted_images_render_like_the_source(tmp_path) -> None:
    again = [pcs([(0, 0, False, 300, 100)], plane=PLANE, state=0), wds([(0, 300, 100, 4, 2)]), end()]
    sets = ((1.0, _show(plane=PLANE, x=100, y=400)), (3.0, clear(plane=PLANE)), (5.0, again), (7.0, clear(plane=PLANE)),
            (8.0, _show(GLYPH[::-1], plane=PLANE, x=200, y=200)), (9.0, clear(plane=PLANE)))
    _check(tmp_path, sets, SyncCalibration.linear(500), asked={0: (S // 2, 4 * S), 2: None},
           pairs=((2.0, 1.2), (2.0, 4.3), (6.0, 5.8), (6.0, 7.3)), blanks=(4.8, 7.8, 9.0))


def test_palette_fade_under_a_cadence_renders_like_the_source(tmp_path) -> None:
    fade = [pcs([(0, 0, False, 100, 400)], plane=PLANE, state=0, palette_update=True),
            pds([(1, 235, 128, 128, 128)]), end()]
    sets = ((2.4, _show(plane=PLANE, x=100, y=400)), (3.6, fade), (4.8, clear(plane=PLANE)))
    cadence = CadenceMismatch(CadenceType.CUSTOM, 24.0, 30.0, 0.8)
    calibration = SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=cadence)
    _check(tmp_path, sets, calibration, pairs=((3.0, 3.8), (4.2, 5.3)), blanks=(2.9, 6.5))


def test_a_constant_shift_renders_like_the_source(tmp_path) -> None:
    sets = ((1.0, _show(plane=PLANE, x=100, y=400)), (3.0, clear(plane=PLANE)),
            (5.0, _show(GLYPH[::-1], plane=PLANE, x=300, y=100)), (7.0, clear(plane=PLANE)))
    _check(tmp_path, sets, SyncCalibration.linear(1_500), pairs=((1.5, 3.0), (5.5, 7.0)), blanks=(4.6, 8.6))


def test_a_placement_hidden_by_its_crop_is_still_drawn_like_the_source(tmp_path) -> None:
    edge = [[1, 0, 0, 0], [0, 0, 0, 0]]  # pixel opaque hors du recadrage : pgssubdec dessine l'objet entier
    two = [pcs([(0, 0, False, 100, 400), (1, 1, True, 300, 400, (1, 0, 3, 2))], plane=PLANE),
           wds([(0, 100, 400, 4, 2), (1, 300, 400, 3, 2)]), pds([(0, 16, 128, 128, 0), (1, *WHITE)]), *ods(0, GLYPH),
           *ods(1, edge), end()]
    sets = ((2.4, two), (4.8, clear(plane=PLANE)))
    cadence = CadenceMismatch(CadenceType.CUSTOM, 24.0, 30.0, 0.8)
    _check(tmp_path, sets, SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=cadence), pairs=((3.0, 4.0),),
           blanks=(2.9, 6.5))


def test_a_composition_hidden_by_its_crop_and_merged_presentations_render_like_the_source(tmp_path) -> None:
    edge = [[1, 0, 0, 0], [0, 0, 0, 0]]
    hidden = [pcs([(0, 0, False, 300, 300, (1, 0, 3, 2))], plane=PLANE), wds([(0, 300, 300, 3, 2)]),
              pds([(0, 16, 128, 128, 0), (1, *WHITE)]), *ods(0, edge), end()]
    plus = [pcs([(0, 0, False, 100, 400), (1, 1, False, 300, 400, (1, 0, 3, 2))], plane=PLANE, state=0),
            wds([(0, 100, 400, 4, 2), (1, 300, 400, 3, 2)]), *ods(1, edge), end()]
    sets = ((1.2, hidden), (1.6, clear(plane=PLANE)), (2.4, _show(plane=PLANE, x=100, y=400)), (3.2, plus),
            (4.0, clear(plane=PLANE)))
    cadence = CadenceMismatch(CadenceType.CUSTOM, 24.0, 30.0, 0.8)
    _check(tmp_path, sets, SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=cadence),
           pairs=((1.28, 1.6), (2.56, 3.2), (3.6, 4.5)), blanks=(2.1, 5.1))


def test_a_composition_hidden_by_its_crop_across_a_silence_renders_like_the_source(tmp_path) -> None:
    edge = [[1, 0, 0, 0], [0, 0, 0, 0]]
    hidden = [pcs([(0, 0, False, 300, 300, (1, 0, 3, 2))], plane=PLANE), wds([(0, 300, 300, 3, 2)]),
              pds([(0, 16, 128, 128, 0), (1, *WHITE)]), *ods(0, edge), end()]
    sets = ((1.0, hidden), (4.0, clear(plane=PLANE)))
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(2_000, 5_000)))
    _check(tmp_path, sets, calibration, pairs=((1.5, 1.5), (3.0, 8.0)), blanks=(4.5, 9.5))


def test_a_transparent_coloured_entry_next_to_an_opaque_one_renders_like_the_source(tmp_path) -> None:
    defined = [pcs([], plane=(1920, 1080)), wds([(0, 100, 400, 4, 2)]),
               pds([(0, 16, 128, 128, 0), (1, *WHITE), (2, 81, 90, 240, 0)]),
               *ods(0, [[1, 2, 2, 1], [2, 1, 1, 2]]), end()]
    shown = [pcs([(0, 0, False, 100, 400)], plane=PLANE, state=0), end()]
    sets = ((1.0, defined), (2.0, shown), (4.0, clear(plane=PLANE)))
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(3_000, 5_000)))
    _check(tmp_path, sets, calibration, pairs=((2.5, 2.5), (3.5, 8.5)), blanks=(4.0, 9.5))
