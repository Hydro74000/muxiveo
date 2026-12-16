"""Recalage PGS : recopie exacte ou régénération, relu par la machine d'époque (états, clés, rendu)."""
from __future__ import annotations

import math
import random

import numpy as np
import pytest

from core.subtitles.bitmap_retime import PgsRetimeError, retime_pgs
from core.subtitles.pgs import entry_rgba, entry_ycbcr, rendered, track_from_blocks, track_from_segments
from core.workflows.cadence import CadenceMismatch, CadenceType
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from core.bluray_p7 import pgs as p7
from core.subtitles.budget import DecodeBudget
from tests.test_subtitles_pgs import (
    GLYPH, PLANE as PLANE_HD, WHITE, YELLOW, S, clear, end, ods, ods_raw, pcs, pds, seg, show, stamped, wds,
)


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
    return [(item.time_ns, item.duration_ns, "copie" if item.copied else ("état" if item.composition else "effacement"))
            for item in result.display_sets]


SILENCE_AT_10 = segments((0, 0), (10_000, 5_000))
CADENCE = SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=CadenceMismatch(CadenceType.CUSTOM, 24.0, 30.0, 0.8))
HIDDEN = [pcs([(0, 0, False, 300, 900, (1, 0, 3, 2))]), wds([(0, 300, 900, 3, 2)]),
          pds([(0, 16, 128, 128, 0), (1, *WHITE)]), *ods(0, [[1, 0, 0, 0], [0, 0, 0, 0]]), end()]
INCOMPLETE = [pcs([(0, 0, False, 100, 900)], palette_id=3), wds([(0, 100, 900, 4, 2)]), pds([(1, *WHITE)]),
              *ods(0, GLYPH), end()]


def test_a_constant_shift_copies_every_display_set_byte_for_byte() -> None:
    source = track((1.0, show()), (3.0, clear()), (5.0, INCOMPLETE), (7.0, clear()))
    result = retime_pgs(source, SyncCalibration.linear(500))
    assert [item.payload() for item in result.display_sets] == [b"".join(item.segments)
                                                                for item in source.display_sets]
    assert emitted(result) == [(at(1.5), None, "copie"), (at(3.5), None, "copie"), (at(5.5), None, "copie"),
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
                               (at(14), None, "copie"), (at(16), None, "copie")]
    assert (result.copied_states, result.regenerated_states) == (1, 2)


def test_a_lost_dependency_regenerates_a_state_that_would_otherwise_be_copied() -> None:
    loader = [pcs([], state=0), *ods(1, GLYPH[::-1])]  # sans END : jamais présenté, objet chargé pour la suite
    uses = [pcs([(1, 0, False, 100, 900)], state=0), end()]
    source = track((1.0, show()), (2.0, clear()), (3.5, loader), (5.0, uses), (7.0, clear()))
    kept = retime_pgs(source, segments((0, 0), (4_000, -1_000)))  # coupe après le chargement : tout recopié
    assert all(item.copied for item in kept.display_sets)
    result = retime_pgs(source, segments((0, 0), (3_000, -1_000)))  # source [3 s, 4 s) coupée, chargement perdu
    assert emitted(result) == [(at(1), None, "copie"), (at(2), None, "copie"), (at(4), at(2), "état"),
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
    assert [(state.start_ns, state.end_ns) for state in again.states] == [(at(9), at(10)), (at(15), at(17))]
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
    assert emitted(result) == [(0, at(1.5), "état"), (at(1.5), None, "effacement"), (at(2.5), None, "copie"),
                               (at(4.5), None, "copie")]


def test_a_clear_meeting_the_next_state_after_rounding_is_omitted() -> None:
    source = track((1.0, show()), (2.0, clear()), (2.0004, show(GLYPH[::-1], x=300)), (3.0, clear()))
    result = retime_pgs(source, segments((0, 0), (1_500, 5_000)))
    assert emitted(result) == [(at(1), at(0.5), "état"), (at(1.5), None, "effacement"), (at(6.5), at(0.5), "état"),
                               (at(7.0004), None, "copie"), (at(8), None, "copie")]
    first, second = (state.key for state in source.states)
    assert spans(reread(result)) == [(at(1), at(1.5), first), (at(6.5), at(7), first), (at(7.0004), at(8), second)]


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


def test_generated_composition_numbers_skip_the_next_copied_one_and_wrap() -> None:
    def numbered(number, x):
        return [pcs([(0, 0, False, x, 900)], number=number), wds([(0, x, 900, 4, 2)]), pds([(1, *WHITE)]),
                *ods(0, GLYPH), end()]

    source = track((1.0, numbered(65_535, 100)), (3.0, numbered(5, 300)), (5.0, [pcs([], state=0, number=9), end()]),
                   (7.0, numbered(0, 500)), (8.0, [pcs([], state=0, number=9), end()]))
    result = retime_pgs(source, segments((0, 0), (4_000, 1_000)))  # silence au milieu du deuxième état
    numbers = [(int.from_bytes(item.segments()[0][8:10], "big"), item.copied) for item in result.display_sets]
    assert numbers == [(65_535, True), (1, False), (2, False), (3, False), (4, False), (0, True), (9, True)]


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
    assert emitted(result) == [(at(1), None, "copie"), (at(3), None, "effacement"), (at(4), None, "copie"),
                               (at(6), None, "copie")]
    written = result.display_sets[1].segments()
    assert [segment[0] for segment in written] == [0x16, 0x17, 0x80] and written[0][10] == 0  # PCS normal, WDS
    assert written[1] == wds([(0, 100, 900, 4, 2)])
    assert spans(reread(result)) == [(at(1), at(3), source.states[0].key), (at(4), at(6), source.states[1].key)]


# ── Ressources actives : la recopie reproduit chaque époque à l'identique jusqu'au premier jeu non reproduit ──
def _loader(*segments_: bytes) -> list[bytes]:
    """Jeu sans END (jamais présenté) : ressources chargées pour la suite de l'époque."""
    return [pcs([], state=0), *segments_]


def test_display_sets_of_a_merged_state_keep_their_source_order() -> None:
    same = [pcs([(1, 0, False, 100, 900)], state=0), end()]  # objet 1 identique à l'objet 0 : même image
    source = track((1.0, show()), (2.0, _loader(*ods(1, GLYPH))), (2.0, same), (3.0, clear()))
    assert len(source.states) == 1 and source.states[0].display_sets == (0, 2)
    result = retime_pgs(source, SyncCalibration.linear(0))
    assert [item.source.index for item in result.display_sets] == [0, 1, 2, 3]
    again = reread(result)
    assert spans(again) == spans(source) and again.states[0].complete


def test_a_state_replaced_at_once_and_a_tiny_state_stay_copied_with_what_depends_on_them() -> None:
    shifted = [pcs([(0, 0, False, 101, 900)], state=0), end()]  # même objet, autre image, sans purge
    reuse = [pcs([(0, 0, False, 100, 900)], state=0), end()]
    source = track((1.0, show()), (1.0, shifted, 0.0002), (3.0, reuse), (4.0, clear()))
    assert [(state.start_ns, state.end_ns) for state in source.states] == [(at(1), at(1)), (at(1), at(1.0002)),
                                                                           (at(3), at(4))]
    result = retime_pgs(source, SyncCalibration.linear(0))
    assert all(item.copied for item in result.display_sets) and len(result.display_sets) == 4
    assert spans(reread(result)) == spans(source)


def test_a_member_close_to_the_end_keeps_its_source_duration() -> None:
    source = track((1.0, show()), (2.0001, show(), 0.0002))
    assert spans(source) == [(at(1), at(2.0003), source.states[0].key)]
    result = retime_pgs(source, SyncCalibration.linear(500))
    assert spans(reread(result)) == [(at(1.5), at(2.5003), source.states[0].key)]


def test_a_transparent_presentation_stays_hidden_when_its_palette_is_cut() -> None:
    hidden = _loader(pds([(1, 235, 128, 128, 0)]))  # entrée blanche rendue transparente
    reuse = [pcs([(0, 0, False, 100, 900)], state=0), end()]
    source = track((1.0, show()), (2.0, clear()), (3.5, hidden), (5.0, reuse), (6.0, clear()))
    assert len(source.states) == 1  # présentation de 5 s transparente : aucun état
    result = retime_pgs(source, segments((0, 0), (3_000, -1_000)))  # source [3 s, 4 s) coupée
    assert spans(reread(result)) == [(at(1), at(2), source.states[0].key)]


def test_the_written_clear_uses_the_window_active_in_the_output() -> None:
    moved = _loader(wds([(0, 300, 900, 4, 2)]))
    uses = [pcs([(0, 0, False, 300, 900)], state=0), end()]
    source = track((1.0, show()), (2.0, moved), (3.0, clear()), (5.0, uses), (6.0, clear()))
    result = retime_pgs(source, segments((0, 0), (3_000, -1_000)))  # effacement de 3 s coupé
    assert emitted(result) == [(at(1), None, "copie"), (at(2), None, "copie"), (at(3), None, "effacement"),
                               (at(4), at(1), "état"), (at(5), None, "effacement")]
    assert result.display_sets[2].segments()[1] == wds([(0, 300, 900, 4, 2)])
    assert spans(reread(result)) == [(at(1), at(3), source.states[0].key), (at(4), at(5), source.states[1].key)]


def test_the_written_clear_names_only_the_windows_of_its_composition() -> None:
    windows = wds([(0, 100, 900, 4, 2), (1, 300, 900, 4, 2), (2, 500, 900, 4, 2)])
    first = [pcs([(0, 2, False, 500, 900)]), windows, pds([(1, *WHITE)]), *ods(0, GLYPH), end()]
    source = track((1.0, first), (3.0, clear()), (5.0, show(x=300)), (6.0, clear()))
    result = retime_pgs(source, segments((0, 0), (3_000, -1_000)))
    assert result.display_sets[1].segments()[1] == wds([(2, 500, 900, 4, 2)])


def test_regeneration_keeps_placements_hidden_by_their_crop_like_pgssubdec() -> None:
    edge = [[1, 0, 0, 0], [0, 0, 0, 0]]  # pixel opaque hors du recadrage
    two = [pcs([(0, 0, False, 100, 900), (1, 1, True, 300, 900, (1, 0, 3, 2))]),
           wds([(0, 100, 900, 4, 2), (1, 300, 900, 3, 2)]), pds([(1, *WHITE)]), *ods(0, GLYPH), *ods(1, edge), end()]
    source = track((9.0, two), (12.0, clear()))
    assert source.states[0].visible == (True, False)
    result = retime_pgs(source, SILENCE_AT_10)
    regenerated = result.display_sets[0].segments()[0]
    assert regenerated[13] == 2  # deux objets de composition, recadrage et forçage gardés
    again = reread(result)
    assert [state.key for state in again.states] == [source.states[0].key] * 2
    assert [placement.crop for placement in again.states[0].placements] == [None, (1, 0, 3, 2)]
    assert [placement.forced for placement in again.states[0].placements] == [False, True]


def test_regenerated_palettes_write_all_entries_and_keep_explicit_zero_ones() -> None:
    two = [pcs([(0, 0, False, 100, 900)]), wds([(0, 100, 900, 4, 2)]), pds([(1, *WHITE), (2, 0, 0, 0, 0)]),
           *ods(0, GLYPH), end()]
    result = retime_pgs(track((9.0, two), (12.0, clear())), SILENCE_AT_10)
    palette = next(segment for segment in result.display_sets[0].segments() if segment[0] == 0x14)
    assert len(palette) == 3 + 2 + 256 * 5 and palette[5 + 2 * 5:5 + 3 * 5] == bytes([2, 0, 0, 0, 0])
    assert palette[5 + 3 * 5:5 + 4 * 5] == bytes([3, 16, 128, 128, 0])  # non définie : noir transparent


@pytest.mark.parametrize("colour, exact", [(YELLOW, True), ((81, 90, 240, 255), True), ((27, 136, 136, 255), False)])
def test_colours_defined_under_another_plane_height_are_reencoded_for_the_regenerated_plane(colour, exact) -> None:
    small = (720, 480)
    defined = [pcs([], plane=PLANE_HD), wds([(0, 100, 400, 4, 2)]), pds([(1, *colour)]), *ods(0, GLYPH), end()]
    shown = [pcs([(0, 0, False, 100, 400)], plane=small, state=0), end()]
    source = track((1.0, defined), (9.0, shown), (12.0, clear(plane=small)))
    original = source.states[0]
    result = retime_pgs(source, SILENCE_AT_10)
    again = reread(result)
    assert bool(result.warnings) is not exact
    with rendered(original) as expected, rendered(again.states[0]) as image:
        gap = np.abs(image.rgba.astype(int) - expected.rgba.astype(int)).max()
    assert (gap == 0) if exact else (0 < gap <= 4)
    if exact:
        assert [state.key for state in again.states] == [original.key] * 2


def test_exact_reencoding_searches_beyond_the_inverse_for_clipped_components() -> None:
    target = entry_rgba(81, 90, 240, 255, True)  # bleu écrêté à 255
    found, exact = entry_ycbcr(target, False)
    assert exact and entry_rgba(*found, False) == target
    assert entry_ycbcr(entry_rgba(27, 136, 136, 255, True), False)[1] is False  # recherche exhaustive : aucune


# ── Relecture n° 2 : groupes, membres en bord d'état, remplaçant d'un état de durée nulle, compositions ──
def test_an_epoch_start_without_end_between_merged_members_keeps_one_group() -> None:
    reload = [pcs([], state=0x80), wds([(0, 100, 900, 4, 2)]), pds([(1, *WHITE)]), *ods(0, GLYPH)]  # sans END
    again_a = [pcs([(0, 0, False, 100, 900)], state=0), end()]
    source = track((1.0, show()), (2.0, reload), (3.0, again_a), (4.0, clear()))
    assert [state.display_sets for state in source.states] == [(0, 2)]
    copied = retime_pgs(source, SyncCalibration.linear(0))
    assert all(item.copied for item in copied.display_sets) and spans(reread(copied)) == spans(source)
    result = retime_pgs(source, segments((0, 0), (1_500, 5_000)))
    key = source.states[0].key
    assert spans(reread(result)) == [(at(1), at(1.5), key), (at(6.5), at(9), key)]


@pytest.mark.parametrize("calibration", [segments((0, 0), (3_000, -1_000)), segments((0, 0), (3_000, 5_000))])
def test_a_member_at_the_very_end_of_its_state_is_never_split_from_it(calibration) -> None:
    source = track((1.0, show()), (3.0, show()), (3.0, clear()))
    assert [(state.display_sets, state.end_ns) for state in source.states] == [((0, 1), at(3))]
    result = retime_pgs(source, calibration)
    assert spans(reread(result)) == [(at(1), at(3), source.states[0].key)]


@pytest.mark.parametrize("first", ["visible", "masquée"])
def test_a_zero_length_state_is_dropped_when_its_replacer_in_another_epoch_is_not_copied(first) -> None:
    loader = [pcs([], state=0x80), wds([(0, 300, 900, 4, 2)]), pds([(1, *WHITE)]), *ods(0, GLYPH[::-1])]
    replacer = [pcs([(0, 0, False, 300, 900)], state=0), end()]
    source = track((1.0, show() if first == "visible" else HIDDEN), (1.0, loader), (1.0, replacer, 1.0))
    expected = [(at(1), at(1)), (at(1), at(2))] if first == "visible" else [(at(1), at(2))]
    assert [(state.start_ns, state.end_ns) for state in source.states] == expected
    result = retime_pgs(source, segments((0, 0), (1_000.1, -1_999.9)))  # source [1,0001 s ; 3 s) coupée
    assert reread(result).states == ()
    assert not any(item.presents for item in result.display_sets)


def test_a_composition_invisible_for_the_epoch_machine_is_still_regenerated() -> None:
    edge = [[1, 0, 0, 0], [0, 0, 0, 0]]  # seul pixel opaque hors du recadrage : pgssubdec le dessine
    hidden = [pcs([(0, 0, False, 300, 900, (1, 0, 3, 2))]), wds([(0, 300, 900, 3, 2)]), pds([(1, *WHITE)]),
              *ods(0, edge), end()]
    source = track((2.4, hidden), (4.8, clear()))
    assert source.states == ()
    result = retime_pgs(source, CADENCE)
    assert emitted(result) == [(at(3), at(3), "état"), (at(6), None, "effacement")]


def test_merged_presentations_are_regenerated_one_by_one() -> None:
    edge = [[1, 0, 0, 0], [0, 0, 0, 0]]
    plus = [pcs([(0, 0, False, 100, 900), (1, 1, False, 300, 900, (1, 0, 3, 2))], state=0),
            wds([(0, 100, 900, 4, 2), (1, 300, 900, 3, 2)]), *ods(1, edge), end()]
    source = track((1.0, show()), (2.0, plus), (3.0, clear()))
    assert [state.display_sets for state in source.states] == [(0, 1)]  # même image pour la machine d'époque
    result = retime_pgs(source, CADENCE)
    regenerated = [item for item in result.display_sets if item.composition is not None]
    assert [(item.time_ns, len(item.composition.placements)) for item in regenerated] == [(at(1.25), 1),
                                                                                          (at(2.5), 2)]
    assert spans(reread(result)) == [(at(1.25), at(3.75), source.states[0].key)]


# ── Relecture n° 3 : chargement pendant une image, compositions hors état, complétude, couleur des transparentes ──
@pytest.mark.parametrize("object_id", [1, 0])
def test_resources_loaded_while_an_image_is_shown_stay_with_its_group(object_id) -> None:
    loader = [pcs([], state=0x80), wds([(0, 300, 900, 4, 2)]), pds([(1, *YELLOW)]), *ods(object_id, GLYPH[::-1])]
    uses = [pcs([(object_id, 0, False, 300, 900)], state=0), end()]
    source = track((1.0, show()), (2.0, loader), (4.0, uses), (5.0, clear()))
    first, second = (state.key for state in source.states)
    result = retime_pgs(source, segments((0, 0), (3_000, 5_000)))
    again = reread(result)
    assert spans(again) == [(at(1), at(3), first), (at(8), at(9), first), (at(9), at(10), second)]
    assert all(state.complete for state in again.states)




def test_a_composition_without_state_is_copied_only_when_the_copy_reproduces_its_interval() -> None:
    source = track((1.0, HIDDEN), (4.0, clear()))
    assert source.states == ()
    assert all(item.copied for item in retime_pgs(source, SyncCalibration.linear(500)).display_sets)
    result = retime_pgs(source, segments((0, 0), (2_000, 5_000)))
    assert emitted(result) == [(at(1), at(1), "état"), (at(2), None, "effacement"), (at(7), at(2), "état"),
                               (at(9), None, "effacement")]
    cut = retime_pgs(track((1.0, HIDDEN), (3.0, clear())), segments((0, 0), (3_000, -1_000)))
    assert emitted(cut) == [(at(1), None, "copie"), (at(3), None, "effacement")]


def test_unreadable_objects_truncated_compositions_and_refused_budgets_are_refused_like_b2() -> None:
    broken = [pcs([(0, 0, False, 100, 900)]), wds([(0, 100, 900, 4, 1)]), pds([(1, *WHITE)]),
              *ods_raw(0, 4, 1, bytes([0, 0x85, 1, 0, 0])), end()]  # cinq pixels sur une ligne de quatre
    first_cut = seg(p7.PCS, pcs([(0, 0, False, 100, 900)], state=0)[3:-4])  # premier placement tronqué
    sources = [track((1.0, broken), (3.0, clear())),
               track((1.0, show()), (2.0, [first_cut, end()]), (3.0, clear())),
               track_from_segments(stamped((1.0, show()), (3.0, clear())), budget=DecodeBudget(0))]
    for source in sources:
        assert not source.states[-1].complete
        with pytest.raises(PgsRetimeError, match=r"\d\.000 s"):
            retime_pgs(source, CADENCE)


def test_transparent_defined_entries_keep_their_colour_under_the_regenerated_matrix() -> None:
    small = (720, 480)
    defined = [pcs([], plane=PLANE_HD), wds([(0, 100, 400, 4, 2)]), pds([(1, *WHITE), (2, 81, 90, 240, 0)]),
               *ods(0, [[1, 2, 2, 1], [2, 1, 1, 2]]), end()]
    shown = [pcs([(0, 0, False, 100, 400)], plane=small, state=0), end()]
    result = retime_pgs(track((1.0, defined), (9.0, shown), (12.0, clear(plane=small))), SILENCE_AT_10)
    regenerated = next(item for item in result.display_sets if item.composition is not None)
    palette = next(segment for segment in regenerated.segments() if segment[0] == 0x14)
    entry = palette[5 + 2 * 5 + 1:5 + 2 * 5 + 5]
    assert entry[3] == 0 and entry_rgba(entry[0], entry[1], entry[2], 255, False) == entry_rgba(81, 90, 240, 255, True)
    assert not result.warnings


def test_no_replay_when_everything_is_copied_and_cancellation_is_checked(monkeypatch) -> None:
    from core.subtitles import bitmap_retime

    source = track((1.0, show()), (3.0, clear()), (5.0, show(x=300)), (7.0, clear()))
    monkeypatch.setattr(bitmap_retime, "compositions", lambda *args, **kwargs: pytest.fail("rejeu inutile"))
    assert all(item.copied for item in retime_pgs(source, SyncCalibration.linear(500)).display_sets)
    monkeypatch.undo()

    class Cancelled(Exception):
        pass

    calls: list[int] = []

    def cancel() -> None:  # 1er appel : le groupe ; suivants : le rejeu des compositions
        calls.append(1)
        if len(calls) == 3:
            raise Cancelled

    reuse = [pcs([(0, 0, False, 100, 900)], state=0), end()]
    one_group = track((1.0, show()), (2.0, reuse), (3.0, reuse), (4.0, clear()))
    with pytest.raises(Cancelled):
        retime_pgs(one_group, CADENCE, check=cancel)
    assert len(calls) == 3


def test_a_written_clear_never_precedes_the_last_copied_member_of_its_state() -> None:
    source = track((1.0, show()), (3.0, show()), (3.0, show(GLYPH[::-1], x=300)), (4.0, clear()))
    assert [(state.start_ns, state.end_ns) for state in source.states][0] == (at(1), at(3))
    result = retime_pgs(source, segments((0, 0), (3_000, 0.000001), (3_000.1, -1_000)))  # 1 ns de plus à 3 s
    again = reread(result)
    assert [(state.start_ns, state.end_ns) for state in again.states] == [(at(1), at(3) + 1)]
