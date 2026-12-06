"""Confrontations de la passe : relevé indépendant ↔ relevé FFmpeg (``framecrc``) ↔ MKV écrits.

Couverture ordonnée (octets, frontières, temps, adler32 de localisation) avec les seuls découpages et regroupements
que justifient les unités relevées par codec, origine de la passe, appariement BL / EL au tick, table EP ↔ fichier,
fin de lecture, bornes de présentation de chaque couche et piste retenue, continuité des flux audio et écriture
confirmée (chaque bloc écrit comparé à son unité au fil de la lecture : instant quantifié, taille, durée, empreinte
forte). Tous les relevés sont lus par fenêtres depuis le disque : mémoire bornée sur un film entier.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re
from typing import BinaryIO, Callable, Iterable, Iterator

import numpy as np

from core.bluray_p7.audio_frames import rescale
from core.bluray_p7.survey import MALFORMED, RECORD, DiskArray, iter_units, update_nal_digest

CRC = np.dtype([("dts", "<i8"), ("pts", "<i8"), ("duration", "<i8"), ("size", "<u4"), ("adler", "<u4"),
                ("flags", "<u2")])
_ADLER_BASE = 65521
_NO_PTS = -(1 << 62)
#: Paquet marqué corrompu par le démultiplexeur (``AV_PKT_FLAG_CORRUPT``).
_CORRUPT = 0x2
#: Paquets confrontés par fenêtre (mémoire bornée).
CHUNK = 1 << 20
#: Types de segments PGS (HDMV) : composition, fenêtres, palette, objet, fin de jeu.
PCS, WDS, PDS, ODS, END = 0x16, 0x17, 0x14, 0x15, 0x80
#: Codecs dont un paquet peut regrouper plusieurs PES au même instant (DTS-HD : cœur et extension).
_GROUPING = frozenset({"dts"})
#: Codecs dont un PES peut être découpé en plusieurs paquets, aux frontières de ses unités.
_SPLITTING = frozenset({"ac3", "eac3", "truehd", "mlp", "dts"})


class PassCheckError(RuntimeError):
    """Écart entre la source, le relevé de la passe et les fichiers écrits : la préparation est refusée."""


@dataclass(frozen=True)
class StreamSpec:
    """Flux démultiplexé de la passe : rang dans ``framecrc``, PID, flux du PID (extension), nature, codec."""

    crc_index: int
    pid: int
    group: int
    kind: str  # "video" | "audio" | "pgs" | "text"
    extensions: frozenset[int] | None = None  # None : toutes les extensions du PID
    label: str = ""
    codec: str = ""

    @property
    def name(self) -> str:
        return self.label or f"PID 0x{self.pid:04x}"


def convert_framecrc(path: Path, out_dir: Path, *, headers: dict[int, dict[str, str]] | None = None,
                     cancelled: Callable[[], bool] | None = None) -> dict[int, Path]:
    """Relevé ``framecrc`` (texte) → un fichier binaire ``CRC`` par flux, lu en flux (mémoire bornée).

    Base de temps exigée : 1/90000. ``flags`` : 1 (image clé) sauf ``F=0x…`` explicite. ``headers`` reçoit les
    lignes d'en-tête par flux (``codec_id``, ``sample_rate``, ``channel_layout_name``, ``dimensions``…) : carte
    effective de la passe.
    """
    timebase = re.compile(r"#tb (\d+): (\d+)/(\d+)")
    header = re.compile(r"#(\w+) (\d+): (.*)")
    handles: dict[int, BinaryIO] = {}
    buffers: dict[int, list[tuple[int, int, int, int, int, int]]] = {}
    paths: dict[int, Path] = {}

    def flush(index: int) -> None:
        rows = buffers.get(index)
        if rows:
            np.array(rows, dtype=CRC).tofile(handles[index])
            rows.clear()

    try:
        with path.open("r", encoding="ascii", errors="replace") as handle:
            for number, line in enumerate(handle):
                if cancelled is not None and number % 65536 == 0 and cancelled():
                    from core.runner import TaskCancelledError

                    raise TaskCancelledError()
                if line.startswith("#"):
                    match = timebase.match(line)
                    if match and (int(match.group(2)), int(match.group(3))) != (1, 90000):
                        raise PassCheckError(f"base de temps inattendue du relevé de la passe : {line.strip()}")
                    field_match = header.match(line)
                    if field_match and headers is not None:
                        headers.setdefault(int(field_match.group(2)), {})[field_match.group(1)] = \
                            field_match.group(3).strip()
                    continue
                fields = line.split(",", 6)
                if len(fields) < 6:
                    continue
                flags = 1
                if len(fields) == 7 and "F=0x" in fields[6]:
                    flags = int(fields[6].split("F=0x", 1)[1].split(",", 1)[0], 16)
                index = int(fields[0])
                dts = _NO_PTS if fields[1].strip() == "NOPTS" else int(fields[1])
                pts = _NO_PTS if fields[2].strip() == "NOPTS" else int(fields[2])
                rows = buffers.setdefault(index, [])
                if index not in handles:
                    paths[index] = out_dir / f"crc-{index}.bin"
                    handles[index] = paths[index].open("wb")
                rows.append((dts, pts, int(fields[3]), int(fields[4]), int(fields[5], 16), flags))
                if len(rows) >= 65536:
                    flush(index)
        for index in list(buffers):
            flush(index)
    finally:
        for opened in handles.values():
            opened.close()
    return paths


def load_crc(path: Path | None) -> "DiskArray | np.ndarray":
    if path is None or not path.exists() or not path.stat().st_size:
        return np.zeros(0, dtype=CRC)
    return DiskArray(path, CRC)


def parse_framecrc(path: Path) -> dict[int, np.ndarray]:
    """Relevé complet en mémoire (petits relevés et tests) ; la préparation passe par :func:`convert_framecrc`."""
    out_dir = path.parent / f".{path.name}.bin"
    out_dir.mkdir(exist_ok=True)
    try:
        return {index: np.asarray(load_crc(target)[:]) for index, target in convert_framecrc(path, out_dir).items()}
    finally:
        for item in out_dir.iterdir():
            item.unlink()
        out_dir.rmdir()


def adler0_combine(first: int, second: int, second_length: int) -> int:
    """adler32 (initialisé à 0) de la concaténation de deux charges."""
    s1a, s2a = first & 0xFFFF, first >> 16
    s1b, s2b = second & 0xFFFF, second >> 16
    s1 = (s1a + s1b) % _ADLER_BASE
    s2 = (s2a + s2b + second_length % _ADLER_BASE * s1a) % _ADLER_BASE
    return s1 | (s2 << 16)


def _adler_runs(adlers: np.ndarray, sizes: np.ndarray, starts: np.ndarray) -> np.ndarray:
    """adler32 (initialisé à 0) de chaque suite contiguë ``[starts[k], starts[k+1])`` de charges consécutives."""
    s1 = (adlers & 0xFFFF).astype(np.int64)
    s2 = (adlers >> 16).astype(np.int64)
    lengths = sizes.astype(np.int64)
    ends = np.append(starts[1:], len(adlers))
    # Longueur suivant chaque charge dans sa suite : somme des longueurs ultérieures du même groupe.
    total = np.add.reduceat(lengths, starts) if len(starts) else np.zeros(0, dtype=np.int64)
    before = np.cumsum(lengths) - lengths
    group = np.repeat(np.arange(len(starts)), ends - starts)
    after = (before[starts][group] + total[group]) - before - lengths
    run_s1 = np.add.reduceat(s1, starts) % _ADLER_BASE if len(starts) else s1
    weighted = (s2 + (after % _ADLER_BASE) * s1) % _ADLER_BASE
    run_s2 = np.add.reduceat(weighted, starts) % _ADLER_BASE if len(starts) else s2
    return (run_s1 | (run_s2 << 16)).astype(np.int64)


def stream_records(records: "DiskArray | np.ndarray", spec: StreamSpec) -> tuple["DiskArray | np.ndarray", np.ndarray]:
    """PES du flux (extension) et leur rang dans le relevé du PID (renvois des unités audio) ; un PID partagé est
    filtré par fenêtres (seuls les PES du flux sont gardés en mémoire)."""
    if spec.extensions is None:
        return records, np.arange(len(records), dtype=np.int64)
    wanted = np.array(sorted(spec.extensions), dtype=np.int16)
    parts, ranks = [], []
    for start in range(0, len(records), CHUNK):
        window = np.asarray(records[start:start + CHUNK])
        mask = np.flatnonzero(np.isin(window["ext"], wanted))
        parts.append(window[mask])
        ranks.append(start + mask)
    if not parts:
        return np.zeros(0, dtype=RECORD), np.zeros(0, dtype=np.int64)
    return np.concatenate(parts), np.concatenate(ranks).astype(np.int64)


def pass_origin(base_records: np.ndarray, base_packets: np.ndarray) -> int:
    """Origine de la passe (90 kHz) : départ absolu de la BL au relevé indépendant − PTS relatif au relevé FFmpeg."""
    if not len(base_records) or not len(base_packets) or int(base_records[0]["pts"]) < 0:
        raise PassCheckError("couche de base absente du relevé de la passe")
    return int(base_records[0]["pts"]) - int(base_packets[0]["pts"])


def check_coverage(spec: StreamSpec, records: "DiskArray | np.ndarray", packets: "DiskArray | np.ndarray",
                   origin: int, *, ranks: np.ndarray | None = None, units_path: Path | None = None,
                   untimed: set[int] | None = None, chunk: int = CHUNK) -> None:
    """Couverture ordonnée : chaque octet de chaque PES du flux dans un paquet FFmpeg, dans l'ordre, au bon instant.

    Paquet = un PES entier ; ou plusieurs PES consécutifs au même instant (codecs qui regroupent : DTS-HD) ; ou une
    partie d'un PES coupée aux frontières de ses unités relevées (AC-3, E-AC-3, TrueHD, DTS), datée du PTS du PES
    plus la durée des unités qui la précèdent. Paquet marqué corrompu, PES malformé, chevauchement : refus.
    Tout paquet porte un PTS, sauf ceux des PES de ``untimed`` (rangs du flux : groupes PGS orphelins attribués).
    """
    name = spec.name
    total_records = total_packets = 0
    for start in range(0, len(records), chunk):
        window = np.asarray(records[start:start + chunk])
        bad = np.flatnonzero(window["flags"] & MALFORMED)
        if bad.size:
            raise PassCheckError(f"{name} : PES malformé au paquet {int(window['spn'][bad[0]])} du clip")
        total_records += int(window["size"].astype(np.int64).sum())
    for start in range(0, len(packets), chunk):
        window = np.asarray(packets[start:start + chunk])
        corrupt = np.flatnonzero(window["flags"] & _CORRUPT)
        if corrupt.size:
            raise PassCheckError(f"{name} : paquet {start + int(corrupt[0])} de la passe marqué corrompu")
        if np.any(window["size"] == 0):
            raise PassCheckError(f"{name} : paquet vide dans la passe")
        total_packets += int(window["size"].astype(np.int64).sum())
    if total_records != total_packets:
        raise PassCheckError(f"{name} : {total_records} octets relevés dans la source, {total_packets} lus par la passe")
    if not len(packets):
        return
    record_ranks: np.ndarray = np.arange(len(records), dtype=np.int64) if ranks is None else ranks
    units = _UnitCursor(units_path)
    try:
        _cover(name, spec, records, packets, origin, record_ranks, units, untimed, chunk)
    finally:
        units.close()


def _cover(name: str, spec: StreamSpec, records: "DiskArray | np.ndarray", packets: "DiskArray | np.ndarray",
           origin: int, record_ranks: np.ndarray, units: "_UnitCursor", untimed: set[int] | None, chunk: int) -> None:
    record_offset = 0  # rang du premier PES de la fenêtre
    record_start = 0  # octet de début de ce PES dans la suite des charges
    byte = 0  # octet de début du paquet courant
    for first in range(0, len(packets), chunk):
        part = np.asarray(packets[first:first + chunk])
        sizes = part["size"].astype(np.int64)
        starts = byte + np.concatenate(([0], np.cumsum(sizes)[:-1]))
        ends = starts + sizes
        # PES couvrant la fenêtre : extension par paliers jusqu'à dépasser la fin de la fenêtre.
        span = max(64, 2 * len(part))
        while True:
            window = np.asarray(records[record_offset:record_offset + span])
            record_ends = record_start + np.cumsum(window["size"].astype(np.int64))
            if record_ends.size and (record_ends[-1] >= ends[-1] or record_offset + span >= len(records)):
                break
            span *= 2
        record_starts = np.concatenate(([record_start], record_ends[:-1]))
        holder = np.searchsorted(record_ends, starts, side="right")
        if np.any(holder >= len(window)):
            raise PassCheckError(f"{name} : paquet de la passe au-delà des PES relevés")
        at_start = starts == record_starts[holder]
        last = np.searchsorted(record_ends, ends, side="left")
        whole = at_start & (last < len(window)) & (record_ends[np.minimum(last, len(window) - 1)] == ends)
        inside = ~whole & (ends <= record_ends[holder])
        if np.any(~whole & ~inside):
            rank = first + int(np.flatnonzero(~whole & ~inside)[0])
            raise PassCheckError(f"{name} : paquet {rank} de la passe à cheval sur deux PES")
        absolute = part["pts"] + origin
        stamped = part["pts"] != _NO_PTS
        # Paquets entiers (un ou plusieurs PES).
        whole_rows = np.flatnonzero(whole)
        if whole_rows.size:
            begin, finish = holder[whole_rows], last[whole_rows]
            count = finish - begin + 1
            grouped = np.flatnonzero(count > 1)
            if grouped.size and spec.codec not in _GROUPING:
                raise PassCheckError(f"{name} : paquet {first + int(whole_rows[grouped[0]])} de la passe regroupe "
                                     f"plusieurs PES ({spec.codec or spec.kind} ne regroupe pas)")
            expected = window["pts"][begin]
            wrong = np.flatnonzero(stamped[whole_rows] & (expected >= 0) & (absolute[whole_rows] != expected))
            if wrong.size:
                rank = int(whole_rows[wrong[0]])
                raise PassCheckError(f"{name} : paquet {first + rank} de la passe à {int(absolute[rank])} (90 kHz), "
                                     f"PES source à {int(expected[wrong[0]])}")
            exempt = np.isin(record_offset + begin, np.array(sorted(untimed or ()), dtype=np.int64))
            missing = np.flatnonzero(~stamped[whole_rows] & ~exempt & (spec.kind != "text"))
            if missing.size:
                raise PassCheckError(f"{name} : paquet {first + int(whole_rows[missing[0]])} de la passe sans PTS")
            combined = window["adler"].astype(np.int64)[begin]
            for index in grouped.tolist():
                members = window[begin[index]:finish[index] + 1]
                stamps = members["pts"][members["pts"] >= 0]
                if stamps.size and np.any(stamps != stamps[0]):
                    raise PassCheckError(f"{name} : paquet {first + int(whole_rows[index])} de la passe regroupe "
                                         "des PES d'instants différents")
                value = int(members["adler"][0])
                for member in members[1:]:
                    value = adler0_combine(value, int(member["adler"]), int(member["size"]))
                combined[index] = value
            mismatch = np.flatnonzero(combined != part["adler"].astype(np.int64)[whole_rows])
            if mismatch.size:
                raise PassCheckError(f"{name} : charge du paquet {first + int(whole_rows[mismatch[0]])} de la passe "
                                     "différente de la source")
        # Parties de PES (découpage aux unités).
        split_rows = np.flatnonzero(inside)
        if split_rows.size:
            if spec.codec not in _SPLITTING:
                raise PassCheckError(f"{name} : paquet {first + int(split_rows[0])} de la passe coupe un PES "
                                     f"({spec.codec or spec.kind} ne se découpe pas)")
            _check_split(name, first, part, starts, ends, holder, split_rows, window, record_starts,
                         record_ranks[record_offset:record_offset + len(window)], units, origin, stamped)
        byte = int(ends[-1])
        # Fenêtre suivante : à partir du PES qui contient le prochain octet.
        consumed = int(np.searchsorted(record_ends, byte, side="right"))
        record_start = int(record_ends[consumed - 1]) if consumed else record_start
        record_offset += consumed


class _UnitCursor:
    """Unités relevées des PES découpés, lues dans l'ordre du fichier (une seule lecture) ; fermé explicitement
    (aucun descripteur laissé ouvert : dossier supprimable sous Windows, y compris après une erreur)."""

    def __init__(self, path: Path | None) -> None:
        self._iter: Iterator[tuple[int, np.ndarray, np.ndarray]] = iter_units(path) if path is not None else iter(())
        self._current: tuple[int, np.ndarray, np.ndarray] | None = None

    def close(self) -> None:
        close = getattr(self._iter, "close", None)
        if close is not None:
            close()

    def get(self, rank: int) -> tuple[np.ndarray, np.ndarray] | None:
        while self._current is None or self._current[0] < rank:
            self._current = next(self._iter, None)
            if self._current is None:
                return None
        return (self._current[1], self._current[2]) if self._current[0] == rank else None


def _check_split(name: str, first: int, part: np.ndarray, starts: np.ndarray, ends: np.ndarray, holder: np.ndarray,
                 rows: np.ndarray, window: np.ndarray, record_starts: np.ndarray, ranks: np.ndarray,
                 units: _UnitCursor, origin: int, stamped: np.ndarray) -> None:
    """Parties d'un PES : frontières = frontières d'unités relevées, PTS = PTS du PES + durée des unités
    antérieures, charges recomposant celle du PES."""
    # Un PES découpé a toutes ses parties dans la fenêtre sauf aux bords ; elles sont regroupées par PES.
    records_of = holder[rows]
    breaks = np.flatnonzero(np.diff(records_of)) + 1
    for group in np.split(np.arange(rows.size), breaks):
        local = int(records_of[group[0]])
        record = window[local]
        found = units.get(int(ranks[local]))
        if found is None:
            raise PassCheckError(f"{name} : PES {int(record['spn'])} du clip découpé par la passe sans unités relevées")
        sizes, samples = found
        bounds = np.concatenate(([0], np.cumsum(sizes.astype(np.int64))))
        index = rows[group]
        offsets_start = starts[index] - record_starts[local]
        offsets_end = ends[index] - record_starts[local]
        position_start = np.searchsorted(bounds, offsets_start)
        position_end = np.searchsorted(bounds, offsets_end)
        if np.any(bounds[np.minimum(position_start, len(bounds) - 1)] != offsets_start) or np.any(
                bounds[np.minimum(position_end, len(bounds) - 1)] != offsets_end):
            raise PassCheckError(f"{name} : PES {int(record['spn'])} du clip coupé hors d'une frontière d'unité")
        rate = int(record["rate"])
        if rate <= 0 or int(record["units"]) != len(sizes):
            raise PassCheckError(f"{name} : PES {int(record['spn'])} du clip découpé sans durée d'unité connue")
        elapsed = np.concatenate(([0], np.cumsum([rescale(int(value), rate) for value in samples])))
        expected = int(record["pts"]) + elapsed[position_start]
        actual = part["pts"][index] + origin
        if np.any(~stamped[index]) or np.any(actual != expected):
            rank = first + int(index[np.flatnonzero(~stamped[index] | (actual != expected))[0]])
            raise PassCheckError(f"{name} : partie {rank} de la passe datée hors de la cadence de ses unités")
    # Charges : les parties successives d'un même PES (dans la fenêtre) recomposent sa charge ; un PES dont les
    # parties débordent de la fenêtre est contrôlé sur la portion présente par l'empreinte forte (écriture).
    groups = np.split(rows, breaks)
    for index in groups:
        local = int(holder[index[0]])
        if starts[index[0]] != record_starts[local] or ends[index[-1]] != record_starts[local] + int(
                window[local]["size"]):
            continue
        run = _adler_runs(part["adler"][index].astype(np.int64), part["size"][index].astype(np.int64),
                          np.array([0]))
        if int(run[0]) != int(window[local]["adler"]):
            raise PassCheckError(f"{name} : charge du PES {int(window[local]['spn'])} du clip différente de ses "
                                 "parties lues par la passe")


def check_layer_pairing(base: np.ndarray, enhancement: np.ndarray, base_packets: np.ndarray,
                        enhancement_packets: np.ndarray) -> None:
    """BL et EL appariées au rang, au tick (90 kHz), à la source comme dans la passe."""
    if base.size != enhancement.size or base_packets.size != enhancement_packets.size:
        raise PassCheckError(
            f"Dolby Vision : {base.size} images BL et {enhancement.size} images EL dans la source "
            f"({base_packets.size} / {enhancement_packets.size} dans la passe)")
    for label, left, right in (("source", base["pts"], enhancement["pts"]),
                               ("passe", base_packets["pts"], enhancement_packets["pts"])):
        for offset in range(0, len(left), CHUNK):
            apart = np.flatnonzero(np.asarray(left[offset:offset + CHUNK]) != np.asarray(right[offset:offset + CHUNK]))
            if apart.size:
                rank = offset + int(apart[0])
                raise PassCheckError(f"Dolby Vision : BL et EL désappariées au rang {rank} ({label}, au tick près)")


def check_entry_points(base: np.ndarray, entry_points: Iterable[tuple[int, int]], *, in_90k: int,
                       frame_90k: float) -> None:
    """Table EP ↔ fichier : chaque entrée (PTS, paquet) désigne un début de PES BL portant ce PTS (précision de la
    table : bits de poids faible ignorés) ; la première désigne le **premier** PES BL livré, présenté à ``IN``
    (demi-image près)."""
    points = list(entry_points)
    if not points:
        raise PassCheckError("table EP de la couche de base vide")
    spns = np.asarray(base["spn"]).astype(np.int64)
    if not spns.size or int(spns[0]) != points[0][1]:
        raise PassCheckError("première entrée EP ailleurs qu'au premier PES de la couche de base livré")
    for rank, (pts, spn) in enumerate(points):
        index = int(np.searchsorted(spns, spn))
        if index >= len(spns) or int(spns[index]) != spn:
            raise PassCheckError(f"entrée EP {rank} : aucun début d'image BL au paquet {spn}")
        if (int(base["pts"][index]) >> 9) != (pts >> 9):
            raise PassCheckError(f"entrée EP {rank} : image BL du paquet {spn} datée autrement que la table EP")
    if abs(int(base["pts"][0]) - in_90k) > frame_90k / 2:
        raise PassCheckError("premier point d'accès de la couche de base éloigné de IN")


def check_end(base: np.ndarray, *, out_90k: int, frame_90k: float) -> None:
    """Fin de la dernière image BL présentée (plus grand PTS + une image) à moins d'une demi-image de ``OUT``."""
    end = int(np.asarray(base["pts"]).max()) + frame_90k
    if abs(end - out_90k) > frame_90k / 2:
        raise PassCheckError(
            f"lecture incomplète : dernière image BL finissant à {end:.0f} (90 kHz), OUT à {out_90k}")


def check_bounds(spec: StreamSpec, records: "DiskArray | np.ndarray", *, in_90k: int, out_90k: int,
                 frame_90k: float, ranks: np.ndarray | None = None, units_path: Path | None = None) -> None:
    """Bornes de présentation (conventions E1 du plan) sur **chaque** PTS du relevé source, avant quantification.

    Vidéo (BL et EL) : image ≥ ``IN`` (demi-image près) et < ``OUT`` ; audio : chaque unité ≥ ``IN`` et < ``OUT``
    — PES, et unités d'un PES découpé, datées du PTS du PES plus la durée des unités qui les précèdent (une unité
    commencée avant ``OUT`` peut finir après) ; PG : ``IN`` ≤ PTS de composition (PCS) < ``OUT``, autres segments
    libres (instants de décodage) ; sous-titres texte : hors du filtre de libbluray, non bornés.
    """

    if spec.kind == "text":
        return
    units = _UnitCursor(units_path) if spec.kind == "audio" else None
    try:
        _bound(spec, records, in_90k, out_90k, frame_90k,
               np.arange(len(records), dtype=np.int64) if ranks is None else ranks, units)
    finally:
        if units is not None:
            units.close()


def _bound(spec: StreamSpec, records: "DiskArray | np.ndarray", in_90k: int, out_90k: int, frame_90k: float,
           record_ranks: np.ndarray, units: "_UnitCursor | None") -> None:
    from core.bluray_p7.survey import COMPOSITION

    for offset in range(0, len(records), CHUNK):
        window = np.asarray(records[offset:offset + CHUNK])
        pts = window["pts"]
        if spec.kind == "pgs":
            pts = pts[(window["flags"] & COMPOSITION) != 0]
            low, high_ok = pts >= in_90k, pts < out_90k
        elif spec.kind == "video":
            low, high_ok = pts >= in_90k - frame_90k / 2, pts < out_90k
        else:
            starts = [pts]
            for local in np.flatnonzero(window["units"] > 1).tolist():
                found = units.get(int(record_ranks[offset + local])) if units is not None else None
                rate = int(window["rate"][local])
                if found is None or rate <= 0:
                    raise PassCheckError(f"{spec.name} : unités du PES {int(window['spn'][local])} introuvables")
                elapsed = np.cumsum([rescale(int(value), rate) for value in found[1][:-1]], dtype=np.int64)
                starts.append(int(pts[local]) + elapsed)
            pts = np.concatenate(starts)
            low, high_ok = pts >= in_90k, pts < out_90k
        bad = np.flatnonzero((pts >= 0) & ~(low & high_ok))
        if bad.size:
            value = int(pts[bad[0]])
            where = "avant IN" if value < in_90k else "à OUT ou après"
            raise PassCheckError(
                f"{spec.name} : présentation {where} livrée par libbluray (PTS {value}, IN {in_90k}, OUT {out_90k}) ; "
                "retirez la piste ou choisissez « Remux HDR10, base seule »")


def audio_gaps(packets: np.ndarray, origin: int, *, limit: int = 1000) -> tuple[list[tuple[int, int]], int]:
    """Trous d'un flux audio continu (PTS + durée ≠ PTS suivant, au tick) : premiers (instant absolu, écart en
    ticks) et nombre total."""
    found: list[tuple[int, int]] = []
    total = 0
    previous_end: int | None = None
    for offset in range(0, len(packets), CHUNK):
        window = np.asarray(packets[offset:offset + CHUNK])
        if not window.size:
            continue
        pts = window["pts"]
        ends = pts + window["duration"]
        following = pts[1:]
        gap = np.flatnonzero((window["duration"][:-1] > 0) & (following != ends[:-1]))
        if previous_end is not None and int(pts[0]) != previous_end:
            total += 1
            if len(found) < limit:
                found.append((previous_end + origin, int(pts[0]) - previous_end))
        total += int(gap.size)
        for index in gap[:max(0, limit - len(found))].tolist():
            found.append((int(pts[index] + origin + window["duration"][index]), int(following[index] - ends[index])))
        previous_end = int(ends[-1]) if window["duration"][-1] > 0 else None
    return found, total


def pgs_units(segment_types: np.ndarray) -> tuple[list[tuple[int, int]], set[int]]:
    """Unités écrites par le muxeur Matroska (``pgs_frame_merge`` : un bloc par END) : jeux complets PCS … END et
    groupes orphelins (segments sans PCS jusqu'au END, ou jusqu'à la fin) ; rend aussi les rangs orphelins."""
    units: list[tuple[int, int]] = []
    orphans: set[int] = set()
    start: int | None = None
    complete = False
    kinds = segment_types.tolist()
    for rank, kind in enumerate(kinds):
        if start is None:
            start, complete = rank, kind == PCS
        elif kind == PCS:
            units.append((start, rank - 1))
            orphans.add(len(units) - 1)
            start, complete = rank, True
        if kind == END:
            units.append((start, rank))
            if not complete:
                orphans.add(len(units) - 1)
            start = None
    if start is not None:
        units.append((start, len(kinds) - 1))
        orphans.add(len(units) - 1)
    return units, orphans


def quantized_ms(pts_90k: np.ndarray) -> np.ndarray:
    """Horodatage Matroska (1 ms) d'un PTS relatif à 90 kHz, arrondi au plus proche (mesuré en A0)."""
    return np.floor(np.asarray(pts_90k) / 90 + 0.5).astype(np.int64)


class ExpectedUnits:
    """Unités attendues d'une piste écrite (relevé FFmpeg) : instant quantifié, taille dans la représentation
    commune, durée (ms, -1 : aucune) ; unités sans horodatage (groupes orphelins retirés ensuite).

    Paquets : calculés par fenêtres depuis le relevé projeté (mémoire bornée) ; PGS : un bloc par jeu, en mémoire.
    """

    _WINDOW = 1 << 16

    def __init__(self, packets: np.ndarray, *, csizes: np.ndarray | None = None,
                 units: list[tuple[int, int]] | None = None, untimed: set[int] | None = None) -> None:
        self.untimed = frozenset(untimed or ())
        self._packets = packets
        self._csizes = csizes
        self._window = (-1, np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64))
        self._grouped: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
        if units is not None:
            pts = np.asarray(packets["pts"]).astype(np.int64)
            sizes = np.asarray(packets["size"]).astype(np.int64)
            firsts = np.array([unit[0] for unit in units], dtype=np.int64)
            lasts = np.array([unit[1] for unit in units], dtype=np.int64)
            cumulative = np.concatenate(([0], np.cumsum(sizes)))
            self._grouped = (quantized_ms(pts[firsts]) if firsts.size else np.zeros(0, dtype=np.int64),
                             cumulative[lasts + 1] - cumulative[firsts], np.full(firsts.size, -1, dtype=np.int64))
            self._length = len(units)
        else:
            self._length = len(packets)

    @classmethod
    def from_packets(cls, packets: np.ndarray, *, csizes: np.ndarray | None = None,
                     units: list[tuple[int, int]] | None = None, untimed: set[int] | None = None) -> "ExpectedUnits":
        """``csizes`` : taille commune de chaque paquet (vidéo : NAL normalisées préfixées de 4 octets) ;
        ``units`` : regroupement des paquets en blocs (PGS : un bloc par jeu)."""
        return cls(packets, csizes=csizes, units=units, untimed=untimed)

    def __len__(self) -> int:
        return self._length

    def at(self, rank: int) -> tuple[int, int, int]:
        """(instant ms, taille, durée ms ou -1) de l'unité ``rank``."""
        if self._grouped is not None:
            return (int(self._grouped[0][rank]), int(self._grouped[1][rank]), int(self._grouped[2][rank]))
        start, stamps, sizes, durations = self._window
        if not start <= rank < start + len(stamps):
            start = rank - rank % self._WINDOW
            part = np.asarray(self._packets[start:start + self._WINDOW])
            stamps = quantized_ms(part["pts"].astype(np.int64))
            source = self._csizes[start:start + self._WINDOW] if self._csizes is not None else part["size"]
            sizes = np.asarray(source).astype(np.int64)
            duration = part["duration"].astype(np.int64)
            durations = np.where(duration > 0, np.floor(duration / 90 + 0.5), -1).astype(np.int64)
            self._window = (start, stamps, sizes, durations)
        offset = rank - start
        return int(stamps[offset]), int(sizes[offset]), int(durations[offset])


@dataclass
class WrittenTrack:
    """Blocs écrits d'une piste, comparés un à un à leurs unités attendues pendant une lecture déjà faite."""

    video: bool
    length_size: int = 4
    expected: ExpectedUnits | None = None
    label: str = ""
    count: int = 0
    first_timestamp_ns: int | None = None
    digest: "hashlib.blake2b" = field(default_factory=lambda: hashlib.blake2b(digest_size=32))
    error: str | None = None

    def add(self, timestamp_ns: int, duration_ns: int | None, payload: bytes) -> None:
        rank = self.count
        self.count += 1
        if self.first_timestamp_ns is None:
            self.first_timestamp_ns = timestamp_ns
        size = 0
        if self.video:
            offset = 0
            while offset + self.length_size <= len(payload):
                length = int.from_bytes(payload[offset:offset + self.length_size], "big")
                offset += self.length_size
                nal = payload[offset:offset + length].rstrip(b"\0")
                offset += length
                if nal:
                    update_nal_digest(self.digest, nal)
                    size += 4 + len(nal)
        else:
            self.digest.update(payload)
            size = len(payload)
        expected = self.expected
        if expected is None or self.error is not None:
            return
        name = self.label or "piste"
        if rank >= len(expected):
            self.error = f"{name} : bloc {rank} écrit au-delà des {len(expected)} unités lues par la passe"
            return
        stamp_ms, unit_size, unit_duration = expected.at(rank)
        if unit_size != size:
            self.error = f"{name} : bloc {rank} de {size} octets pour une unité de {unit_size}"
        elif rank not in expected.untimed and timestamp_ns != stamp_ms * 1_000_000:
            self.error = f"{name} : bloc {rank} écrit à {timestamp_ns / 1e6:g} ms au lieu de {stamp_ms} ms"
        elif duration_ns is not None and (unit_duration < 0 or duration_ns != unit_duration * 1_000_000):
            # Durée explicite : celle de l'unité, arrondie à la milliseconde comme le muxeur ; durées implicites :
            # différences d'instants déjà confrontés un à un.
            self.error = f"{name} : bloc {rank} d'une durée de {duration_ns / 1e6:g} ms différente de son unité"


def check_written(spec: StreamSpec, written: WrittenTrack, source_digest: str) -> None:
    """Écriture confirmée : erreurs relevées au fil de la lecture, nombre de blocs, empreinte forte."""
    name = spec.name
    if written.error is not None:
        raise PassCheckError(written.error)
    expected = written.expected
    if expected is not None and written.count != len(expected):
        raise PassCheckError(f"{name} : {len(expected)} unités lues par la passe, {written.count} blocs écrits")
    if written.digest.hexdigest() != source_digest:
        raise PassCheckError(f"{name} : contenu écrit différent de la source (empreinte forte)")


def survey_records(path: Path) -> DiskArray:
    return DiskArray(path, RECORD)
