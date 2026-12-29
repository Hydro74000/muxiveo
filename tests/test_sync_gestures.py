"""Jonctions éditées sur place et gestes de la frise (calculs purs)."""
from __future__ import annotations

import math
import random

import pytest

from core.workflows.cadence import CadenceMismatch, CadenceType
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from core.workflows.sync_gestures import JunctionHandle, add_zone, drag_junction, slide_cue

INF = math.inf
SLOWER = CadenceMismatch(CadenceType.FILM_23976_TO_PAL, 23.976, 25.0, 25025.0 / 24000.0)
PAL = CadenceMismatch(CadenceType.PAL_TO_FILM_23976, 25.0, 23.976, 24000.0 / 25025.0)


def _cal(*segments, cadence=None, **fields):
    return SyncCalibration(tuple(SyncSegment(*segment) for segment in segments), cadence_mismatch=cadence, **fields)


def _shifts(calibration):
    return [(segment.start_ms, segment.shift_ms) for segment in calibration.segments]


def _played(calibration):
    """(début, fin) en sortie et départ sur la cible de chaque plage jouée."""
    return [(round(p.output_start_ms, 3), round(p.output_stop_ms, 3), round(p.donor_start_ms, 3))
            for p in calibration.played_ranges()]


def _durations(calibration):
    return [(round(j.donor_ms, 3), round(j.removed_ms, 3), round(j.silence_ms, 3)) for j in calibration.junctions()]


BLANK = _cal((0, 0), (1000, 500))
CUT = _cal((0, 0), (1000, -400))
MIXED = SyncCalibration.linear(0).with_edit(5000, 6000, silence=True).with_edit(5500, 6500, silence=False)


def test_junctions_read_any_calibration():
    assert _durations(BLANK) == [(0, 0, 0), (1000, 0, 500)]
    assert _durations(CUT) == [(0, 0, 0), (1000, 400, 0)]
    # Coupe et blanc au même endroit : segment recouvert, une seule jonction.
    assert _durations(MIXED) == [(0, 0, 0), (5000, 500, 500)]
    assert _durations(_cal((0, 40))) == [(0, 0, 40)]
    assert _durations(_cal((0, -40))) == [(0, 40, 0)]
    # Jonction sans saut : visible, durées nulles.
    assert _durations(_cal((0, 0), (1000, 0), (2000, 100))) == [(0, 0, 0), (1000, 0, 0), (2000, 0, 100)]


@pytest.mark.parametrize("handle, delta, expected", [
    # Bord droit : bord gauche fixe, la suite suit.
    (JunctionHandle.BLANK_END, 200, [(0, 1000, 0), (1700, INF, 1000)]),
    (JunctionHandle.BLANK_END, -200, [(0, 1000, 0), (1300, INF, 1000)]),
    # Bord gauche : la cible de la zone gagnée passe après le blanc.
    (JunctionHandle.BLANK_START, -200, [(0, 800, 0), (1500, INF, 800)]),
    (JunctionHandle.BLANK_START, 200, [(0, 1200, 0), (1500, INF, 1200)]),
    (JunctionHandle.BODY, 300, [(0, 1300, 0), (1800, INF, 1300)]),
    (JunctionHandle.BODY, -300, [(0, 700, 0), (1200, INF, 700)]),
])
def test_blank_handles(handle, delta, expected):
    result = drag_junction(BLANK, BLANK.junctions()[1], handle, delta)
    assert (_played(result.calibration), result.applied_ms) == (expected, delta)


@pytest.mark.parametrize("handle, delta, expected", [
    (JunctionHandle.CUT_START, -200, [(0, 800, 0), (800, INF, 1400)]),
    (JunctionHandle.CUT_START, 200, [(0, 1200, 0), (1200, INF, 1400)]),
    (JunctionHandle.CUT_END, 200, [(0, 1000, 0), (1000, INF, 1600)]),
    (JunctionHandle.CUT_END, -200, [(0, 1000, 0), (1000, INF, 1200)]),
    (JunctionHandle.BODY, 300, [(0, 1300, 0), (1300, INF, 1700)]),
])
def test_cut_handles(handle, delta, expected):
    result = drag_junction(CUT, CUT.junctions()[1], handle, delta)
    assert (_played(result.calibration), result.applied_ms) == (expected, delta)


@pytest.mark.parametrize("calibration, handle, delta, applied", [
    (BLANK, JunctionHandle.BLANK_END, -800, -500),
    (BLANK, JunctionHandle.BLANK_START, 800, 500),
    (CUT, JunctionHandle.CUT_START, 900, 400),
    (CUT, JunctionHandle.CUT_END, -900, -400),
])
def test_junction_brought_to_zero_disappears(calibration, handle, delta, applied):
    result = drag_junction(calibration, calibration.junctions()[1], handle, delta)
    assert (_shifts(result.calibration), result.applied_ms) == ([(0, 0)], applied)


def test_mixed_junction_keeps_both_parts():
    junction = MIXED.junctions()[1]
    longer = drag_junction(MIXED, junction, JunctionHandle.BLANK_END, 250).calibration
    assert _durations(longer)[1] == (5000, 500, 750)
    # Le bord commun ne bouge que par la poignée gauche de la coupe.
    assert drag_junction(MIXED, junction, JunctionHandle.BLANK_START, -100).calibration is MIXED
    earlier = drag_junction(MIXED, junction, JunctionHandle.CUT_START, -100).calibration
    assert _durations(earlier)[1] == (4900, 600, 500)
    assert _durations(drag_junction(MIXED, junction, JunctionHandle.BLANK_END, -500).calibration)[1] == (5000, 500, 0)
    assert _durations(drag_junction(MIXED, junction, JunctionHandle.CUT_END, -500).calibration)[1] == (5000, 0, 500)


def test_neighbour_junctions_merge_when_nothing_is_played_between():
    base = _cal((0, 0), (1000, -400), (3000, -100))
    # La poignée droite de la coupe atteint la suivante : durées retirées réunies, blanc de la voisine gardé.
    result = drag_junction(base, base.junctions()[1], JunctionHandle.CUT_END, 9000)
    assert result.applied_ms == 1600
    assert _durations(result.calibration)[1:] == [(1000, 2000, 300)]
    # Poignée gauche de la seconde jusqu'à la première.
    cuts = _cal((0, 0), (1000, -400), (3000, -900))
    result = drag_junction(cuts, cuts.junctions()[2], JunctionHandle.CUT_START, -9000)
    assert (result.applied_ms, _durations(result.calibration)[1:]) == (-1600, [(1000, 2500, 0)])
    with pytest.raises(ValueError, match="voisine"):
        cuts.with_junction(cuts.junctions()[2], donor_ms=500)


def test_cut_reaching_the_start_of_the_track():
    base = _cal((0, 300), (1000, -100))
    result = drag_junction(base, base.junctions()[1], JunctionHandle.CUT_START, -5000).calibration
    # Début coupé à la main : retiré pour de bon, le blanc de tête reste.
    assert _played(result) == [(300, INF, 1400)] and not result.segments[0].played
    assert _played(result.with_start_offset(result.segments[0].shift_ms + 500)) == [(800, INF, 1400)]
    # Début rogné par zéro : il revient quand la piste est retardée, la partie coupée non.
    base = _cal((0, -200), (1000, -600))
    result = drag_junction(base, base.junctions()[1], JunctionHandle.CUT_START, -5000).calibration
    assert _played(result) == [(0, INF, 1400)]
    delayed = result.with_junction(result.junctions()[0], silence_ms=500)
    assert _played(delayed) == [(300, 500, 0), (500, INF, 1400)]


def test_segments_hidden_before_zero_come_back():
    base = _cal((0, -200), (200, -200), (1000, -600))
    result = drag_junction(base, base.junctions()[-1], JunctionHandle.CUT_START, -900).calibration
    assert _played(result) == [(0, INF, 1400)]
    delayed = result.with_junction(result.junctions()[0], silence_ms=700)
    assert _played(delayed) == [(500, 700, 0), (700, INF, 1400)]
    # Premier segment joué lui-même rogné : sa partie masquée revient avec ceux qui le précèdent.
    base = _cal((0, -500), (200, -300), (1000, -600))
    result = drag_junction(base, base.junctions()[-1], JunctionHandle.CUT_START, -900).calibration
    delayed = result.with_junction(result.junctions()[0], silence_ms=700)
    assert _played(delayed)[:2] == [(200, 400, 0), (600, 700, 200)]


@pytest.mark.parametrize("cadence", [None, PAL, SLOWER])
def test_a_cut_dragged_to_a_clipped_start_keeps_what_zero_hides(cadence):
    """Coupe menée jusqu'au départ d'une piste rognée par zéro : jamais refusée, plus rien n'est joué avant elle ; piste
    retardée, tout ce qui était masqué revient à sa place."""
    rng = random.Random(7)
    base = _cal((0, -1200), (679, -708), (2000, -1500), cadence=PAL)  # début joué à 679,000999 ms de la cible
    cases = [base]
    for _ in range(2000):
        shifts = [-rng.randint(1, 3000)]
        shifts += [shifts[0] + rng.randint(0, 900), shifts[0] - rng.randint(1, 900)]
        starts = sorted(rng.sample(range(1, 6000), 2))
        cases.append(_cal((0, shifts[0]), (starts[0], shifts[1]), (starts[1], shifts[2]), cadence=cadence))
    checked = 0
    for case in cases:
        cuts = [junction for junction in case.junctions() if junction.before is not None and junction.removed_ms > 0]
        if not cuts or cuts[-1].before != case.played_ranges()[0].index:
            continue
        checked += 1
        head = case.played_ranges()[0].donor_start_ms
        result = drag_junction(case, cuts[-1], JunctionHandle.CUT_START, -1e6).calibration
        resumed = cuts[-1].donor_ms + cuts[-1].removed_ms
        assert [p.donor_start_ms for p in result.played_ranges()] == [pytest.approx(resumed, abs=1e-3)], case
        before, after = (c.with_junction(c.junctions()[0], silence_ms=c.junctions()[0].silence_ms + 9000)
                         for c in (case, result))
        assert _pieces(after, 0, head) == [pytest.approx(piece, abs=0.01) for piece in _pieces(before, 0, head)], case
    assert checked > 300


def test_rounding_leaves_no_played_remainder():
    base = _cal((0, 0), (1000, -137), cadence=PAL)
    mixed = base.with_junction(base.junctions()[1], silence_ms=200)
    delayed = mixed.with_junction(mixed.junctions()[0], silence_ms=500)
    assert len(delayed.played_ranges()) == 2
    assert drag_junction(delayed, delayed.junctions()[1], JunctionHandle.CUT_END, 100).applied_ms == 100


def test_head_only_moves_the_whole_track():
    removed = SyncCalibration((SyncSegment(0, -700, played=False), SyncSegment(700, -700), SyncSegment(2000, 0)))
    head = removed.junctions()[0]
    assert (head.before, head.removed_ms, head.silence_ms) == (None, 700, 0)
    moved = drag_junction(removed, head, JunctionHandle.BLANK_END, 200).calibration
    assert _played(moved) == [(200, 1500, 700), (2200, INF, 2000)]
    assert drag_junction(removed, head, JunctionHandle.BODY, 200).calibration is removed
    with pytest.raises(ValueError, match="début"):
        removed.with_junction(head, removed_ms=100)


def test_other_junctions_are_untouched():
    base = _cal((0, 10), (1000, 10), (2000, 500), (3000, 500), (4000, 100), axis_lead_ms=40.0, confidence=0.7,
                cadence_audio_method="asetrate", cadence=PAL)
    edited = base.with_junction(base.junctions()[2], silence_ms=790)
    assert edited.segments[:2] == base.segments[:2]
    assert [(s.start_ms, round(s.shift_ms - b.shift_ms, 6)) for s, b in zip(edited.segments[2:], base.segments[2:])] \
        == [(2000, 300), (3000, 300), (4000, 300)]
    assert (edited.axis_lead_ms, edited.confidence, edited.cadence_audio_method) == (40.0, 0.7, "asetrate")
    assert base.with_junction(base.junctions()[2]) is base


def _starts(calibration, cues):
    return [next((round(a, 3) for a, _b, _s in calibration.source_intervals(*cue)), None) for cue in cues]


CUES = [(1000, 2000), (3000, 4000), (6000, 7000)]


def test_slide_right_adds_a_blank_before_the_cue():
    result = slide_cue(SyncCalibration.linear(0), CUES, 1, 250)
    assert (_shifts(result.calibration), result.split_cues) == ([(0, 0), (3000, 250)], ())
    # Blanc déjà présent dans l'intervalle libre : élargi, sans nouvelle jonction.
    base = _cal((0, 0), (2500, 100))
    assert _shifts(slide_cue(base, CUES, 1, 250).calibration) == [(0, 0), (2500, 350)]
    first = slide_cue(SyncCalibration.linear(0), CUES, 0, 250)
    assert (_shifts(first.calibration), first.moves_start) == ([(0, 250)], True)


def test_slide_right_splits_a_cue_still_displayed():
    result = slide_cue(SyncCalibration.linear(0), [(1000, 3500), (3000, 4000)], 1, 200)
    assert (_shifts(result.calibration), result.split_cues) == ([(0, 0), (3000, 200)], (0,))
    assert slide_cue(SyncCalibration.linear(0), [(1000, 3500), (3000, 4000)], 1, -200).applied_ms == 0


def test_slide_left_uses_blanks_then_cuts_and_stops_at_the_previous_cue():
    base = _cal((0, 0), (2200, 100), (2600, 300))
    # Deux blancs de l'intervalle : le plus proche d'abord, jonctions en place.
    assert _shifts(slide_cue(base, CUES, 1, -150).calibration) == [(0, 0), (2200, 100), (2600, 150)]
    assert _shifts(slide_cue(base, CUES, 1, -250).calibration) == [(0, 0), (2200, 50)]
    # Blancs épuisés : 100 ms retirés juste avant la réplique.
    result = slide_cue(base, CUES, 1, -400)
    assert (_shifts(result.calibration), result.applied_ms) == ([(0, 0), (2900, -100)], -400)
    # Butée : blancs + ce qui est joué après la dernière jonction (400 ms).
    result = slide_cue(base, CUES, 1, -5000)
    assert result.applied_ms == -700 and _starts(result.calibration, CUES) == [1000, 2600, 5600]


def test_slide_cue_older_than_its_source_moves_the_track():
    cues = [(-300, 500), (2000, 3000)]
    base = SyncCalibration.linear(1000)
    result = slide_cue(base, cues, 0, 200)
    assert (_shifts(result.calibration), result.moves_start) == ([(0, 1200)], True)
    result = slide_cue(base, cues, 0, -5000)
    assert (_shifts(result.calibration), result.applied_ms) == ([(0, 300)], -700)


def test_slide_keeps_an_earlier_cue_older_than_the_source():
    cues = [(-500, -300), (200, 700)]
    result = slide_cue(SyncCalibration.linear(1000), cues, 1, -150)
    assert (_starts(result.calibration, cues), result.applied_ms) == ([500, 1050], -150)
    # Butée : le départ de la piste, une milliseconde gardée pour la réplique antérieure.
    result = slide_cue(SyncCalibration.linear(1000), cues, 1, -500)
    assert (_starts(result.calibration, cues), result.applied_ms) == ([500, 1001], -199)


def test_blank_falls_exactly_between_touching_cues():
    cues = [(100, 1000.0007), (1000.0007, 1500)]
    result = slide_cue(SyncCalibration.linear(0), cues, 1, 200).calibration
    assert [len(list(result.source_intervals(*cue))) for cue in cues] == [1, 1]
    back = slide_cue(result, cues, 1, -200)
    assert (back.applied_ms, _shifts(back.calibration)) == (-200, [(0, 0)])


def test_slide_refuses_a_cue_absent_from_the_output():
    with pytest.raises(ValueError, match="absente"):
        slide_cue(_cal((0, 0), (1000, -2000)), [(1200, 2500), (5000, 6000)], 0, 100)


def _end(calibration, cue):
    return max(b for _a, b, _s in calibration.source_intervals(*cue))


def _random_calibration(rng, grid):
    count, instants = rng.randint(1, 5), [0]
    for _ in range(count - 1):
        instants.append(instants[-1] + rng.randint(2, 60) * grid)
    segments = [SyncSegment(start, rng.randint(-20, 20) * grid) for start in instants]
    if len(segments) > 1 and rng.random() < 0.2:
        segments[0] = SyncSegment(0, segments[1].shift_ms, played=False)
    return SyncCalibration(tuple(segments), cadence_mismatch=rng.choice([None, PAL]))


def _pieces(calibration, start, stop):
    return [(a, b, s) for a, b, s in calibration.source_intervals(start, stop) if b - a > 0.05]


@pytest.mark.parametrize("grid", [100, 37])
def test_random_junction_edits_only_move_what_follows(grid):
    rng = random.Random(grid)
    for _ in range(1000):
        base = _random_calibration(rng, grid)
        ratio, junctions = base.stretch_ratio, base.junctions()
        rank = rng.randrange(len(junctions))
        junction = junctions[rank]
        handle = rng.choice(list(JunctionHandle))
        result = drag_junction(base, junction, handle, rng.randint(-30, 30) * grid / 2)
        edited = result.calibration
        ranges, after = base.played_ranges(), edited.played_ranges()
        # Rien de joué deux fois, ordre gardé, aucune durée négative.
        for left, right in zip(after, after[1:]):
            assert right.output_start_ms >= left.output_stop_ms - 1e-6
            assert right.donor_start_ms >= left.donor_stop_ms - 1e-6
        if junction.before is None:
            continue
        shift = edited.segments[-1].shift_ms - base.segments[-1].shift_ms
        low = ranges[rank - 1].donor_start_ms
        high = ranges[rank].donor_stop_ms
        # Avant la plage qui précède : identique ; après celle qui suit : décalé d'une même valeur.
        for a, b, delta in ((0, low, 0.0), (high, high + 20_000 if high < INF else INF, shift)):
            if a >= b or a == INF:
                continue
            expected = [(x + delta, y + delta, s) for x, y, s in _pieces(base, a, b)]
            assert _pieces(edited, a, b) == [pytest.approx(piece, abs=0.02) for piece in expected], (base, junction)
        # Total des blancs et de la cible retirée : changé de ce que dit le geste, réunions comprises.
        silence, removed = {
            JunctionHandle.BLANK_START: (-1, 0), JunctionHandle.BLANK_END: (1, 0), JunctionHandle.BODY: (0, 0),
            JunctionHandle.CUT_START: (0, -1), JunctionHandle.CUT_END: (0, 1),
        }[handle]
        kept = edited.junctions()
        assert sum(j.silence_ms for j in kept) == pytest.approx(
            sum(j.silence_ms for j in junctions) + silence * result.applied_ms, abs=0.05), (base, junction, handle)
        assert sum(j.removed_ms for j in kept) * ratio == pytest.approx(
            sum(j.removed_ms for j in junctions) * ratio + removed * result.applied_ms, abs=0.05)


@pytest.mark.parametrize("grid", [100, 37])
def test_random_slides_keep_what_precedes(grid):
    rng = random.Random(1000 + grid)
    for _ in range(1000):
        base = _random_calibration(rng, grid)
        cues, start = [], rng.choice([0, 0, -10 * grid])
        for _cue in range(8):
            start += rng.randint(1, 20) * grid
            cues.append((start, start + rng.randint(1, 12) * grid))
        index, delta = rng.randrange(len(cues)), rng.randint(-20, 20) * grid / 2
        before = _starts(base, cues)
        if before[index] is None:
            continue
        result = slide_cue(base, cues, index, delta)
        after = _starts(result.calibration, cues)
        assert abs(result.applied_ms) <= abs(delta)
        assert _end(result.calibration, cues[index]) == pytest.approx(
            _end(base, cues[index]) + result.applied_ms, abs=0.02), (base, cues, index, delta)
        if delta >= 0:
            assert result.applied_ms == delta
        if result.moves_start:
            # Toute la piste : un début de réplique rogné par zéro peut revenir, et arrêter le geste inverse.
            continue
        if result.applied_ms == delta > 0 and not result.split_cues:
            back = slide_cue(result.calibration, cues, index, -delta)
            assert back.applied_ms == pytest.approx(-delta), (base, cues, index, delta)
        assert after[index] == pytest.approx(before[index] + result.applied_ms, abs=0.02), (base, cues, index, delta)
        for rank, cue in enumerate(cues):
            if before[rank] is not None and before[rank] < before[index]:
                assert after[rank] == pytest.approx(before[rank], abs=0.02)
                if rank not in result.split_cues:
                    old = sum(b - a for a, b, _ in base.source_intervals(*cue))
                    new = sum(b - a for a, b, _ in result.calibration.source_intervals(*cue))
                    assert new == pytest.approx(old, abs=0.02), (base, cues, index, delta, rank)


def test_drawn_zones():
    """Blanc inséré ou allongé ; coupe d'un passage, qui traverse un blanc ou une autre coupe."""
    assert _durations(add_zone(SyncCalibration.linear(0), 2000, 2500, blank=True))[1:] == [(2000, 0, 500)]
    assert _durations(add_zone(BLANK, 1200, 1500, blank=True))[1:] == [(1000, 0, 800)]
    assert _durations(add_zone(SyncCalibration.linear(0), 2000, 2500, blank=False))[1:] == [(2000, 500, 0)]
    # Blanc de 1 000 à 1 500 en sortie : coupe dedans, à cheval, tout autour.
    assert _durations(add_zone(BLANK, 1100, 1300, blank=False))[1:] == [(1000, 0, 300)]
    assert _played(add_zone(BLANK, 800, 1200, blank=False)) == [(0, 800, 0), (1100, INF, 1000)]
    assert _played(add_zone(BLANK, 800, 1700, blank=False)) == [(0, 800, 0), (800, INF, 1200)]
    for start, end in ((500, 500), (-10, 200), (300, 100)):
        with pytest.raises(ValueError):
            add_zone(BLANK, start, end, blank=False)


@pytest.mark.parametrize("grid", [100, 37])
def test_random_drawn_zones_follow_the_output(grid):
    """Coupe : la sortie entre les deux instants disparaît, la suite avance d'autant. Blanc : la suite recule."""
    rng = random.Random(grid)
    for _ in range(1500):
        base = _random_calibration(rng, grid)
        last = base.played_ranges()[-1].output_start_ms
        start = rng.randint(0, int(last / grid) + 10) * grid / 2
        length = rng.randint(1, 30) * grid / 2
        ranges = base.played_ranges()
        for blank in (False, True):
            inside = [j for j in base.junctions()
                      if j.silence_ms and j.output_ms <= start <= j.output_ms + j.silence_ms] if blank else []
            if inside and inside[0].before is None or blank and start >= ranges[-1].output_stop_ms:
                continue  # blanc de début : toute la piste se déplace, un début rogné revient
            edited = add_zone(base, start, start + length, blank=blank)
            for output in (start / 3, start * 0.9, start + length * 1.01, start + length + 777, start + length + 5000):
                if not blank and start <= output < start + length:
                    continue  # partie retirée
                expected = _source_at(base, output)
                moved = output if output < start else output + (length if blank else -length)
                if inside and start <= output <= inside[0].output_ms + inside[0].silence_ms:
                    continue
                found = _source_at(edited, moved)
                assert found == (None if expected is None else pytest.approx(expected, abs=0.02)), (
                    base, start, length, blank, output)


def _source_at(calibration, output):
    """Instant de la cible joué à cet instant de sortie (``None`` : blanc)."""
    played = next((p for p in calibration.played_ranges() if p.output_start_ms <= output < p.output_stop_ms), None)
    return None if played is None else played.donor_start_ms + (output - played.output_start_ms) / calibration.stretch_ratio
