"""Recalage PGS : recopie exacte ou régénération, relu par la machine d'époque (états, clés, rendu)."""
from __future__ import annotations

import math
import random

import numpy as np
import pytest

from core.subtitles.bitmap_retime import PgsRetimeError, retime_pgs
from core.subtitles.pgs import rendered, track_from_blocks, track_from_segments
from core.workflows.cadence import CadenceMismatch, CadenceType
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests.test_subtitles_pgs import GLYPH, WHITE, YELLOW, S, clear, end, ods, pcs, pds, show, stamped, wds


def at(seconds: float) -> int:
    return round(seconds * S)


def track(*sets):
    return track_from_segments(stamped(*sets))


def reread(result):
    return track_from_blocks([(item.time_ns, item.duration_ns, item.payload()) for item in result.display_sets])


def spans(pgs_track) -> list[tuple[int, int | None, str]]:
    return [(state.start_ns, state.end_ns, state.key) for state in pgs_track.states]


def segments(*points: tuple[float, float]) -> SyncCalibration:
    return SyncCalibration(tuple(SyncSegment(start, shift) for start, shift in points))


def emitted(result) -> list[tuple[int, int | None, str]]:
    """Jeux émis : instant, durée, nature (recopie, état régénéré, effacement écrit)."""
    return [(item.time_ns, item.duration_ns, "copie" if item.copied else ("état" if item.state else "effacement"))
            for item in result.display_sets]


SILENCE_AT_10 = segments((0, 0), (10_000, 5_000))
CADENCE = SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=CadenceMismatch(CadenceType.CUSTOM, 24.0, 30.0, 0.8))
INCOMPLETE = [pcs([(0, 0, False, 100, 900)], palette_id=3), wds([(0, 100, 900, 4, 2)]), pds([(1, *WHITE)]),
              *ods(0, GLYPH), end()]


def test_a_constant_shift_copies_every_display_set_byte_for_byte() -> None:
    source = track((1.0, show()), (3.0, clear()), (5.0, INCOMPLETE), (7.0, clear()))
    result = retime_pgs(source, SyncCalibration.linear(500))
    assert [item.payload() for item in result.display_sets] == [b"".join(item.segments)
                                                                for item in source.display_sets]
    assert emitted(result) == [(at(1.5), at(2), "copie"), (at(3.5), None, "copie"), (at(5.5), at(2), "copie"),
                               (at(7.5), None, "copie")]
    again = reread(result)
    assert spans(again) == [(at(1.5), at(3.5), source.states[0].key), (at(5.5), at(7.5), source.states[1].key)]
    assert not again.states[1].complete  # état incomplet conservé tel quel
    assert (result.copied_states, result.regenerated_states, result.removed_states) == (2, 0, 0)


def test_a_silence_inside_a_state_gives_two_closed_pieces_without_block_duration_in_the_source() -> None:
    source = track((9.0, show()), (12.0, clear()))
    result = retime_pgs(source, SILENCE_AT_10)
    key = source.states[0].key
    assert spans(reread(result)) == [(at(9), at(10), key), (at(15), at(17), key)]
    assert emitted(result) == [(at(9), at(1), "état"), (at(10), None, "effacement"), (at(15), at(2), "état"),
                               (at(17), None, "effacement")]
    assert result.regenerated_states == 1


def test_a_cut_inside_a_state_keeps_one_image_and_a_state_inside_the_cut_is_removed() -> None:
    cut = segments((0, 0), (10_000, -1_000))  # source [10 s, 11 s) non jouée
    source = track((9.0, show()), (12.0, clear()), (13.0, show(x=300), 0.5), (13.5, show(x=500)), (13.8, clear()))
    result = retime_pgs(source, cut)
    keys = [state.key for state in source.states]
    assert spans(reread(result)) == [(at(9), at(11), keys[0]), (at(12), at(12.5), keys[1]),
                                     (at(12.5), at(12.8), keys[2])]
    hidden = track((10.2, show()), (10.8, clear()))
    removed = retime_pgs(hidden, cut)
    assert (removed.display_sets, removed.removed_states) == ((), 1)


def test_a_cadence_regenerates_every_state_and_copies_nothing() -> None:
    source = track((2.4, show()), (4.8, clear()), (6.0, show(x=300)), (7.2, clear()))
    result = retime_pgs(source, CADENCE)
    assert not any(item.copied for item in result.display_sets)
    assert spans(reread(result)) == [(at(3), at(6), source.states[0].key), (at(7.5), at(9), source.states[1].key)]


@pytest.mark.parametrize("calibration, instant", [(segments((0, 0), (11_500, 5_000)), "11.000 s"),
                                                  (CADENCE, "11.000 s"),
                                                  (SyncCalibration.linear(-11_500), "11.000 s")])
def test_an_incomplete_state_that_cannot_be_copied_is_refused_with_its_instant(calibration, instant) -> None:
    source = track((1.0, show()), (2.0, clear()), (11.0, INCOMPLETE), (12.0, clear()))
    with pytest.raises(PgsRetimeError, match=instant):
        retime_pgs(source, calibration)


def test_once_a_state_is_regenerated_the_rest_of_its_epoch_is_too_until_the_next_epoch_start() -> None:
    reuse = [pcs([(0, 0, False, 100, 900)], state=0), end()]  # objet, palette et fenêtre du premier jeu
    source = track((1.0, show()), (3.0, clear()), (5.0, reuse), (7.0, clear()), (9.0, show(GLYPH[::-1], x=300)),
                   (11.0, clear()))
    copied = retime_pgs(source, SyncCalibration.linear(0))
    assert all(item.copied for item in copied.display_sets)
    result = retime_pgs(source, segments((0, 0), (2_000, 5_000)))
    first, second = source.states[0].key, source.states[2].key
    assert source.states[1].key == first
    assert spans(reread(result)) == [(at(1), at(2), first), (at(7), at(8), first), (at(10), at(12), first),
                                     (at(14), at(16), second)]
    assert emitted(result) == [(at(1), at(1), "état"), (at(2), None, "effacement"), (at(7), at(1), "état"),
                               (at(8), None, "effacement"), (at(10), at(2), "état"), (at(12), None, "effacement"),
                               (at(14), at(2), "copie"), (at(16), None, "copie")]
    assert (result.copied_states, result.regenerated_states) == (1, 2)


def test_a_lost_dependency_regenerates_a_state_that_would_otherwise_be_copied() -> None:
    loader = [pcs([], state=0), *ods(1, GLYPH[::-1])]  # sans END : jamais présenté, objet chargé pour la suite
    uses = [pcs([(1, 0, False, 100, 900)], state=0), end()]
    source = track((1.0, show()), (2.0, clear()), (3.5, loader), (5.0, uses), (7.0, clear()))
    kept = retime_pgs(source, segments((0, 0), (4_000, -1_000)))  # coupe après le chargement : tout recopié
    assert all(item.copied for item in kept.display_sets)
    result = retime_pgs(source, segments((0, 0), (3_000, -1_000)))  # source [3 s, 4 s) coupée, chargement perdu
    assert emitted(result) == [(at(1), at(1), "copie"), (at(2), None, "copie"), (at(4), at(2), "état"),
                               (at(6), None, "effacement")]
    assert spans(reread(result)) == [(at(1), at(2), source.states[0].key), (at(4), at(6), source.states[1].key)]


def test_a_palette_fade_becomes_successive_autonomous_states() -> None:
    fade = [pcs([(0, 0, False, 100, 900)], state=0, palette_update=True), pds([(1, 235, 128, 128, 128)]), end()]
    source = track((1.0, show()), (2.0, fade), (3.0, clear()))
    result = retime_pgs(source, segments((0, 0), (1_500, 5_000)))
    opaque, faded = (state.key for state in source.states)
    again = reread(result)
    assert spans(again) == [(at(1), at(1.5), opaque), (at(6.5), at(7), opaque), (at(7), at(8), faded)]
    with rendered(again.states[2]) as image:
        assert image.rgba[0, 0, 3] == 128


def test_crop_two_objects_and_forced_flags_survive_the_regeneration() -> None:
    big = [[(column + row) % 3 for column in range(8)] for row in range(4)]
    two = [pcs([(0, 0, True, 200, 100, (2, 1, 4, 2)), (1, 1, False, 300, 950)]),
           wds([(0, 200, 100, 4, 2), (1, 300, 950, 4, 2)]), pds([(1, *WHITE), (2, *YELLOW)]), *ods(0, big),
           *ods(1, GLYPH[::-1]), end()]
    source = track((9.0, two), (12.0, clear()))
    again = reread(retime_pgs(source, SILENCE_AT_10))
    original = source.states[0]
    for state in again.states:
        assert (state.key, state.forced, state.position, state.bounds()) == (
            original.key, original.forced, original.position, original.bounds())
        assert [placement.forced for placement in state.placements] == [True, False]
        with rendered(original) as expected, rendered(state) as image:
            assert (image.x, image.y) == (expected.x, expected.y)
            assert np.array_equal(image.rgba, expected.rgba)


def test_a_negative_start_is_clipped_by_regeneration_and_the_next_epoch_is_copied() -> None:
    source = track((1.0, show()), (3.0, clear()), (4.0, show(x=300)), (6.0, clear()))
    result = retime_pgs(source, SyncCalibration.linear(-1_500))
    assert spans(reread(result)) == [(0, at(1.5), source.states[0].key), (at(2.5), at(4.5), source.states[1].key)]
    assert emitted(result) == [(0, at(1.5), "état"), (at(1.5), None, "effacement"), (at(2.5), at(2), "copie"),
                               (at(4.5), None, "copie")]


def test_a_clear_meeting_the_next_state_after_rounding_is_omitted() -> None:
    source = track((1.0, show()), (2.0, clear()), (2.0004, show(GLYPH[::-1], x=300)), (3.0, clear()))
    result = retime_pgs(source, segments((0, 0), (1_500, 5_000)))
    assert emitted(result) == [(at(1), at(0.5), "état"), (at(1.5), None, "effacement"), (at(6.5), at(0.5), "état"),
                               (at(7), at(1), "copie"), (at(8), None, "copie")]
    first, second = (state.key for state in source.states)
    assert spans(reread(result)) == [(at(1), at(1.5), first), (at(6.5), at(7), first), (at(7), at(8), second)]


def test_an_open_final_state_keeps_only_its_last_piece_open() -> None:
    source = track((1.0, show()), (3.0, clear()), (5.0, show(x=300)))
    copied = retime_pgs(source, SyncCalibration.linear(500))
    assert reread(copied).states[-1].end_ns is None and copied.display_sets[-1].duration_ns is None
    result = retime_pgs(source, segments((0, 0), (6_000, 5_000)))
    first, last = (state.key for state in source.states)
    assert spans(reread(result)) == [(at(1), at(3), first), (at(5), at(6), last), (at(11), None, last)]
    assert emitted(result)[-3:] == [(at(5), at(1), "état"), (at(6), None, "effacement"), (at(11), None, "état")]


def test_states_ended_by_their_block_duration_are_copied_without_an_added_clear() -> None:
    source = track((1.0, show(), 2.0), (5.0, show(x=300), 1.0))
    result = retime_pgs(source, SyncCalibration.linear(1_000))
    assert emitted(result) == [(at(2), at(2), "copie"), (at(6), at(1), "copie")]
    assert [(start, stop) for start, stop, _key in spans(reread(result))] == [(at(2), at(4)), (at(6), at(7))]


def test_a_large_object_is_fragmented_within_the_segment_size_and_renders_alike() -> None:
    noise = random.Random(7)
    rows = [[noise.randrange(3) for _column in range(1500)] for _row in range(200)]
    from tests._bluray_ts import rle
    parts = math.ceil(len(rle(rows)) / 60_000)
    big = [pcs([(0, 0, False, 100, 600)]), wds([(0, 100, 600, 1500, 200)]), pds([(1, *WHITE), (2, *YELLOW)]),
           *ods(0, rows, parts=parts), end()]
    source = track((9.0, big), (12.0, clear()))
    result = retime_pgs(source, SILENCE_AT_10)
    regenerated = result.display_sets[0].segments()
    fragments = [segment for segment in regenerated if segment[0] == 0x15]
    assert len(fragments) > 1 and max(len(segment) for segment in regenerated) <= 3 + 0xFFFF
    again = reread(result)
    assert [state.key for state in again.states] == [source.states[0].key] * 2
    with rendered(source.states[0]) as expected, rendered(again.states[1]) as image:
        assert np.array_equal(image.rgba, expected.rgba)


def test_generated_composition_numbers_differ_from_their_neighbours() -> None:
    source = track((1.0, show()), (3.0, clear()), (4.0, show(x=300)), (6.0, clear()))
    result = retime_pgs(source, segments((0, 0), (2_000, 1_000)))
    numbers = [(int.from_bytes(item.segments()[0][8:10], "big"), item.copied) for item in result.display_sets]
    assert [copied for _number, copied in numbers] == [False, False, False, False, True, True]
    assert all(first[0] != second[0] for first, second in zip(numbers, numbers[1:]) if not (first[1] and second[1]))


def test_a_state_replaced_at_the_same_instant_is_copied_with_its_successor() -> None:
    source = track((1.0, show()), (1.0, show(x=300)), (3.0, clear()))
    assert [(state.start_ns, state.end_ns) for state in source.states] == [(at(1), at(1)), (at(1), at(3))]
    result = retime_pgs(source, SyncCalibration.linear(500))
    assert [item.copied for item in result.display_sets] == [True] * 3
    assert spans(reread(result)) == [(at(1.5), at(1.5), source.states[0].key),
                                     (at(1.5), at(3.5), source.states[1].key)]


def test_a_copied_state_whose_clear_is_cut_gets_a_clear_with_the_windows_of_its_epoch() -> None:
    source = track((1.0, show()), (3.0, clear()), (5.0, show(x=300)), (7.0, clear()))
    result = retime_pgs(source, segments((0, 0), (3_000, -1_000)))  # source [3 s, 4 s) coupée
    assert emitted(result) == [(at(1), at(2), "copie"), (at(3), None, "effacement"), (at(4), at(2), "copie"),
                               (at(6), None, "copie")]
    written = result.display_sets[1].segments()
    assert [segment[0] for segment in written] == [0x16, 0x17, 0x80] and written[0][10] == 0  # PCS normal, WDS
    assert written[1] == wds([(0, 100, 900, 4, 2)])
    assert spans(reread(result)) == [(at(1), at(3), source.states[0].key), (at(4), at(6), source.states[1].key)]
