"""Copie d'un titre Blu-ray réel dont des pistes PGS sont renumérotées et re-datées, octets et tailles conservés.

Les PG des UHD (0x12A0…) échappent au filtre de libbluray (0x1200 + rang) : renumérotés dans sa plage, ils sont
réellement neutralisés par libbluray aux bornes. Seuls changent le PID des paquets, la PMT (et son CRC) et les
PTS / DTS des PES désignés."""
from __future__ import annotations

from pathlib import Path
import shutil

import numpy as np

from tests._bluray_ts import _crc32_mpeg, _timestamp

_WINDOW = 192 * 32 * 4096


def _payload_offset(packet: np.ndarray) -> int:
    return 8 + (1 + int(packet[8]) if packet[7] & 0x20 else 0)


def _patch_pmt(rows: np.ndarray, positions: list[int], remap: dict[int, int]) -> int:
    """Renumérote les flux de chaque section PMT (reconstituée sur ses paquets) et recalcule son CRC."""
    section: list[tuple[int, int]] = []  # (paquet, octet) de chaque octet de la section en cours
    length = 0
    patched = 0
    for position in positions:
        packet = rows[position]
        offset = _payload_offset(packet)
        if packet[5] & 0x40:
            section, length = [], 0
            offset += 1 + int(packet[offset])  # pointer_field
        elif not section:
            continue
        section += [(position, column) for column in range(offset, 192)]
        data = bytes(int(rows[where]) for where in section)
        if not length and len(data) >= 3:
            length = 3 + (((data[1] & 0x0F) << 8) | data[2])
        if not length or len(data) < length:
            continue
        out = bytearray(data[:length])
        cursor = 12 + (((out[10] & 0x0F) << 8) | out[11])
        while cursor < length - 4:
            pid = ((out[cursor + 1] & 0x1F) << 8) | out[cursor + 2]
            if pid in remap:
                out[cursor + 1] = (out[cursor + 1] & 0xE0) | (remap[pid] >> 8)
                out[cursor + 2] = remap[pid] & 0xFF
            cursor += 5 + (((out[cursor + 3] & 0x0F) << 8) | out[cursor + 4])
        out[-4:] = _crc32_mpeg(bytes(out[:-4])).to_bytes(4, "big")
        for where, value in zip(section, out):
            rows[where] = value
        patched += 1
        section, length = [], 0
    return patched


def _read_timestamp(raw: np.ndarray) -> int:
    b = [int(value) for value in raw]
    return ((b[0] >> 1) & 0x07) << 30 | b[1] << 22 | (b[2] >> 1) << 15 | b[3] << 7 | b[4] >> 1


def _move_set(rows: np.ndarray, entries: list[tuple[int, int]], composition_90k: int) -> None:
    """Décale en bloc un jeu d'affichage (PTS et DTS de chaque PES) : PCS à ``composition_90k``, écarts réels gardés."""
    def fields(packet: np.ndarray) -> list[tuple[int, int]]:
        start = _payload_offset(packet)
        with_dts = bool(packet[start + 7] & 0x40)
        return [(start + 9, 3 if with_dts else 2), *(((start + 14, 1),) if with_dts else ())]

    assert entries[0][1] == 0x16
    position = fields(rows[entries[0][0]])[0][0]
    delta = composition_90k - _read_timestamp(rows[entries[0][0]][position:position + 5])
    for spn, _kind in entries:
        for position, marker in fields(rows[spn]):
            value = _read_timestamp(rows[spn][position:position + 5]) + delta
            rows[spn][position:position + 5] = list(_timestamp(marker, value))


def edited_title(source: Path, target: Path, *, cut_at_out: dict[int, int], before_in: dict[int, int],
                 in_90k: int, out_90k: int) -> Path:
    """Copie le disque de ``source`` (``.mpls``) sous ``target`` ; rend la playlist copiée.

    ``cut_at_out`` / ``before_in`` : PID d'origine → PID écrit (identique : piste hors du filtre de libbluray, livrée
    entière). Piste ``cut_at_out`` : dernier
    effacement re-daté (jeux suivants retirés), PCS à ``OUT``, WDS et END juste avant. Piste ``before_in`` : premier jeu entier
    re-daté avant ``IN``, son effacement d'origine conservé."""
    root = source.parents[2]
    shutil.copytree(root, target)
    clip = next((target / "BDMV" / "STREAM").glob("*.m2ts"))
    remap = {**cut_at_out, **before_in}
    rows = np.memmap(clip, dtype=np.uint8, mode="r+").reshape(-1, 192)
    pmt: list[int] = []
    starts: dict[int, list[tuple[int, int]]] = {pid: [] for pid in remap}  # (paquet, type de segment)
    for first in range(0, len(rows), _WINDOW // 192):
        window = rows[first:first + _WINDOW // 192]
        pids = ((window[:, 5].astype(np.int32) & 0x1F) << 8) | window[:, 6]
        pmt += (first + np.flatnonzero(pids == 0x0100)).tolist()
        for pid, new in remap.items():
            for local in np.flatnonzero(pids == pid).tolist():
                packet = window[local]
                if packet[5] & 0x40:
                    start = _payload_offset(packet)
                    starts[pid].append((first + local, int(packet[start + 9 + int(packet[start + 8])])))
                packet[5] = (packet[5] & 0xE0) | (new >> 8)
                packet[6] = new & 0xFF
    assert _patch_pmt(rows, pmt, remap)

    for pid, new in cut_at_out.items():
        entries = starts[pid]
        kinds = [kind for _spn, kind in entries]
        rank = max(k for k in range(len(kinds) - 2) if kinds[k:k + 3] == [0x16, 0x17, 0x80])
        if rank + 3 < len(entries):
            # Jeux suivants remplacés par du bourrage dans la copie : l'effacement re-daté est le dernier de la piste.
            tail = rows[entries[rank + 3][0]:]
            later = np.flatnonzero((((tail[:, 5].astype(np.int32) & 0x1F) << 8) | tail[:, 6]) == new)
            tail[later, 5] |= 0x1F
            tail[later, 6] = 0xFF
        _move_set(rows, entries[rank:rank + 3], out_90k)
    for pid in before_in:
        opening = starts[pid]
        end = next(rank for rank, (_spn, kind) in enumerate(opening) if kind == 0x80)
        _move_set(rows, opening[:end + 1], in_90k - 1000)
    rows.flush()
    del rows
    return target / source.relative_to(root)
