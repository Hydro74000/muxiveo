"""Chronologie d'un HEVC brut (Annex B) et écriture en Matroska daté, sans réencodage.

Le flux n'a pas d'horodatage : chaque image prend son rang d'affichage (POC, ``poc.py``) à la cadence du flux. Les
images restent écrites dans l'ordre de décodage. FFmpeg ne sait pas le faire (images B sans horodatage refusées ;
``dts2pts`` place mal les dernières images).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Callable

from core.matroska.hevc.access_units import iter_hevc_access_units
from core.matroska.hevc.poc import PocError, iter_pictures
from core.matroska.ids import SIMPLE_BLOCK_FLAG_KEYFRAME
from core.matroska.mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack
from core.matroska.reader import MatroskaBlock, MatroskaTrack
from core.matroska.timestamps import TimestampSequence
from core.matroska.writer import MatroskaWriter

_NAL_VCL_LAST = 31


def display_ranks(keys: Iterable[tuple[int, int]]) -> list[int]:
    """Rang d'affichage de chaque image, données en ordre de décodage par leur clé (séquence codée, POC)."""
    listed = list(keys)
    ranks = [0] * len(listed)
    for rank, index in enumerate(sorted(range(len(listed)), key=listed.__getitem__)):
        ranks[index] = rank
    return ranks


def raw_hevc_timestamps(source: Path, rate: Fraction, *, cancelled: Callable[[], bool] | None = None,
                        progress: Callable[[int], None] | None = None) -> TimestampSequence:
    """Horodatages (ordre de décodage) des images de ``source`` affichées à ``rate`` i/s, la première à zéro.

    :class:`PocError` si le flux est illisible ou vide ; ``progress`` : octets lus.
    """
    if rate <= 0:
        raise PocError("cadence nulle")
    ranks = display_ranks(key for key, _kinds in iter_pictures(source, cancelled=cancelled, progress=progress))
    if not ranks:
        raise PocError("aucune image HEVC")
    starts = [round(rank * 1000 / rate) for rank in range(len(ranks) + 1)]
    return TimestampSequence(
        pts_ms=tuple(starts[rank] for rank in ranks),
        durations_ms=tuple(starts[rank + 1] - starts[rank] for rank in ranks),
        nominal_frame_duration_ns=round(Fraction(1_000_000_000) / rate),
    )


def write_raw_hevc_mkv(source: Path, output: Path, track: MatroskaTrack, timestamps: TimestampSequence, *,
                       cancelled: Callable[[], bool] | None = None,
                       progress: Callable[[int], None] | None = None) -> None:
    """Écrit ``source`` dans ``output``, une image par bloc aux horodatages donnés, sous l'en-tête ``track``.

    Toutes les NAL sont gardées, dans l'ordre du flux. ``progress`` : octets lus.
    """
    length_size = (track.codec_private[21] & 0x03) + 1
    track = replace(track, default_duration_ns=timestamps.nominal_frame_duration_ns)

    def packets() -> Iterator[MatroskaMuxPacket]:
        count = 0
        for unit in iter_hevc_access_units(source, cancel_cb=cancelled, progress_cb=progress):
            if not any(nal.nal_type <= _NAL_VCL_LAST and nal.first_slice_in_pic for nal in unit.nal_units):
                continue                        # unité sans image (paramètres seuls), ignorée aussi au calcul des rangs
            if count >= len(timestamps):
                raise PocError("flux modifié pendant sa lecture")
            pts = timestamps.pts_ms[count]
            yield MatroskaMuxPacket(1, MatroskaBlock(
                track_number=1, timestamp_ms=pts, timestamp_ns=pts * 1_000_000,
                flags=SIMPLE_BLOCK_FLAG_KEYFRAME if unit.is_keyframe else 0,
                payload=b"".join(part for nal in unit.nal_units
                                 for part in (len(nal.payload).to_bytes(length_size, "big"), nal.payload)),
            ), source_sequence=count)
            count += 1
        if count != len(timestamps):
            raise PocError("flux modifié pendant sa lecture")

    duration_ms = timestamps.total_duration_ms
    MatroskaWriter().write(MatroskaMuxPlan(
        output=output,
        tracks=(MatroskaMuxTrack(output, track, 1, track.uid, patch_language=False, patch_name=False,
                                 patch_flags=False),),
        packets=packets(), duration_ms=duration_ms, duration_ns=duration_ms * 1_000_000,
    ), cancel_cb=cancelled)


__all__ = ["display_ranks", "raw_hevc_timestamps", "write_raw_hevc_mkv"]
