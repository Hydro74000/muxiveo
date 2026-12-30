"""Chronologie d'un HEVC brut (Annex B) et écriture en Matroska daté, sans réencodage.

Le flux n'a pas d'horodatage : chaque image prend son rang d'affichage (POC, ``poc.py``) à la cadence du flux. Les
images restent écrites dans l'ordre de décodage. FFmpeg ne sait pas le faire (images B sans horodatage refusées ;
``dts2pts`` place mal les dernières images).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from typing import Callable

from core.matroska.hevc.access_units import iter_hevc_access_units
from core.matroska.hevc.poc import PocError, iter_picture_units, iter_pictures
from core.matroska.ids import SIMPLE_BLOCK_FLAG_KEYFRAME
from core.matroska.mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack
from core.matroska.reader import MatroskaBlock, MatroskaTrack
from core.matroska.timestamps import TimestampSequence
from core.matroska.writer import MatroskaWriter

_NAL_VCL_LAST = 31
_IRAP, _RASL = range(16, 24), (8, 9)
_PARAMETER_SETS, _TIMED_SETS = (32, 33, 34), (32, 33)      # VPS, SPS, PPS ; ceux qui portent la cadence


@dataclass(frozen=True)
class RawTimestamps(TimestampSequence):
    """Horodatages des images gardées ; ``kept`` : pour chaque image du flux, gardée ou non."""

    kept: tuple[bool, ...] = ()


@dataclass(frozen=True)
class _Picture:
    key: tuple[int, int]        # (séquence codée, POC)
    #: Faux : RASL d'une CRA qui ouvre une séquence (flux coupé), sans références : aucun décodeur ne l'affiche.
    shown: bool
    rate: Fraction


def _pictures(source: Path, rate: Fraction, rate_of: Callable[[bytes], Fraction | None] | None,
              cancelled: Callable[[], bool] | None, progress: Callable[[int], None] | None) -> Iterator[_Picture]:
    """Images en ordre de décodage ; ``rate_of`` : cadence d'une séquence dont les jeux de paramètres ont changé."""
    parameters: dict[int, bytes] = {}
    rates: dict[tuple[bytes, ...], Fraction] = {}
    sequence, starts_sequence = -1, False
    for key, _kinds, unit in iter_picture_units(source, cancelled=cancelled, progress=progress):
        parameters.update((nal.nal_type, nal.payload) for nal in unit.nal_units if nal.nal_type in _PARAMETER_SETS)
        nal_type = next(nal.nal_type for nal in unit.nal_units if nal.nal_type <= _NAL_VCL_LAST and nal.first_slice_in_pic)
        if nal_type in _IRAP:
            starts_sequence, sequence = key[0] != sequence, key[0]
            if starts_sequence and rate_of is not None:
                signature = tuple(parameters.get(kind, b"") for kind in _TIMED_SETS)
                if signature not in rates:
                    head = b"".join(b"\0\0\0\1" + parameters[kind] for kind in _PARAMETER_SETS if kind in parameters)
                    rates[signature] = (rate_of(head + unit.payload) if rates else None) or rate
                rate = rates[signature]
        yield _Picture(key, not (nal_type in _RASL and starts_sequence), rate)


def display_ranks(keys: Iterable[tuple[int, int]]) -> list[int]:
    """Rang d'affichage de chaque image, données en ordre de décodage par leur clé (séquence codée, POC)."""
    listed = list(keys)
    ranks = [0] * len(listed)
    for rank, index in enumerate(sorted(range(len(listed)), key=listed.__getitem__)):
        ranks[index] = rank
    return ranks


def raw_hevc_timestamps(source: Path, rate: Fraction, *, rate_of: Callable[[bytes], Fraction | None] | None = None,
                        every_picture: bool = False, cancelled: Callable[[], bool] | None = None,
                        progress: Callable[[int], None] | None = None) -> RawTimestamps:
    """Horodatages (ordre de décodage) des images de ``source``, la première à zéro : ``rate`` i/s, ou la cadence
    ``rate_of`` (extrait Annex B d'une séquence) des séquences dont les jeux de paramètres changent.

    ``every_picture`` : images jamais affichées datées aussi. :class:`PocError` si le flux est illisible ou vide ;
    ``progress`` : octets lus.
    """
    if rate <= 0:
        raise PocError("cadence nulle")
    pictures = list(_pictures(source, rate, rate_of, cancelled, progress))
    kept = [every_picture or picture.shown for picture in pictures]
    listed = [picture for picture, keep in zip(pictures, kept) if keep]
    if not listed:
        raise PocError("aucune image HEVC")
    pts, durations = [0] * len(listed), [0] * len(listed)
    origin, count, current = Fraction(0), 0, listed[0].rate   # départ, images et cadence de la plage à cadence égale
    for index in sorted(range(len(listed)), key=lambda index: listed[index].key):
        if listed[index].rate != current:
            origin, count, current = origin + count / current, 0, listed[index].rate
        start, end = round((origin + count / current) * 1000), round((origin + (count + 1) / current) * 1000)
        pts[index], durations[index] = start, end - start
        count += 1
    return RawTimestamps(
        pts_ms=tuple(pts), durations_ms=tuple(durations),
        nominal_frame_duration_ns=round(Fraction(1_000_000_000) / listed[0].rate), kept=tuple(kept),
    )


def reordered_timestamps(source: Path, presentation: TimestampSequence, *,
                         cancelled: Callable[[], bool] | None = None) -> TimestampSequence:
    """``presentation`` (images dans l'ordre d'affichage) rangée dans l'ordre de décodage de ``source``.

    Pour un flux réencodé, dont l'ordre de décodage n'est plus celui de la vidéo d'origine. Images en trop : placées
    à la suite, à la cadence nominale.
    """
    ranks = display_ranks(key for key, _kinds in iter_pictures(source, cancelled=cancelled))
    pts, durations = list(presentation.pts_ms), list(presentation.durations_ms)
    while len(pts) < len(ranks):
        pts.append(pts[-1] + durations[-1])
        durations.append(durations[-1])
    return TimestampSequence(tuple(pts[rank] for rank in ranks), tuple(durations[rank] for rank in ranks),
                             presentation.nominal_frame_duration_ns)


def write_raw_hevc_mkv(source: Path, output: Path, track: MatroskaTrack, timestamps: RawTimestamps, *,
                       cancelled: Callable[[], bool] | None = None,
                       progress: Callable[[int], None] | None = None) -> None:
    """Écrit ``source`` dans ``output``, une image par bloc aux horodatages donnés, sous l'en-tête ``track``.

    Toutes les NAL des images gardées sont reprises, dans l'ordre du flux. ``progress`` : octets lus.
    """
    length_size = (track.codec_private[21] & 0x03) + 1
    track = replace(track, default_duration_ns=timestamps.nominal_frame_duration_ns)

    def packets() -> Iterator[MatroskaMuxPacket]:
        seen = count = 0
        for unit in iter_hevc_access_units(source, cancel_cb=cancelled, progress_cb=progress):
            if not any(nal.nal_type <= _NAL_VCL_LAST and nal.first_slice_in_pic for nal in unit.nal_units):
                continue                        # unité sans image (paramètres seuls), ignorée aussi au calcul des rangs
            if seen >= len(timestamps.kept):
                raise PocError("flux modifié pendant sa lecture")
            seen += 1
            if not timestamps.kept[seen - 1]:
                continue
            pts = timestamps.pts_ms[count]
            yield MatroskaMuxPacket(1, MatroskaBlock(
                track_number=1, timestamp_ms=pts, timestamp_ns=pts * 1_000_000,
                flags=SIMPLE_BLOCK_FLAG_KEYFRAME if unit.is_keyframe else 0,
                payload=b"".join(part for nal in unit.nal_units
                                 for part in (len(nal.payload).to_bytes(length_size, "big"), nal.payload)),
            ), source_sequence=count)
            count += 1
        if seen != len(timestamps.kept):
            raise PocError("flux modifié pendant sa lecture")

    duration_ms = timestamps.total_duration_ms
    MatroskaWriter().write(MatroskaMuxPlan(
        output=output,
        tracks=(MatroskaMuxTrack(output, track, 1, track.uid, patch_language=False, patch_name=False,
                                 patch_flags=False),),
        packets=packets(), duration_ms=duration_ms, duration_ns=duration_ms * 1_000_000,
    ), cancel_cb=cancelled)


__all__ = ["RawTimestamps", "display_ranks", "raw_hevc_timestamps", "reordered_timestamps", "write_raw_hevc_mkv"]
