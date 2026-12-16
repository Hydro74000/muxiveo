"""Recalage VobSub : un paquet SPU autonome par morceau, relu par la lecture B3 (instants, clés, rendu)."""
from __future__ import annotations

import numpy as np
import pytest

from core.subtitles.bitmap_retime import MAX_SPU_TICKS, VobSubRetimeError, retime_vobsub
from core.subtitles.vobsub import rendered, track_from_blocks
from core.workflows.cadence import CadenceMismatch, CadenceType
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests.test_subtitles_vobsub import (
    COLORS, FSTA, OPAQUE, PRIVATE, STA, STP, S, colcon, darea, dspxa, field, quad, shown, spu, ticks_ns,
)
from tests.test_subtitles_vobsub import GLYPH as ROWS

MS = 1_000_000


def at(seconds: float) -> int:
    return round(seconds * S)


def track(*blocks):
    """Paquets ``(instant s, charge[, durée s])`` → piste lue par B3."""
    return track_from_blocks([(at(time_s), at(rest[0]) if rest else None, payload)
                              for time_s, payload, *rest in blocks], PRIVATE)


def reread(result):
    return track_from_blocks([(packet.time_ns, packet.duration_ns, packet.payload()) for packet in result.packets],
                             PRIVATE)


def spans(vobsub_track) -> list[tuple[int, int | None, str]]:
    return [(state.start_ns, state.end_ns, state.key) for state in vobsub_track.states]


def segments(*points: tuple[float, float]) -> SyncCalibration:
    return SyncCalibration(tuple(SyncSegment(start, shift) for start, shift in points))


CADENCE = SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=CadenceMismatch(CadenceType.CUSTOM, 24.0, 30.0, 0.8))


def same_image(first, second) -> None:
    with rendered(first) as expected, rendered(second) as image:
        assert (image.x, image.y) == (expected.x, expected.y)
        assert np.array_equal(image.rgba, expected.rgba)


def test_a_piece_on_the_spu_grid_gives_the_packet_written_by_hand() -> None:
    source = track((1.0, shown(180)))
    result = retime_vobsub(source, SyncCalibration.linear(500))
    (packet,) = result.packets
    assert (packet.time_ns, packet.duration_ns, packet.stop_ticks) == (at(1.5), ticks_ns(180), 180)
    payload = shown(180)
    size = int.from_bytes(payload[:2], "big")
    start = size  # anciennes commandes gardées, inertes : nouvelles séquences à la suite
    commands = (STA + quad(3, (0, 1, 2, 3)) + quad(4, (0, 15, 15, 15)) + darea(100, 500, 105, 503)
                + dspxa(4, 4 + len(field(ROWS[0::2]))) + b"\xff")
    stop = start + 4 + len(commands)
    control = (0).to_bytes(2, "big") + stop.to_bytes(2, "big") + commands
    control += (180).to_bytes(2, "big") + stop.to_bytes(2, "big") + STP + b"\xff"
    expected = (start + len(control)).to_bytes(2, "big") + start.to_bytes(2, "big") + payload[4:size] + control
    assert packet.payload() == expected
    again = reread(result)
    assert spans(again) == [(at(1.5), at(1.5) + ticks_ns(180), source.states[0].key)]
    same_image(source.states[0], again.states[0])


def test_a_delayed_start_begins_the_packet_at_the_shown_instant() -> None:
    source = track((1.0, spu([(45, STA + COLORS + OPAQUE), (180, STP)])))
    assert [(state.start_ns, state.end_ns) for state in source.states] == [(S + ticks_ns(45), S + ticks_ns(180))]
    result = retime_vobsub(source, SyncCalibration.linear(0))
    assert [(packet.time_ns, packet.stop_ticks) for packet in result.packets] == [(S + ticks_ns(45), 135)]
    assert spans(reread(result)) == spans(source)


def test_a_visual_change_and_a_cut_in_the_same_spu_meet_without_a_gap() -> None:
    other = quad(3, (0, 3, 2, 1))
    source = track((1.0, spu([(0, STA + COLORS + OPAQUE), (90, other), (180, STP)])))
    first, second = source.states
    result = retime_vobsub(source, segments((0, 0), (1_500, -1_000)))  # source [1,5 s ; 2,5 s) coupée
    assert [(packet.time_ns, packet.stop_ticks) for packet in result.packets] == [(at(1), None), (at(1.5), 48)]
    assert result.packets[0].duration_ns == at(0.5)  # remplacé par le paquet suivant, sans arrêt
    again = reread(result)
    assert spans(again) == [(at(1), at(1.5), first.key), (at(1.5), at(1.5) + ticks_ns(48), second.key)]
    same_image(second, again.states[1])


def test_a_silence_never_receives_part_of_a_piece() -> None:
    source = track((9.0, shown(None)), (12.0, spu([(0, STP)], geometry=False)))
    (state,) = source.states
    result = retime_vobsub(source, segments((0, 0), (10_000, 5_000)))
    again = reread(result)
    assert [(item.start_ns, item.end_ns) for item in again.states] == [(at(9), at(9) + ticks_ns(87)),
                                                                       (at(15), at(15) + ticks_ns(175))]
    assert all(item.end_ns <= bound for item, bound in zip(again.states, (at(10), at(17))))
    assert {item.key for item in again.states} == {state.key}


def test_chg_colcon_of_an_earlier_sequence_is_folded_into_a_later_piece_and_rendered() -> None:
    rows = [[1] * 8 for _ in range(4)]
    bands = colcon([(501, 502, [(103, (0, 3, 3, 3), (0, 15, 15, 15)), (106, (0, 1, 1, 1), (0, 0, 0, 0))])])
    payload = spu([(0, STA + COLORS + OPAQUE + bands), (90, quad(4, (0, 8, 15, 15))), (180, STP)], rows)
    source = track((1.0, payload))
    later = source.states[1]
    assert later.colcon and later.contrast == (0, 8, 15, 15)
    result = retime_vobsub(source, segments((0, 0), (2_200, 4_000)))  # silence dans le second état
    again = reread(result)
    assert [item.key for item in again.states] == [state.key for state in source.states] + [later.key]
    for state in again.states[1:]:
        assert state.colcon == later.colcon
        same_image(later, state)


def test_a_cadence_stretches_every_piece() -> None:
    source = track((2.4, shown(180)))
    again = reread(retime_vobsub(source, CADENCE))
    ((start, end, key),) = spans(again)
    assert start == at(3.0) and key == source.states[0].key
    assert at(3.0 + 2.048 * 1.25) - ticks_ns(1) <= end <= at(3.0 + 2.048 * 1.25)


def test_a_piece_longer_than_the_spu_delay_is_split_into_contiguous_packets() -> None:
    source = track((0.0, shown(None), 800.0))
    result = retime_vobsub(source, SyncCalibration.linear(0))
    assert len(result.packets) == 2 and result.packets[0].stop_ticks is None
    assert result.packets[1].stop_ticks <= MAX_SPU_TICKS
    again = reread(result)
    ((start, end, key),) = spans(again)  # remplacé sans écart : une seule image relue
    assert (start, key) == (0, source.states[0].key) and at(800) - ticks_ns(1) <= end <= at(800)


def test_a_piece_shorter_than_one_unit_after_rounding_is_omitted_and_reported() -> None:
    source = track((1.0, spu([(0, STA + COLORS + OPAQUE), (1, STP)])), (3.0, shown(180)))
    result = retime_vobsub(source, SyncCalibration.linear(0.4))  # 11,4 ms décalés de 0,4 ms : 10,8 ms à 1,001 s
    assert result.omitted_pieces == 1 and any("omis" in warning for warning in result.warnings)
    assert [packet.time_ns for packet in result.packets] == [at(3.001)]


def test_forced_open_and_inherited_registers_are_written_explicitly() -> None:
    first = spu([(0, FSTA + COLORS + OPAQUE), (90, STP)])
    second = spu([(0, STA), (90, STP)], x=300)  # couleurs et contrastes du paquet précédent
    third = shown(None, x=200)
    source = track((1.0, first), (3.0, second), (5.0, third))
    result = retime_vobsub(source, segments((0, 0), (2_500, 1_000)))  # silence entre le premier et le deuxième
    again = reread(result)
    assert [state.forced for state in again.states] == [True, False, False]
    assert again.states[-1].end_ns is None and result.packets[-1].duration_ns is None
    for state, expected in zip(again.states, source.states):
        same_image(expected, state)


def test_an_incomplete_state_is_refused_with_its_instant() -> None:
    broken = bytes([7, 0, 6]) + (1 << 16 | 1 << 12 | 2).to_bytes(4, "big")  # CHG_COLCON illisible
    source = track((1.0, shown(180)), (4.0, spu([(0, STA + COLORS + OPAQUE + broken), (90, STP)])))
    with pytest.raises(VobSubRetimeError, match="4.000 s"):
        retime_vobsub(source, CADENCE)


def test_identical_contiguous_packets_stay_one_image() -> None:
    source = track((1.0, shown(None)), (2.0, shown(180)))
    assert len(source.states) == 1
    again = reread(retime_vobsub(source, CADENCE))
    assert [(state.start_ns, state.key) for state in again.states] == [(at(1.25), source.states[0].key)]


# ── Relecture n° 1 ──────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("stop", [3, 93, 180])
def test_durations_on_the_spu_grid_keep_every_unit(stop) -> None:
    source = track((1.0, shown(stop)))
    result = retime_vobsub(source, SyncCalibration.linear(0))
    assert [packet.stop_ticks for packet in result.packets] == [stop]
    assert spans(reread(result)) == spans(source)


def test_a_short_piece_between_two_kept_ones_is_omitted_and_its_neighbour_stopped() -> None:
    steps = [(0, STA + COLORS + OPAQUE), (90, quad(3, (0, 3, 2, 1))), (91, quad(3, (0, 2, 3, 1))), (180, STP)]
    source = track((1.0, spu(steps)))
    assert len(source.states) == 3
    result = retime_vobsub(source, SyncCalibration.linear(0.4))  # 1 unité décalée de 0,4 ms : 10,8 ms
    assert result.omitted_pieces == 1
    first, last = result.packets
    assert first.stop_ticks is not None and first.time_ns + ticks_ns(first.stop_ticks) <= S + ticks_ns(90) + 400_000
    assert last.time_ns >= S + ticks_ns(91) + 400_000


def test_a_long_piece_followed_without_gap_is_split_then_replaced() -> None:
    source = track((0.0, shown(None)), (800.0, shown(180, x=300)))
    result = retime_vobsub(source, SyncCalibration.linear(0))
    long = [packet for packet in result.packets if packet.state is source.states[0]]
    assert len(long) == 2 and all(packet.stop_ticks is None for packet in long)
    assert long[1].time_ns + long[1].duration_ns == at(800)
    assert [(start, key) for start, _end, key in spans(reread(result))] == [
        (0, source.states[0].key), (at(800), source.states[1].key)]


def test_registers_inherited_from_a_packet_removed_by_a_cut_are_written_in_the_packet() -> None:
    first = shown(180)
    second = spu([(0, STA), (90, STP)], x=300)  # couleurs et contrastes du premier paquet
    source = track((1.0, first), (5.0, second))
    result = retime_vobsub(source, segments((0, 0), (500, -3_500)))  # source [0,5 s ; 4 s) coupée
    (packet,) = result.packets
    alone = track_from_blocks([(packet.time_ns, packet.duration_ns, packet.payload())], PRIVATE)
    assert [state.key for state in alone.states] == [source.states[1].key]
    same_image(source.states[1], alone.states[0])


def _with_tail(payload: bytes, size: int, *, top: int | None = None) -> bytes:
    """Paquet porté à ``size`` octets par des octets inertes après ses commandes ; ``top`` : adresse du champ haut."""
    grown = size.to_bytes(2, "big") + payload[2:] + bytes(size - len(payload))
    if top is not None:  # SET_DSPXA après l'en-tête de séquence (4) et SET_DAREA (7) : cf. ``head``
        position = int.from_bytes(payload[2:4], "big") + 4 + 7
        assert grown[position] == 6
        grown = grown[:position + 1] + top.to_bytes(2, "big") + grown[position + 3:]
    return grown


def test_a_packet_too_large_with_its_new_commands_keeps_only_its_pixel_data() -> None:
    payload = _with_tail(shown(180), 65_530)
    source = track((1.0, payload))
    result = retime_vobsub(source, CADENCE)
    (packet,) = result.packets
    assert len(packet.payload()) < 1_000
    same_image(source.states[0], reread(result).states[0])


def test_a_field_reading_the_packet_header_is_refused() -> None:
    rows = [[1], [1]]
    payload = spu([(0, STA + COLORS + OPAQUE), (90, STP)], rows)
    payload = _with_tail(payload, 0x50, top=1)  # octet faible de la taille lu comme RLE : 0x5 → un pixel de 1
    source = track((1.0, payload))
    assert source.states and source.states[0].complete
    with pytest.raises(VobSubRetimeError, match="en-tête"):
        retime_vobsub(source, CADENCE)


def test_a_grid_too_coarse_for_the_split_is_rejected() -> None:
    with pytest.raises(ValueError, match="grille"):
        retime_vobsub(track((1.0, shown(180))), CADENCE, grid_ns=800 * S)


def test_cancellation_is_checked_while_a_long_piece_is_split(monkeypatch) -> None:
    from core.subtitles import bitmap_retime

    built: list[int] = []
    original = bitmap_retime.RetimedSpuPacket
    monkeypatch.setattr(bitmap_retime, "RetimedSpuPacket", lambda *args: built.append(1) or original(*args))

    class Cancelled(Exception):
        pass

    calls: list[int] = []

    def cancel() -> None:  # 1 : l'état ; 2 : son morceau ; 3 : première scission
        calls.append(1)
        if len(calls) == 4:
            raise Cancelled

    with pytest.raises(Cancelled):
        retime_vobsub(track((0.0, shown(None), 100_000.0)), SyncCalibration.linear(0), check=cancel)
    assert len(built) == 1  # arrêté pendant la scission, pas après les 135 fragments
