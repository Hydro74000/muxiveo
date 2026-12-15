"""Sous-titres VobSub : paquets SPU, séquences de contrôle, états d'écran, rendu (RLE 2 bits, CHG_COLCON)."""
from __future__ import annotations

import hashlib
import random
import threading
import tracemalloc
import zlib
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pytest

from core.subtitles import vobsub as vobsub_mod
from core.subtitles.budget import DecodeBudget
from core.subtitles.cues import SubtitleSyncError
from core.subtitles.vobsub import (
    VobSubReadError, decode_indices, effective_table, parse_codec_private, read_vobsub, rendered, state_cues,
    state_signature, track_from_blocks,
)

S = 1_000_000_000
PALETTE = (0x000000, 0xFFFFFF, 0x808080, 0xFFFF00) + tuple(0x101010 * k for k in range(12))
PRIVATE = ("size: 720x576\npalette: " + ", ".join(f"{color:06x}" for color in PALETTE) + "\n").encode()
GLYPH = [[0, 1, 1, 1, 1, 0], [1, 1, 2, 2, 1, 1], [0, 1, 1, 1, 1, 0], [1, 3, 3, 3, 3, 1]]


def ticks_ns(ticks: int) -> int:
    return (ticks * 1024 * S + 45_000) // 90_000


# ── Construction des paquets ────────────────────────────────────────────────────────────────────────────────────
def _run(count: int, value: int) -> list[int]:
    code = count << 2 | value
    if count < 4:
        return [code]
    if count < 16:
        return [code >> 4, code & 15]
    if count < 64:
        return [0, code >> 4, code & 15]
    return [0, code >> 8, (code >> 4) & 15, code & 15]


def field(rows: list[list[int]], *, fill: bool = False) -> bytes:
    """Champ RLE 2 bits ; ``fill`` : dernière répétition de chaque ligne en code « fin de ligne »."""
    nibbles: list[int] = []
    for row in rows:
        runs: list[list[int]] = []
        for value in row:
            if runs and runs[-1][1] == value and runs[-1][0] < 255:
                runs[-1][0] += 1
            else:
                runs.append([1, value])
        for rank, (count, value) in enumerate(runs):
            nibbles += [0, 0, 0, value] if fill and rank == len(runs) - 1 else _run(count, value)
        if len(nibbles) % 2:
            nibbles.append(0)
    return bytes(nibbles[k] << 4 | nibbles[k + 1] for k in range(0, len(nibbles), 2))


def quad(command: int, values: tuple[int, int, int, int]) -> bytes:
    return bytes([command, values[3] << 4 | values[2], values[1] << 4 | values[0]])


def darea(x1: int, y1: int, x2: int, y2: int) -> bytes:
    return bytes([5, x1 >> 4, (x1 & 15) << 4 | x2 >> 8, x2 & 255, y1 >> 4, (y1 & 15) << 4 | y2 >> 8, y2 & 255])


def dspxa(top: int, bottom: int) -> bytes:
    return bytes([6]) + top.to_bytes(2, "big") + bottom.to_bytes(2, "big")


def colcon(bands) -> bytes:
    """CHG_COLCON : bandes ``(première ligne, dernière, [(colonne, couleurs, contrastes)])``."""
    body = b""
    for first, last, columns in bands:
        body += (first << 16 | len(columns) << 12 | last).to_bytes(4, "big")
        for column, colors, contrast in columns:
            body += column.to_bytes(2, "big") + quad(0, colors)[1:] + quad(0, contrast)[1:]
    body += (0x0FFFFFFF).to_bytes(4, "big")
    return bytes([7]) + (len(body) + 2).to_bytes(2, "big") + body


STA, FSTA, STP = b"\x01", b"\x00", b"\x02"
COLORS = quad(3, (0, 1, 2, 3))
OPAQUE = quad(4, (0, 15, 15, 15))


def head(rows=GLYPH, *, x=100, y=500, fill=False) -> bytes:
    """Zone et adresses des champs d'un paquet construit par :func:`spu`."""
    width, height = len(rows[0]), len(rows)
    return darea(x, y, x + width - 1, y + height - 1) + dspxa(4, 4 + len(field(rows[0::2], fill=fill)))


def spu(sequences, rows=GLYPH, *, x=100, y=500, geometry=True, fill=False) -> bytes:
    """Paquet SPU : champs haut puis bas, séquences ``(délai, commandes)`` ; ``geometry`` : zone et adresses en tête
    de la première séquence."""
    top, bottom = field(rows[0::2], fill=fill), field(rows[1::2], fill=fill)
    start = head(rows, x=x, y=y, fill=fill) if geometry else b""
    bodies = [(start if rank == 0 else b"") + commands + b"\xff" for rank, (_delay, commands) in enumerate(sequences)]
    positions, position = [], 4 + len(top) + len(bottom)
    for body in bodies:
        positions.append(position)
        position += 4 + len(body)
    control = b""
    for rank, ((delay, _commands), body) in enumerate(zip(sequences, bodies)):
        following = positions[rank + 1] if rank + 1 < len(positions) else positions[rank]
        control += delay.to_bytes(2, "big") + following.to_bytes(2, "big") + body
    return position.to_bytes(2, "big") + positions[0].to_bytes(2, "big") + top + bottom + control


def shown(stop_ticks: int | None = 180, **kwargs) -> bytes:
    sequences = [(0, STA + COLORS + OPAQUE)]
    if stop_ticks is not None:
        sequences.append((stop_ticks, STP))
    return spu(sequences, **kwargs)


def times(track) -> list[tuple[int, int | None]]:
    return [(state.start_ns, state.end_ns) for state in track.states]


def rgba_of(rows, table) -> np.ndarray:
    return effective_table(*table, PALETTE)[np.array(rows, dtype=np.uint8)]


# ── Paquets et séquences ────────────────────────────────────────────────────────────────────────────────────────
def test_one_packet_gives_one_state_with_its_times_position_and_pixels() -> None:
    track = track_from_blocks([(S, None, shown())], PRIVATE)
    assert track.warnings == () and track.params.size == (720, 576) and track.params.palette == PALETTE
    (state,) = track.states
    assert (state.start_ns, state.end_ns, state.forced, state.complete, state.position) == (
        S, S + ticks_ns(180), False, True, "bottom")
    assert state.bounds() == (100, 500, 106, 504)
    with rendered(state) as image:
        assert (image.x, image.y) == (100, 500)
        assert np.array_equal(image.rgba, rgba_of(GLYPH, ((0, 1, 2, 3), (0, 15, 15, 15))))
    assert image.rgba[1, 2].tolist() == [128, 128, 128, 255] and image.rgba[3, 1].tolist() == [255, 255, 0, 255]
    assert image.rgba[0, 0].tolist() == [0, 0, 0, 0]


def test_both_fields_rows_and_fill_codes_decode_to_the_rows() -> None:
    generator = random.Random(7)
    for _ in range(200):
        width, height = generator.randrange(1, 300), generator.randrange(2, 9)
        rows = [[generator.choice([0, 0, 0, 1, 2, 3]) for _ in range(width)] for _ in range(height)]
        for fill in (False, True):
            payload = spu([(0, STA + COLORS + OPAQUE)], rows, fill=fill)
            top = len(field(rows[0::2], fill=fill))
            indices = decode_indices(payload, (0, 0, width - 1, height - 1), (4, 4 + top))
            assert indices.tolist() == rows


def test_delayed_start_multiple_sequences_and_a_color_change_give_successive_states() -> None:
    payload = spu([(45, STA + COLORS + quad(4, (0, 8, 8, 8))), (90, quad(4, (0, 15, 15, 15))),
                   (135, quad(3, (0, 3, 2, 3))), (200, STP)])
    track = track_from_blocks([(10 * S, None, payload)], PRIVATE)
    assert times(track) == [(10 * S + ticks_ns(45), 10 * S + ticks_ns(90)),
                            (10 * S + ticks_ns(90), 10 * S + ticks_ns(135)),
                            (10 * S + ticks_ns(135), 10 * S + ticks_ns(200))]
    assert len({state.key for state in track.states}) == 3
    with rendered(track.states[0]) as faint, rendered(track.states[2]) as yellow:
        assert faint.rgba[0, 1, 3] == 8 * 17 and yellow.rgba[0, 1].tolist() == [255, 255, 0, 255]


def test_forced_start_marks_the_state_forced() -> None:
    payload = spu([(0, FSTA + COLORS + OPAQUE), (90, STP)], y=40)
    (state,) = track_from_blocks([(S, None, payload)], PRIVATE).states
    assert state.forced and state.position == "top"


def test_change_of_an_unused_value_keeps_one_state() -> None:
    rows = [[0, 1, 1, 0], [1, 1, 1, 1]]  # valeurs 2 et 3 jamais employées
    payload = spu([(0, STA + COLORS + OPAQUE), (50, quad(3, (0, 1, 2, 0))), (100, quad(4, (0, 15, 0, 15))),
                   (150, STP)], rows)
    track = track_from_blocks([(S, None, payload)], PRIVATE)
    assert times(track) == [(S, S + ticks_ns(150))]


def test_change_of_a_transparent_value_color_has_the_same_key(monkeypatch) -> None:
    calls = []
    original = vobsub_mod.decode_indices
    monkeypatch.setattr(vobsub_mod, "decode_indices", lambda *args: calls.append(args) or original(*args))
    payload = spu([(0, STA + COLORS + quad(4, (0, 15, 15, 0))), (50, quad(3, (0, 1, 2, 2))), (100, STP)])
    track = track_from_blocks([(S, None, payload)], PRIVATE)
    assert times(track) == [(S, S + ticks_ns(100))] and len(calls) == 1  # même image ; zone décodée une fois
    unused = spu([(0, STA + COLORS + OPAQUE), (50, quad(3, (0, 1, 2, 0))), (100, STP)], [[0, 1], [1, 1]])
    assert times(track_from_blocks([(S, None, unused)], PRIVATE)) == [(S, S + ticks_ns(100))]
    assert len(calls) == 2  # une zone par paquet, quel que soit le nombre d'états


def test_chg_colcon_changes_colors_and_contrasts_by_band_and_column() -> None:
    rows = [[1] * 8 for _ in range(4)]
    bands = colcon([(501, 502, [(103, (0, 3, 3, 3), (0, 15, 15, 15)), (106, (0, 1, 1, 1), (0, 0, 0, 0))])])
    payload = spu([(0, STA + COLORS + OPAQUE + bands), (90, STP)], rows)
    (state,) = track_from_blocks([(S, None, payload)], PRIVATE).states
    assert len(state.colcon) == 1 and state.complete
    with rendered(state) as image:
        alpha, red, blue = image.rgba[..., 3], image.rgba[..., 0], image.rgba[..., 2]
        assert alpha[0].tolist() == [255] * 8 and blue[0].tolist() == [255] * 8      # ligne 500 : hors bande
        assert blue[1].tolist() == [255] * 3 + [0] * 3 + [0, 0]                        # jaune de la colonne 103
        assert alpha[1].tolist() == [255] * 6 + [0, 0] and red[1, 3] == 255            # colonne 106 transparente
        assert alpha[3].tolist() == [255] * 8 and blue[3].tolist() == [255] * 8      # ligne 503 : hors bande
    other = spu([(0, STA + COLORS + OPAQUE), (90, STP)], rows)
    assert state.key != track_from_blocks([(S, None, other)], PRIVATE).states[0].key


def test_unreadable_chg_colcon_is_ignored_and_marks_the_state_incomplete() -> None:
    broken = bytes([7, 0, 6]) + (1 << 16 | 1 << 12 | 2).to_bytes(4, "big")  # PX_CTLI annoncé, absent, sans fin
    payload = spu([(0, STA + COLORS + OPAQUE + broken), (90, STP)])
    track = track_from_blocks([(S, None, payload)], PRIVATE)
    assert any("CHG_COLCON illisible" in warning for warning in track.warnings)
    assert not track.states[0].complete and track.states[0].colcon == ()
    assert any("image incomplète" in warning for warning in track.warnings)


# ── Fins ────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_end_follows_stop_then_block_duration_then_default_duration_then_next_packet() -> None:
    stop, open_ = shown(), shown(None)
    assert times(track_from_blocks([(S, S // 2, stop)], PRIVATE)) == [(S, S + ticks_ns(180))]
    assert times(track_from_blocks([(S, S // 2, open_)], PRIVATE, default_duration_ns=S)) == [(S, S + S // 2)]
    assert times(track_from_blocks([(S, None, open_)], PRIVATE, default_duration_ns=S)) == [(S, 2 * S)]
    moved = shown(x=300)
    assert times(track_from_blocks([(S, None, open_), (3 * S, None, moved)], PRIVATE)) == [
        (S, 3 * S), (3 * S, 3 * S + ticks_ns(180))]
    assert times(track_from_blocks([(S, None, stop), (S + S // 2, None, moved)], PRIVATE)) == [
        (S, S + S // 2), (S + S // 2, S + S // 2 + ticks_ns(180))]  # paquet suivant avant STP_DSP


def test_last_open_state_gets_a_finite_observation_end_for_the_cues() -> None:
    track = track_from_blocks([(S, None, shown(None))], PRIVATE)
    assert times(track) == [(S, None)]
    cues = state_cues(track, track_key="vob")
    assert [(cue.start_ms, cue.end_ms, cue.image, cue.cue_id) for cue in cues] == [
        (1000, 6000, track.states[0].key, ("vob", 0))]
    assert state_cues(track, origin_ns=S // 2, observation_end_ms=20_000)[0].end_ms == 20_000
    closed = track_from_blocks([(S, None, shown())], PRIVATE)
    (cue,) = state_cues(closed, origin_ns=S // 4)
    assert (cue.start_ms, cue.end_ms) == (750, 750 + ticks_ns(180) / 1e6)


def test_packet_without_start_command_is_shown_from_its_time() -> None:
    payload = spu([(0, COLORS + OPAQUE), (90, STP)])
    assert times(track_from_blocks([(S, None, payload)], PRIVATE)) == [(S, S + ticks_ns(90))]


def test_colors_and_contrasts_are_taken_from_the_previous_packet() -> None:
    first = shown()
    second = spu([(0, STA), (90, STP)], x=300)
    track = track_from_blocks([(S, None, first), (5 * S, None, second)], PRIVATE)
    assert [state.packets for state in track.states] == [(0,), (0, 1)]
    with rendered(track.states[1]) as image:
        assert image.rgba[0, 1].tolist() == [255, 255, 255, 255]


def test_non_increasing_delays_are_applied_in_delay_order_with_a_warning() -> None:
    payload = spu([(90, STP), (0, head() + STA + COLORS + OPAQUE)], geometry=False)
    track = track_from_blocks([(S, None, payload)], PRIVATE)
    assert times(track) == [(S, S + ticks_ns(90))]
    assert any("délais non croissants" in warning for warning in track.warnings)


def test_one_line_area_or_transparent_values_show_nothing() -> None:
    flat = spu([(0, STA + COLORS + OPAQUE), (90, STP)], [[1, 1, 1, 1]])
    clear = spu([(0, STA + COLORS + quad(4, (0, 0, 0, 0))), (90, STP)])
    assert track_from_blocks([(S, None, flat), (2 * S, None, clear)], PRIVATE).states == ()


def test_identical_images_of_contiguous_packets_are_merged() -> None:
    track = track_from_blocks([(S, None, shown(None)), (2 * S, None, shown())], PRIVATE)
    assert times(track) == [(S, 2 * S + ticks_ns(180))] and track.states[0].packets == (0, 1)


def _padded(rows, margin: int) -> list[list[int]]:
    """``rows`` entourées de ``margin`` pixels de valeur 0 (transparente avec :data:`OPAQUE`)."""
    width = len(rows[0]) + 2 * margin
    return [[0] * width] * margin + [[0] * margin + row + [0] * margin for row in rows] + [[0] * width] * margin


def test_same_pixels_from_other_values_or_with_transparent_margins_have_the_same_key() -> None:
    swapped = [[{1: 3, 3: 1}.get(value, value) for value in row] for row in GLYPH]
    other_values = spu([(0, STA + quad(3, (0, 3, 2, 1)) + OPAQUE), (180, STP)], swapped)
    margins = spu([(0, STA + COLORS + OPAQUE), (180, STP)], _padded(GLYPH, 3), x=97, y=497)
    track = track_from_blocks([(S, None, shown()), (4 * S, None, other_values), (7 * S, None, margins)], PRIVATE)
    first, second, third = track.states
    assert first.key == second.key == third.key and third.bounds() == (97, 497, 109, 507)
    with rendered(first) as one, rendered(third) as padded:
        assert np.array_equal(one.rgba, padded.rgba[3:-3, 3:-3]) and not padded.rgba[:3].any()
    contiguous = track_from_blocks([(S, None, shown(None)), (2 * S, None, margins)], PRIVATE)
    assert times(contiguous) == [(S, 2 * S + ticks_ns(180))] and contiguous.states[0].packets == (0, 1)
    moved = track_from_blocks([(S, None, shown(None)), (2 * S, None, shown(x=101))], PRIVATE)
    assert len(moved.states) == 2 and moved.states[0].key != moved.states[1].key


def test_the_position_follows_the_opaque_pixels_of_the_area() -> None:
    # plan 720 × 576 (milieu 288) : encre sur les lignes 270 à 279, 60 lignes transparentes de plus (zone 270 à 339)
    rows = [[1, 1, 1, 1]] * 10 + [[0, 0, 0, 0]] * 60
    payload = spu([(0, STA + COLORS + OPAQUE), (180, STP)], rows, y=270)
    (state,) = track_from_blocks([(S, None, payload)], PRIVATE).states
    assert (state.ink_rows, state.bounds()[3], state.position) == ((270, 280), 340, "top")
    assert [cue.position for cue in state_cues(track_from_blocks([(S, None, payload)], PRIVATE))] == ["top"]
    (unverified,) = track_from_blocks([(S, None, payload)], PRIVATE, budget=DecodeBudget(0)).states
    assert (unverified.complete, unverified.ink_rows, unverified.position) == (False, None, "bottom")  # zone


def test_unverified_states_are_never_merged_and_have_no_signature() -> None:
    blocks = [(S, None, shown(None)), (2 * S, None, shown())]
    track = track_from_blocks(blocks, PRIVATE, budget=DecodeBudget(0))
    assert [(state.start_ns, state.complete) for state in track.states] == [(S, False), (2 * S, False)]
    assert any("sans décodage (budget refusé)" in warning for warning in track.warnings)
    assert sum("image incomplète" in warning for warning in track.warnings) == 2
    assert state_signature(track.states[0]) is None
    with rendered(track.states[0]) as image:  # rendu possible pour l'aperçu
        assert image.rgba is not None


def test_colors_set_before_a_refused_packet_are_kept_like_dvdsubdec() -> None:
    refused = spu([(0, STA + quad(3, (0, 3, 2, 1)) + b"\x04")])  # SET_CONTR tronquée après SET_COLOR
    later = spu([(0, STA), (180, STP)])  # ni couleurs ni contrastes : registres repris
    track = track_from_blocks([(S, None, shown()), (3 * S, None, refused), (5 * S, None, later)], PRIVATE)
    assert any("commande tronquée" in warning and "paquet ignoré" in warning for warning in track.warnings)
    first, second = track.states
    assert (second.colors, second.contrast, second.packets) == ((0, 3, 2, 1), (0, 15, 15, 15), (0, 1, 2))
    assert first.key != second.key
    alone = track_from_blocks([(S, None, shown()), (5 * S, None, later)], PRIVATE)
    assert alone.states[1].colors == (0, 1, 2, 3) and alone.states[1].key == first.key


def test_field_addresses_and_sequence_bounds_follow_dvdsubdec() -> None:
    outside = dspxa(0xFFF0, 8)
    corrected = spu([(0, head()[:7] + outside + head()[7:] + STA + COLORS + OPAQUE), (180, STP)], geometry=False)
    assert len(track_from_blocks([(S, None, corrected)], PRIVATE).states) == 1  # dernières adresses de la séquence
    spoiled = spu([(0, head() + outside + STA + COLORS + OPAQUE)], geometry=False)
    track = track_from_blocks([(S, None, spoiled)], PRIVATE)
    assert track.states == () and any("adresse de champ hors du paquet" in warning for warning in track.warnings)
    short = track_from_blocks([(S, None, shown()[:9])], PRIVATE)
    assert short.states == () and any("paquet tronqué (9 octets)" in warning for warning in short.warnings)
    payload = bytearray(shown(None))
    first = int.from_bytes(payload[2:4], "big")
    payload[first + 2:first + 4] = (len(payload) - 4).to_bytes(2, "big")  # séquence suivante sans commande
    kept = track_from_blocks([(S, None, bytes(payload))], PRIVATE)
    assert times(kept) == [(S, None)] and any("séquence suivante hors du paquet" in warning
                                              for warning in kept.warnings)


def test_a_sequence_inside_the_commands_of_the_previous_one_ends_the_parsing() -> None:
    payload = bytearray(spu([(0, STA + COLORS * 2000 + OPAQUE), (90, STP)]))
    first = int.from_bytes(payload[2:4], "big")
    payload[first + 2:first + 4] = (first + 8).to_bytes(2, "big")  # dans les SET_COLOR : relus à chaque séquence
    warnings: list[str] = []
    assert len(vobsub_mod.parse_spu(bytes(payload), "p", warnings)) == 1
    assert any("dans les commandes de la précédente" in warning for warning in warnings)


def test_block_duration_bounds_a_display_restarted_after_a_stop() -> None:
    payload = spu([(0, STA + COLORS + OPAQUE), (90, STP), (180, STA)])
    stop, again = S + ticks_ns(90), S + ticks_ns(180)
    assert times(track_from_blocks([(S, 4 * S, payload)], PRIVATE)) == [(S, stop), (again, 5 * S)]
    assert times(track_from_blocks([(S, None, payload)], PRIVATE, default_duration_ns=3 * S)) == [
        (S, stop), (again, 4 * S)]
    moved = shown(x=300)
    assert times(track_from_blocks([(S, 4 * S, payload), (4 * S, None, moved)], PRIVATE)) == [
        (S, stop), (again, 4 * S), (4 * S, 4 * S + ticks_ns(180))]
    late = spu([(0, STA + COLORS + OPAQUE), (900, STP)])  # arrêt après la durée du bloc : l'arrêt prime
    assert times(track_from_blocks([(S, 4 * S, late)], PRIVATE)) == [(S, S + ticks_ns(900))]


def test_registers_passed_to_the_next_packet_follow_the_packet_order() -> None:
    blue, yellow = quad(3, (0, 1, 1, 1)), quad(3, (0, 3, 3, 3))
    payload = spu([(90, yellow), (0, head() + STA + blue + OPAQUE), (180, STP)], geometry=False)
    later = spu([(0, STA), (180, STP)], x=300)
    track = track_from_blocks([(S, None, payload), (5 * S, None, later)], PRIVATE)
    assert [state.colors for state in track.states] == [(0, 1, 1, 1), (0, 3, 3, 3), (0, 1, 1, 1)]


def _colcon_raw(body: bytes) -> bytes:
    return bytes([7]) + (len(body) + 2).to_bytes(2, "big") + body


_END = (0x0FFFFFFF).to_bytes(4, "big")


@pytest.mark.parametrize("bands", [
    _colcon_raw(colcon([(501, 502, [(103, (0, 3, 3, 3), (0, 15, 15, 15))])])[3:] + b"\0\0\0\0"),
    colcon([(502, 501, [(103, (0, 3, 3, 3), (0, 15, 15, 15))])]),
    colcon([(501, 502, [(106, (0, 3, 3, 3), (0, 15, 15, 15)), (103, (0, 1, 1, 1), (0, 15, 15, 15))])]),
    colcon([(501, 502, [(103, (0, 3, 3, 3), (0, 15, 15, 15)), (103, (0, 1, 1, 1), (0, 15, 15, 15))])]),
    colcon([(501, 502, [(0x1064, (0, 3, 3, 3), (0, 15, 15, 15))])]),
    colcon([(501 | 0x1000, 502, [(103, (0, 3, 3, 3), (0, 15, 15, 15))])]),
    colcon([(501, 503, [(103, (0, 3, 3, 3), (0, 15, 15, 15))]), (503, 504, [(103, (0, 1, 1, 1), (0, 15, 15, 15))])]),
    colcon([(503, 504, [(103, (0, 3, 3, 3), (0, 15, 15, 15))]), (501, 502, [(103, (0, 1, 1, 1), (0, 15, 15, 15))])]),
], ids=["fin-suivie-de-donnees", "lignes-inversees", "colonnes-decroissantes", "colonnes-egales", "colonne-reservee",
        "ligne-reservee", "bandes-chevauchantes", "bandes-decroissantes"])
def test_inconsistent_chg_colcon_marks_the_state_incomplete(bands) -> None:
    track = track_from_blocks([(S, None, spu([(0, STA + COLORS + OPAQUE + bands), (90, STP)]))], PRIVATE)
    assert any("CHG_COLCON illisible" in warning for warning in track.warnings)
    assert not track.states[0].complete


def test_several_bands_then_their_removal() -> None:
    rows = [[1] * 8 for _ in range(4)]
    bands = colcon([(500, 500, [(100, (0, 3, 3, 3), (0, 15, 15, 15))]),
                    (502, 503, [(104, (0, 2, 2, 2), (0, 15, 15, 15))])])
    payload = spu([(0, STA + COLORS + OPAQUE + bands), (90, _colcon_raw(_END)), (180, STP)], rows)
    first, second = track_from_blocks([(S, None, payload)], PRIVATE).states
    assert len(first.colcon) == 2 and second.colcon == () and first.key != second.key
    with rendered(first) as image:
        blue = image.rgba[..., 2]
        assert blue[0].tolist() == [0] * 8 and blue[1].tolist() == [255] * 8  # ligne 500 jaune, 501 blanche
        assert blue[2].tolist() == [255] * 4 + [128] * 4                      # gris à partir de la colonne 104
    with rendered(second) as image:
        assert image.rgba[..., 2].tolist() == [[255] * 8] * 4


def test_bands_are_mapped_once_for_all_the_states_that_share_them(monkeypatch) -> None:
    calls = []
    original = vobsub_mod._band_map
    monkeypatch.setattr(vobsub_mod, "_band_map", lambda *args: calls.append(1) or original(*args))
    rows = [[1] * 8 for _ in range(4)]
    bands = colcon([(500 + k, 500 + k, [(100 + k, (0, 3, 3, 3), (0, 15, 15, 15))]) for k in range(3)])
    sequences = [(0, STA + COLORS + OPAQUE + bands)]
    sequences += [(10 * k, quad(3, (0, 1 + k % 2, 2, 3))) for k in range(1, 60)] + [(700, STP)]
    track = track_from_blocks([(S, None, spu(sequences, rows))], PRIVATE)
    assert len(track.states) == 60 and len(calls) == 1
    assert len({state.key for state in track.states}) == 2 and track.states[0].colcon.opaque


def test_palette_is_read_like_ff_dvdsub_parse_palette() -> None:
    values = ", ".join(["0x00ff00", "FFFFFF"] + ["10"] * 14)
    assert parse_codec_private(f"palette: {values}\n".encode()).palette == (0x00FF00, 0xFFFFFF) + (0x10,) * 14
    wide = parse_codec_private(("palette: 1234567," + " 0" * 15).encode()).palette
    assert wide is not None and wide[0] == 0x234567
    warnings: list[str] = []
    assert parse_codec_private(b"palette: 000000 zz ffffff" + b" 0" * 14, warnings).palette is None
    assert "palette incomplète (1 couleurs)" in warnings[0]
    negative = parse_codec_private(("palette: -10000000000000000," + " 0" * 15).encode()).palette
    assert negative is not None and negative[0] == 0xFFFFFF  # saturé avant le signe, comme strtoul
    assert parse_codec_private(b"palette: 1 2\n" + PRIVATE[PRIVATE.index(b"palette"):]).palette == PALETTE
    assert parse_codec_private(PRIVATE + b"palette: 1 2\n").palette is None  # dernière ligne retenue
    assert parse_codec_private(b"size: " + b"9" * 5000 + b"x480\n").size is None
    assert parse_codec_private(b"size: 000720x0480\n").size == (720, 480)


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


def test_image_keys_stay_within_their_reservation_and_a_zero_budget_reads_without_decoding() -> None:
    top, bottom = bytes([0, 1]) * 2048, bytes([0, 1]) * 2048  # 4 096 lignes pleines (code « fin de ligne »)
    body = darea(0, 0, 4095, 4095) + dspxa(4, 4 + len(top)) + STA + COLORS + OPAQUE + b"\xff"
    second = quad(3, (0, 2, 2, 2)) + b"\xff"
    position = 4 + len(top) + len(bottom)
    following = position + 4 + len(body)
    control = (0).to_bytes(2, "big") + following.to_bytes(2, "big") + body
    control += (50).to_bytes(2, "big") + following.to_bytes(2, "big") + second
    payload = (position + len(control)).to_bytes(2, "big") + position.to_bytes(2, "big") + top + bottom + control
    private = PRIVATE.replace(b"720x576", b"4096x4096")
    budget = _RecordingBudget()
    with _traced() as peak:
        track = track_from_blocks([(S, None, payload)], private, budget=budget)
    assert [(state.complete, state.ink_rows) for state in track.states] == [(True, (0, 4096))] * 2
    assert budget.used == 0 and peak[0] <= budget.peak + 4 * len(payload) + 64 * 1024
    with _traced() as peak:
        tiny = track_from_blocks([(S, None, payload)], private, budget=DecodeBudget(0))
    assert [state.complete for state in tiny.states] == [False, False] and peak[0] <= 4 * len(payload) + 64 * 1024



class _CountingHashlib:
    """``hashlib`` dont ``sha256`` compte ses appels."""

    def __init__(self) -> None:
        self.sha256_calls = 0
        self.hashed: list[int] = []
        self.data: list = []

    def __getattr__(self, name: str):
        return getattr(hashlib, name)

    def sha256(self, data=b""):
        self.sha256_calls += 1
        self.hashed.append(len(data))
        self.data.append(data)
        return hashlib.sha256(data)


def test_unverified_states_of_a_packet_hash_its_content_once(monkeypatch) -> None:
    counting = _CountingHashlib()
    monkeypatch.setattr(vobsub_mod, "hashlib", counting)
    sequences = [(0, STA + COLORS + OPAQUE)] + [(k, quad(3, (0, 1 + k % 2, 2, 3))) for k in range(1, 400)]
    payload = spu(sequences)
    track = track_from_blocks([(S, None, payload + b"\xaa" * 100)], PRIVATE, budget=DecodeBudget(0))
    assert len(track.states) == 400 and not any(state.complete for state in track.states)
    assert counting.hashed == [len(payload)]  # une fois, sur la taille SPU déclarée


def test_packet_bytes_are_read_through_views_of_the_payload(monkeypatch) -> None:
    seen = []
    original = vobsub_mod._nibbles
    monkeypatch.setattr(vobsub_mod, "_nibbles", lambda data: seen.append(data) or original(data))
    counting = _CountingHashlib()
    monkeypatch.setattr(vobsub_mod, "hashlib", counting)
    payload = shown() + b"\xaa" * 10
    (state,) = track_from_blocks([(S, None, payload)], PRIVATE).states
    with rendered(state) as image:
        assert image.rgba is not None
    views = seen + counting.data
    assert len(seen) == 2 and len(counting.data) == 1  # clés, rendu ; empreinte du paquet
    assert all(isinstance(view, memoryview) and view.obj is payload for view in views)


def test_many_areas_of_a_packet_share_its_nibbles_and_visit_only_their_bands(monkeypatch) -> None:
    nibbles = []
    original = vobsub_mod._nibbles
    monkeypatch.setattr(vobsub_mod, "_nibbles", lambda data: nibbles.append(1) or original(data))
    visits, mapping = [0], [False]

    class _Counted(vobsub_mod.ColconBands):
        """Bandes dont chaque lecture pendant leur projection est comptée (indice ou parcours)."""

        def __getitem__(self, index):
            visits[0] += mapping[0]
            return super().__getitem__(index)

        def __iter__(self):
            for band in super().__iter__():
                visits[0] += mapping[0]
                yield band

    def band_map(*args):
        mapping[0] = True
        try:
            return original_map(*args)
        finally:
            mapping[0] = False

    original_map = vobsub_mod._band_map
    monkeypatch.setattr(vobsub_mod, "ColconBands", _Counted)
    monkeypatch.setattr(vobsub_mod, "_band_map", band_map)
    far = [(k, k, [(0, (0, 3, 3, 3), (0, 15, 15, 15))]) for k in range(150)]
    far += [(600 + k, 600 + k, [(0, (0, 3, 3, 3), (0, 15, 15, 15))]) for k in range(150)]
    width, height = len(GLYPH[0]), len(GLYPH)
    sequences = [(0, STA + COLORS + OPAQUE + colcon(far))]
    sequences += [(k, darea(2 * k, 500, 2 * k + width - 1, 500 + height - 1)) for k in range(1, 200)]
    track = track_from_blocks([(S, None, spu(sequences, x=0))], PRIVATE)
    assert len({state.area for state in track.states}) == 200 and all(state.complete for state in track.states)
    assert len(nibbles) == 1 and visits[0] <= 200  # une bande examinée par zone au plus


class _CheckedBudget(DecodeBudget):
    """Budget qui relève, à chaque changement de réservation, le dépassement du pic réel (tracemalloc) sur les octets
    réservés depuis le changement précédent."""

    def __init__(self) -> None:
        super().__init__()
        self.base: int | None = None
        self.excess = 0

    def _check(self) -> None:
        assert self.base is not None
        self.excess = max(self.excess, tracemalloc.get_traced_memory()[1] - self.base - self.used)
        tracemalloc.reset_peak()

    @contextmanager
    def reserve(self, size: int):
        if self.base is not None:
            self._check()
        with super().reserve(size):
            top = self.base is None
            if top:
                tracemalloc.reset_peak()
                self.base = tracemalloc.get_traced_memory()[0]
            try:
                yield
            finally:
                self._check()
                if top:
                    self.base = None


def test_a_large_packet_with_trailing_bytes_stays_within_each_reservation() -> None:
    top, bottom = field(GLYPH[0::2]), field(GLYPH[1::2])
    filler = bytes(60_000)  # données inutilisées dans le paquet
    position = 4 + len(top) + len(bottom) + len(filler)
    body = head() + STA + COLORS + OPAQUE + b"\xff"
    control = (0).to_bytes(2, "big") + position.to_bytes(2, "big") + body
    payload = (position + len(control)).to_bytes(2, "big") + position.to_bytes(2, "big") + top + bottom + filler
    payload += control + b"\xaa" * 60_000  # octets au-delà de la taille SPU
    budget = _CheckedBudget()
    with _traced():
        track = track_from_blocks([(S, None, payload)], PRIVATE, budget=budget)
    assert [state.complete for state in track.states] == [True]
    assert budget.excess <= 16 * 1024


def test_rendering_of_short_runs_stays_within_its_reservation() -> None:
    rows = [[1 + (x + y) % 2 for x in range(256)] for y in range(200)]  # répétitions d'un pixel : 51 200 codes
    (state,) = track_from_blocks([(S, None, spu([(0, STA + COLORS + OPAQUE), (90, STP)], rows, x=0, y=0))],
                                 PRIVATE).states
    with _traced() as peak:
        with rendered(state) as image:
            assert image.rgba is not None and image.rgba[0, :2, 2].tolist() == [255, 128]
    assert peak[0] <= vobsub_mod.render_cost(state) + 64 * 1024


def test_rendering_with_many_bands_stays_within_its_reservation() -> None:
    top = bottom = bytes([0, 1]) * 256  # 512 lignes pleines
    columns = [(34 * j, (0, 3, 3, 3) if j % 2 else (0, 2, 2, 2), (0, 15, 15, 15)) for j in range(15)]
    bands = colcon([(10 * k, 10 * k + 3, columns) for k in range(50)])
    body = darea(0, 0, 511, 511) + dspxa(4, 4 + len(top)) + STA + COLORS + OPAQUE + bands + b"\xff"
    position = 4 + len(top) + len(bottom)
    control = (0).to_bytes(2, "big") + position.to_bytes(2, "big") + body
    payload = (position + len(control)).to_bytes(2, "big") + position.to_bytes(2, "big") + top + bottom + control
    (state,) = track_from_blocks([(S, None, payload)], PRIVATE.replace(b"720x576", b"512x512")).states
    assert state.complete and len(state.colcon) == 50
    with _traced() as peak:
        with rendered(state) as image:
            assert image.rgba is not None and image.rgba[10, 40].tolist() == [255, 255, 0, 255]
    assert peak[0] <= vobsub_mod.render_cost(state) + 64 * 1024


# ── Paquets invalides ───────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("mutate, message", [
    (lambda data: data[:3], "paquet tronqué"),
    (lambda data: data[:-1], "paquet tronqué"),
    (lambda data: b"\0\0" + data[2:], "HD"),
    (lambda data: data[:2] + (len(data)).to_bytes(2, "big") + data[4:], "séquence de contrôle hors du paquet"),
    (lambda data: data.replace(head(), head()[:-4] + b"\xff\xf0\0\x08"), "adresse de champ hors du paquet"),
    (lambda data: (len(data) - 1).to_bytes(2, "big") + data[2:-2] + b"\x04", "commande tronquée"),
], ids=["sans-en-tete", "taille-plus-grande", "hd", "sequence-hors", "adresse-hors", "commande-tronquee"])
def test_invalid_packets_are_ignored_with_a_warning(mutate, message) -> None:
    good = shown()
    assert head() in good
    track = track_from_blocks([(S, None, shown(None)), (3 * S, None, mutate(good))], PRIVATE)
    assert any(message in warning and "paquet ignoré" in warning for warning in track.warnings)
    assert times(track) == [(S, None)]  # le paquet ignoré ne coupe pas l'état précédent


def test_backward_pointer_and_unknown_command_end_the_parsing_with_a_warning() -> None:
    payload = bytearray(spu([(0, STA + COLORS + OPAQUE), (90, STP)]))
    first = int.from_bytes(payload[2:4], "big")
    payload[first + 2:first + 4] = (first - 1).to_bytes(2, "big")
    track = track_from_blocks([(S, None, bytes(payload))], PRIVATE)
    assert any("en arrière" in warning for warning in track.warnings) and times(track) == [(S, None)]
    unknown = spu([(0, STA + COLORS + OPAQUE + b"\x09" + STP)])
    track = track_from_blocks([(S, None, unknown)], PRIVATE)
    assert any("0x09 inconnue" in warning for warning in track.warnings) and times(track) == [(S, None)]


def test_registers_written_after_an_unreadable_image_are_still_passed_on() -> None:
    payload = bytearray(spu([(0, STA + COLORS + OPAQUE), (90, quad(3, (0, 3, 3, 3))), (180, STP)]))
    payload[4], payload[5] = 0x0F, 0xF0  # RLE illisible : dvdsubdec s'arrêterait à la première séquence
    later = spu([(0, STA), (180, STP)], x=300)
    track = track_from_blocks([(S, None, bytes(payload)), (5 * S, None, later)], PRIVATE)
    assert track.states[-1].colors == (0, 3, 3, 3)  # choix : validité du RLE connue au décodage seulement


def test_invalid_rle_is_not_rendered() -> None:
    payload = bytearray(shown())
    payload[4], payload[5] = 0x0F, 0xF0  # code 12 bits : 63 pixels de la valeur 3 sur une ligne de 6
    (state,) = track_from_blocks([(S, None, bytes(payload))], PRIVATE).states
    with rendered(state) as image:
        assert image.rgba is None and "hors de la ligne" in image.warnings[0]
    assert state_signature(state) is None


# ── Palette, plan, budget ───────────────────────────────────────────────────────────────────────────────────────
def test_codec_private_without_palette_uses_the_grey_levels_of_dvdsubdec() -> None:
    warnings: list[str] = []
    params = parse_codec_private(b"size: 720x480\npalette: 000000, ffffff\n", warnings)
    assert params == vobsub_mod.VobSubParams((720, 480), None) and "palette incomplète" in warnings[0]
    table = effective_table((0, 1, 2, 3), (0, 15, 15, 8), None)  # trois couleurs opaques : niveaux 0, 0x80, 0xFF
    assert table.tolist() == [[0, 0, 0, 0], [0, 0, 0, 255], [127, 127, 127, 255], [254, 254, 254, 136]]
    shared = effective_table((0, 5, 5, 6), (0, 15, 8, 15), None)  # même couleur : même gris, alpha propre
    assert shared[1, :3].tolist() == shared[2, :3].tolist() == [0, 0, 0] and shared[2, 3] == 136
    assert shared[3].tolist() == [254, 254, 254, 255]


def test_plane_without_size_and_area_beyond_the_plane() -> None:
    (state,) = track_from_blocks([(S, None, shown(y=500))], b"").states
    assert state.plane == (720, 576) and state.palette is None
    (low,) = track_from_blocks([(S, None, shown(y=300))], b"").states
    assert low.plane == (720, 480)
    (wide,) = track_from_blocks([(S, None, shown(x=716))], PRIVATE).states
    assert wide.bounds() == (716, 500, 720, 504)
    with rendered(wide) as image:
        assert image.rgba.shape == (4, 4, 4)


def test_rendering_is_reserved_on_the_budget_and_released() -> None:
    (state,) = track_from_blocks([(S, None, shown())], PRIVATE).states
    budget = DecodeBudget()
    with rendered(state, budget=budget) as image:
        assert image.rgba is not None and budget.used == vobsub_mod.render_cost(state)
    assert budget.used == 0
    small = DecodeBudget(100)
    with rendered(state, budget=small) as image:
        assert image.rgba is None and "non rendue" in image.warnings[0]
    assert small.used == 0
    signature = state_signature(state)
    assert signature is not None and signature.pixels == (6, 4)



def test_budget_is_released_after_an_rle_error_and_after_an_exception_of_the_consumer() -> None:
    payload = bytearray(shown())
    payload[4], payload[5] = 0x0F, 0xF0  # répétition au-delà de la ligne
    (broken,) = track_from_blocks([(S, None, bytes(payload))], PRIVATE).states
    budget = DecodeBudget()
    with rendered(broken, budget=budget) as image:
        assert image.rgba is None
    assert budget.used == 0
    (state,) = track_from_blocks([(S, None, shown())], PRIVATE).states
    with pytest.raises(KeyError):
        with rendered(state, budget=budget):
            raise KeyError("consommateur")
    assert budget.used == 0


def test_rle_codes_at_their_length_boundaries_written_as_bytes() -> None:
    line = bytes.fromhex("D123F0410FE01030")  # 3, 4, 15, 16, 63, 64 pixels ; 15 quartets : ligne complétée
    expected = [1] * 3 + [2] * 4 + [3] * 15 + [1] * 16 + [2] * 63 + [3] * 64
    area, top, bottom = (11, 501, 11 + len(expected) - 1, 503), line * 2, line  # trois lignes, colonne impaire
    payload = (4 + len(top) + len(bottom)).to_bytes(2, "big") + b"\0\0" + top + bottom  # champs seuls
    assert decode_indices(payload, area, (4, 4 + len(top))).tolist() == [expected] * 3

# ── Matroska ────────────────────────────────────────────────────────────────────────────────────────────────────
def _el(element_id: int, payload: bytes) -> bytes:
    raw_id = element_id.to_bytes((element_id.bit_length() + 7) // 8, "big")
    return raw_id + (len(payload) | (1 << 56)).to_bytes(8, "big") + payload


def _uint(element_id: int, value: int) -> bytes:
    return _el(element_id, value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big"))


def _mkv(path: Path, blocks, *, codec="S_VOBSUB", private=PRIVATE, zlib_frames=False, default_ms=None) -> None:
    track = _uint(0xD7, 1) + _uint(0x73C5, 1) + _uint(0x83, 0x11) + _el(0x86, codec.encode())
    if default_ms is not None:
        track += _uint(0x23E383, round(default_ms * 1_000_000))
    if zlib_frames:
        track += _el(0x63A2, zlib.compress(private))
        compression = _el(0x5034, _uint(0x4254, 0))
        track += _el(0x6D80, _el(0x6240, _uint(0x5031, 0) + _uint(0x5032, 3) + compression))
    else:
        track += _el(0x63A2, private)
    clusters = b""
    for time_ms, duration_ms, payload in blocks:
        if isinstance(payload, tuple):  # frames de même taille, laçage fixe
            assert len({len(frame) for frame in payload}) == 1
            group = _el(0xA1, bytes([0x81, 0, 0, 0x04, len(payload) - 1]) + b"".join(payload))
        else:
            data = zlib.compress(payload) if zlib_frames else payload
            group = _el(0xA1, bytes([0x81, 0, 0, 0]) + data)
        if duration_ms is not None:
            group += _uint(0x9B, duration_ms)
        clusters += _el(0x1F43B675, _uint(0xE7, time_ms) + _el(0xA0, group))
    info = _el(0x1549A966, _uint(0x2AD7B1, 1_000_000))
    ebml = _el(0x1A45DFA3, _el(0x4282, b"matroska") + _uint(0x4287, 4) + _uint(0x4285, 2))
    path.write_bytes(ebml + _el(0x18538067, info + _el(0x1654AE6B, _el(0xAE, track)) + clusters))


def test_matroska_track_with_zlib_frames_and_private_is_read_like_its_blocks(tmp_path) -> None:
    blocks = [(1000, None, shown()), (4000, 1500, shown(None, x=300))]
    path = tmp_path / "vob.mkv"
    _mkv(path, blocks, zlib_frames=True)
    track = read_vobsub(path)
    expected = track_from_blocks([(t * 1_000_000, None if d is None else d * 1_000_000, p) for t, d, p in blocks],
                                 PRIVATE)
    assert track.warnings == () and track.params == expected.params
    assert [(s.start_ns, s.end_ns, s.key) for s in track.states] == [(s.start_ns, s.end_ns, s.key)
                                                                       for s in expected.states]
    assert times(track) == [(S, S + ticks_ns(180)), (4 * S, int(5.5 * S))]


def test_laced_frames_are_dated_like_matroskadec(tmp_path) -> None:
    pair = (shown(None), shown(None, x=300))
    path = tmp_path / "lace.mkv"
    _mkv(path, [(1000, 4000, pair)])
    assert times(read_vobsub(path)) == [(S, 3 * S), (3 * S, 5 * S)]
    _mkv(path, [(1000, None, pair)])
    track = read_vobsub(path)
    assert times(track) == [(S, None)] and any("lacée(s)" in warning for warning in track.warnings)


def test_laced_durations_are_split_in_matroska_units_like_matroskadec(tmp_path) -> None:
    pair = (shown(None), shown(None, x=300))
    path = tmp_path / "lace.mkv"
    _mkv(path, [(1000, 4001, pair)])  # 4 001 ms en deux : 2 000 puis 2 001
    assert times(read_vobsub(path)) == [(S, 3 * S), (3 * S, 5 * S + 1_000_000)]
    _mkv(path, [(1000, None, pair)], default_ms=1500)  # DefaultDuration × frames
    assert times(read_vobsub(path)) == [(S, 2 * S + S // 2), (2 * S + S // 2, 4 * S)]
    _mkv(path, [(1000, 1, pair), (9000, None, shown(None, x=500))])  # première part nulle : suite non datée
    track = read_vobsub(path)
    assert times(track) == [(S, 9 * S), (9 * S, None)] and any("non datée" in warning for warning in track.warnings)
    _mkv(path, [(1000, 0, shown(None))], default_ms=1500)  # durée nulle = absente
    assert times(read_vobsub(path)) == [(S, 2 * S + S // 2)]
    _mkv(path, [(1000, None, pair)], default_ms=1.9)  # 3,8 ms arrondis au plus proche (av_rescale_q) : 4 ms
    ms = 1_000_000
    assert times(read_vobsub(path)) == [(S, S + 2 * ms), (S + 2 * ms, S + 4 * ms)]
    assert times(track_from_blocks([(S, 0, shown(None))], PRIVATE, default_duration_ns=S)) == [(S, 2 * S)]


def test_matroska_other_codec_and_cancellation_are_refused(tmp_path) -> None:
    text = tmp_path / "texte.mkv"
    _mkv(text, [(1000, None, b"Salut")], codec="S_TEXT/UTF8", private=b"")
    with pytest.raises(VobSubReadError, match="pas de sous-titres VobSub"):
        read_vobsub(text)
    plain = tmp_path / "vob.mkv"
    _mkv(plain, [(1000, None, shown())])
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(SubtitleSyncError, match="annulée"):
        read_vobsub(plain, cancel_event=cancel)
