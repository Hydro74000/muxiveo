"""Bords et déplacement d'une réplique sur la frise (``core/workflows/cue_gestures.py``) : morceaux, butées, inversion."""
from __future__ import annotations

import math
import random

import pytest

from core.workflows.cadence import detect_cadence_from_metadata
from core.workflows.cue_gestures import CueSpan, cue_fragments, drag_cue, drag_cue_end, drag_cue_start
from core.workflows.sync_calibration import SyncCalibration, SyncSegment

_PLAIN = SyncCalibration.linear(0)
#: Blanc de 2 s à 9,5 s ; coupe de 9,5 à 11,5 s.
_BLANK = SyncCalibration((SyncSegment(0, 0), SyncSegment(9_500, 2_000)))
_CUT = SyncCalibration((SyncSegment(0, 0), SyncSegment(9_500, -2_000)))


def _edges(calibration, cue):
    return [(round(f.start_ms, 3), round(f.end_ms, 3), f.starts, f.ends) for f in cue_fragments(calibration, cue)]


def test_only_real_edges_can_be_seized():
    assert _edges(_BLANK, (9_000, 10_000)) == [(9_000, 9_500, True, False), (11_500, 12_000, False, True)]
    assert _edges(_CUT, (9_000, 12_000)) == [(9_000, 9_500, True, False), (9_500, 10_000, False, True)]
    assert _edges(_CUT, (10_000, 12_000)) == [(9_500, 10_000, False, True)]  # début retiré par la coupe
    assert _edges(_CUT, (10_000, 11_000)) == []
    assert _edges(SyncCalibration.linear(-1_500), (1_000, 2_000)) == [(0, 500, False, True)]  # rognée par zéro
    assert _edges(_BLANK, (9_000, 9_500)) == [(9_000, 9_500, True, True)]
    with pytest.raises(ValueError):
        drag_cue_start(_CUT, (10_000, 12_000), (), 100)
    with pytest.raises(ValueError):
        drag_cue(_CUT, (10_000, 11_000), (), 100)


@pytest.mark.parametrize(("delta", "expected"), [(-700, -700), (-5_000, -1_000), (500, 500), (5_000, 1_960)])
def test_start_stops_at_the_previous_cue_and_keeps_a_minimum(delta, expected):
    others = [(1_000, 3_000), (7_000, 8_000)]
    assert drag_cue_start(_PLAIN, (4_000, 6_000), others, delta) == CueSpan(4_000 + expected, 6_000, expected)


@pytest.mark.parametrize(("delta", "expected"), [(700, 700), (5_000, 1_000), (-500, -500), (-5_000, -1_960)])
def test_end_stops_at_the_next_cue_and_keeps_a_minimum(delta, expected):
    others = [(1_000, 3_000), (7_000, 8_000)]
    assert drag_cue_end(_PLAIN, (4_000, 6_000), others, delta) == CueSpan(4_000, 6_000 + expected, expected)


def test_an_overlap_is_kept_but_never_enlarged():
    cue, before, after = (4_000, 6_000), (3_000, 4_500), (5_500, 7_000)
    assert drag_cue_start(_PLAIN, cue, [before], -300).applied_ms == 0
    assert drag_cue_start(_PLAIN, cue, [before], 300).applied_ms == 300
    assert drag_cue_end(_PLAIN, cue, [after], 300).applied_ms == 0
    # Panneau affiché pendant tout le dialogue, ou réplique contenue : ils ne retiennent rien.
    for other in ((1_000, 9_000), (4_500, 5_000)):
        assert drag_cue_start(_PLAIN, cue, [other], -300).applied_ms == -300
        assert drag_cue_end(_PLAIN, cue, [other], 300).applied_ms == 300


def test_an_edge_stops_at_the_junction():
    assert drag_cue_end(_BLANK, (8_000, 9_000), (), 5_000) == CueSpan(8_000, 9_500, 500)
    assert drag_cue_start(_BLANK, (10_000, 11_000), (), -5_000) == CueSpan(9_500, 11_000, -500)
    assert drag_cue_end(_CUT, (8_000, 9_000), (), 5_000) == CueSpan(8_000, 9_500, 500)
    assert drag_cue_start(_CUT, (12_000, 13_000), (), -5_000) == CueSpan(11_500, 13_000, -500)
    # Traversée par un blanc : chaque bord reste dans sa plage, un morceau visible au moins.
    assert drag_cue_start(_BLANK, (9_000, 10_000), (), 5_000) == CueSpan(9_460, 10_000, 460)
    assert drag_cue_end(_BLANK, (9_000, 10_000), (), -5_000) == CueSpan(9_000, 9_540, -460)


def test_the_start_of_the_output_and_negative_cues():
    late = SyncCalibration.linear(2_000)
    assert drag_cue_start(late, (500, 1_500), (), -5_000) == CueSpan(0, 1_500, -500)  # départ de la piste
    assert drag_cue_start(late, (-500, 1_500), (), -5_000) == CueSpan(-2_000, 1_500, -1_500)  # jusqu'à zéro
    early = SyncCalibration.linear(-1_000)
    assert drag_cue_start(early, (1_500, 3_000), (), -5_000) == CueSpan(1_000, 3_000, -500)


def test_a_cue_moves_alone_between_its_neighbours():
    others = [(1_000, 3_000), (7_000, 8_000)]
    assert drag_cue(_PLAIN, (4_000, 6_000), others, 400) == CueSpan(4_400, 6_400, 400)
    assert drag_cue(_PLAIN, (4_000, 6_000), others, 4_000) == CueSpan(5_000, 7_000, 1_000)
    assert drag_cue(_PLAIN, (4_000, 6_000), others, -4_000) == CueSpan(3_000, 5_000, -1_000)
    assert drag_cue(_BLANK, (9_000, 10_000), (), 5_000) == CueSpan(9_460, 10_460, 460)
    assert drag_cue(_BLANK, (9_000, 10_000), (), -5_000) == CueSpan(8_540, 9_540, -460)


def test_a_cue_already_shorter_than_the_minimum_can_only_grow():
    assert drag_cue_end(_PLAIN, (1_000, 1_020), (), -500).applied_ms == 0
    assert drag_cue_start(_PLAIN, (1_000, 1_020), (), 500).applied_ms == 0
    assert drag_cue_end(_PLAIN, (1_000, 1_020), (), 500).applied_ms == 500


def test_every_drag_lands_where_the_pointer_left_it():
    """Synchros quelconques avec cadence : bord affiché après le geste = bord d'avant + déplacement obtenu, l'autre bord
    et les autres répliques ne bougent pas."""
    rng = random.Random(11)
    cadence = detect_cadence_from_metadata("24000/1001", "25/1")
    done = 0
    for _ in range(400):
        starts = [0, *sorted(rng.sample(range(5_000, 60_000), 3))]
        shift, segments = rng.randint(-3_000, 3_000), []
        for start in starts:
            segments.append(SyncSegment(start, shift))
            shift += rng.randint(-4_000, 4_000)
        calibration = SyncCalibration(tuple(segments), cadence_mismatch=rng.choice((None, cadence)))
        begin = rng.randint(-500, 60_000)
        cue = (begin, begin + rng.randint(200, 6_000))
        others = [(start, start + 900) for start in rng.sample(range(0, 66_000), 6)]
        before = cue_fragments(calibration, cue)
        for drag, start_moves, end_moves in ((drag_cue_start, True, False), (drag_cue_end, False, True),
                                             (drag_cue, True, True)):
            delta = rng.uniform(-3_000, 3_000)
            try:
                result = drag(calibration, cue, others, delta)
            except ValueError:
                assert not before or not (before[0].starts and before[-1].ends)
                continue
            after = cue_fragments(calibration, (result.start_ms, result.end_ms))
            assert abs(result.applied_ms) <= abs(delta) + 1e-6 and result.applied_ms * delta >= 0
            expected = before[0].start_ms + (result.applied_ms if start_moves else 0)
            assert math.isclose(after[0].start_ms, expected, abs_tol=1e-3)
            expected = before[-1].end_ms + (result.applied_ms if end_moves else 0)
            assert math.isclose(after[-1].end_ms, expected, abs_tol=1e-3)
            assert (after[0].starts or not start_moves) and (after[-1].ends or not end_moves)
            done += 1
    assert done > 600


def test_a_cue_shorter_than_the_minimum_moves_to_the_start():
    assert drag_cue(_PLAIN, (100, 120), (), -500) == CueSpan(0, 20, -100)


def test_a_piece_barely_past_a_junction_keeps_its_own_range():
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(5_000, -1_639)),
                                  cadence_mismatch=detect_cadence_from_metadata(24, 25))
    end = 5_000 + (1_639 + 0.000999) / calibration.stretch_ratio
    last = cue_fragments(calibration, (4_000, end))[-1]
    assert last.ends and last.end_ms - last.start_ms < 0.0011
    assert drag_cue_end(calibration, (4_000, end), (), 500).applied_ms == pytest.approx(500)
