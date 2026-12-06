"""Paquets livrés en 0x1FFF relus dans le ``.m2ts`` : chaque neutralisation est confrontée à l'état exact du filtre.

libbluray (``m2ts_filter.c``) remplace le PID d'un paquet par 0x1FFF sans le déplacer. Son état se reconstitue
entièrement depuis les débuts de PES (livrés : relevé ; neutralisés : relecture) et la liste initiale des PID filtrés
d'après les comptes STN du PlayItem (vidéo, audio, IG puis PG, dans cet ordre). À chaque début examiné : PID trouvé
dans la liste de neutralisation et ``IN ≤ PTS ≤ OUT`` → liste de lecture ; puis PID trouvé dans la liste de lecture
et ``PTS > OUT`` (``≥ OUT`` pour PG / IG) → réinséré, trié, dans la liste de neutralisation ; un paquet est neutralisé
tant que son PID est **trouvé** dans la liste de neutralisation. La recherche s'arrête à la première valeur
supérieure : un PG placé derrière une IG n'est ni neutralisé ni contrôlé tant que cette IG n'a pas quitté sa place
(y compris par l'aller-retour d'un même début exactement à ``OUT``). Vidéo et audio, toujours placés avant les IG /
PG, sont modélisés PID par PID (vectorisé, par fenêtres) ; PG et IG, dont l'état dépend de l'ordre de la liste, par
le rejeu exact des mutations de libbluray. La règle sert de contrôle, jamais de filtre : chaque paquet neutralisé
doit l'être d'après cet état, chaque début de PES livré doit être lu ; sinon refus.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

import numpy as np

from core.bluray_p7.clip import ALIGNED_UNIT, M2TS_PACKET
from core.bluray_p7.survey import NULL_PID, PUSI, PUSI_INDETERMINATE, PUSI_SKIPPED, libbluray_pts

_PG_FIRST, _PG_LAST = 0x1200, 0x121F
_IG_FIRST, _IG_LAST = 0x1400, 0x141F
_WIPE, _PASS = 0, 1
_KEEP = -1
_WINDOW = 1 << 20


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


#: Écart entre unités alignées en deçà duquel elles sont lues d'un trait, et taille d'une telle lecture.
_RUN_GAP, _RUN_UNITS = 16, 1365
#: Paquets réellement neutralisés gardés en mémoire (bornes de la playlist : quelques milliers sur un disque).
_MAX_NEUTRALIZED = 1_000_000


def _reread(m2ts: Path, positions: object, keep: set[int], cancelled: Callable[[], bool] | None
            ) -> tuple[int, list[_Read]]:
    """Paquets livrés en 0x1FFF relus dans le clip, par lectures groupées : bourrage d'origine écarté d'un bloc et
    seulement compté (un multiplex à débit constant peut en être plein), paquets neutralisés rendus un à un."""
    from core.runner import TaskCancelledError

    padding = 0
    found: list[_Read] = []
    with m2ts.open("rb") as handle:
        for start in range(0, len(positions), _WINDOW):  # type: ignore[arg-type]
            window = np.asarray(positions[start:start + _WINDOW]).astype(np.int64)  # type: ignore[index]
            units = window // 32
            opened = 0
            while opened < len(window):
                if cancelled is not None and cancelled():
                    raise TaskCancelledError()
                # Suite d'unités proches, bornée à une lecture de 8 Mio.
                limit = int(np.searchsorted(units, units[opened] + _RUN_UNITS))
                jumps = np.flatnonzero(np.diff(units[opened:limit]) > _RUN_GAP)
                closed = opened + int(jumps[0]) + 1 if jumps.size else limit
                first, last = int(units[opened]), int(units[closed - 1])
                handle.seek(first * ALIGNED_UNIT)
                block = handle.read((last - first + 1) * ALIGNED_UNIT)
                local = window[opened:closed] - first * 32
                if (int(local[-1]) + 1) * M2TS_PACKET > len(block):
                    raise NeutralizationError(f"unité alignée {last} du clip illisible à la relecture")
                selected = np.frombuffer(block, dtype=np.uint8, count=len(block) // M2TS_PACKET * M2TS_PACKET
                                         ).reshape(-1, M2TS_PACKET)[local]
                if np.any(selected[:, 4] != 0x47):
                    raise NeutralizationError(f"paquet illisible à la relecture (unités alignées {first} à {last})")
                pids = ((selected[:, 5].astype(np.int32) & 0x1F) << 8) | selected[:, 6]
                real = np.flatnonzero(pids != NULL_PID)
                padding += int(len(pids) - real.size)
                if real.size:
                    if len(found) + real.size > _MAX_NEUTRALIZED:
                        raise NeutralizationError("trop de paquets neutralisés par libbluray pour être vérifiés")
                    found += _reads(selected[real], window[opened:closed][real], pids[real], keep)
                opened = closed
    return padding, found


def _reads(rows: np.ndarray, spns: np.ndarray, pids: np.ndarray, keep: set[int]) -> list[_Read]:
    pts, flags = libbluray_pts(rows)
    found = []
    for row, spn, pid, value, flag in zip(rows, spns.tolist(), pids.tolist(), pts.tolist(), flags.tolist()):
        control = (row[7] >> 4) & 3
        offset = 8 + (1 + int(row[8]) if control & 2 else 0)
        has_payload = bool(control & 1) and offset < M2TS_PACKET
        starts = bool(row[5] & 0x40)
        payload = bytes(row[offset:]) if has_payload and (starts or pid in keep) else b""
        found.append(_Read(int(spn), int(pid), starts, payload, has_payload, int(value), int(flag)))
    return found


@dataclass
class _Timeline:
    """État du filtre d'un PID par changements : (paquet, neutralisé, déjà lu) valables à partir de ce paquet."""

    spns: list[int] = field(default_factory=list)
    wiped: list[bool] = field(default_factory=list)
    passed: list[bool] = field(default_factory=list)
    initial_wiped: bool = True

    def record(self, spn: int, wiped: bool, passed: bool) -> None:
        if (wiped, passed) != self.at(spn):
            self.spns.append(spn)
            self.wiped.append(wiped)
            self.passed.append(passed)

    def at(self, spn: int) -> tuple[bool, bool]:
        index = bisect_right(self.spns, spn) - 1
        if index < 0:
            return self.initial_wiped, False
        return self.wiped[index], self.passed[index]


class _GraphicsFilter:
    """Rejeu exact des listes de libbluray restreintes aux PID PG / IG (``_add_pid``, ``_remove_pid``,
    ``_pid_in_list``) : vidéo et audio, toujours placés avant eux, n'y changent rien."""

    def __init__(self, filtered: Sequence[int]) -> None:
        self.wipe = [pid for pid in filtered if is_graphics_pid(pid)]
        self.passing: list[int] = []
        self.pids = list(self.wipe)
        self.passed: set[int] = set()
        self.timelines = {pid: _Timeline(initial_wiped=self.found(self.wipe, pid)) for pid in self.pids}

    @staticmethod
    def found(items: list[int], pid: int) -> bool:
        for value in items:
            if value > pid:
                return False
            if value == pid:
                return True
        return False

    @staticmethod
    def add(items: list[int], pid: int) -> None:
        index = next((rank for rank, value in enumerate(items) if value >= pid), len(items))
        items.insert(index, pid)

    def event(self, spn: int, pid: int, pts: int, flags: int, in_90k: int, out_90k: int) -> None:
        if not flags & PUSI_SKIPPED:
            if self.found(self.wipe, pid) and in_90k <= pts <= out_90k:
                self.wipe.remove(pid)
                self.add(self.passing, pid)
                self.passed.add(pid)
            if self.found(self.passing, pid) and pts >= out_90k:
                self.passing.remove(pid)
                self.add(self.wipe, pid)
        for other in self.pids:
            self.timelines[other].record(spn, self.found(self.wipe, other), other in self.passed)


def _check_continuations(pid: int, queries: list[tuple[int, int]], spns: np.ndarray) -> None:
    """Paquet de continuation neutralisé : aucun début livré du même PID entre son début neutralisé et lui."""
    for first, last in queries:
        index = int(np.searchsorted(spns, first, side="right"))
        if index < spns.size and int(spns[index]) < last:
            raise NeutralizationError(
                f"paquet {last} du PID 0x{pid:04x} neutralisé au milieu d'un PES livré : perte inexpliquée")


def check_neutralized(
    m2ts: Path, positions: object, *, layers: set[int], filtered: Sequence[int], delivered: object,
    in_90k: int, out_90k: int, keep_payload: set[int] | None = None, cancelled: Callable[[], bool] | None = None,
) -> NeutralizationReport:
    """Relit chaque paquet livré en 0x1FFF (``positions`` : rangs triés, tableau ou relevé sur disque) et le confronte à l'état du filtre.

    ``filtered`` : liste initiale de libbluray (:func:`filter_list`) ; ``delivered`` : débuts de PES livrés des PID
    du filtre (relevé, dtype ``PUSI``, tableau ou :class:`core.bluray_p7.survey.DiskArray`, parcouru par fenêtres) ;
    ``keep_payload`` : PID dont les PES neutralisés sont gardés en entier (état PGS antérieur à ``IN``, jeu coupé à
    ``OUT``).
    """
    from core.bluray_p7.survey import parse_pes_header

    keep = keep_payload or set()
    padding, reads = _reread(m2ts, positions, keep, cancelled)
    report = NeutralizationReport(padding=padding)
    filtered_set = set(filtered)
    for read in reads:
        if read.pid in layers:
            raise NeutralizationError(
                f"paquet {read.spn} de la couche vidéo (PID 0x{read.pid:04x}) neutralisé par libbluray")
        if read.pid not in filtered_set:
            raise NeutralizationError(
                f"paquet {read.spn} du PID 0x{read.pid:04x}, hors du filtre de libbluray, neutralisé")
        if read.pusi and read.flags & PUSI_INDETERMINATE:
            raise NeutralizationError(f"début de PES du PID 0x{read.pid:04x} (paquet {read.spn}) dont libbluray lit "
                                      "l'instant hors du paquet : neutralisation non vérifiable")
    neutral_starts: dict[int, list[_Read]] = {}
    queries: dict[int, list[tuple[int, int]]] = {}
    for read in reads:
        if read.pusi:
            neutral_starts.setdefault(read.pid, []).append(read)
            continue
        opened = neutral_starts.get(read.pid)
        if not opened:
            raise NeutralizationError(
                f"paquet {read.spn} du PID 0x{read.pid:04x} neutralisé au milieu d'un PES livré : perte inexpliquée")
        queries.setdefault(read.pid, []).append((opened[-1].spn, read.spn))
    timelines = _filter_timelines(filtered, delivered, neutral_starts, queries, in_90k=in_90k, out_90k=out_90k,
                                  cancelled=cancelled)
    current: dict[int, NeutralizedPes] = {}
    for read in reads:
        wiped, passed = timelines[read.pid].at(read.spn)
        if not wiped:
            raise NeutralizationError(
                f"paquet {read.spn} du PID 0x{read.pid:04x} neutralisé alors que libbluray le lit (PTS du PES "
                f"{read.pts}) : perte inexpliquée")
        if read.pusi:
            pts = dts = -1
            if read.payload:
                pts, dts, _length, _extension, _defect = parse_pes_header(read.payload)
            current[read.pid] = NeutralizedPes(read.pid, read.spn, pts, dts, "after" if passed else "before")
            report.pes.append(current[read.pid])
        entry = current[read.pid]
        entry.packets.append(read.spn)
        if read.has_payload:
            entry.payload_packets.append(read.spn)
        if read.pid in keep:
            entry.data += read.payload
    return report


def _filter_timelines(filtered: Sequence[int], delivered: object, neutral_starts: dict[int, list[_Read]],
                      queries: dict[int, list[tuple[int, int]]], *, in_90k: int, out_90k: int,
                      cancelled: Callable[[], bool] | None) -> dict[int, _Timeline]:
    """État du filtre de chaque PID de la liste, d'après tous ses débuts de PES (livrés et neutralisés), en un
    parcours fenêtré des débuts livrés ; refus si un début livré tombe dans un état de neutralisation."""
    from core.runner import TaskCancelledError

    plain = [pid for pid in filtered if not is_graphics_pid(pid)]
    graphics_pids = [pid for pid in filtered if is_graphics_pid(pid)]
    timelines = {pid: _Timeline() for pid in plain}
    state = {pid: (_WIPE, False) for pid in plain}
    pending = {pid: sorted(neutral_starts.get(pid, []), key=lambda read: read.spn) for pid in plain}
    graphic_events: list[tuple[int, int, int, int, bool]] = []
    for pid in graphics_pids:
        graphic_events.extend((read.spn, pid, read.pts, read.flags, False) for read in neutral_starts.get(pid, []))
    graphics_array = np.array(graphics_pids, dtype=np.int32)
    length = len(delivered)  # type: ignore[arg-type]
    empty = np.zeros(0, dtype=PUSI)
    for start in range(0, length, _WINDOW):
        if cancelled is not None and cancelled():
            raise TaskCancelledError()
        window = np.asarray(delivered[start:start + _WINDOW])  # type: ignore[index]
        if np.any(window["flags"] & PUSI_INDETERMINATE):
            row = window[np.flatnonzero(window["flags"] & PUSI_INDETERMINATE)[0]]
            raise NeutralizationError(f"début de PES du PID 0x{int(row['pid']):04x} (paquet {int(row['spn'])}) dont "
                                      "libbluray lit l'instant hors du paquet : neutralisation non vérifiable")
        last_spn = int(window["spn"][-1]) if start + _WINDOW < length else None
        pids = window["pid"].astype(np.int32)
        for pid in plain:
            rows = window[pids == pid]
            count = len([read for read in pending[pid] if last_spn is None or read.spn <= last_spn])
            extra, pending[pid] = pending[pid][:count], pending[pid][count:]
            if rows.size or extra:
                _advance(pid, rows, extra, state, timelines[pid], in_90k, out_90k)
                _check_continuations(pid, queries.get(pid, []), rows["spn"].astype(np.int64))
        graphic_rows = window[np.isin(pids, graphics_array)]
        graphic_events.extend((int(row["spn"]), int(row["pid"]), int(row["pts"]), int(row["flags"]), True)
                              for row in graphic_rows)
        for pid in graphics_pids:
            _check_continuations(pid, queries.get(pid, []), window["spn"][pids == pid].astype(np.int64))
    for pid in plain:
        if pending[pid]:
            _advance(pid, empty, pending[pid], state, timelines[pid], in_90k, out_90k)
    simulation = _GraphicsFilter(filtered)
    for spn, pid, pts, flags, livre in sorted(graphic_events):
        simulation.event(spn, pid, pts, flags, in_90k, out_90k)
        if livre and simulation.timelines[pid].at(spn)[0]:
            raise NeutralizationError(
                f"PES du PID 0x{pid:04x} (paquet {spn}, PTS {pts}) livré alors que le filtre de libbluray le "
                "neutralise : lecture non conforme")
    timelines.update(simulation.timelines)
    return timelines


def _advance(pid: int, rows: np.ndarray, extra: list[_Read], state: dict[int, tuple[int, bool]], timeline: _Timeline,
             in_90k: int, out_90k: int) -> None:
    """Fenêtre d'un PID vidéo / audio (jamais masqué) : débuts livrés et neutralisés fusionnés, état propagé depuis
    la fenêtre précédente, changements consignés, débuts livrés en état de neutralisation refusés."""
    spns = rows["spn"].astype(np.int64)
    pts = rows["pts"].astype(np.int64)
    flags = rows["flags"].astype(np.uint8)
    livre = np.ones(spns.size, dtype=bool)
    if extra:
        spns = np.concatenate([spns, np.array([read.spn for read in extra], dtype=np.int64)])
        pts = np.concatenate([pts, np.array([read.pts for read in extra], dtype=np.int64)])
        flags = np.concatenate([flags, np.array([read.flags for read in extra], dtype=np.uint8)])
        livre = np.concatenate([livre, np.zeros(len(extra), dtype=bool)])
        order = np.argsort(spns, kind="stable")
        spns, pts, flags, livre = spns[order], pts[order], flags[order], livre[order]
    stamped = (pts >= 0) & ((flags & PUSI_SKIPPED) == 0)
    decisions = np.where(stamped & (pts >= in_90k) & (pts <= out_90k), _PASS,
                         np.where(stamped & (pts > out_90k), _WIPE, _KEEP))
    carried, ever = state[pid]
    acting = np.where(decisions != _KEEP, np.arange(spns.size), -1)
    last = np.maximum.accumulate(acting)
    states = np.where(last >= 0, decisions[np.maximum(last, 0)], carried)
    passed = np.logical_or.accumulate(decisions == _PASS) | ever
    wrong = np.flatnonzero(livre & (states == _WIPE))
    if wrong.size:
        raise NeutralizationError(
            f"PES du PID 0x{pid:04x} (paquet {int(spns[wrong[0]])}, PTS {int(pts[wrong[0]])}) livré alors que le "
            "filtre de libbluray le neutralise : lecture non conforme")
    before_states = np.concatenate(([carried], states[:-1]))
    before_passed = np.concatenate(([ever], passed[:-1]))
    for index in np.flatnonzero((states != before_states) | (passed != before_passed)).tolist():
        timeline.record(int(spns[index]), int(states[index]) == _WIPE, bool(passed[index]))
    state[pid] = (int(states[-1]), bool(passed[-1]))


def explained_break(neutralized_payload: np.ndarray, previous_spn: int, spn: int, expected: int, got: int) -> bool:
    """Rupture de continuité expliquée par des paquets neutralisés (avec charge) du même PID entre les deux paquets
    livrés : au moins un, et en nombre congru à l'écart des compteurs (modulo 16)."""
    count = int(np.searchsorted(neutralized_payload, spn) - np.searchsorted(neutralized_payload, previous_spn,
                                                                             side="right"))
    return count >= 1 and (expected + count) % 16 == got


__all__ = ["NeutralizationError", "NeutralizationReport", "NeutralizedPes", "check_neutralized",
           "explained_break", "filter_list", "is_graphics_pid"]
