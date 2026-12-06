"""Paquets livrés en 0x1FFF relus dans le ``.m2ts`` : chaque neutralisation est confrontée à l'état exact du filtre.

libbluray (``m2ts_filter.c``) remplace le PID d'un paquet par 0x1FFF sans le déplacer. Son état se reconstitue
entièrement depuis les débuts de PES (livrés : relevé ; neutralisés : relecture) : liste initiale des PID filtrés
d'après les comptes STN du PlayItem (vidéo, audio, IG puis PG, dans cet ordre), passage d'un PID en lecture quand
un début porte ``IN ≤ PTS ≤ OUT``, retour en neutralisation quand il porte ``PTS > OUT`` (``≥ OUT`` pour PG / IG),
début sans PTS ou non examiné sans effet. Particularité reproduite : la recherche dans la liste s'arrête à la
première valeur supérieure, donc un PID PG placé derrière une IG n'est ni neutralisé ni contrôlé tant que chaque
IG de la liste initiale n'est pas passée en lecture. La règle sert de contrôle, jamais de filtre : chaque paquet
neutralisé doit l'être d'après cet état, chaque début de PES livré doit être en lecture ; sinon refus.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

import numpy as np

from core.bluray_p7.clip import ALIGNED_UNIT, M2TS_PACKET
from core.bluray_p7.survey import NULL_PID, PUSI_INDETERMINATE, PUSI_SKIPPED, libbluray_pts

_PG_FIRST, _PG_LAST = 0x1200, 0x121F
_IG_FIRST, _IG_LAST = 0x1400, 0x141F
_WIPE, _PASS, _UNFILTERED = 0, 1, 2
_KEEP = -1


def is_graphics_pid(pid: int) -> bool:
    """PG (0x1200–0x121F) ou IG (0x1400–0x141F), au sens de libbluray : coupés dès ``OUT``."""
    return _PG_FIRST <= pid <= _PG_LAST or _IG_FIRST <= pid <= _IG_LAST


def filter_list(video: int, audio: int, pg: int, ig: int) -> list[int]:
    """Liste initiale des PID neutralisés de libbluray (``m2ts_filter_init``) : vidéo, audio, IG, PG."""
    return [*(0x1011 + i for i in range(video)), *(0x1100 + i for i in range(audio)),
            *(_IG_FIRST + i for i in range(ig)), *(_PG_FIRST + i for i in range(pg))]


class NeutralizationError(RuntimeError):
    """Paquet neutralisé que l'état du filtre ne justifie pas (perte inexpliquée)."""


@dataclass
class NeutralizedPes:
    """PES neutralisé : PID d'origine, rang de son premier paquet, PTS / DTS, côté de la borne, paquets."""

    pid: int
    spn: int
    pts: int
    dts: int
    side: str  # "before" : PID jamais encore passé en lecture ; "after" : neutralisé après une lecture
    packets: list[int] = field(default_factory=list)
    #: Paquets neutralisés portant une charge (incrément du compteur de continuité).
    payload_packets: list[int] = field(default_factory=list)
    data: bytearray = field(default_factory=bytearray)

    @property
    def composition(self) -> bool:
        """PES PGS ouvrant un jeu d'affichage (PCS) — relu en entier pour les PID conservés."""
        from core.bluray_p7.survey import parse_pes_header

        if not self.data:
            return False
        _pts, _dts, length, _extension, _defect = parse_pes_header(bytes(self.data))
        return bytes(self.data)[length:length + 1] == b"\x16"


@dataclass
class NeutralizationReport:
    padding: int = 0
    pes: list[NeutralizedPes] = field(default_factory=list)

    def by_pid(self, pid: int) -> list[NeutralizedPes]:
        return [entry for entry in self.pes if entry.pid == pid]

    def payload_positions(self, pid: int) -> np.ndarray:
        """Rangs triés des paquets neutralisés avec charge d'un PID."""
        values = sorted(spn for entry in self.pes if entry.pid == pid for spn in entry.payload_packets)
        return np.array(values, dtype=np.int64)


@dataclass
class _Read:
    spn: int
    pid: int
    pusi: bool
    payload: bytes
    has_payload: bool
    pts: int
    flags: int


def _reread(m2ts: Path, positions: np.ndarray, cancelled: Callable[[], bool] | None) -> tuple[int, list[_Read]]:
    """Paquets relus, une lecture par unité alignée qui en contient ; rend le bourrage d'origine compté à part."""
    padding = 0
    found: list[_Read] = []
    if not positions.size:
        return 0, found
    units = positions.astype(np.int64) // 32
    unique_units, first_index = np.unique(units, return_index=True)
    bounds = [*first_index.tolist(), int(positions.size)]
    with m2ts.open("rb") as handle:
        for rank, unit in enumerate(unique_units.tolist()):
            if cancelled is not None and rank % 1024 == 0 and cancelled():
                from core.runner import TaskCancelledError

                raise TaskCancelledError()
            handle.seek(unit * ALIGNED_UNIT)
            block = handle.read(ALIGNED_UNIT)
            members = positions[bounds[rank]:bounds[rank + 1]].astype(np.int64)
            local = members - unit * 32
            if np.any((local + 1) * M2TS_PACKET > len(block)):
                raise NeutralizationError(f"unité alignée {unit} du clip illisible à la relecture")
            rows = np.frombuffer(block, dtype=np.uint8)[:len(block) - len(block) % M2TS_PACKET].reshape(-1, M2TS_PACKET)
            selected = rows[local]
            if np.any(selected[:, 4] != 0x47):
                raise NeutralizationError(f"paquet de l'unité alignée {unit} du clip illisible à la relecture")
            pids = ((selected[:, 5].astype(np.int32) & 0x1F) << 8) | selected[:, 6]
            pts, flags = libbluray_pts(selected)
            for row, spn, pid, value, flag in zip(selected, members.tolist(), pids.tolist(), pts.tolist(),
                                                 flags.tolist()):
                if pid == NULL_PID:
                    padding += 1
                    continue
                control = (row[7] >> 4) & 3
                offset = 8 + (1 + int(row[8]) if control & 2 else 0)
                has_payload = bool(control & 1) and offset < M2TS_PACKET
                found.append(_Read(int(spn), int(pid), bool(row[5] & 0x40), bytes(row[offset:]) if has_payload
                                   else b"", has_payload, int(value), int(flag)))
    return padding, found


def check_neutralized(
    m2ts: Path, positions: np.ndarray, *, layers: set[int], filtered: Sequence[int], delivered: np.ndarray,
    in_90k: int, out_90k: int, keep_payload: set[int] | None = None, cancelled: Callable[[], bool] | None = None,
) -> NeutralizationReport:
    """Relit chaque paquet livré en 0x1FFF (``positions`` : rangs triés) et le confronte à l'état du filtre.

    ``filtered`` : liste initiale de libbluray (:func:`filter_list`) ; ``delivered`` : débuts de PES livrés des PID
    du filtre (relevé, dtype ``PUSI``) ; ``keep_payload`` : PID dont les PES neutralisés sont gardés en entier
    (état PGS antérieur à ``IN``, jeu incomplet à ``OUT``).
    """
    from core.bluray_p7.survey import parse_pes_header

    keep = keep_payload or set()
    padding, reads = _reread(m2ts, positions, cancelled)
    report = NeutralizationReport(padding=padding)
    filtered_set = set(filtered)
    for read in reads:
        if read.pid in layers:
            raise NeutralizationError(
                f"paquet {read.spn} de la couche vidéo (PID 0x{read.pid:04x}) neutralisé par libbluray")
        if read.pid not in filtered_set:
            raise NeutralizationError(
                f"paquet {read.spn} du PID 0x{read.pid:04x}, hors du filtre de libbluray, neutralisé")
    by_pid: dict[int, list[_Read]] = {}
    for read in reads:
        by_pid.setdefault(read.pid, []).append(read)
    states = _filter_states(filtered, delivered, by_pid, in_90k=in_90k, out_90k=out_90k)
    for pid, items in by_pid.items():
        timeline = states[pid]
        current: NeutralizedPes | None = None
        for read in items:
            state, passed = timeline.at(read.spn)
            if state != _WIPE:
                raise NeutralizationError(
                    f"paquet {read.spn} du PID 0x{pid:04x} neutralisé alors que libbluray le lit (PTS du PES "
                    f"{read.pts}) : perte inexpliquée")
            if read.pusi:
                pts = dts = -1
                if read.payload:
                    pts, dts, _length, _extension, _defect = parse_pes_header(read.payload)
                current = NeutralizedPes(pid, read.spn, pts, dts, "after" if passed else "before")
                report.pes.append(current)
            elif current is None or timeline.last_event(read.spn) > current.spn:
                raise NeutralizationError(
                    f"paquet {read.spn} du PID 0x{pid:04x} neutralisé au milieu d'un PES livré : perte inexpliquée")
            current.packets.append(read.spn)
            if read.has_payload:
                current.payload_packets.append(read.spn)
            if pid in keep:
                current.data += read.payload
    return report


@dataclass
class _Timeline:
    """État du filtre d'un PID : débuts de PES (livrés et neutralisés), état et « déjà lu » après chacun.

    ``blocked_until`` : PG masqué derrière une IG — ``None`` (jamais masqué), -1 (masqué jusqu'à la fin) ou rang du
    paquet IG qui le démasque ; tant qu'il est masqué, libbluray ne le neutralise ni ne le contrôle.
    """

    spns: np.ndarray
    states: np.ndarray
    passed: np.ndarray
    blocked_until: int | None = None

    def at(self, spn: int) -> tuple[int, bool]:
        if self.blocked_until is not None and (self.blocked_until < 0 or spn <= self.blocked_until):
            return _UNFILTERED, False
        index = int(np.searchsorted(self.spns, spn, side="right")) - 1
        if index < 0:
            return _WIPE, False
        return int(self.states[index]), bool(self.passed[index])

    def last_event(self, spn: int) -> int:
        index = int(np.searchsorted(self.spns, spn, side="right")) - 1
        return int(self.spns[index]) if index >= 0 else -1


def _decisions(pts: np.ndarray, flags: np.ndarray, graphics: bool, in_90k: int, out_90k: int) -> np.ndarray:
    """Effet de chaque début de PES : lecture, neutralisation ou état conservé (``_filter_es_pts``)."""
    stamped = (pts >= 0) & ((flags & PUSI_SKIPPED) == 0)
    if graphics:
        wipe = stamped & (pts >= out_90k)
        read = stamped & (pts >= in_90k) & (pts < out_90k)
    else:
        wipe = stamped & (pts > out_90k)
        read = stamped & (pts >= in_90k) & (pts <= out_90k)
    return np.where(read, _PASS, np.where(wipe, _WIPE, _KEEP))


def _filter_states(filtered: Sequence[int], delivered: np.ndarray, neutralized: dict[int, list[_Read]], *,
                   in_90k: int, out_90k: int) -> dict[int, _Timeline]:
    """État du filtre de chaque PID de la liste, d'après tous ses débuts de PES (livrés et neutralisés)."""
    events: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    pids = delivered["pid"] if delivered.size else np.zeros(0, dtype=np.uint16)
    for pid in filtered:
        mask = pids == pid
        spns = delivered["spn"][mask].astype(np.int64)
        pts = delivered["pts"][mask].astype(np.int64)
        flags = delivered["flags"][mask].astype(np.uint8)
        livre = np.ones(spns.size, dtype=bool)
        extra = [read for read in neutralized.get(pid, []) if read.pusi]
        if extra:
            spns = np.concatenate([spns, np.array([read.spn for read in extra], dtype=np.int64)])
            pts = np.concatenate([pts, np.array([read.pts for read in extra], dtype=np.int64)])
            flags = np.concatenate([flags, np.array([read.flags for read in extra], dtype=np.uint8)])
            livre = np.concatenate([livre, np.zeros(len(extra), dtype=bool)])
            order = np.argsort(spns, kind="stable")
            spns, pts, flags, livre = spns[order], pts[order], flags[order], livre[order]
        if np.any(flags & PUSI_INDETERMINATE):
            spn = int(spns[np.flatnonzero(flags & PUSI_INDETERMINATE)[0]])
            raise NeutralizationError(
                f"début de PES du PID 0x{pid:04x} (paquet {spn}) dont libbluray lit l'instant hors du paquet : "
                "neutralisation non vérifiable")
        events[pid] = (spns, pts, flags, livre)
    ig_pids = [pid for pid in filtered if _IG_FIRST <= pid <= _IG_LAST]
    unblock: int | None = None
    if ig_pids:
        firsts: list[int | None] = []
        for pid in ig_pids:
            spns, pts, flags, _livre = events[pid]
            reads = np.flatnonzero(_decisions(pts, flags, True, in_90k, out_90k) == _PASS)
            firsts.append(int(spns[reads[0]]) if reads.size else None)
        unblock = -1 if None in firsts else max(first for first in firsts if first is not None)
    timelines: dict[int, _Timeline] = {}
    for pid in filtered:
        spns, pts, flags, livre = events[pid]
        decisions = _decisions(pts, flags, is_graphics_pid(pid), in_90k, out_90k)
        blocked = unblock if ig_pids and _PG_FIRST <= pid <= _PG_LAST else None
        if blocked is not None:
            # Masqué : aucun début de PES n'agit avant le paquet qui le démasque (jamais s'il ne l'est pas).
            decisions = np.where(spns > blocked, decisions, _KEEP) if blocked >= 0 else np.full(spns.size, _KEEP)
        acting = np.where(decisions != _KEEP, np.arange(spns.size), -1)
        last = np.maximum.accumulate(acting) if spns.size else acting
        states = np.where(last >= 0, decisions[np.maximum(last, 0)], _WIPE).astype(np.int8)
        passed = np.logical_or.accumulate(decisions == _PASS) if spns.size else np.zeros(0, dtype=bool)
        timelines[pid] = _Timeline(spns, states, passed, blocked)
        masked = (spns <= blocked) if blocked is not None and blocked >= 0 else np.full(spns.size, blocked is not None)
        wrong = np.flatnonzero(livre & (states == _WIPE) & ~masked)
        if wrong.size:
            spn = int(spns[wrong[0]])
            raise NeutralizationError(
                f"PES du PID 0x{pid:04x} (paquet {spn}, PTS {int(pts[wrong[0]])}) livré alors que le filtre de "
                "libbluray le neutralise : lecture non conforme")
    return timelines


def explained_break(neutralized_payload: np.ndarray, previous_spn: int, spn: int, expected: int, got: int) -> bool:
    """Rupture de continuité expliquée par des paquets neutralisés (avec charge) du même PID entre les deux paquets
    livrés : au moins un, et en nombre congru à l'écart des compteurs (modulo 16)."""
    count = int(np.searchsorted(neutralized_payload, spn) - np.searchsorted(neutralized_payload, previous_spn,
                                                                             side="right"))
    return count >= 1 and (expected + count) % 16 == got


__all__ = ["NeutralizationError", "NeutralizationReport", "NeutralizedPes", "check_neutralized",
           "explained_break", "filter_list", "is_graphics_pid"]
