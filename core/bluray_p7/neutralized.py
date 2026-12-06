"""Paquets livrés en 0x1FFF relus dans le ``.m2ts`` : seules les neutralisations que justifient les bornes passent.

libbluray (``m2ts_filter.c``) remplace le PID d'un paquet par 0x1FFF sans le déplacer : chaque paquet livré en
0x1FFF est relu au même rang dans le clip. Bourrage d'origine : admis. BL / EL : refus. Autre PID : admis seulement
si son PES (relu avec son en-tête) est daté avant ``IN`` et antérieur au premier PES livré de ce PID, ou daté après
``OUT`` (à ``OUT`` pour PG / IG) — la règle du filtre appliquée comme contrôle, jamais comme filtre.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

from core.bluray_p7.clip import M2TS_PACKET
from core.bluray_p7.survey import NULL_PID, parse_pes_header


def is_graphics_pid(pid: int) -> bool:
    """PG (0x1200–0x125F) ou IG (0x1400–0x141F) : coupés dès ``OUT`` par libbluray."""
    return 0x1200 <= pid <= 0x125F or 0x1400 <= pid <= 0x141F


class NeutralizationError(RuntimeError):
    """Paquet neutralisé que les bornes ne justifient pas (perte inexpliquée)."""


@dataclass
class NeutralizedPes:
    """PES neutralisé par libbluray : PID d'origine, rang de son premier paquet, PTS / DTS, côté de la borne."""

    pid: int
    spn: int
    pts: int
    dts: int
    side: str  # "before" (avant IN) | "after" (après OUT)
    packets: list[int] = field(default_factory=list)
    data: bytearray = field(default_factory=bytearray)


@dataclass
class NeutralizationReport:
    padding: int = 0
    pes: list[NeutralizedPes] = field(default_factory=list)

    def by_pid(self, pid: int) -> list[NeutralizedPes]:
        return [entry for entry in self.pes if entry.pid == pid]


def check_neutralized(
    m2ts: Path, positions: np.ndarray, *, layers: set[int], delivered_starts: dict[int, np.ndarray],
    in_90k: int, out_90k: int, keep_payload: set[int] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> NeutralizationReport:
    """Relit chaque paquet livré en 0x1FFF (``positions`` : rangs triés) et justifie sa neutralisation.

    ``delivered_starts`` : rangs des débuts de PES livrés par PID (relevé indépendant). ``keep_payload`` : PID dont
    les PES neutralisés sont gardés en entier (état PGS antérieur à ``IN``, jeu incomplet à ``OUT``).
    """
    keep = keep_payload or set()
    report = NeutralizationReport()
    current: dict[int, NeutralizedPes] = {}
    state: dict[int, str] = {}
    with m2ts.open("rb") as handle:
        for rank, spn in enumerate(positions.tolist()):
            if cancelled is not None and rank % 4096 == 0 and cancelled():
                from core.runner import TaskCancelledError

                raise TaskCancelledError()
            handle.seek(spn * M2TS_PACKET)
            packet = handle.read(M2TS_PACKET)
            if len(packet) != M2TS_PACKET or packet[4] != 0x47:
                raise NeutralizationError(f"paquet {spn} du clip illisible à la relecture")
            pid = ((packet[5] & 0x1F) << 8) | packet[6]
            if pid == NULL_PID:
                report.padding += 1
                continue
            if pid in layers:
                raise NeutralizationError(
                    f"paquet {spn} de la couche vidéo (PID 0x{pid:04x}) neutralisé par libbluray")
            control = (packet[7] >> 4) & 3
            offset = 8 + (1 + packet[8] if control & 2 else 0)
            payload = packet[offset:] if control & 1 and offset < M2TS_PACKET else b""
            starts = delivered_starts.get(pid)
            if packet[5] & 0x40 and payload:
                pts, dts, _length, _extension, _defect = parse_pes_header(payload)
                side = _side(pid, spn, pts, starts, state.get(pid), current.get(pid), in_90k, out_90k)
                if side is None:
                    raise NeutralizationError(
                        f"PES du PID 0x{pid:04x} (paquet {spn}, PTS {pts}) neutralisé à l'intérieur de IN–OUT : "
                        "perte inexpliquée")
                entry = NeutralizedPes(pid, spn, pts, dts, side)
                current[pid] = entry
                state[pid] = side
                report.pes.append(entry)
            else:
                found = current.get(pid)
                if found is None or _delivered_between(starts, found.spn, spn):
                    raise NeutralizationError(
                        f"paquet {spn} du PID 0x{pid:04x} neutralisé au milieu d'un PES livré : perte inexpliquée")
                entry = found
            entry.packets.append(spn)
            if pid in keep:
                entry.data += payload
    return report


def _delivered_between(starts: np.ndarray | None, first: int, last: int) -> bool:
    if starts is None or not starts.size:
        return False
    index = int(np.searchsorted(starts, first, side="right"))
    return index < len(starts) and int(starts[index]) < last


def _side(pid: int, spn: int, pts: int, starts: np.ndarray | None, previous: str | None,
          entry: NeutralizedPes | None, in_90k: int, out_90k: int) -> str | None:
    """Côté de la borne qui justifie la neutralisation d'un PES, ``None`` si aucun."""
    first_delivered = int(starts[0]) if starts is not None and starts.size else None
    after_out = pts >= 0 and (pts >= out_90k if is_graphics_pid(pid) else pts > out_90k)
    if after_out:
        return "after"
    if previous == "after" and entry is not None and not _delivered_between(starts, entry.spn, spn):
        return "after"  # PID resté neutralisé depuis un PES postérieur à OUT
    before_in = pts < 0 or pts < in_90k
    if (before_in or previous == "before") and (first_delivered is None or spn < first_delivered):
        if not before_in:
            return None  # PES daté dans IN–OUT : libbluray l'aurait livré
        return "before"
    return None
