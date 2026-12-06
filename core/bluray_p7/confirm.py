"""Confrontations de la passe : relevé indépendant ↔ relevé FFmpeg (``framecrc``) ↔ MKV écrits.

Couverture ordonnée (octets, frontières, temps, adler32 de localisation), origine de la passe, appariement BL / EL
au tick, table EP ↔ fichier, fin de lecture, bornes de présentation de chaque piste retenue, continuité des flux
audio et écriture confirmée (nombre, ordre, horodatage quantifié et empreinte forte de chaque bloc écrit).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re
from typing import Iterable

import numpy as np

from core.bluray_p7.survey import MALFORMED, RECORD, update_nal_digest

CRC = np.dtype([("dts", "<i8"), ("pts", "<i8"), ("duration", "<i8"), ("size", "<u4"), ("adler", "<u4")])
_ADLER_BASE = 65521
_NO_PTS = -(1 << 62)
#: Types de segments PGS (HDMV) : composition, fenêtres, palette, objet, fin de jeu.
PCS, WDS, PDS, ODS, END = 0x16, 0x17, 0x14, 0x15, 0x80


class PassCheckError(RuntimeError):
    """Écart entre la source, le relevé de la passe et les fichiers écrits : la préparation est refusée."""


@dataclass(frozen=True)
class StreamSpec:
    """Flux démultiplexé de la passe : rang dans ``framecrc``, PID, flux du PID (extension), nature."""

    crc_index: int
    pid: int
    group: int
    kind: str  # "video" | "audio" | "pgs" | "ig"
    extensions: frozenset[int] | None = None  # None : toutes les extensions du PID
    label: str = ""

    @property
    def name(self) -> str:
        return self.label or f"PID 0x{self.pid:04x}"


def parse_framecrc(path: Path) -> dict[int, np.ndarray]:
    """Paquets par flux (``framecrc`` : DTS, PTS, durée, taille, adler32 initialisé à 0), base de temps 1/90000."""
    rows: dict[int, list[tuple[int, int, int, int, int]]] = {}
    timebase = re.compile(r"#tb (\d+): (\d+)/(\d+)")
    with path.open("r", encoding="ascii", errors="replace") as handle:
        for line in handle:
            if line.startswith("#"):
                match = timebase.match(line)
                if match and (int(match.group(2)), int(match.group(3))) != (1, 90000):
                    raise PassCheckError(f"base de temps inattendue du relevé de la passe : {line.strip()}")
                continue
            fields = [value.strip() for value in line.split(",")]
            if len(fields) < 6:
                continue
            dts = _NO_PTS if fields[1] == "NOPTS" else int(fields[1])
            pts = _NO_PTS if fields[2] == "NOPTS" else int(fields[2])
            rows.setdefault(int(fields[0]), []).append((dts, pts, int(fields[3]), int(fields[4]), int(fields[5], 16)))
    return {index: np.array(values, dtype=CRC) for index, values in rows.items()}


def adler0_combine(first: int, second: int, second_length: int) -> int:
    """adler32 (initialisé à 0) de la concaténation de deux charges."""
    s1a, s2a = first & 0xFFFF, first >> 16
    s1b, s2b = second & 0xFFFF, second >> 16
    s1 = (s1a + s1b) % _ADLER_BASE
    s2 = (s2a + s2b + second_length % _ADLER_BASE * s1a) % _ADLER_BASE
    return s1 | (s2 << 16)


def stream_records(records: np.ndarray, spec: StreamSpec) -> np.ndarray:
    if spec.extensions is None:
        return records
    return records[np.isin(records["ext"], np.array(sorted(spec.extensions), dtype=np.int16))]


@dataclass
class CoverageResult:
    """Correspondance paquet FFmpeg → PES du relevé (index du premier PES de chaque paquet)."""

    first_pes: np.ndarray
    pes_per_packet: np.ndarray


def pass_origin(base_records: np.ndarray, base_packets: np.ndarray) -> int:
    """Origine de la passe (90 kHz) : départ absolu de la BL au relevé indépendant − PTS relatif au relevé FFmpeg."""
    if not base_records.size or not base_packets.size or base_records["pts"][0] < 0:
        raise PassCheckError("couche de base absente du relevé de la passe")
    return int(base_records["pts"][0]) - int(base_packets["pts"][0])


def check_coverage(spec: StreamSpec, records: np.ndarray, packets: np.ndarray, origin: int) -> CoverageResult:
    """Couverture ordonnée : chaque octet de chaque PES du flux dans un paquet FFmpeg, dans l'ordre, au bon instant.

    Un paquet commence à une frontière de PES et peut en regrouper plusieurs consécutifs (DTS-HD : cœur et
    extension au même PTS) ; tout PES regroupé porteur d'un PTS doit avoir celui du paquet. Aucun découpage de PES
    n'est admis (aucun observé sur les codecs des disques mesurés).
    """
    name = spec.name
    if records.size and np.any(records["flags"] & MALFORMED):
        bad = int(records["spn"][np.flatnonzero(records["flags"] & MALFORMED)[0]])
        raise PassCheckError(f"{name} : PES malformé au paquet {bad} du clip")
    sizes = records["size"].astype(np.int64)
    if int(sizes.sum()) != int(packets["size"].astype(np.int64).sum()):
        raise PassCheckError(
            f"{name} : {int(sizes.sum())} octets relevés dans la source, {int(packets['size'].sum())} lus par la passe")
    ends = np.cumsum(sizes)
    packet_ends = np.cumsum(packets["size"].astype(np.int64))
    boundaries = np.searchsorted(ends, packet_ends)
    if np.any(boundaries >= len(ends)) or np.any(ends[np.minimum(boundaries, len(ends) - 1)] != packet_ends):
        rank = int(np.flatnonzero(ends[np.minimum(boundaries, len(ends) - 1)] != packet_ends)[0])
        raise PassCheckError(f"{name} : paquet {rank} de la passe coupé à l'intérieur d'un PES (découpage non admis)")
    first = np.concatenate(([0], boundaries[:-1] + 1)).astype(np.int64)
    count = (boundaries + 1 - first).astype(np.int64)
    expected_pts = records["pts"][first]
    absolute = packets["pts"] + origin
    wrong = np.flatnonzero((expected_pts >= 0) & (packets["pts"] != _NO_PTS) & (absolute != expected_pts))
    if wrong.size:
        rank = int(wrong[0])
        raise PassCheckError(
            f"{name} : paquet {rank} de la passe à {int(absolute[rank])} (90 kHz), PES source à {int(expected_pts[rank])}")
    grouped = np.flatnonzero(count > 1)
    for rank in grouped.tolist():
        members = records[first[rank]:first[rank] + count[rank]]
        stamped = members["pts"][members["pts"] >= 0]
        if stamped.size and np.any(stamped != stamped[0]):
            raise PassCheckError(f"{name} : paquet {rank} de la passe regroupe des PES d'instants différents")
    adlers = records["adler"].astype(np.int64)
    combined = adlers[first].copy()
    for rank in grouped.tolist():
        value = int(adlers[first[rank]])
        for member in range(first[rank] + 1, first[rank] + count[rank]):
            value = adler0_combine(value, int(adlers[member]), int(sizes[member]))
        combined[rank] = value
    mismatch = np.flatnonzero(combined != packets["adler"].astype(np.int64))
    if mismatch.size:
        raise PassCheckError(f"{name} : charge du paquet {int(mismatch[0])} de la passe différente de la source")
    return CoverageResult(first, count)


def check_layer_pairing(base: np.ndarray, enhancement: np.ndarray, base_packets: np.ndarray,
                        enhancement_packets: np.ndarray) -> None:
    """BL et EL appariées au rang, au tick (90 kHz), à la source comme dans la passe."""
    if base.size != enhancement.size or base_packets.size != enhancement_packets.size:
        raise PassCheckError(
            f"Dolby Vision : {base.size} images BL et {enhancement.size} images EL dans la source "
            f"({base_packets.size} / {enhancement_packets.size} dans la passe)")
    for label, left, right in (("source", base["pts"], enhancement["pts"]),
                               ("passe", base_packets["pts"], enhancement_packets["pts"])):
        apart = np.flatnonzero(left != right)
        if apart.size:
            rank = int(apart[0])
            raise PassCheckError(f"Dolby Vision : BL et EL désappariées au rang {rank} ({label}, au tick près)")


def check_entry_points(base: np.ndarray, entry_points: Iterable[tuple[int, int]], *, in_90k: int,
                       frame_90k: float) -> None:
    """Table EP ↔ fichier : chaque entrée (PTS, paquet) désigne un début de PES BL portant ce PTS (précision de la
    table : bits de poids faible ignorés) ; la première présente la première image à ``IN`` (demi-image près)."""
    points = list(entry_points)
    if not points:
        raise PassCheckError("table EP de la couche de base vide")
    spns = base["spn"].astype(np.int64)
    for rank, (pts, spn) in enumerate(points):
        index = int(np.searchsorted(spns, spn))
        if index >= len(spns) or int(spns[index]) != spn:
            raise PassCheckError(f"entrée EP {rank} : aucun début d'image BL au paquet {spn}")
        if (int(base["pts"][index]) >> 9) != (pts >> 9):
            raise PassCheckError(f"entrée EP {rank} : image BL du paquet {spn} datée autrement que la table EP")
    first_pts = int(base["pts"][int(np.searchsorted(spns, points[0][1]))])
    if abs(first_pts - in_90k) > frame_90k / 2:
        raise PassCheckError("premier point d'accès de la couche de base éloigné de IN")


def check_end(base: np.ndarray, *, out_90k: int, frame_90k: float) -> None:
    """Fin de la dernière image BL présentée (plus grand PTS + une image) à moins d'une demi-image de ``OUT``."""
    end = int(base["pts"].max()) + frame_90k
    if abs(end - out_90k) > frame_90k / 2:
        raise PassCheckError(
            f"lecture incomplète : dernière image BL finissant à {end:.0f} (90 kHz), OUT à {out_90k}")


def check_bounds(spec: StreamSpec, records: np.ndarray, *, in_90k: int, out_90k: int, frame_90k: float,
                 segment_types: np.ndarray | None = None) -> None:
    """Bornes de présentation (conventions E1) sur **chaque** PTS du relevé source, avant toute quantification.

    Vidéo : image ≥ ``IN`` (demi-image près) et < ``OUT`` ; audio : unité ≥ ``IN`` et ≤ ``OUT`` (convention de
    libbluray : l'unité à ``OUT`` est lue) ; PG / IG : ``IN`` ≤ PTS de composition < ``OUT``, segments de
    préparation libres (instants de décodage).
    """
    pts = records["pts"]
    if spec.kind in ("pgs", "ig"):
        if segment_types is None:
            raise PassCheckError(f"{spec.name} : types de segments graphiques inconnus")
        pts = pts[segment_types == (PCS if spec.kind == "pgs" else 0x18)]
        low, high_ok = pts >= in_90k, pts < out_90k
    elif spec.kind == "video":
        low, high_ok = pts >= in_90k - frame_90k / 2, pts < out_90k
    else:
        low, high_ok = pts >= in_90k, pts <= out_90k
    stamped = pts >= 0
    bad = np.flatnonzero(stamped & ~(low & high_ok))
    if bad.size:
        value = int(pts[bad[0]])
        where = "avant IN" if value < in_90k else "après OUT"
        raise PassCheckError(
            f"{spec.name} : présentation {where} livrée par libbluray (PTS {value}, IN {in_90k}, OUT {out_90k}) ; "
            "retirez la piste ou choisissez « Remux HDR10, base seule »")


def audio_gaps(packets: np.ndarray, origin: int) -> list[tuple[int, int]]:
    """Trous d'un flux audio continu (PTS + durée ≠ PTS suivant, au tick) : (instant absolu, écart en ticks)."""
    if packets.size < 2:
        return []
    following = packets["pts"][1:]
    expected = packets["pts"][:-1] + packets["duration"][:-1]
    gap = np.flatnonzero((packets["duration"][:-1] > 0) & (following != expected))
    return [(int(packets["pts"][index] + origin), int(following[index] - expected[index])) for index in gap.tolist()]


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


def display_sets(segment_types: np.ndarray) -> list[tuple[int, int]]:
    """Jeux d'affichage PGS (rangs de segments [début, fin]) : PCS … END, comme le regroupement du muxeur."""
    sets: list[tuple[int, int]] = []
    start = None
    for rank, kind in enumerate(segment_types.tolist()):
        if kind == PCS:
            start = rank
        elif kind == END and start is not None:
            sets.append((start, rank))
            start = None
    return sets


@dataclass
class WrittenTrack:
    """Blocs écrits d'une piste, accumulés pendant une lecture que la préparation fait déjà."""

    video: bool
    length_size: int = 4
    count: int = 0
    timestamps: list[int] = field(default_factory=list)  # ns
    durations: list[int] = field(default_factory=list)  # ns, -1 si absente
    sizes: list[int] = field(default_factory=list)
    digest: "hashlib.blake2b" = field(default_factory=lambda: hashlib.blake2b(digest_size=32))

    def add(self, timestamp_ns: int, duration_ns: int | None, payload: bytes) -> None:
        self.count += 1
        self.timestamps.append(timestamp_ns)
        self.durations.append(-1 if duration_ns is None else duration_ns)
        if self.video:
            size = 0
            offset = 0
            while offset + self.length_size <= len(payload):
                length = int.from_bytes(payload[offset:offset + self.length_size], "big")
                offset += self.length_size
                nal = payload[offset:offset + length]
                offset += length
                update_nal_digest(self.digest, nal)
                size += len(nal)
            self.sizes.append(size)
        else:
            self.digest.update(payload)
            self.sizes.append(len(payload))


def quantized_ms(pts_90k: np.ndarray) -> np.ndarray:
    """Horodatage Matroska (1 ms) d'un PTS relatif à 90 kHz, arrondi au plus proche (mesuré en A0)."""
    return np.floor(pts_90k / 90 + 0.5).astype(np.int64)


def check_written(spec: StreamSpec, packets: np.ndarray, written: WrittenTrack, source_digest: str, *,
                  units: list[tuple[int, int]] | None = None, untimed: set[int] | None = None) -> None:
    """Écriture confirmée : bloc i = unité i du relevé de la passe (paquet, ou jeu d'affichage PGS), même instant
    quantifié à 1 ms, même empreinte forte que la source dans la représentation commune."""
    name = spec.name
    if units is None:
        unit_pts = packets["pts"]
    else:
        unit_pts = np.array([packets["pts"][first] for first, _last in units], dtype=np.int64)
    if written.count != len(unit_pts):
        raise PassCheckError(f"{name} : {len(unit_pts)} unités lues par la passe, {written.count} blocs écrits")
    expected = quantized_ms(unit_pts)
    actual = np.array(written.timestamps, dtype=np.int64) // 1_000_000
    mismatch = expected != actual
    if untimed:
        mismatch[np.array(sorted(untimed), dtype=np.int64)] = False  # groupes orphelins retirés ensuite
    wrong = np.flatnonzero(mismatch)
    if wrong.size:
        rank = int(wrong[0])
        raise PassCheckError(f"{name} : bloc {rank} écrit à {int(actual[rank])} ms au lieu de {int(expected[rank])} ms")
    if written.digest.hexdigest() != source_digest:
        raise PassCheckError(f"{name} : contenu écrit différent de la source (empreinte forte)")


def survey_records(path: Path) -> np.ndarray:
    return np.fromfile(path, dtype=RECORD) if path.exists() else np.zeros(0, dtype=RECORD)
