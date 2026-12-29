"""Retouches d'une piste gardée en image : états PGS et VobSub allongés, raccourcis ou supprimés, relus après
recalage ; retouches sans effet ou impossibles signalées, jamais au prix d'une autre image."""
from __future__ import annotations

import random
from pathlib import Path

import pytest

from core.subtitles.bitmap_artifact import asked_spans, write_retimed_bitmap
from core.subtitles.bitmap_retime import edited_spans, retime_pgs, retime_vobsub
from core.subtitles.cue_edits import CueEdits, EditedTrack
from core.subtitles.sources import BitmapTrack, load_bitmap_track
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests.test_bitmap_retime_pgs import CADENCE, at, emitted, reread, segments, spans, track
from tests.test_bitmap_retime_vobsub import reread as reread_spu
from tests.test_bitmap_retime_vobsub import track as spu_track
from tests.test_subtitles_pgs import GLYPH, clear, end, pcs, show, sup
from tests.test_subtitles_vobsub import COLORS, OPAQUE, STA, STP, quad, shown, spu, ticks_ns

STILL = SyncCalibration.linear(0)
REUSE = [pcs([(0, 0, False, 100, 900)], state=0), end()]  # objet, palette et fenêtre d'un jeu précédent

BLANK = [pcs([], state=0x80), end()]  # effacement qui commence une époque


def bitmap(source) -> BitmapTrack:
    return BitmapTrack(source, 0, "", "", 0, "sup")


def edited(source, *changes) -> CueEdits:
    """Retouches ``(rang, début s ou None, fin s ou None)``, ou ``(rang,)`` pour une suppression."""
    held = EditedTrack(tuple(bitmap(source).cues()), composed=False)
    for rank, *bounds in changes:
        row = next(row for row in held.rows if row.cue.image == source.states[rank].key
                   and row.cue.cue_id[1] in (rank, 0) and _origin(held, row) == rank)
        if bounds:
            start, stop = (None if value is None else value * 1000 for value in bounds)
            held = EditedTrack(held.source, held.retimed(row, start_ms=start, end_ms=stop), composed=False)
        else:
            held = EditedTrack(held.source, held.without_rows([row]), composed=False)
    return held.edits


def _origin(held: EditedTrack, row) -> int:
    return held.origins(row)[0].cue_id[1]


def placed(source, edits: CueEdits, calibration=STILL):
    asked, notes = asked_spans(bitmap(source), edits)
    assert not notes
    return retime_pgs(source, calibration, spans=edited_spans(source.states, asked))


def test_a_longer_image_is_not_cut_by_its_former_clear() -> None:
    source = track((1.0, show()), (3.0, clear()), (6.0, show(x=300)), (7.0, clear()))
    result = placed(source, edited(source, (0, None, 4.0)))
    first, second = (state.key for state in source.states)
    assert spans(reread(result)) == [(at(1), at(4), first), (at(6), at(7), second)]
    assert emitted(result) == [(at(1), at(3), "état"), (at(4), None, "effacement"), (at(6), None, "copie"),
                               (at(7), None, "copie")]


def test_a_former_clear_that_starts_an_epoch_does_not_cut_a_longer_image() -> None:
    source = track((1.0, show()), (3.0, BLANK), (7.0, show(x=300)), (8.0, clear()))
    result = placed(source, edited(source, (0, 0.5, 4.0)))
    assert spans(reread(result)) == [(at(0.5), at(4), source.states[0].key), (at(7), at(8), source.states[-1].key)]


def test_the_rest_of_the_epoch_keeps_its_images_and_the_next_epoch_is_copied() -> None:
    source = track((1.0, show()), (3.0, clear()), (5.0, REUSE), (7.0, clear()), (9.0, show(GLYPH[::-1])),
                   (11.0, clear()))
    first, _again, last = (state.key for state in source.states)
    for changes, expected in ((((0, None, 2.5),), [(at(1), at(2.5), first), (at(5), at(7), first)]),
                              (((0,),), [(at(5), at(7), first)])):
        result = placed(source, edited(source, *changes))
        assert spans(reread(result)) == [*expected, (at(9), at(11), last)]
        assert [item.copied for item in result.display_sets[-2:]] == [True, True]


def test_a_deleted_image_leaves_the_previous_one_its_end() -> None:
    source = track((1.0, show()), (3.0, show(x=300)), (5.0, show(x=500)), (7.0, clear()))
    result = placed(source, edited(source, (1,)))
    first, _gone, last = (state.key for state in source.states)
    assert spans(reread(result)) == [(at(1), at(3), first), (at(5), at(7), last)]


def test_an_open_image_is_closed_only_when_its_end_is_edited() -> None:
    source = track((1.0, show()), (3.0, clear()), (5.0, show(x=300)))
    key = source.states[1].key
    assert spans(reread(placed(source, edited(source, (1, 4.0, None)))))[-1] == (at(4), None, key)
    assert spans(reread(placed(source, edited(source, (1, None, 20.0)))))[-1] == (at(5), at(20), key)


def test_a_retouch_goes_through_the_calibration_like_the_file() -> None:
    source = track((8.0, show()), (9.0, clear()))
    edits = edited(source, (0, None, 12.0))
    key = source.states[0].key
    assert spans(reread(placed(source, edits, segments((0, 0), (10_000, 5_000))))) == [(at(8), at(10), key),
                                                                                    (at(15), at(17), key)]
    assert spans(reread(placed(source, edits, CADENCE))) == [(at(10), at(15), key)]


def test_overlapping_images_stop_at_the_next_one() -> None:
    source = track((1.0, show()), (3.0, clear()), (4.0, show(x=300)), (6.0, clear()), (7.0, show(x=500)),
                   (8.0, clear()))
    first, second, third = (state.key for state in source.states)
    result = placed(source, edited(source, (0, None, 5.0), (2, 5.5, None)))
    assert spans(reread(result)) == [(at(1), at(4), first), (at(4), at(5.5), second), (at(5.5), at(8), third)]


def test_an_image_wholly_covered_by_another_is_reported(tmp_path: Path) -> None:
    path, output = tmp_path / "piste.sup", tmp_path / "sortie.sup"
    path.write_bytes(sup((0.0, clear()), (1.0, show()), (2.0, clear()), (3.0, show(x=300)), (4.0, clear())))
    source = load_bitmap_track(path).track
    artifact = write_retimed_bitmap(path, None, STILL, output, edits=edited(source, (0, None, 5.0), (1, 1.0, None)))
    assert spans(load_bitmap_track(artifact.path).track) == [(at(1), at(4), source.states[1].key)]
    (warning,) = artifact.warnings
    assert "00:00:01,000" in warning and "recouverte" in warning


def test_an_image_kept_because_the_retouch_was_dropped_is_not_reported_as_covered(tmp_path: Path) -> None:
    path, output = tmp_path / "piste.sup", tmp_path / "sortie.sup"
    broken = [pcs([(0, 0, False, 100, 900)], state=0, palette_id=3), end()]
    path.write_bytes(sup((0.0, clear()), (1.0, show()), (2.0, clear()), (3.0, show(x=300)), (4.0, clear()),
                         (5.0, broken), (6.0, clear())))
    source = load_bitmap_track(path).track
    artifact = write_retimed_bitmap(path, None, STILL, output, edits=edited(source, (1, 1.0, None)))
    assert spans(load_bitmap_track(artifact.path).track) == spans(source)
    (warning,) = artifact.warnings
    assert "00:00:03,000" in warning


def test_only_the_retouch_that_covers_the_start_of_an_epoch_is_dropped(tmp_path: Path) -> None:
    path, output = tmp_path / "piste.sup", tmp_path / "sortie.sup"
    path.write_bytes(sup((0.0, clear()), (1.0, show()), (2.0, clear()), (4.0, BLANK), (6.0, REUSE), (7.0, clear()),
                         (8.0, show(x=300)), (9.0, clear())))
    source = load_bitmap_track(path).track
    assert [state.complete for state in source.states] == [True, False, True]
    artifact = write_retimed_bitmap(path, None, STILL, output, edits=edited(source, (0, 0.5, None), (2, 3.0, 5.0)))
    assert spans(load_bitmap_track(artifact.path).track) == [(at(0.5), at(2), source.states[0].key), *spans(source)[1:]]
    (warning,) = artifact.warnings
    assert "00:00:08,000" in warning


def test_an_incomplete_image_stays_as_it_is_and_costs_only_the_retouches_before_it(tmp_path: Path) -> None:
    path, output = tmp_path / "piste.sup", tmp_path / "sortie.sup"
    broken = [pcs([(0, 0, False, 100, 900)], state=0, palette_id=3), end()]  # palette absente
    path.write_bytes(sup((0.0, clear()), (1.0, show()), (2.0, clear()), (3.0, broken), (4.0, clear()), (5.0, REUSE),
                         (6.0, clear()), (7.0, show(x=300)), (8.0, clear())))
    source = load_bitmap_track(path).track
    assert [state.complete for state in source.states] == [True, False, True, True]
    keys = [state.key for state in source.states]

    def written(*changes) -> tuple[list, tuple[str, ...]]:
        artifact = write_retimed_bitmap(path, None, STILL, output, edits=edited(source, *changes))
        return spans(load_bitmap_track(artifact.path).track), artifact.warnings

    plain = [(at(rank * 2 + 1), at(rank * 2 + 2), key) for rank, key in enumerate(keys)]
    found, warnings = written((0, None, 2.5), (1, None, 4.5), (2, None, 6.5), (3, None, 9.0))
    assert found == [*plain[:2], (at(5), at(6.5), keys[2]), (at(7), at(9), keys[3])]
    assert [warning.split(" : ")[0][-12:] for warning in warnings] == ["00:00:03,000", "00:00:01,000"]
    # Recouverte par une voisine avancée : la voisine reste à sa place.
    found, warnings = written((2, 3.5, None))
    assert found == plain and len(warnings) == 1
    # Elle peut être supprimée.
    assert written((1,)) == ([plain[0], *plain[2:]], ())


def test_an_incomplete_image_of_the_next_epoch_costs_only_the_retouch_that_covers_its_start(tmp_path: Path) -> None:
    path, output = tmp_path / "piste.sup", tmp_path / "sortie.sup"
    path.write_bytes(sup((0.0, clear()), (1.0, show(x=500)), (2.0, clear()), (3.0, show()), (4.0, BLANK), (6.0, REUSE),
                         (7.0, clear())))
    source = load_bitmap_track(path).track
    assert [state.complete for state in source.states] == [True, True, False]
    artifact = write_retimed_bitmap(path, None, STILL, output, edits=edited(source, (0, 0.5, None), (1, None, 5.0)))
    assert spans(load_bitmap_track(artifact.path).track) == [(at(0.5), at(2), source.states[0].key), *spans(source)[1:]]
    assert len(artifact.warnings) == 1 and "00:00:03,000" in artifact.warnings[0]


def test_texts_splits_and_merges_do_nothing_on_a_track_kept_as_image(tmp_path: Path) -> None:
    path = tmp_path / "piste.sup"
    path.write_bytes(sup((0.0, clear()), (1.0, show()), (3.0, clear()), (4.0, show(x=300)), (5.0, clear())))
    source = load_bitmap_track(path).track
    held = EditedTrack(tuple(bitmap(source).cues()))
    held = EditedTrack(held.source, held.split(held.rows[0], 2_000, "Un", "Deux"))
    held = EditedTrack(held.source, held.without_rows([held.rows[2]]))
    artifact = write_retimed_bitmap(path, None, STILL, tmp_path / "sortie.sup", edits=held.edits)
    assert spans(load_bitmap_track(artifact.path).track) == spans(source)[:1]
    (warning,) = artifact.warnings
    assert "00:00:01,000" in warning and "scission" in warning


def test_a_track_whose_images_are_all_deleted_gives_no_file(tmp_path: Path) -> None:
    path = tmp_path / "piste.sup"
    path.write_bytes(sup((0.0, clear()), (1.0, show()), (3.0, clear()), (4.0, show(x=300)), (5.0, clear())))
    source = load_bitmap_track(path).track
    artifact = write_retimed_bitmap(path, None, STILL, tmp_path / "sortie.sup", edits=edited(source, (0,), (1,)))
    assert artifact.path is None and not (tmp_path / "sortie.sup").exists()


def _expected(source, asked) -> list[tuple[int, int | None, str]]:
    """Affichage attendu, sans le moteur : l'image commencée la dernière est seule à l'écran."""
    live = sorted(((span[0], span[1], rank) for rank, state in enumerate(source.states)
                   if (span := asked.get(rank, (state.start_ns, state.end_ns))) is not None),
                  key=lambda item: (item[0], item[2]))
    shown_ = []
    for index, (start, stop, rank) in enumerate(live):
        following = live[index + 1][0] if index + 1 < len(live) else None
        stop = following if stop is None else stop if following is None else min(stop, following)
        if stop is None or stop > start:
            shown_.append((start, stop, source.states[rank].key))
    merged: list[tuple[int, int | None, str]] = []
    for start, stop, key in shown_:  # même image sans interruption : un seul état relu
        if merged and merged[-1][1] == start and merged[-1][2] == key:
            start = merged.pop()[0]
        merged.append((start, stop, key))
    return merged


@pytest.mark.parametrize("seed", range(60))
def test_random_retouches_give_the_expected_screen(seed: int) -> None:
    draw = random.Random(seed)
    instant, sets, glyphs = 1.0, [], [GLYPH, GLYPH[::-1]]
    for _ in range(draw.randrange(2, 9)):
        fresh = not sets or sets[-1][1] is BLANK or draw.random() < 0.5
        sets.append((instant, show(draw.choice(glyphs), x=draw.choice((100, 300, 500))) if fresh else REUSE))
        instant += draw.choice((0.5, 1.0, 2.0))
        if draw.random() < 0.7:
            sets.append((instant, draw.choice((BLANK, clear()))))
            instant += draw.choice((0.5, 1.0))
    source = track(*sets)
    asked: dict[int, tuple[int, int | None] | None] = {}
    for rank, state in enumerate(source.states):
        assert state.complete
        if draw.random() < 0.2:
            asked[rank] = None
        elif draw.random() < 0.4:
            start = state.start_ns + at(draw.choice((-0.3, 0, 0.2)))
            stop = None if state.end_ns is None else max(start, state.end_ns + at(draw.choice((-0.2, 0.7, 3))))
            asked[rank] = (start, stop)
    result = retime_pgs(source, STILL, spans=edited_spans(source.states, asked))
    assert spans(reread(result)) == _expected(source, asked)


# ── VobSub ──────────────────────────────────────────────────────────────────────────────────────────────────────
def spu_placed(source, *changes):
    asked, notes = asked_spans(bitmap(source), edited(source, *changes))
    return retime_vobsub(source, STILL, spans=edited_spans(source.states, asked)), notes


def test_vobsub_images_take_their_new_times_on_the_spu_grid() -> None:
    source = spu_track((1.0, shown(180)), (5.0, shown(180, x=300)), (9.0, shown(180, x=500)))
    result, _notes = spu_placed(source, (0, 0.5, 4.0), (1,))
    first, _gone, last = (state.key for state in source.states)
    (start, stop, key), kept = spans(reread_spu(result))
    assert (start, key) == (at(0.5), first) and 0 <= at(4.0) - stop < ticks_ns(1) + 1
    assert kept == (at(9), at(9) + ticks_ns(180), last)
    assert result.removed_states == 1


def test_a_vobsub_image_of_a_packet_with_several_can_be_edited_alone() -> None:
    source = spu_track((1.0, spu([(0, STA + COLORS + OPAQUE), (90, quad(3, (0, 3, 2, 1))), (180, STP)])))
    first, second = source.states
    result, _notes = spu_placed(source, (0,))
    ((start, stop, key),) = spans(reread_spu(result))
    assert key == second.key and 0 <= start - second.start_ns < 1_000_000  # début arrondi à la milliseconde suivante
    assert 0 <= second.end_ns - stop <= ticks_ns(1)
    result, _notes = spu_placed(source, (1, None, 6.0))
    again = spans(reread_spu(result))
    assert [item[2] for item in again] == [first.key, second.key] and at(6.0) - again[1][1] <= ticks_ns(1)


BROKEN = bytes([7, 0, 6]) + (1 << 16 | 1 << 12 | 2).to_bytes(4, "big")  # CHG_COLCON illisible : image incomplète


def times(result) -> list[tuple[float, float]]:
    return [(round(state.start_ns / 1e9, 2), round((state.end_ns or 0) / 1e9, 2)) for state in reread_spu(result).states]


def test_an_unreadable_vobsub_image_never_outlasts_the_one_that_replaced_it() -> None:
    source = spu_track((1.0, spu([(0, STA + COLORS + OPAQUE + BROKEN), (270, STP)])), (2.0, shown(270, x=300)))
    assert [state.complete for state in source.states] == [False, True] and source.states[0].end_ns == at(2)
    untouched, _notes = spu_placed(source)
    assert untouched.packets[0].payload() == source.states[0].payload  # rien à borner : octets d'origine
    result, notes = spu_placed(source, (1,))
    assert times(result) == [(1.0, 1.99)] and not notes
    assert times(spu_placed(source, (1, 3.0, None))[0]) == [(1.0, 1.99), (3.0, 5.07)]
    cut = SyncCalibration(tuple(SyncSegment(start, shift) for start, shift in ((0, 0), (2_000, -3_200))))
    assert times(retime_vobsub(source, cut))[0] == (1.0, 1.99)


def test_an_image_too_short_to_be_written_replaces_no_unreadable_one() -> None:
    """Deuxième image plus courte qu'une unité SPU : omise, la première s'arrête quand même à sa place."""
    broken = spu([(0, STA + COLORS + OPAQUE + BROKEN), (270, STP)])
    source = spu_track((1.0, broken), (2.0, broken), (2.01, shown(270, x=300)))
    assert [state.complete for state in source.states] == [False, False, True]
    result, notes = spu_placed(source, (2, 3.0, None))
    assert result.omitted_pieces == 1 and not notes
    assert times(result) == [(1.0, 1.99), (3.0, 5.07)]


def test_the_wait_of_an_unreadable_image_never_puts_its_packet_before_zero() -> None:
    source = spu_track((2.0, spu([(90, STA + COLORS + OPAQUE + BROKEN), (180, STP)])))
    result = retime_vobsub(source, SyncCalibration.linear(-2_500))
    assert [packet.time_ns >= 0 for packet in result.packets] == [True]
    assert times(result) == [(0.52, 1.55)]


def test_a_vobsub_image_lengthened_over_the_wait_of_an_unreadable_one_stays_until_it_shows() -> None:
    source = spu_track((1.0, shown(45)), (2.0, spu([(90, STA + COLORS + OPAQUE + BROKEN), (180, STP)])))
    assert [state.complete for state in source.states] == [True, False]
    result, notes = spu_placed(source, (0, None, 2.8))
    assert times(result) == [(1.0, 2.8), (3.02, 4.05)] and not notes
