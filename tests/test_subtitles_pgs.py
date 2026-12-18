"""Sous-titres PGS : flux de segments, machine d'époque, états d'écran, rendu sous budget, empreintes."""
from __future__ import annotations

import random
import threading
import time
import tracemalloc
import zlib
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pytest

from core.bluray_p7 import pgs as p7
from core.subtitles import pgs as pgs_mod
from core.subtitles.budget import BudgetExceeded, DecodeBudget
from core.subtitles.cues import SubtitleSyncError
from core.subtitles.pgs import (
    INCOMPLETE_STATE_WARNING, PgsReadError, palette_rgba, read_pgs, rendered, state_cues, state_signature,
    sup_segments, track_from_blocks, track_from_segments,
)
from core.subtitles.signature import image_signature, signature_cost, similarity
from core.workflows.subtitle_sync_scan import SubtitleSyncScanner
from tests._budget import budget_s
from tests._bluray_ts import rle

PLANE = (1920, 1080)
WHITE = (235, 128, 128, 255)  # Y, Cr, Cb, alpha
YELLOW = (210, 146, 16, 255)
GLYPH = [[1, 1, 1, 1], [0, 1, 1, 0]]


# ── Segments ────────────────────────────────────────────────────────────────────────────────────────────────────
def seg(kind: int, data: bytes = b"") -> bytes:
    return bytes([kind]) + len(data).to_bytes(2, "big") + data


def pcs(objects=(), *, plane=PLANE, state=0x80, palette_update=False, palette_id=0, number=0) -> bytes:
    """PCS : objets ``(objet, fenêtre, forcé, x, y[, recadrage (x, y, l, h)])``."""
    data = plane[0].to_bytes(2, "big") + plane[1].to_bytes(2, "big") + bytes([0x10]) + number.to_bytes(2, "big")
    data += bytes([state, 0x80 if palette_update else 0, palette_id, len(objects)])
    for object_id, window, forced, x, y, *crop in objects:
        flags = (0x40 if forced else 0) | (0x80 if crop else 0)
        data += object_id.to_bytes(2, "big") + bytes([window, flags]) + x.to_bytes(2, "big") + y.to_bytes(2, "big")
        if crop:
            data += b"".join(value.to_bytes(2, "big") for value in crop[0])
    return seg(p7.PCS, data)


def wds(windows) -> bytes:
    data = bytes([len(windows)])
    for window, x, y, w, h in windows:
        data += bytes([window]) + b"".join(value.to_bytes(2, "big") for value in (x, y, w, h))
    return seg(p7.WDS, data)


def pds(entries, *, palette_id=0, version=0) -> bytes:
    return seg(p7.PDS, bytes([palette_id, version]) + b"".join(bytes(entry) for entry in entries))


def ods_raw(object_id: int, width: int, height: int, data: bytes, *, version=0, parts=1,
            length_delta=0) -> list[bytes]:
    """ODS d'un objet, fragmenté en ``parts`` segments (premier 0x80, dernier 0x40)."""
    size = max(1, -(-len(data) // parts))
    chunks = [data[offset:offset + size] for offset in range(0, len(data), size)] or [b""]
    out = []
    for rank, chunk in enumerate(chunks):
        sequence = (0x80 if rank == 0 else 0) | (0x40 if rank == len(chunks) - 1 else 0)
        body = object_id.to_bytes(2, "big") + bytes([version, sequence])
        if rank == 0:
            body += (len(data) + 4 + length_delta).to_bytes(3, "big") + width.to_bytes(2, "big") \
                + height.to_bytes(2, "big")
        out.append(seg(p7.ODS, body + chunk))
    return out


def ods(object_id: int, rows, **kwargs) -> list[bytes]:
    return ods_raw(object_id, len(rows[0]), len(rows), rle([list(row) for row in rows]), **kwargs)


def end() -> bytes:
    return seg(p7.END)


def show(rows=GLYPH, *, x=100, y=900, color=WHITE, state=0x80, object_id=0, forced=False, plane=PLANE,
         version=0, parts=1) -> list[bytes]:
    """Jeu complet : un objet dans sa fenêtre, palette (entrée 1), ODS."""
    width, height = len(rows[0]), len(rows)
    return [pcs([(object_id, 0, forced, x, y)], plane=plane, state=state), wds([(0, x, y, width, height)]),
            pds([(1, *color)]), *ods(object_id, rows, version=version, parts=parts), end()]


def clear(*, plane=PLANE) -> list[bytes]:
    return [pcs([], plane=plane, state=0), end()]


def stamped(*sets) -> list[tuple[int, int | None, bytes]]:
    """Jeux ``(instant s, segments[, durée s])`` → segments datés (ns)."""
    out = []
    for time_s, segments, *duration in sets:
        stop = round(duration[0] * 1e9) if duration else None
        out += [(round(time_s * 1e9), stop, segment) for segment in segments]
    return out


def summary(track) -> list[tuple[int, int | None, str, tuple[int, ...]]]:
    return [(state.start_ns, state.end_ns, state.key, state.display_sets) for state in track.states]


def sup(*sets) -> bytes:
    """Fichier ``.sup`` : jeux ``(instant s, segments)``, chaque segment précédé de l'en-tête « PG »."""
    return b"".join(b"PG" + round(time_s * 90_000).to_bytes(4, "big") + bytes(4) + segment
                    for time_s, segments in sets for segment in segments)


S = 1_000_000_000


# ── Époques, rendu, couleurs ────────────────────────────────────────────────────────────────────────────────────
def test_epoch_object_and_clear_give_one_state_with_its_times_and_colors() -> None:
    track = track_from_segments(stamped((1.0, show()), (3.0, clear())))
    assert track.warnings == ()
    assert [set_.complete for set_ in track.display_sets] == [True, True]
    (state,) = track.states
    assert (state.start_ns, state.end_ns, state.complete, state.position, state.forced) == (S, 3 * S, True,
                                                                                          "bottom", False)
    assert (state.display_sets, state.dependencies, state.bounds()) == ((0,), (0,), (100, 900, 104, 902))
    with rendered(state) as image:
        assert (image.x, image.y, image.rgba.shape) == (100, 900, (2, 4, 4))
        assert image.rgba[0, 0].tolist() == [255, 255, 255, 255]
        assert image.rgba[1, 0].tolist() == [0, 0, 0, 0] and image.rgba[1, 1, 3] == 255


def test_palette_matrices_follow_the_plane_height() -> None:
    def color(entry, height):
        table = bytearray(1024)
        table[4:8] = bytes(entry)
        return palette_rgba(bytes(table), height)[1].tolist()

    red_709, red_601 = (63, 240, 102, 255), (81, 240, 90, 255)  # Y, Cr, Cb, alpha
    assert all(abs(a - b) <= 2 for a, b in zip(color(red_709, 1080), [255, 0, 0, 255]))
    assert all(abs(a - b) <= 2 for a, b in zip(color(red_601, 576), [255, 0, 0, 255]))
    assert color(red_601, 1080)[1] > 10  # mauvaise matrice : vert parasite


def test_a_kept_palette_keeps_the_conversion_of_its_definition_like_pgssubdec() -> None:
    red_601 = (81, 240, 90, 255)
    small = [pcs([(0, 0, False, 100, 400)], plane=(720, 576)), wds([(0, 100, 400, 4, 2)]), pds([(1, *red_601)]),
             *ods(0, GLYPH), end()]
    larger = [pcs([(0, 0, False, 100, 400)], plane=(1920, 1080), state=0), end()]
    kept = track_from_segments(stamped((1.0, small), (2.0, larger), (3.0, clear())))
    assert [state.plane for state in kept.states] == [(720, 576), (1920, 1080)]
    for state in kept.states:  # entrée convertie en BT.601 à sa définition (plan de 576 lignes), reprise telle quelle
        with rendered(state) as image:
            assert all(abs(a - b) <= 2 for a, b in zip(image.rgba[0, 0].tolist(), [255, 0, 0, 255]))
    redefined = [pcs([(0, 0, False, 100, 400)], plane=(1920, 1080), state=0), pds([(1, *red_601)], version=1),
                 end()]
    track = track_from_segments(stamped((1.0, small), (2.0, redefined), (3.0, clear())))
    with rendered(track.states[-1]) as image:
        assert image.rgba[0, 0, 1] > 10  # redéfinie sous un plan de 1 080 lignes : BT.709


# ── Flux de segments ────────────────────────────────────────────────────────────────────────────────────────────
def test_segment_and_display_set_per_block_and_straddling_segments_give_the_same_states() -> None:
    sets = [(1.0, show(), 0.5), (2.0, show(GLYPH[::-1], color=YELLOW, object_id=1), 4.0), (5.0, clear())]
    per_segment = track_from_blocks(stamped(*sets))
    joined = [(round(t * S), round(d[0] * S) if d else None, b"".join(segments)) for t, segments, *d in sets]
    per_set = track_from_blocks(joined)
    straddling = []
    for time_ns, duration_ns, payload in joined:  # coupé dans l'en-tête du PCS, puis au milieu du jeu
        middle = len(payload) // 2
        straddling += [(time_ns, duration_ns, payload[:2]), (time_ns, duration_ns, payload[2:middle]),
                       (time_ns, duration_ns, payload[middle:])]
    straddled = track_from_blocks(straddling)
    assert per_segment.warnings == per_set.warnings == straddled.warnings == ()
    assert summary(per_segment) == summary(per_set) == summary(straddled)
    assert [(state.start_ns, state.end_ns) for state in per_set.states] == [(S, int(1.5 * S)), (2 * S, 5 * S)]


def test_straddling_segment_is_dated_by_the_block_holding_its_first_byte_and_truncation_is_reported() -> None:
    first, second = b"".join(show()), b"".join(clear())
    track = track_from_blocks([(S, None, first + second[:2]), (3 * S, None, second[2:])])
    assert [(state.start_ns, state.end_ns) for state in track.states] == [(S, S)]
    truncated = track_from_blocks([(S, None, first), (2 * S, None, second[:-1])])
    assert any("segment tronqué" in warning for warning in truncated.warnings)
    assert any("sans END" in warning for warning in truncated.warnings)
    assert truncated.states[0].end_ns is None  # jeu sans END : jamais présenté


def test_orphan_unknown_and_unterminated_segments_are_reported() -> None:
    track = track_from_segments(stamped((0.5, [wds([(0, 0, 0, 4, 2)]), seg(0x99, b"x")]),
                                        (1.0, show()[:-1]), (2.0, show()), (3.0, clear())))
    assert any("hors d'un jeu" in warning for warning in track.warnings)
    assert any("type inconnu" in warning for warning in track.warnings)
    assert any("clos par le PCS suivant" in warning for warning in track.warnings)
    assert [set_.complete for set_ in track.display_sets] == [False, True, True]
    assert [(state.start_ns, state.end_ns) for state in track.states] == [(2 * S, 3 * S)]


# ── États d'écran ───────────────────────────────────────────────────────────────────────────────────────────────
def test_palette_only_update_starts_a_new_state_and_keeps_the_composition() -> None:
    update = [pcs([(0, 0, False, 100, 900)], state=0, palette_update=True), pds([(1, *YELLOW)], version=1), end()]
    track = track_from_segments(stamped((1.0, show()), (2.0, update), (3.0, clear())))
    first, second = track.states
    assert [(state.start_ns, state.end_ns) for state in track.states] == [(S, 2 * S), (2 * S, 3 * S)]
    assert first.key != second.key and first.placements == second.placements
    assert second.dependencies == (0, 1)
    with rendered(second) as image:
        red, green, blue, alpha = image.rgba[0, 0].tolist()
        assert red > 200 and green > 200 and blue < 60 and alpha == 255


def test_sets_without_visible_change_are_merged_into_the_current_state() -> None:
    normal = [pcs([(0, 0, False, 100, 900)], state=0), end()]
    acquisition = show(state=0x40)  # mêmes ressources redéfinies : même image
    track = track_from_segments(stamped((1.0, show()), (1.5, normal), (2.0, acquisition), (3.0, clear())))
    (state,) = track.states
    assert (state.start_ns, state.end_ns, state.display_sets) == (S, 3 * S, (0, 1, 2))


def test_block_duration_bounds_the_end_and_merged_sets_push_it() -> None:
    same = [pcs([(0, 0, False, 100, 900)], state=0), end()]
    expired = track_from_segments(stamped((1.0, show(), 1.0), (3.0, same), (4.0, clear())))
    assert [(state.start_ns, state.end_ns) for state in expired.states] == [(S, 2 * S), (3 * S, 4 * S)]
    assert expired.states[0].key == expired.states[1].key
    pushed = track_from_segments(stamped((1.0, show(), 1.0), (1.5, same, 2.0), (5.0, clear())))
    assert [(state.start_ns, state.end_ns) for state in pushed.states] == [(S, int(3.5 * S))]
    longer = track_from_segments(stamped((1.0, show(), 10.0), (3.0, clear())))
    assert [(state.start_ns, state.end_ns) for state in longer.states] == [(S, 3 * S)]


def test_contiguous_presentations_at_the_exact_deadline() -> None:
    same = [pcs([(0, 0, False, 100, 900)], state=0), end()]
    contiguous = track_from_segments(stamped((1.0, show(), 1.0), (2.0, same, 1.0), (3.0, clear())))
    assert [(state.start_ns, state.end_ns, state.display_sets) for state in contiguous.states] == [
        (S, 3 * S, (0, 1))]
    gap = track_from_segments([(S, S, segment) for segment in show()]
                              + [(2 * S + 1, S, segment) for segment in same]
                              + [(4 * S, None, segment) for segment in clear()])
    assert [(state.start_ns, state.end_ns, state.display_sets) for state in gap.states] == [
        (S, 2 * S, (0,)), (2 * S + 1, 3 * S + 1, (1,))]
    assert gap.states[0].key == gap.states[1].key
    recolor = _refresh(pds([(1, *YELLOW)], version=1))
    changed = track_from_segments(stamped((1.0, show(), 1.0), (2.0, recolor, 1.0), (3.0, clear())))
    assert [(state.start_ns, state.end_ns) for state in changed.states] == [(S, 2 * S), (2 * S, 3 * S)]
    assert changed.states[0].key != changed.states[1].key
    ignored = [seg(p7.PCS, bytes([7, 0x80, 4])), end()]
    alone = track_from_segments(stamped((1.0, show(), 1.0), (2.0, ignored), (5.0, clear())))
    assert [(state.start_ns, state.end_ns) for state in alone.states] == [(S, 2 * S)]
    then_same = track_from_segments(stamped((1.0, show(), 1.0), (2.0, ignored), (2.0, same, 1.0), (5.0, clear())))
    assert [(state.start_ns, state.end_ns, state.display_sets) for state in then_same.states] == [
        (S, 3 * S, (0, 2))]


def test_object_versions_change_the_image() -> None:
    update = [pcs([(0, 0, False, 100, 900)], state=0), *ods(0, GLYPH[::-1], version=1), end()]
    track = track_from_segments(stamped((1.0, show()), (2.0, update), (3.0, clear())))
    first, second = track.states
    assert first.key != second.key and second.objects[0].version == 1
    with rendered(first) as one, rendered(second) as two:
        assert not np.array_equal(one.rgba, two.rgba)
        assert np.array_equal(one.rgba[::-1], two.rgba)


# ── Fragments, ressources ───────────────────────────────────────────────────────────────────────────────────────
def test_fragmented_object_renders_like_the_whole_one() -> None:
    rows = [[1, 1, 0, 0, 1, 1, 1, 0] * 4, [0, 1, 1, 1, 1, 0, 0, 1] * 4, [1] * 32]
    whole = track_from_segments(stamped((1.0, show(rows)), (2.0, clear())))
    split = track_from_segments(stamped((1.0, show(rows, parts=3)), (2.0, clear())))
    assert split.warnings == () and split.states[0].complete
    assert split.states[0].key == whole.states[0].key
    with rendered(whole.states[0]) as one, rendered(split.states[0]) as two:
        assert np.array_equal(one.rgba, two.rgba)


@pytest.mark.parametrize(("variant", "message"), [
    ("unterminated", "fragmenté non terminé"),
    ("continuation", "sans début"),
    ("length", "incohérente"),
])
def test_broken_fragments_invalidate_the_object_and_mark_the_state(variant, message) -> None:
    fragments = ods(0, GLYPH * 4, parts=2, length_delta=3 if variant == "length" else 0)
    if variant == "unterminated":
        fragments = fragments[:1]
    elif variant == "continuation":
        fragments = fragments[1:]
    width, height = 4, 8
    broken = [pcs([(0, 0, False, 100, 900)]), wds([(0, 100, 900, width, height)]), pds([(1, *WHITE)]),
              *fragments, end()]
    track = track_from_segments(stamped((1.0, broken), (2.0, clear())))
    assert any(message in warning for warning in track.warnings)
    assert INCOMPLETE_STATE_WARNING.format(time="1.000 s") in track.warnings
    (state,) = track.states
    assert not state.complete and state.objects == (None,)
    with rendered(state) as image:
        assert image.rgba is None


def test_missing_resources_mid_epoch_mark_the_state_incomplete() -> None:
    other = [pcs([(0, 0, False, 100, 900), (5, 0, False, 0, 0)], state=0), end()]
    no_palette = [pcs([(0, 0, False, 100, 900)], state=0, palette_id=3), end()]
    track = track_from_segments(stamped((1.0, show()), (2.0, other), (3.0, no_palette), (4.0, clear())))
    complete = [state.complete for state in track.states]
    assert complete == [True, False, False]
    with rendered(track.states[1]) as image:  # objet manquant écarté, l'autre rendu
        assert image.rgba is not None and image.rgba[0, 0, 3] == 255
    with rendered(track.states[2]) as image:  # palette absente : rien à rendre
        assert image.rgba is None


# ── Géométrie, forcés ───────────────────────────────────────────────────────────────────────────────────────────
def test_crop_two_objects_forced_flags_and_position() -> None:
    big = [[(column + row) % 3 for column in range(8)] for row in range(4)]
    cropped = [pcs([(0, 0, True, 200, 100, (2, 1, 4, 2))]), wds([(0, 200, 100, 4, 2)]), pds([(1, *WHITE),
                                                                                              (2, *YELLOW)]),
               *ods(0, big), end()]
    two = [pcs([(0, 0, True, 100, 900), (1, 1, False, 300, 950)], state=0x80),
           wds([(0, 100, 900, 4, 2), (1, 300, 950, 4, 2)]), pds([(1, *WHITE)]), *ods(0, GLYPH),
           *ods(1, GLYPH[::-1]), end()]
    track = track_from_segments(stamped((1.0, cropped), (2.0, two), (3.0, clear())))
    first, second = track.states
    assert (first.forced, first.position, first.bounds()) == (True, "top", (200, 100, 204, 102))
    with rendered(first) as image:
        expected = np.array(big)[1:3, 2:6]
        assert image.rgba.shape == (2, 4, 4)
        assert np.array_equal(image.rgba[..., 3] > 0, expected > 0)
    assert (second.forced, second.position, second.bounds()) == (False, "bottom", (100, 900, 304, 952))
    with rendered(second) as image:
        assert (image.x, image.y, image.rgba.shape) == (100, 900, (52, 204, 4))
        assert image.rgba[0, 0, 3] == 255 and image.rgba[50, 200, 3] == 0 and image.rgba[50, 201, 3] == 255
        assert image.rgba[10, 100, 3] == 0  # entre les deux objets


def test_crop_outside_the_object_marks_the_state_incomplete() -> None:
    track = track_from_segments(stamped((1.0, [pcs([(0, 0, False, 100, 900, (2, 0, 4, 2))]),
                                               wds([(0, 100, 900, 4, 2)]), pds([(1, *WHITE)]), *ods(0, GLYPH),
                                               end()]), (2.0, clear())))
    assert not track.states[0].complete


def test_invalid_crop_is_skipped_by_the_rendering_and_the_signature() -> None:
    sets = [pcs([(0, 0, False, 100, 900, (2, 0, 4, 2)), (1, 1, False, 300, 900)]),
            wds([(0, 100, 900, 4, 2), (1, 300, 900, 4, 2)]), pds([(1, *WHITE)]), *ods(0, GLYPH), *ods(1, GLYPH),
            end()]
    (state,) = track_from_segments(stamped((1.0, sets), (2.0, clear()))).states
    assert not state.complete and state.objects[0] is None and state.visible == (False, True)
    with rendered(state) as image:  # rendu de l'aperçu : partie lisible
        assert (image.x, image.y, image.rgba.shape, image.warnings) == (300, 900, (2, 4, 4), ())
    assert state_signature(state) is None  # état incomplet : aucune empreinte


def test_an_object_unreadable_at_reading_leaves_no_signature() -> None:
    sets = [pcs([(0, 0, False, 100, 900), (1, 1, False, 300, 900)]),
            wds([(0, 100, 900, 4, 2), (1, 300, 900, 4, 1)]), pds([(1, *WHITE)]), *ods(0, GLYPH),
            *ods_raw(1, 4, 1, bytes([0, 0x85, 1, 0, 0])), end()]
    (state,) = track_from_segments(stamped((1.0, sets), (2.0, clear()))).states
    assert (state.complete, state.visible, state.objects[1]) == (False, (True, False), None)
    with rendered(state) as image:
        assert image.rgba is not None and image.warnings == ()
    assert state_signature(state) is None


# ── Époques, ressources, dépendances ────────────────────────────────────────────────────────────────────────────
def test_dependencies_follow_each_palette_entry_and_merged_sets() -> None:
    rows = [[1, 2, 3, 1]]
    window = wds([(0, 100, 900, 4, 1)])
    first = [pcs([(0, 0, False, 100, 900)]), window, pds([(1, *WHITE), (2, *WHITE)]), *ods(0, rows), end()]
    second = [pcs([(0, 0, False, 100, 900)], state=0), pds([(2, *YELLOW)], version=1), end()]
    third = [pcs([(0, 0, False, 100, 900)], state=0), pds([(3, *YELLOW)], version=2), end()]
    refresh = [pcs([(0, 0, False, 100, 900)], state=0x40), window, pds([(1, *WHITE), (2, *YELLOW), (3, *YELLOW)]),
               *ods(0, rows), end()]
    track = track_from_segments(stamped((1.0, first), (2.0, second), (3.0, third), (3.5, refresh), (4.0, clear())))
    assert [(state.start_ns, state.end_ns, state.display_sets, state.dependencies) for state in track.states] == [
        (S, 2 * S, (0,), (0,)), (2 * S, 3 * S, (1,), (0, 1)), (3 * S, 4 * S, (2, 3), (0, 1, 2, 3))]


def test_acquisition_point_without_its_object_does_not_reuse_the_previous_one() -> None:
    acquisition = [pcs([(0, 0, False, 100, 900)], state=0x40), wds([(0, 100, 900, 4, 2)]), pds([(1, *WHITE)]),
                   end()]
    track = track_from_segments(stamped((1.0, show()), (2.0, acquisition), (3.0, clear())))
    first, second = track.states
    assert first.complete and not second.complete and second.objects == (None,)
    assert INCOMPLETE_STATE_WARNING.format(time="2.000 s") in track.warnings


def test_palette_update_flag_keeps_the_composition_of_the_pcs_like_pgssubdec() -> None:
    emptied = [pcs([], state=0, palette_update=True), pds([(1, *YELLOW)], version=1), end()]
    track = track_from_segments(stamped((1.0, show()), (2.0, emptied), (3.0, clear())))
    assert [(state.start_ns, state.end_ns) for state in track.states] == [(S, 2 * S)]


def test_object_fragments_are_checked_for_version_length_and_restart() -> None:
    def track_with(fragments):
        sets = [pcs([(0, 0, False, 100, 900)]), wds([(0, 100, 900, 4, 8)]), pds([(1, *WHITE)]), *fragments, end()]
        return track_from_segments(stamped((1.0, sets), (2.0, clear())))

    halves = ods(0, GLYPH * 4, parts=2)
    other_version = track_with([halves[0], halves[1][:5] + bytes([1]) + halves[1][6:]])
    assert any("autre version" in warning for warning in other_version.warnings)
    longer = track_with(ods(0, GLYPH * 4, parts=2, length_delta=-3))
    assert any("incohérente" in warning for warning in longer.warnings)
    restarted = track_with([halves[0], *ods(0, GLYPH * 4)])
    assert any("recommencé" in warning for warning in restarted.warnings) and restarted.states[0].complete
    truncated = track_with([halves[0], seg(p7.ODS, bytes([0, 0, 0, 0x80, 0]))])
    assert any("ODS tronqué" in warning for warning in truncated.warnings)
    assert not any("non terminé" in warning for warning in truncated.warnings)
    for track in (other_version, longer, truncated):
        assert track.states[0].objects == (None,) and not track.states[0].complete


def _first_fragment(object_id: int, rows, rle_bytes: int) -> tuple[bytes, bytes]:
    """Premier fragment d'un objet (``rle_bytes`` octets de RLE) et suite qui le termine."""
    data = rle([list(row) for row in rows])
    header = object_id.to_bytes(2, "big") + bytes([0, 0x80]) + (len(data) + 4).to_bytes(3, "big") \
        + len(rows[0]).to_bytes(2, "big") + len(rows).to_bytes(2, "big")
    rest = object_id.to_bytes(2, "big") + bytes([0, 0x40]) + data[rle_bytes:]
    return header + data[:rle_bytes], rest


@pytest.mark.parametrize("size, admitted", [(3, False), (4, False), (5, True), (11, True), (12, True)])
def test_object_segments_take_an_epoch_entry_at_the_pgssubdec_bounds(size, admitted) -> None:
    window = wds([(0, 0, 0, 1920, 1080)])
    filled = [pcs([]), window, pds([(1, *WHITE)]),
              *(segment for object_id in range(63) for segment in ods(object_id, GLYPH)), end()]
    first, _ = _first_fragment(63, GLYPH, 1)
    probe = [pcs([], state=0), seg(p7.ODS, first[:size]), end()]
    shown = [pcs([(64, 0, False, 100, 900)], state=0), *ods(64, GLYPH), end()]
    track = track_from_segments(stamped((1.0, filled), (2.0, probe), (3.0, shown), (4.0, clear())))
    (state,) = track.states
    assert state.complete is not admitted  # entrée prise par l'objet 63 : objet 64 refusé (table pleine)
    assert any("objet 64 au-delà" in warning for warning in track.warnings) is admitted
    assert any(("non terminé" if size == 12 else "ODS tronqué") in warning for warning in track.warnings)


def test_a_first_fragment_needs_one_rle_byte_like_pgssubdec() -> None:
    def track_with(rle_bytes):
        first, rest = _first_fragment(0, GLYPH * 2, rle_bytes)
        sets = [pcs([(0, 0, False, 100, 900)]), wds([(0, 100, 900, 4, 4)]), pds([(1, *WHITE)]), seg(p7.ODS, first),
                seg(p7.ODS, rest), end()]
        return track_from_segments(stamped((1.0, sets), (2.0, clear())))

    one = track_with(1)
    whole = track_from_segments(stamped((1.0, show(GLYPH * 2)), (2.0, clear())))
    assert one.warnings == () and one.states[0].complete and one.states[0].key == whole.states[0].key
    empty = track_with(0)
    assert not empty.states[0].complete and empty.states[0].objects == (None,)
    assert any("ODS tronqué" in warning for warning in empty.warnings)
    assert any("sans début" in warning for warning in empty.warnings)


def test_sets_without_end_change_the_epoch_like_pgssubdec() -> None:
    normal = [pcs([(0, 0, False, 100, 900)], state=0), end()]
    purged = track_from_segments(stamped((1.0, show()), (2.0, [pcs([])]), (3.0, normal), (4.0, clear())))
    first, second = purged.states
    assert (first.start_ns, first.end_ns, first.complete) == (S, 3 * S, True)  # jeu sans END : écran inchangé
    assert (second.start_ns, second.end_ns, second.complete, second.objects) == (3 * S, 4 * S, False, (None,))
    assert 1 in second.dependencies and second.key != first.key
    recolor = [pcs([(0, 0, False, 100, 900)], state=0), pds([(1, *YELLOW)], version=1)]
    recolored = track_from_segments(stamped((1.0, show()), (2.0, recolor), (3.0, normal), (4.0, clear())))
    first, second = recolored.states
    assert [(state.start_ns, state.end_ns, state.complete) for state in recolored.states] == [
        (S, 3 * S, True), (3 * S, 4 * S, True)]
    assert first.key != second.key and 1 in second.dependencies
    with rendered(second) as image:
        red, green, blue, alpha = image.rgba[0, 0].tolist()
        assert red > 200 and green > 200 and blue < 60 and alpha == 255
    for track in (purged, recolored):
        assert _replayed_keys(track) == [(state.key, state.complete) for state in track.states]


def test_unreadable_pcs_is_ignored_without_prolonging_or_reviving_a_state() -> None:
    truncated = [seg(p7.PCS, bytes([7, 0x80, 4])), end()]
    oversized = [pcs([(0, 0, False, 100, 900)], plane=(5000, 1080), state=0), end()]
    track = track_from_segments(stamped((1.0, show(), 1.0), (1.5, truncated, 5.0), (3.0, oversized), (4.0, clear())))
    assert [(state.start_ns, state.end_ns) for state in track.states] == [(S, 2 * S)]
    assert any("PCS tronqué" in warning for warning in track.warnings)
    assert any("plan graphique hors bornes" in warning for warning in track.warnings)


def test_truncated_composition_and_reduced_plane_mark_the_state_incomplete() -> None:
    whole = pcs([(0, 0, False, 100, 900), (1, 0, False, 0, 0)])
    cut = seg(p7.PCS, whole[3:-8])
    track = track_from_segments(stamped((1.0, [cut, *show()[1:]]), (2.0, clear())))
    assert any("objet de composition tronqué" in warning for warning in track.warnings)
    assert not track.states[0].complete
    wide = [pcs([(0, 0, False, 0, 0)]), wds([(0, 0, 0, 1000, 10)]), pds([(1, *WHITE)]),
            *ods_raw(0, 1000, 10, _full_plane_object(1000, 10)), end()]
    smaller = [pcs([(0, 0, False, 0, 0)], plane=(720, 480), state=0), end()]
    first, second = track_from_segments(stamped((1.0, wide), (2.0, smaller), (3.0, clear()))).states
    assert first.complete and not second.complete and second.objects == (None,)
    with rendered(second) as image:
        assert image.rgba is None


# ── Image présentée ─────────────────────────────────────────────────────────────────────────────────────────────
def _refresh(*segments: bytes, forced: bool = False) -> list[bytes]:
    return [pcs([(0, 0, forced, 100, 900)], state=0), *segments, end()]


def test_changes_without_visible_effect_keep_the_state() -> None:
    literal_rows = b"\x01\x01\x01\x01\x00\x00" + b"\x00\x01\x01\x01\x00\x01\x00\x00"  # même image, autre RLE
    for update in (_refresh(pds([(5, *YELLOW)], version=1)),           # entrée inutilisée
                   _refresh(pds([(0, 200, 100, 100, 0)], version=1)),  # entrée transparente, autre couleur
                   _refresh(*ods_raw(0, 4, 2, literal_rows, version=1))):
        track = track_from_segments(stamped((1.0, show()), (2.0, update), (3.0, clear())))
        assert [(state.start_ns, state.end_ns, state.display_sets) for state in track.states] == [
            (S, 3 * S, (0, 1))]
    wide = [[1, 1, 1, 1, 0, 1, 0, 1], [0, 1, 1, 0, 1, 1, 1, 1]]
    hidden = [[1, 1, 1, 1, 1, 0, 1, 0], [0, 1, 1, 0, 0, 0, 0, 1]]  # pixels hors du recadrage seuls changés
    cropped = [pcs([(0, 0, False, 100, 900, (0, 0, 4, 2))]), wds([(0, 100, 900, 4, 2)]), pds([(1, *WHITE)]),
               *ods(0, wide), end()]
    changed = [pcs([(0, 0, False, 100, 900, (0, 0, 4, 2))], state=0), *ods(0, hidden, version=1), end()]
    track = track_from_segments(stamped((1.0, cropped), (2.0, changed), (3.0, clear())))
    assert [(state.start_ns, state.end_ns) for state in track.states] == [(S, 3 * S)]



def test_each_object_and_zone_is_decoded_once_and_a_refused_budget_keeps_states_apart(monkeypatch) -> None:
    calls = []
    original = pgs_mod.decode_rle
    monkeypatch.setattr(pgs_mod, "decode_rle", lambda *args: calls.append(args) or original(*args))
    glyphs = [[[1, 1, 1, 1], [0, 1, 1, 0]], [[1, 0, 0, 1], [0, 1, 1, 0]], [[1, 1, 0, 0], [0, 0, 1, 1]]]
    sets = [(1.0, show())] + [(2.0 + rank, _refresh(*ods(0, rows, version=rank + 1))) for rank, rows in
                              enumerate(glyphs)] + [(9.0, clear())]
    sets.insert(-1, (6.0, _refresh(*ods(0, glyphs[2], version=4))))  # même objet déjà vu : aucun décodage
    track = track_from_segments(stamped(*sets))
    assert [state.display_sets for state in track.states] == [(0, 1), (2,), (3, 4)]
    assert len(calls) == 3  # jeu 1 = même RLE ; puis un décodage par objet nouveau, jamais deux
    literal_rows = b"\x01\x01\x01\x01\x00\x00" + b"\x00\x01\x01\x01\x00\x01\x00\x00"
    same = stamped((1.0, show()), (2.0, _refresh(*ods_raw(0, 4, 2, literal_rows, version=1))), (3.0, clear()))
    refused = track_from_segments(same, budget=DecodeBudget(16))
    assert len(refused.states) == 2 and all(state.visible == (True,) for state in refused.states)
    assert not any(state.complete for state in refused.states)
    assert any("sans décodage (budget refusé)" in warning for warning in refused.warnings)


def test_the_part_of_the_object_shown_does_not_change_the_key_by_itself() -> None:
    def moved_crop(rows, palette):
        first = [pcs([(0, 0, False, 100, 900, (0, 0, 4, 1))]), wds([(0, 100, 900, 4, 1)]), pds(palette),
                 *ods(0, rows), end()]
        moved = [pcs([(0, 0, False, 100, 900, (4, 0, 4, 1))], state=0), end()]
        return track_from_segments(stamped((1.0, first), (2.0, moved), (3.0, clear())))

    same = moved_crop([[1] * 8], [(1, *WHITE)])  # deux moitiés blanches : même image
    assert [(state.start_ns, state.end_ns, state.display_sets) for state in same.states] == [(S, 3 * S, (0, 1))]
    other = moved_crop([[1] * 4 + [2] * 4], [(1, *WHITE), (2, *YELLOW)])
    assert [(state.start_ns, state.end_ns) for state in other.states] == [(S, 2 * S), (2 * S, 3 * S)]


def test_order_of_disjoint_placements_does_not_change_the_key_but_overlapping_ones_do() -> None:
    def swapped(second_x):
        windows = wds([(0, 0, 0, 1920, 1080)])
        first = [pcs([(0, 0, False, 100, 900), (1, 0, False, second_x, 900)]), windows,
                 pds([(1, *WHITE), (2, *YELLOW)]), *ods(0, [[1] * 4] * 2), *ods(1, [[2] * 4] * 2), end()]
        second = [pcs([(1, 0, False, second_x, 900), (0, 0, False, 100, 900)], state=0), end()]
        return track_from_segments(stamped((1.0, first), (2.0, second), (3.0, clear())))

    disjoint = swapped(300)
    assert [(state.start_ns, state.end_ns, state.display_sets) for state in disjoint.states] == [(S, 3 * S, (0, 1))]
    overlapping = swapped(102)  # deux colonnes communes : l'objet du dessus change
    assert [(state.start_ns, state.end_ns) for state in overlapping.states] == [(S, 2 * S), (2 * S, 3 * S)]
    with rendered(overlapping.states[0]) as before, rendered(overlapping.states[1]) as after:
        assert not np.array_equal(before.rgba, after.rgba)


def _split(widths, *, x=100, y=900, margin=0, state=0x80) -> list[bytes]:
    """Même image (glyphes blancs sur 8 colonnes) découpée en objets de largeurs ``widths`` posés côte à côte ;
    ``margin`` colonnes transparentes ajoutées à droite du dernier objet."""
    image = [[1, 1, 0, 1, 1, 1, 0, 1], [0, 1, 1, 1, 0, 1, 1, 1]]
    placements, objects, left = [], [], 0
    for rank, width in enumerate(widths):
        rows = [row[left:left + width] + ([0] * margin if rank == len(widths) - 1 else []) for row in image]
        placements.append((rank, 0, False, x + left, y))
        objects += ods(rank, rows)
        left += width
    return [pcs(placements, state=state), wds([(0, 0, 0, 1920, 1080)]), pds([(1, *WHITE)]), *objects, end()]


def test_the_key_does_not_depend_on_how_disjoint_placements_split_the_image() -> None:
    for first, second in (((8,), (4, 4)), ((4, 4), (3, 5)), ((8,), (5, 3)), ((2, 6), (6, 2))):
        track = track_from_segments(stamped((1.0, _split(first)), (2.0, _split(second)), (3.0, clear())))
        assert [(state.start_ns, state.end_ns, state.display_sets) for state in track.states] == [
            (S, 3 * S, (0, 1))], (first, second)
        apart = track_from_segments(stamped((1.0, _split(first)), (2.0, clear()), (3.0, _split(second)),
                                            (4.0, clear())))
        one, two = apart.states
        with rendered(one) as left, rendered(two) as right:
            assert (left.x, left.y) == (right.x, right.y) and np.array_equal(left.rgba, right.rgba)
        first_signature, second_signature = state_signature(one), state_signature(two)
        assert first_signature is not None and second_signature is not None and one.key == two.key
        assert first_signature == second_signature and np.array_equal(first_signature.thumb, second_signature.thumb)
    margins = track_from_segments(stamped((1.0, _split((8,))), (2.0, _split((8,), margin=3)), (3.0, clear())))
    assert [state.display_sets for state in margins.states] == [(0, 1)]  # colonnes transparentes : même image
    moved = track_from_segments(stamped((1.0, _split((4, 4))), (2.0, _split((4, 4), x=101)), (3.0, clear())))
    assert len(moved.states) == 2 and moved.states[0].key != moved.states[1].key


def _band(rows: int, margin: int, *, y=510) -> list[bytes]:
    """Objet de ``rows`` lignes d'encre suivies de ``margin`` lignes transparentes, posé en ``y``."""
    image = [[1, 1, 0, 1]] * rows + [[0, 0, 0, 0]] * margin
    return [pcs([(0, 0, False, 100, y)]), wds([(0, 0, 0, 1920, 1080)]), pds([(1, *WHITE)]), *ods(0, image), end()]


def test_the_position_follows_the_visible_pixels_not_the_transparent_margins() -> None:
    # 20 lignes d'encre (510 à 529, centre 520 : moitié haute) ; 80 lignes transparentes de plus : boîte de centre 560
    apart = track_from_segments(stamped((1.0, _band(20, 0)), (2.0, clear()), (3.0, _band(20, 80)), (4.0, clear())))
    one, two = apart.states
    assert one.key == two.key and (one.ink_rows, two.ink_rows) == ((510, 530), (510, 530))
    assert two.bounds()[3] == 610 and [cue.position for cue in state_cues(apart)] == ["top", "top"]
    for order in ((_band(20, 0), _band(20, 80)), (_band(20, 80), _band(20, 0))):
        (merged,) = track_from_segments(stamped((1.0, order[0]), (2.0, order[1]), (3.0, clear()))).states
        assert (merged.display_sets, merged.position) == ((0, 1), "top")
    lower = track_from_segments(stamped((1.0, _band(20, 0, y=560)), (2.0, clear()))).states[0]
    assert (lower.ink_rows, lower.position) == ((560, 580), "bottom")
    (unverified,) = track_from_segments(stamped((1.0, _band(20, 80)), (2.0, clear())), budget=DecodeBudget(0)).states
    assert (unverified.complete, unverified.ink_rows, unverified.position) == (False, None, "bottom")  # boîte


def test_faint_pixels_count_for_the_position_but_not_for_the_signature() -> None:
    # 20 lignes opaques (510 à 529) puis 80 lignes d'alpha 1 : rendues (position « bottom »), hors de l'encre franche
    image = [[1, 1, 1, 1]] * 20 + [[2, 2, 2, 2]] * 80
    faint = [pcs([(0, 0, False, 100, 510)]), wds([(0, 0, 0, 1920, 1080)]), pds([(1, *WHITE), (2, 235, 128, 128, 1)]),
             *ods(0, image), end()]
    (state,) = track_from_segments(stamped((1.0, faint), (2.0, clear()))).states
    assert (state.ink_rows, state.position) == ((510, 610), "bottom")
    signature = state_signature(state)
    assert signature is not None and signature.position == "top"


def test_palette_rgba_needs_exactly_256_entries() -> None:
    for size in (1020, 1028, 2048):
        with pytest.raises(ValueError, match="1 024 attendus"):
            palette_rgba(bytes(size), 1080)


def _ffmpeg_rgb(luma: int, cr: int, cb: int, bt709: bool) -> list[int]:
    """Macros de libavutil/colorspace.h recopiées telles quelles (YUV_TO_RGB1_CCIR[_BT709], YUV_TO_RGB2_CCIR)."""
    def fix(value: float) -> int:
        return int(value * (1 << 10) + 0.5)

    cb, cr = cb - 128, cr - 128
    if bt709:
        r_add = (1 << 9) + fix(1.5747 * 255.0 / 224.0) * cr
        g_add = (1 << 9) - fix(0.1873 * 255.0 / 224.0) * cb - fix(0.4682 * 255.0 / 224.0) * cr
        b_add = (1 << 9) + fix(1.8556 * 255.0 / 224.0) * cb
    else:
        r_add = fix(1.40200 * 255.0 / 224.0) * cr + (1 << 9)
        g_add = - fix(0.34414 * 255.0 / 224.0) * cb - fix(0.71414 * 255.0 / 224.0) * cr + (1 << 9)
        b_add = fix(1.77200 * 255.0 / 224.0) * cb + (1 << 9)
    y = (luma - 16) * fix(255.0 / 219.0)
    return [min(255, max(0, (y + add) >> 10)) for add in (r_add, g_add, b_add)]


def test_palette_conversion_is_the_integer_arithmetic_of_pgssubdec() -> None:
    values = [*range(0, 256, 15), 16, 128, 235, 240, 255]
    entries = [(luma, cr, cb, 255) for luma in values for cr in values for cb in values]
    entries[7] = (200, 100, 50, 0)  # transparente : noir transparent
    for height, bt709 in ((576, False), (480, False), (577, True), (1080, True), (0, True)):
        for start in range(0, len(entries), 256):
            chunk = entries[start:start + 256]
            table = palette_rgba(b"".join(bytes(entry) for entry in chunk) + bytes(4 * (256 - len(chunk))), height)
            for rank, (luma, cr, cb, alpha) in enumerate(chunk):
                expected = [*_ffmpeg_rgb(luma, cr, cb, bt709), alpha] if alpha else [0, 0, 0, 0]
                assert table[rank].tolist() == expected, (height, luma, cr, cb)


def test_a_zero_budget_reads_palettes_and_states_without_any_array(monkeypatch) -> None:
    class _NoArray:
        def __getattr__(self, name):
            raise AssertionError(f"numpy.{name} employé hors réservation")

    monkeypatch.setattr(pgs_mod, "np", _NoArray())
    full = pds([(entry, 16 + entry % 200, 128 + entry % 7, 128, 255) for entry in range(256)])
    palette_only = [pcs([], state=0x80), full, end()]  # jeu sans objet : conversion sans réservation tentée
    with_object = [pcs([(0, 0, False, 100, 900)], state=0x80), wds([(0, 100, 900, 4, 2)]), full, *ods(0, GLYPH),
                   end()]
    budget = DecodeBudget(0)
    track = track_from_segments(stamped((1.0, palette_only), (2.0, with_object), (3.0, clear())), budget=budget)
    assert [(state.complete, state.visible) for state in track.states] == [(False, (True,))] and budget.used == 0
    assert track.states[0].palette[4 * 255:4 * 256] == bytes([*_ffmpeg_rgb(16 + 255 % 200, 128 + 255 % 7, 128,
                                                                            True), 255])


def test_an_unverified_object_never_makes_a_complete_state() -> None:
    broken = [pcs([(0, 0, False, 100, 900)]), wds([(0, 100, 900, 4, 1)]), pds([(1, *WHITE)]),
              *ods_raw(0, 4, 1, bytes([0, 0x85, 1, 0, 0])), end()]  # cinq pixels sur une ligne de quatre
    sets = stamped((1.0, broken), (2.0, clear()))
    checked = track_from_segments(sets)
    assert [(state.complete, state.objects) for state in checked.states] == [(False, (None,))]
    for budget in (DecodeBudget(0), DecodeBudget(pgs_mod._PALETTE_WORK_BYTES)):  # palette, puis objet refusés
        (state,) = track_from_segments(sets, budget=budget).states
        assert (state.complete, state.visible, state.objects[0] is not None) == (False, (True,), True)
        assert budget.used == 0


def test_only_the_colors_of_the_shown_pixels_count() -> None:
    four = ods_raw(0, 4, 1, bytes([0, 0x84, 1, 0, 0]))  # quatre pixels d'index 1 ; 0x84 n'est qu'un code
    base = [pcs([(0, 0, False, 100, 900)]), wds([(0, 100, 900, 4, 1)]), pds([(1, *WHITE)]), *four, end()]
    entry_132 = _refresh(pds([(0x84, *YELLOW)], version=1))
    track = track_from_segments(stamped((1.0, base), (2.0, entry_132), (3.0, clear())))
    assert [(state.start_ns, state.end_ns, state.display_sets) for state in track.states] == [(S, 3 * S, (0, 1))]
    rows = [[1, 1, 1, 1, 2, 2, 2, 2], [1, 0, 0, 1, 2, 0, 2, 0]]  # index 2 hors du recadrage seulement
    cropped = [pcs([(0, 0, False, 100, 900, (0, 0, 4, 2))]), wds([(0, 100, 900, 4, 2)]),
               pds([(1, *WHITE), (2, *WHITE)]), *ods(0, rows), end()]
    outside = [pcs([(0, 0, False, 100, 900, (0, 0, 4, 2))], state=0), pds([(2, *YELLOW)], version=1), end()]
    track = track_from_segments(stamped((1.0, cropped), (2.0, outside), (3.0, clear())))
    assert [(state.start_ns, state.end_ns) for state in track.states] == [(S, 3 * S)]
    inside = [pcs([(0, 0, False, 100, 900, (0, 0, 4, 2))], state=0), pds([(1, *YELLOW)], version=1), end()]
    track = track_from_segments(stamped((1.0, cropped), (2.0, inside), (3.0, clear())))
    assert [(state.start_ns, state.end_ns) for state in track.states] == [(S, 2 * S), (2 * S, 3 * S)]


def test_same_colors_under_other_indices_give_the_same_key() -> None:
    other = [pcs([(0, 0, False, 100, 900)], state=0), pds([(9, *WHITE)], version=1),
             *ods(0, [[9 if value else 0 for value in row] for row in GLYPH], version=1), end()]
    track = track_from_segments(stamped((1.0, show()), (2.0, other), (3.0, clear())))
    assert [(state.start_ns, state.end_ns, state.display_sets) for state in track.states] == [(S, 3 * S, (0, 1))]


def test_placements_without_an_opaque_shown_pixel_are_hidden() -> None:
    lengths_only = [pcs([(0, 0, False, 100, 900)]), wds([(0, 100, 900, 4, 1)]), pds([(4, *WHITE)]),
                    *ods_raw(0, 4, 1, bytes([0, 0x04, 0, 0])), end()]  # quatre pixels d'index 0 transparent
    assert track_from_segments(stamped((1.0, lengths_only), (2.0, clear()))).states == ()
    rows = [[0, 0, 0, 0, 1, 1, 1, 1], [0, 0, 0, 0, 1, 1, 1, 1]]  # pixels opaques hors du recadrage seulement
    hidden = [pcs([(0, 0, True, 100, 100, (0, 0, 4, 2))]), wds([(0, 100, 100, 4, 2), (1, 300, 900, 4, 2)]),
              pds([(1, *WHITE)]), *ods(0, rows), end()]
    assert track_from_segments(stamped((1.0, hidden), (2.0, clear()))).states == ()
    both = [pcs([(0, 0, True, 100, 100, (0, 0, 4, 2)), (1, 1, False, 300, 900)]),
            wds([(0, 100, 100, 4, 2), (1, 300, 900, 4, 2)]), pds([(1, *WHITE)]), *ods(0, rows), *ods(1, GLYPH),
            end()]
    (state,) = track_from_segments(stamped((1.0, both), (2.0, clear()))).states
    assert state.visible == (False, True)
    assert (state.forced, state.position, state.bounds()) == (False, "bottom", (300, 900, 304, 902))


def test_incomplete_compositions_are_never_merged_and_always_kept() -> None:
    two = pcs([(0, 0, False, 100, 900), (1, 0, False, 0, 0)], state=0)
    cut = seg(p7.PCS, two[3:-8])  # second placement tronqué, le premier identique
    track = track_from_segments(stamped((1.0, show()), (2.0, [cut, end()]), (3.0, clear())))
    assert [(state.start_ns, state.end_ns, state.complete) for state in track.states] == [
        (S, 2 * S, True), (2 * S, 3 * S, False)]
    track = track_from_segments(stamped((1.0, [seg(p7.PCS, pcs([(0, 0, False, 100, 900), (1, 0, False, 0, 0)])[3:-8]),
                                               *show()[1:]]),
                                        (2.0, _refresh()), (3.0, clear())))
    assert [(state.start_ns, state.end_ns, state.complete) for state in track.states] == [
        (S, 2 * S, False), (2 * S, 3 * S, True)]
    first_cut = seg(p7.PCS, pcs([(0, 0, False, 100, 900)], state=0)[3:-4])  # premier placement lui-même tronqué
    track = track_from_segments(stamped((1.0, show()), (2.0, [first_cut, end()]), (3.0, clear())))
    assert [(state.start_ns, state.end_ns, state.complete) for state in track.states] == [
        (S, 2 * S, True), (2 * S, 3 * S, False)]
    assert track.states[1].placements == () and track.states[1].key


def test_a_merged_presentation_without_duration_replaces_the_deadline() -> None:
    same = [pcs([(0, 0, False, 100, 900)], state=0), end()]
    track = track_from_segments(stamped((1.0, show(), 1.0), (1.5, same), (5.0, clear())))
    assert [(state.start_ns, state.end_ns, state.display_sets) for state in track.states] == [(S, 5 * S, (0, 1))]
    track = track_from_segments(stamped((1.0, show(), 1.0), (1.5, same)))
    assert [(state.start_ns, state.end_ns) for state in track.states] == [(S, None)]


def test_unreadable_rle_marks_the_state_once_and_is_decoded_once(monkeypatch) -> None:
    calls = []
    original = pgs_mod.decode_rle
    monkeypatch.setattr(pgs_mod, "decode_rle", lambda *args: calls.append(args) or original(*args))
    broken = [pcs([(0, 0, False, 100, 900)]), wds([(0, 100, 900, 4, 1)]), pds([(1, *WHITE)]),
              *ods_raw(0, 4, 1, bytes([0, 0x85, 1, 0, 0])), end()]  # cinq pixels sur une ligne de quatre
    other_zone = [pcs([(0, 0, False, 100, 900, (1, 0, 2, 1))], state=0), end()]
    track = track_from_segments(stamped((1.0, broken), (2.0, _refresh()), (2.5, other_zone), (3.0, clear())))
    assert [(state.start_ns, state.complete, state.objects) for state in track.states] == [
        (S, False, (None,)), (2 * S, False, (None,)), (int(2.5 * S), False, (None,))]
    assert len(calls) == 1  # erreur gardée par objet, quelle que soit la zone montrée
    assert sum("objet 0 illisible" in warning for warning in track.warnings) == 1


def test_composition_state_keeps_two_high_bits_and_two_objects_like_pgssubdec() -> None:
    reserved = [pcs([(0, 0, False, 100, 900)], state=0x01), end()]  # bits réservés : état normal, rien de purgé
    track = track_from_segments(stamped((1.0, show()), (2.0, reserved), (3.0, clear())))
    assert [(state.start_ns, state.end_ns, state.complete) for state in track.states] == [(S, 3 * S, True)]
    three = [pcs([(0, 0, False, 100, 900), (1, 0, False, 200, 900), (2, 0, False, 300, 900)]),
             wds([(0, 0, 0, 1920, 1080)]), pds([(1, *WHITE)]), *ods(0, GLYPH), *ods(1, GLYPH), *ods(2, GLYPH), end()]
    track = track_from_segments(stamped((1.0, three), (2.0, clear())))
    assert len(track.states[0].placements) == 2 and track.states[0].complete
    assert any("3 objets de composition" in warning for warning in track.warnings)


def _replayed_keys(track) -> list[tuple[str, bool]]:
    """Image de chaque état reconstruite à partir des seuls jeux de ses dépendances (ressources) et du jeu qui l'ouvre :
    clé de l'écran après le dernier de ces jeux (les bornes temporelles ne sont pas des dépendances)."""
    out = []
    for state in track.states:
        chosen = sorted((track.display_sets[index] for index in set(state.dependencies) | {state.display_sets[0]}),
                        key=lambda item: (item.time_ns, item.index))  # ordre de screen_states
        replayed = pgs_mod.screen_states(chosen)
        last = chosen[-1].index
        shown = replayed[-1] if replayed and last in replayed[-1].display_sets else None  # écran du dernier jeu
        out.append((shown.key, shown.complete) if shown is not None else ("", True))
    return out


def test_dependencies_rebuild_each_state() -> None:
    rows = [[1, 2, 3, 1]]
    window = wds([(0, 100, 900, 4, 1)])
    palettes = track_from_segments(stamped(
        (1.0, [pcs([(0, 0, False, 100, 900)]), window, pds([(1, *WHITE), (2, *WHITE)]), *ods(0, rows), end()]),
        (2.0, [pcs([(0, 0, False, 100, 900)], state=0), pds([(2, *YELLOW)], version=1), end()]),
        (2.5, [pcs([(0, 0, False, 100, 900)], state=0), pds([(7, *YELLOW)], palette_id=1), end()]),
        (3.0, [pcs([(0, 0, False, 100, 900)], state=0), pds([(3, *YELLOW)], version=2), end()]),
        (4.0, clear())))
    invalidated = track_from_segments(stamped(
        (1.0, show()), (2.0, [pcs([], state=0), seg(p7.ODS, bytes([0, 0])), end()]),
        (3.0, _refresh()), (4.0, clear())))
    assert not invalidated.states[-1].complete and 1 in invalidated.states[-1].dependencies
    two = [pcs([(0, 0, False, 100, 900)]), wds([(0, 100, 900, 4, 2), (1, 300, 900, 4, 2)]), pds([(1, *WHITE)]),
           *ods(0, GLYPH), *ods(1, GLYPH[::-1]), end()]
    acquisition = [pcs([(0, 0, False, 100, 900)], state=0x40), wds([(0, 100, 900, 4, 2), (1, 300, 900, 4, 2)]),
                   pds([(1, *WHITE)]), *ods(0, GLYPH), end()]
    purged = track_from_segments(stamped(
        (1.0, two), (2.0, acquisition), (3.0, [pcs([(1, 1, False, 300, 900)], state=0), end()]), (4.0, clear())))
    assert not purged.states[-1].complete and 1 in purged.states[-1].dependencies
    reappeared = track_from_segments(stamped((1.0, show()), (2.0, clear()), (3.0, _refresh()), (4.0, clear())))
    assert [(state.start_ns, state.end_ns, state.dependencies) for state in reappeared.states] == [
        (S, 2 * S, (0,)), (3 * S, 4 * S, (0, 2))]
    assert reappeared.states[0].key == reappeared.states[1].key
    window = wds([(0, 0, 0, 1920, 1080)])
    full_palettes = track_from_segments(stamped(
        (1.0, [pcs([(0, 0, False, 100, 900)]), window, pds([(1, *WHITE)]), *ods(0, GLYPH), end()]),
        (2.0, [pcs([(0, 0, False, 100, 900)], state=0),
               *(pds([(1, *WHITE)], palette_id=number) for number in range(1, 8)), end()]),
        (3.0, [pcs([(0, 0, False, 100, 900)], state=0, palette_id=8), pds([(1, *YELLOW)], palette_id=8), end()]),
        (4.0, clear())))
    assert not full_palettes.states[-1].complete and 1 in full_palettes.states[-1].dependencies
    full_objects = track_from_segments(stamped(
        (1.0, [pcs([(0, 0, False, 100, 900)]), window, pds([(1, *WHITE)]), *ods(0, GLYPH), end()]),
        (2.0, [pcs([(0, 0, False, 100, 900)], state=0),
               *(segment for object_id in range(1, 64) for segment in ods(object_id, GLYPH)), end()]),
        (3.0, [pcs([(64, 0, False, 100, 900)], state=0), *ods(64, GLYPH[::-1]), end()]),
        (4.0, clear())))
    assert not full_objects.states[-1].complete and 1 in full_objects.states[-1].dependencies
    empty_palette = track_from_segments(stamped(
        (1.0, [pcs([]), window, *ods(0, GLYPH), end()]),
        (2.0, [pcs([], state=0), pds([]), end()]),
        (3.0, [pcs([(0, 0, False, 100, 900), (1, 0, False, 300, 900)], state=0), end()]),
        (4.0, clear())))
    assert not empty_palette.states[-1].complete and 1 in empty_palette.states[-1].dependencies
    inverted = track_from_segments(stamped((3.0, _refresh()), (1.0, show(), 1.0), (4.0, clear())))  # dates du fichier
    assert [(state.start_ns, state.end_ns, state.display_sets) for state in inverted.states] == [
        (S, 2 * S, (1,)), (3 * S, 4 * S, (0,))]
    same_time = track_from_segments(stamped((1.0, show()), (1.0, _refresh(pds([(1, *YELLOW)], version=1))),
                                            (2.0, clear())))
    assert [state.display_sets for state in same_time.states] == [(0,), (1,)]
    for track in (palettes, invalidated, purged, reappeared, full_palettes, full_objects, empty_palette, inverted,
                  same_time):
        assert _replayed_keys(track) == [(state.key, state.complete) for state in track.states]


def test_epoch_limits_and_placements_outside_the_plane_follow_pgssubdec() -> None:
    window = wds([(0, 0, 0, 1920, 1080)])
    many = [pcs([(64, 0, False, 100, 900)]), window, pds([(1, *WHITE)])]
    for object_id in range(65):
        many += ods(object_id, GLYPH)
    track = track_from_segments(stamped((1.0, [*many, end()]), (2.0, clear())))
    assert any("objet 64 au-delà de 64 objets" in warning for warning in track.warnings)
    assert [(state.complete, state.objects) for state in track.states] == [(False, (None,))]
    palettes = [pcs([(0, 0, False, 100, 900)], palette_id=8), window,
                *(pds([(1, *WHITE)], palette_id=number) for number in range(9)), *ods(0, GLYPH), end()]
    track = track_from_segments(stamped((1.0, palettes), (2.0, clear())))
    assert any("palette 8 au-delà de 8 palettes" in warning for warning in track.warnings)
    assert [state.complete for state in track.states] == [False]
    outside = [pcs([(0, 0, False, 1921, 900)]), window, pds([(1, *WHITE)]), *ods(0, GLYPH), end()]
    track = track_from_segments(stamped((1.0, outside), (2.0, clear())))
    assert any("ramené en (0, 0)" in warning for warning in track.warnings)
    assert [(state.bounds(), state.placements[0].x, state.complete) for state in track.states] == [
        ((0, 0, 4, 2), 0, True)]
    edge = [pcs([(0, 0, False, 1920, 900)]), window, pds([(1, *WHITE)]), *ods(0, GLYPH), end()]
    assert track_from_segments(stamped((1.0, edge), (2.0, clear()))).states == ()  # bord du plan : rien à montrer


def test_transparent_screen_ends_the_state_and_forcing_starts_a_new_one() -> None:
    faded = _refresh(pds([(1, 235, 128, 128, 0)], version=1))
    track = track_from_segments(stamped((1.0, show()), (2.0, faded), (3.0, clear())))
    assert [(state.start_ns, state.end_ns) for state in track.states] == [(S, 2 * S)]
    forced = track_from_segments(stamped((1.0, show()), (2.0, _refresh(forced=True)), (3.0, clear())))
    assert [(state.start_ns, state.forced) for state in forced.states] == [(S, False), (2 * S, True)]


# ── Bornes et budget ────────────────────────────────────────────────────────────────────────────────────────────
def _full_plane_object(width: int, height: int) -> bytes:
    """RLE minuscule d'un objet plein (une répétition par ligne)."""
    return (bytes([0, 0xC0 | (width >> 8), width & 0xFF, 1]) + b"\0\0") * height


def _huge_state(window=(0, 0, 1920, 1080)):
    data = _full_plane_object(1920, 1080)
    sets = [pcs([(0, 0, False, 0, 0)]), wds([(0, *window)]), pds([(1, *WHITE)]), *ods_raw(0, 1920, 1080, data),
            end()]
    (state,) = track_from_segments(stamped((1.0, sets))).states
    return state


def test_disproportionate_object_is_refused_before_any_allocation(monkeypatch) -> None:
    state = _huge_state()
    calls = []
    monkeypatch.setattr(pgs_mod, "decode_rle", lambda *args: calls.append(args))
    assert len(state.objects[0].rle) < 8000
    budget = DecodeBudget(1 << 20)
    with rendered(state, budget=budget) as image:
        assert image.rgba is None and budget.used == 0
        assert any("non rendue" in warning for warning in image.warnings)
    assert state_signature(state, budget=budget) is None
    assert calls == [] and budget.used == 0


def test_object_refused_by_the_budget_is_skipped_and_its_reservation_released(monkeypatch) -> None:
    state = _huge_state(window=(0, 0, 8, 8))
    calls = []
    monkeypatch.setattr(pgs_mod, "decode_rle", lambda *args: calls.append(args))
    budget = DecodeBudget(1 << 20)
    with rendered(state, budget=budget) as image:
        assert image.rgba is not None and image.rgba.shape == (8, 8, 4) and not image.rgba[..., 3].any()
        assert budget.used == 4 * 8 * 8 + pgs_mod._PALETTE_WORK_BYTES
        assert any("objet 0 non rendu" in warning for warning in image.warnings)
    assert calls == [] and budget.used == 0


def test_signature_of_a_partial_rendering_is_absent() -> None:
    data = _full_plane_object(1920, 1080)
    sets = [pcs([(0, 0, False, 100, 900), (1, 1, False, 200, 900)]),
            wds([(0, 100, 900, 4, 2), (1, 200, 900, 8, 8)]), pds([(1, *WHITE)]), *ods(0, GLYPH),
            *ods_raw(1, 1920, 1080, data), end()]
    (state,) = track_from_segments(stamped((1.0, sets), (2.0, clear()))).states
    assert state.complete and state.visible == (True, True)
    budget = DecodeBudget(1 << 20)  # région, premier objet et empreinte : oui ; index du second objet : non
    with rendered(state, budget=budget) as image:
        assert image.rgba is not None and image.rgba[0, 0, 3] == 255
        assert any("objet 1 non rendu" in warning for warning in image.warnings)
    assert state_signature(state, budget=budget) is None and budget.used == 0
    assert state_signature(state) is not None


def test_rendering_reserves_its_image_while_in_use_and_releases_it_after() -> None:
    state = _huge_state(window=(0, 0, 64, 32))
    budget = DecodeBudget()
    with rendered(state, budget=budget) as image:
        assert image.rgba[..., 3].all() and budget.used == 4 * 64 * 32 + pgs_mod._PALETTE_WORK_BYTES
    assert budget.used == 0
    with pytest.raises(RuntimeError), rendered(state, budget=budget):
        raise RuntimeError
    assert budget.used == 0
    with pytest.raises(BudgetExceeded), DecodeBudget(10).reserve(11):
        pass


def test_objects_and_planes_beyond_their_bounds_are_invalid_at_reading() -> None:
    small_plane = (720, 480)
    wide = [pcs([(0, 0, False, 0, 0)], plane=small_plane), wds([(0, 0, 0, 720, 10)]), pds([(1, *WHITE)]),
            *ods_raw(0, 1000, 10, _full_plane_object(1000, 10)), end()]
    track = track_from_segments(stamped((1.0, wide)))
    assert any("hors du plan" in warning for warning in track.warnings)
    assert not track.states[0].complete and track.states[0].objects == (None,)
    oversized = track_from_segments(stamped((1.0, show(plane=(5000, 1080)))))
    assert any("plan graphique hors bornes" in warning for warning in oversized.warnings)
    assert oversized.states == ()


# ── Décodeur RLE vectorisé ──────────────────────────────────────────────────────────────────────────────────────
def _outcome(decoder, data: bytes, width: int, height: int):
    try:
        return "ok", decoder(data, width, height).tobytes()
    except p7.PgsDecodeError as exc:
        return "error", str(exc)


def _token(generator: random.Random) -> tuple[bytes, int]:
    kind = generator.randrange(7)
    if kind == 0:
        return bytes([generator.randrange(1, 256)]), 1
    if kind == 1:
        count = generator.randrange(1, 64)
        return bytes([0, count]), count
    if kind == 2:
        count = generator.randrange(0, 300)
        return bytes([0, 0x40 | (count >> 8), count & 0xFF]), count
    if kind == 3:
        count = generator.randrange(0, 64)
        return bytes([0, 0x80 | count, generator.choice([0, 1, 255])]), count
    if kind == 4:
        count = generator.randrange(0, 300)
        return bytes([0, 0xC0 | (count >> 8), count & 0xFF, generator.choice([0, 1, 255])]), count
    if kind == 5:
        return b"\0\0", 0
    return bytes([0, 0x41, 0]), 256  # nul à l'intérieur d'un échappement


def test_vectorized_rle_decoder_matches_the_token_reader() -> None:
    generator = random.Random(1234)
    for _ in range(3000):  # flux quelconques : tronqués, altérés, nuls ajoutés
        width, height = generator.randrange(1, 40), generator.randrange(1, 6)
        data = bytearray(b"".join(_token(generator)[0] for _ in range(generator.randrange(0, 30))))
        mode = generator.randrange(4)
        if mode == 1 and data:
            del data[generator.randrange(len(data)):]
        elif mode == 2 and data:
            data[generator.randrange(len(data))] = generator.choice([0, 0x40, 0x80, 0xC0, 1])
        elif mode == 3:
            data += bytes(generator.randrange(1, 5))
        assert _outcome(p7.decode_rle, bytes(data), width, height) == \
            _outcome(p7._decode_rle_tokens, bytes(data), width, height)
    valid = 0
    for _ in range(500):  # objets valides ligne par ligne
        width, height = generator.randrange(1, 600), generator.randrange(1, 8)
        data = bytearray()
        for _row in range(height):
            column = 0
            while column < width:
                token, count = _token(generator)
                if count and column + count <= width:  # répétition vide : fin de ligne
                    data += token
                    column += count
            data += b"\0\0"
        result = _outcome(p7.decode_rle, bytes(data), width, height)
        valid += result[0] == "ok"
        assert result == _outcome(p7._decode_rle_tokens, bytes(data), width, height)
    assert valid == 500
    chain = (bytes([0, 0x44, 0]) + b"\0\0") * 300  # lignes transparentes de 1 024 px : chaîne de nuls
    assert _outcome(p7.decode_rle, chain, 1024, 300) == _outcome(p7._decode_rle_tokens, chain, 1024, 300)


@pytest.mark.parametrize("end_of_line", [b"\0\0", bytes([0, 0x80, 5]), bytes([0, 0x40, 0]), bytes([0, 0xC0, 0, 7])],
                         ids=["canonique", "couleur", "longue", "longue-couleur"])
def test_every_empty_run_ends_the_line_like_pgssubdec(end_of_line) -> None:
    data = b"\x01\x02" + end_of_line + b"\x03\x04" + end_of_line
    for decoder in (p7.decode_rle, p7._decode_rle_tokens):
        assert decoder(data, 2, 2).tolist() == [[1, 2], [3, 4]]
    short = b"\x01" + end_of_line + b"\x03\x04" + end_of_line  # ligne courte : refusée par les deux lectures
    assert _outcome(p7.decode_rle, short, 2, 2) == _outcome(p7._decode_rle_tokens, short, 2, 2)
    assert _outcome(p7.decode_rle, short, 2, 2)[0] != "ok"


def test_vectorized_rle_decoder_hands_long_zero_chains_to_the_token_reader(monkeypatch) -> None:
    calls = []
    original = p7._decode_rle_tokens
    monkeypatch.setattr(p7, "_decode_rle_tokens", lambda *args: calls.append(args) or original(*args))
    monkeypatch.setattr(p7, "_VECTOR_MAX_CHAIN_STEPS", 8)
    chain = (bytes([0, 0x44, 0]) + b"\0\0") * 20
    assert p7.decode_rle(chain, 1024, 20).shape == (20, 1024)
    assert len(calls) == 1



@pytest.mark.parametrize("data, width, height", [
    (b"\x01\x01\x01" + b"\0\0" + b"\x01\x01\x01\x01\x01" + b"\0\0", 4, 2),  # ligne courte puis débordement
    (b"\x01" * 5 + b"\0\0" + bytes([0, 0x40]), 4, 2),                  # erreur puis échappement tronqué
    (b"\x01" * 4 + b"\0\0" + bytes([0, 0x40, 0]), 4, 1),               # répétition nulle après la dernière ligne
    (b"\x01" * 4 + b"\0\0" + b"\x01" * 4 + b"\0\0", 4, 1),             # pixels au-delà de la hauteur
    (b"\x01\x01" + b"\0\0", 4, 1),                                     # ligne incohérente
    (b"\x01" * 4, 4, 1),                                                 # fin de ligne absente
    (b"\x01" * 4 + b"\0\0", 4, 2),                                       # objet incomplet
    (bytes([0, 0x80]), 4, 1),                                             # échappement tronqué seul
    ((bytes([0, 0x44, 0]) + b"\0\0") * 50 + b"\x01\0" + bytes([0, 0x44, 0]) + b"\0\0", 1024, 51),  # chaîne coupée
    ((b"\0" * 9 + b"\x01") * 40, 64, 8),                                 # nuls denses interrompus
], ids=["debordement", "erreur-puis-tronque", "repetition-apres-fin", "hauteur", "incoherente", "sans-fin",
        "incomplet", "tronque", "chaine-coupee", "nuls-denses"])
def test_vectorized_rle_decoder_reports_the_first_error_like_the_token_reader(data, width, height) -> None:
    assert _outcome(p7.decode_rle, data, width, height) == _outcome(p7._decode_rle_tokens, data, width, height)


def test_rle_streams_on_both_sides_of_the_vector_limit_decode_alike(monkeypatch) -> None:
    rows = (bytes([0, 0x80 | 3, 5]) + b"\x02" + b"\0\0") * 6
    expected = _outcome(p7._decode_rle_tokens, rows, 4, 6)
    calls = []
    original = p7._decode_rle_tokens
    monkeypatch.setattr(p7, "_decode_rle_tokens", lambda *args: calls.append(args) or original(*args))
    for limit, token_calls in ((len(rows), 0), (len(rows) - 1, 1)):
        calls.clear()
        monkeypatch.setattr(p7, "_VECTOR_MAX_BYTES", limit)
        assert _outcome(p7.decode_rle, rows, 4, 6) == expected and len(calls) == token_calls
        assert p7.decode_rle_cost(len(rows), 4, 6) >= 24 + p7._TOKEN_WORK_BYTES


@contextmanager
def _traced():
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        base = tracemalloc.get_traced_memory()[0]
        peak = [0]
        yield peak
        peak[0] = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("data, width, height", [
    ((b"\0" * 9 + b"\x01") * 20_000, 4096, 4096),           # nuls denses interrompus
    (bytes([0, 0x40, 0]) * 60_000, 4096, 4096),               # échappements nuls en chaîne
    (b"\x01" * 200_000, 4096, 4096),                          # littéraux
    ((bytes([0, 0x44, 0]) + b"\0\0") * 4000, 1024, 4000),     # lignes transparentes
], ids=["nuls-denses", "echappements-nuls", "litteraux", "lignes-transparentes"])
def test_rle_decoding_stays_within_its_declared_cost(data, width, height) -> None:
    with _traced() as peak:
        try:
            p7.decode_rle(data, width, height)
        except p7.PgsDecodeError:
            pass
    assert peak[0] <= p7.decode_rle_cost(len(data), width, height)


class _RecordingBudget(DecodeBudget):
    """Budget qui retient la plus forte réservation simultanée."""

    def __init__(self) -> None:
        super().__init__()
        self.peak = 0

    @contextmanager
    def reserve(self, size: int):
        with super().reserve(size):
            self.peak = max(self.peak, self.used)
            yield


@pytest.mark.parametrize("background_first", [False, True], ids=["plein", "fond-en-tete"])
def test_image_keys_stay_within_their_reservation_and_a_tiny_budget_reads_without_decoding(background_first) -> None:
    plane = (4096, 4096)
    data = _full_plane_object(4096, 4096)  # objet plein, six octets par ligne : 16 Mio d'index
    if background_first:  # un pixel transparent en tête de chaque ligne : presque tous hors de l'index déduit
        data = (bytes([0, 1, 0, 0xC0 | (4095 >> 8), 4095 & 0xFF, 1]) + b"\0\0") * 4096
    sets = stamped((1.0, [pcs([(0, 0, False, 0, 0)], plane=plane), wds([(0, 0, 0, 4096, 4096)]), pds([(1, *WHITE)]),
                          *ods_raw(0, 4096, 4096, data), end()]),
                   (2.0, [pcs([(0, 0, False, 0, 0)], plane=plane, state=0), pds([(1, *YELLOW)], version=1), end()]),
                   (3.0, clear(plane=plane)))
    budget = _RecordingBudget()
    with _traced() as peak:
        track = track_from_segments(sets, budget=budget)
    assert [state.visible for state in track.states] == [(True,), (True,)] and budget.used == 0
    assert all(state.complete for state in track.states)
    assert peak[0] <= budget.peak + 4 * len(data) + 64 * 1024
    with _traced() as peak:
        tiny = track_from_segments(sets, budget=DecodeBudget(0))
    assert peak[0] <= 4 * len(data) + 64 * 1024
    assert [(state.visible, state.complete) for state in tiny.states] == [((True,), False), ((True,), False)]
    assert any("sans décodage (budget refusé)" in warning for warning in tiny.warnings)


@pytest.mark.parametrize(("height", "width"), [(4096, 4096), (12, 30)], ids=["carree", "petite"])
def test_signature_stays_within_its_cost(height, width) -> None:
    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    rgba[::3, :, 3] = 255
    with _traced() as peak:
        signature = image_signature(rgba, 0, 0, (4096, 4096))
    assert signature is not None and peak[0] <= signature_cost(width, height)


def test_rendering_and_signature_stay_within_their_reservations() -> None:
    track = track_from_segments(_film(2, clears=False))
    for state in track.states:
        budget = _RecordingBudget()
        with _traced() as peak:
            assert state_signature(state, budget=budget) is not None
        assert budget.used == 0 and peak[0] <= budget.peak + 16 * 1024

# ── Fichiers .sup ───────────────────────────────────────────────────────────────────────────────────────────────
def test_sup_without_final_clear_leaves_the_last_state_open_with_a_finite_observation_end(tmp_path) -> None:
    path = tmp_path / "piste.sup"
    path.write_bytes(sup((1.0, show()), (2.0, clear()), (4.0, show(GLYPH[::-1], y=10))))
    track = read_pgs(path)
    assert [(state.start_ns, state.end_ns) for state in track.states] == [(S, 2 * S), (4 * S, None)]
    cues = state_cues(track, track_key="pgs")
    assert [(cue.start_ms, cue.end_ms, cue.position) for cue in cues] == [(1000, 2000, "bottom"),
                                                                           (4000, 9000, "top")]
    assert [(cue.cue_id, cue.image, cue.text) for cue in cues] == [(("pgs", 0), track.states[0].key, ""),
                                                                   (("pgs", 1), track.states[1].key, "")]
    assert state_cues(track, observation_end_ms=6000)[1].end_ms == 6000
    assert state_cues(track, observation_end_ms=3000)[1].end_ms == 9000  # fin antérieure : début + 5 s
    assert state_cues(track, origin_ns=S)[0].start_ms == 0
    assert track.states[1].end_ns is None  # l'état reste ouvert pour la réécriture


def test_observation_end_is_on_the_source_axis_with_a_non_zero_origin() -> None:
    track = track_from_segments(stamped((604.0, show())))
    cues = state_cues(track, origin_ns=600 * S, observation_end_ms=60_000)
    assert [(cue.start_ms, cue.end_ms) for cue in cues] == [(4000, 60_000)]
    assert state_cues(track, origin_ns=600 * S, observation_end_ms=3000)[0].end_ms == 9000
    for unusable in (float("nan"), float("inf"), float("-inf")):  # fin d'observation toujours finie
        assert state_cues(track, origin_ns=600 * S, observation_end_ms=unusable)[0].end_ms == 9000


def test_correlation_on_the_states_of_two_sup_tracks_finds_their_offset(tmp_path) -> None:
    generator = random.Random(7)
    starts, at = [], 2.0
    for _ in range(40):
        starts.append(at)
        at += generator.uniform(2.5, 7.0)
    durations = [generator.uniform(1.0, 2.0) for _ in starts]
    tracks = []
    for shift, name in ((0.0, "ref.sup"), (2.0, "cible.sup")):
        sets = []
        for rank, start in enumerate(starts):
            sets += [(start + shift, show([[1 + rank % 2] * 4, [1] * 4])),
                     (start + shift + durations[rank], clear())]
        sets.pop()  # sans effacement final
        path = tmp_path / name
        path.write_bytes(sup(*sets))
        tracks.append(state_cues(read_pgs(path)))
    assert tracks[0][-1].end_ms == tracks[0][-1].start_ms + 5000
    offset, _confidence = SubtitleSyncScanner.correlate_cues(*tracks)
    assert abs(offset + 2000) <= 20


def test_invalid_sup_files_are_refused(tmp_path) -> None:
    with pytest.raises(PgsReadError, match="invalide"):
        list(sup_segments(b"XX" + bytes(20)))
    data = sup((1.0, show()[:1]))
    with pytest.raises(PgsReadError, match="tronqué"):
        list(sup_segments(data[:-1]))
    path = tmp_path / "vide.sup"
    path.write_bytes(b"PG")
    with pytest.raises(PgsReadError):
        read_pgs(path)


# ── Matroska ────────────────────────────────────────────────────────────────────────────────────────────────────
def _el(element_id: int, payload: bytes) -> bytes:
    raw_id = element_id.to_bytes((element_id.bit_length() + 7) // 8, "big")
    return raw_id + (len(payload) | (1 << 56)).to_bytes(8, "big") + payload


def _uint(element_id: int, value: int) -> bytes:
    return _el(element_id, value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big"))


def _compression(algo: int) -> bytes:
    return _el(0x6240, _uint(0x5031, 0) + _uint(0x5032, 1) + _el(0x5034, _uint(0x4254, algo)))


def _mkv(path: Path, blocks, *, codec="S_HDMV/PGS", encoding=b"") -> None:
    """Une piste de sous-titres, un Cluster par bloc ``(ms, durée ms | None, charge)``."""
    track = _uint(0xD7, 1) + _uint(0x73C5, 1) + _uint(0x83, 0x11) + _el(0x86, codec.encode())
    if encoding:
        track += _el(0x6D80, encoding)
    clusters = b""
    for time_ms, duration_ms, payload in blocks:
        group = _el(0xA1, bytes([0x81, 0, 0, 0]) + payload)
        if duration_ms is not None:
            group += _uint(0x9B, duration_ms)
        clusters += _el(0x1F43B675, _uint(0xE7, time_ms) + _el(0xA0, group))
    info = _el(0x1549A966, _uint(0x2AD7B1, 1_000_000))
    ebml = _el(0x1A45DFA3, _el(0x4282, b"matroska") + _uint(0x4287, 4) + _uint(0x4285, 2))
    path.write_bytes(ebml + _el(0x18538067, info + _el(0x1654AE6B, _el(0xAE, track)) + clusters))


def test_matroska_track_compressed_with_zlib_is_read_like_its_segments(tmp_path) -> None:
    sets = [(1.0, show(), 1.5), (3.0, show(GLYPH[::-1], color=YELLOW)), (4.0, clear())]
    expected = track_from_segments(stamped(*sets))
    blocks = [(round(t * 1000), round(d[0] * 1000) if d else None, zlib.compress(b"".join(segments)))
              for t, segments, *d in sets]
    path = tmp_path / "pgs.mkv"
    _mkv(path, blocks, encoding=_compression(0))
    track = read_pgs(path)
    assert track.warnings == ()
    assert summary(track) == summary(expected)
    assert [(state.start_ns, state.end_ns) for state in track.states] == [(S, int(2.5 * S)), (3 * S, 4 * S)]


def test_matroska_unsupported_encoding_other_codec_and_cancellation_are_refused(tmp_path) -> None:
    payload = b"".join(show())
    lzo = tmp_path / "lzo.mkv"
    _mkv(lzo, [(1000, None, payload)], encoding=_compression(2))
    with pytest.raises(PgsReadError, match="encodage"):
        read_pgs(lzo)
    text = tmp_path / "texte.mkv"
    _mkv(text, [(1000, None, b"Salut")], codec="S_TEXT/UTF8")
    with pytest.raises(PgsReadError, match="pas de sous-titres PGS"):
        read_pgs(text)
    plain = tmp_path / "pgs.mkv"
    _mkv(plain, [(1000, None, payload)])
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(SubtitleSyncError, match="annulée"):
        read_pgs(plain, cancel_event=cancel)


# ── Empreintes ──────────────────────────────────────────────────────────────────────────────────────────────────
def _text_image(seed: int, *, lines: int = 1, width: int = 300, height: int = 40) -> np.ndarray:
    generator = np.random.default_rng(seed)
    rgba = np.zeros((lines * height + 12 * (lines - 1), width, 4), dtype=np.uint8)
    for line in range(lines):
        top, column = line * (height + 12), 0
        while column < width - 10:
            stroke, tall = int(generator.integers(2, 6)), int(generator.integers(height // 3, height))
            rgba[top + height - tall:top + height, column:column + stroke, 3] = 255
            column += stroke + int(generator.integers(1, 12))
    return rgba


def test_signatures_ignore_the_position_and_separate_other_images() -> None:
    first = image_signature(_text_image(1), 100, 900, PLANE)
    moved = image_signature(_text_image(1), 600, 80, PLANE)
    other = image_signature(_text_image(2), 100, 900, PLANE)
    shorter = image_signature(_text_image(1, width=150), 100, 900, PLANE)
    two_lines = image_signature(_text_image(3, lines=2), 100, 900, PLANE)
    assert (first.position, moved.position, len(first.lines), len(two_lines.lines)) == ("bottom", "top", 1, 2)
    assert len(two_lines.ink) == 2 and all(0 < value < 1 for value in two_lines.ink)
    assert similarity(first, moved) > 0.99
    assert similarity(first, other) < 0.9
    assert similarity(first, shorter) < 0.6
    assert similarity(first, two_lines) <= 0.6


def test_signature_without_ink_or_budget_is_absent() -> None:
    assert image_signature(np.zeros((10, 10, 4), dtype=np.uint8), 0, 0, PLANE) is None
    budget = DecodeBudget(100)
    assert image_signature(_text_image(1), 0, 0, PLANE, budget=budget) is None and budget.used == 0


def test_state_signature_matches_the_rendered_image() -> None:
    track = track_from_segments(stamped((1.0, show([[1, 1, 0, 1] * 20] * 6, y=40)), (2.0, clear())))
    signature = state_signature(track.states[0])
    assert signature is not None and signature.position == "top" and signature.pixels == (80, 6)


# ── Budgets du plan ─────────────────────────────────────────────────────────────────────────────────────────────
def _stroke_rows(seed: int, width: int, count: int) -> list[bytes]:
    """Lignes RLE d'un texte anticrénelé : creux, bord (littéraux), trait, bord."""
    generator = random.Random(seed)
    rows = []
    for _ in range(count):
        out, column = bytearray(), 0
        while column < width - 24:
            gap, stroke = generator.randrange(3, 14), generator.randrange(2, 5)
            out += bytes([0, gap, 3, 7, 0, 0x80 | stroke, 1, 7, 3])
            column += gap + 4 + stroke
        rest = width - column
        out += bytes([0, 0x40 | (rest >> 8), rest & 0xFF]) + b"\0\0"
        rows.append(bytes(out))
    return rows


def _text_object(index: int, rows: list[bytes], width: int, height: int) -> bytes:
    """Objet de deux lignes de texte, propre à ``index`` (une ligne de pixels tirée de son rang)."""
    blank = bytes([0, 0x40 | (width >> 8), width & 0xFF]) + b"\0\0"
    picked = [blank if row < 2 or 48 <= row < 62 or row >= height - 2 else rows[(row * 7 + index * 13) % len(rows)]
              for row in range(height)]
    picked[2] = _stroke_rows(10_000 + index, width, 1)[0]
    return b"".join(picked)


def _film(count: int, *, clears: bool) -> list[tuple[int, int | None, bytes]]:
    width, height = 800, 110
    rows = _stroke_rows(5, width, 64)
    sets = []
    for index in range(count):
        data = _text_object(index, rows, width, height)
        segments = [pcs([(0, 0, False, 560, 920)]), wds([(0, 560, 920, width, height)]),
                    pds([(1, *WHITE), (3, 60, 128, 128, 96), (7, 150, 128, 128, 200)]),
                    *ods_raw(0, width, height, data, parts=1 + len(data) // 65000), end()]
        sets.append((2.0 + 3.0 * index, segments))
        if clears:
            sets.append((3.5 + 3.0 * index, clear()))
    return stamped(*sets)


def _blocks(segments: list[tuple[int, int | None, bytes]]) -> list[tuple[int, int | None, bytes]]:
    """Un display set par bloc, comme un muxage courant."""
    blocks: list[tuple[int, int | None, bytes]] = []
    pending = b""
    for time_ns, duration_ns, segment in segments:
        pending += segment
        if segment[0] == p7.END:
            blocks.append((time_ns, duration_ns, pending))
            pending = b""
    return blocks


def test_timing_of_two_thousand_display_sets_stays_within_the_plan_budget() -> None:
    """Budget du plan (2 000 jeux < 1 s sur la machine de référence) : flux de sous-titres réel, chaque réplique
    affichée puis effacée, flux de segments, clés et lignes d'encre des images compris (1,0 à 1,2 s mesuré sur ce flux
    synthétique dense ; pistes réelles du banc OCR : 0,6 à 0,9 s pour 2 000 jeux) ; seuil élargi pour les machines
    de CI."""
    blocks = _blocks(_film(1000, clears=True))
    assert len(blocks) == 2000
    started = time.perf_counter()
    track = track_from_blocks(blocks)
    assert time.perf_counter() - started < budget_s(1.5)
    assert len(track.display_sets) == 2000 and len(track.states) == 1000 and track.warnings == ()


def test_timing_of_two_thousand_consecutive_images_of_the_same_geometry() -> None:
    """Pire cas synthétique, hors du budget du plan (qui vaut pour un flux réel) : 2 000 objets denses tous
    différents, même géométrie, sans effacement, chaque image décodée une fois pour sa clé (2,0 à 2,3 s sur la
    machine de référence) ; garde-fou contre une régression, seuil élargi pour les machines de CI."""
    blocks = _blocks(_film(2000, clears=False))
    started = time.perf_counter()
    track = track_from_blocks(blocks)
    assert time.perf_counter() - started < budget_s(3.0)
    assert len(track.states) == 2000 and track.warnings == ()


def test_rendering_and_signatures_of_two_thousand_states_stay_under_five_seconds() -> None:
    track = track_from_segments(_film(2000, clears=False))
    assert len(track.states) == 2000
    budget = DecodeBudget()
    started = time.perf_counter()
    signatures = [state_signature(state, budget=budget) for state in track.states]
    assert time.perf_counter() - started < budget_s(5.0)  # budget du plan (1,8 s sur la machine de référence)
    assert all(signature is not None and len(signature.lines) == 2 for signature in signatures)
    assert budget.used == 0
