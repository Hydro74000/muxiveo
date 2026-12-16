"""Piste image (PGS, VobSub) recalée sous une calibration et écrite en Matroska mono-piste par le writer natif :
lecture B4, recalage B6 / B7, TrackEntry décodée (ni ContentEncodings ni DefaultDuration)."""
from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from core.matroska.content_encoding import decoded_track_entry, entry_without
from core.matroska.ebml import binary_element, string_element, uint_element
from core.matroska.ids import (
    CODEC_ID_ID, CODEC_PRIVATE_ID, DEFAULT_DURATION_ID, LANGUAGE_ID, TRACK_NUMBER_ID, TRACK_TYPE_ID, TRACK_UID_ID,
)
from core.matroska.mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack
from core.matroska.reader import MatroskaBlock, MatroskaReader, MatroskaTrack
from core.matroska.writer import MatroskaWriter

from .bitmap_retime import retime_pgs, retime_vobsub
from .pgs import PGS_CODEC_ID, PgsTrack
from .sources import PGS_CODEC, BitmapTrack, read_bitmap_track
from .vobsub import VOBSUB_CODEC_ID, VobSubParams, VobSubTrack

_SUBTITLE_TRACK_TYPE = 0x11


@dataclass(frozen=True)
class BitmapArtifact:
    """Artefact écrit : chemin, premier instant (ns, axe de sortie), avertissements du recalage."""

    path: Path
    start_ns: int
    warnings: tuple[str, ...]


def write_retimed_bitmap(source: Path, stream: int | str | None, calibration, destination: Path, *,
                         ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
                         cancel_event: threading.Event | None = None, work_dir: Path | None = None,
                         check: Callable[[], None] | None = None, keep_origin: bool = False) -> BitmapArtifact | None:
    """Piste image de ``source`` recalée par ``calibration`` (axe source de la piste → sortie) dans ``destination``
    (Matroska, ou ``.sup`` si la destination l'est) ; ``keep_origin`` : origine de la source rendue aux instants
    (fichier autonome : calibration identité → mêmes instants). ``None`` : aucune image ne reste (rien d'écrit) ;
    refus du recalage (image incomplète…) : exception du moteur."""
    bitmap = read_bitmap_track(Path(source), stream, ffmpeg=ffmpeg, ffprobe=ffprobe, cancel_event=cancel_event,
                               work_dir=work_dir)
    blocks: list[tuple[int, int | None, bytes]]
    if isinstance(bitmap.track, PgsTrack):
        pgs_result = retime_pgs(bitmap.track, calibration, origin_ns=bitmap.origin_ns, check=check)
        if not pgs_result.copied_states + pgs_result.regenerated_states:
            return None
        blocks = [(item.time_ns, item.duration_ns, item.payload()) for item in pgs_result.display_sets]
        warnings = pgs_result.warnings
    else:
        vob_result = retime_vobsub(bitmap.track, calibration, origin_ns=bitmap.origin_ns, check=check)
        if not vob_result.packets:
            return None
        blocks = [(packet.time_ns, packet.duration_ns, packet.payload()) for packet in vob_result.packets]
        warnings = vob_result.warnings
    if keep_origin and bitmap.origin_ns:
        blocks = [(time_ns + bitmap.origin_ns, duration, payload) for time_ns, duration, payload in blocks]
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.suffix.lower() == ".sup":
        if not isinstance(bitmap.track, PgsTrack):
            raise ValueError("sortie .sup réservée aux sous-titres PGS")
        destination.write_bytes(b"".join(_sup_segments(time_ns, payload) for time_ns, _duration, payload in blocks))
        return BitmapArtifact(destination, min(time_ns for time_ns, _duration, _payload in blocks), warnings)
    origin = _artifact_track(Path(source), bitmap)
    MatroskaWriter().write(MatroskaMuxPlan(
        output=destination,
        tracks=(MatroskaMuxTrack(Path(source), origin, 1, origin.uid or 1, patch_language=False, patch_name=False,
                                 patch_flags=False),),
        packets=tuple(_packet(rank, time_ns, duration, payload) for rank, (time_ns, duration, payload) in enumerate(blocks)),
    ))
    return BitmapArtifact(destination, _ms(min(time_ns for time_ns, _duration, _payload in blocks)), warnings)


def _sup_segments(time_ns: int, payload: bytes) -> bytes:
    """Jeu d'affichage en ``.sup`` : chaque segment précédé de l'en-tête « PG », PTS à 90 kHz (DTS nul)."""
    pts = ((time_ns * 90_000 + 500_000_000) // 1_000_000_000).to_bytes(4, "big")
    out = bytearray()
    position = 0
    while position + 3 <= len(payload):
        size = int.from_bytes(payload[position + 1:position + 3], "big")
        out += b"PG" + pts + bytes(4) + payload[position:position + 3 + size]
        position += 3 + size
    return bytes(out)


def _ms(time_ns: int) -> int:
    """Instant arrondi à la milliseconde (échelle de l'artefact), à la demi-unité supérieure."""
    return (time_ns + 500_000) // 1_000_000 * 1_000_000


def _packet(rank: int, time_ns: int, duration_ns: int | None, payload: bytes) -> MatroskaMuxPacket:
    """Bloc à l'échelle de 1 ms : extrémités arrondies chacune (comme l'assemblage natif), ordre du recalage gardé."""
    start = _ms(time_ns)
    duration = None if duration_ns is None else max(0, _ms(time_ns + duration_ns) - start) or None
    return MatroskaMuxPacket(1, MatroskaBlock(1, start // 1_000_000, 0x80, payload,
                                              duration_ms=None if duration is None else duration // 1_000_000,
                                              timestamp_ns=start, duration_ns=duration), rank)


def _artifact_track(source: Path, bitmap: BitmapTrack) -> MatroskaTrack:
    """TrackEntry de l'artefact : celle de la source Matroska décodée, sans DefaultDuration (un état ouvert garde sa
    fin ouverte) ; sinon construite (codec, langue, CodecPrivate VobSub reconstituée)."""
    if bitmap.reader == "matroska":
        track = MatroskaReader(source).tracks()[bitmap.stream_index]
        decoded = entry_without(decoded_track_entry(track), frozenset({DEFAULT_DURATION_ID}))
        return replace(track, raw_entry=decoded, default_duration_ns=0)
    pgs = bitmap.codec == PGS_CODEC
    codec_id = PGS_CODEC_ID if pgs else VOBSUB_CODEC_ID
    private = _idx_header(bitmap.track.params) if isinstance(bitmap.track, VobSubTrack) else b""
    raw = (uint_element(TRACK_NUMBER_ID, 1) + uint_element(TRACK_UID_ID, 1)
           + uint_element(TRACK_TYPE_ID, _SUBTITLE_TRACK_TYPE) + string_element(CODEC_ID_ID, codec_id)
           + (binary_element(CODEC_PRIVATE_ID, private) if private else b"")
           + string_element(LANGUAGE_ID, bitmap.language or "und"))
    return MatroskaTrack(1, 1, _SUBTITLE_TRACK_TYPE, codec_id, private, "", bitmap.language or "und", "", raw)


def _idx_header(params: VobSubParams) -> bytes:
    """CodecPrivate VobSub (en-tête ``.idx``) : taille du plan et palette, seules clés lues par ``dvdsubdec``."""
    lines = []
    if params.size is not None:
        lines.append(f"size: {params.size[0]}x{params.size[1]}")
    if params.palette is not None:
        lines.append("palette: " + ", ".join(f"{colour:06x}" for colour in params.palette))
    return ("\n".join(lines) + "\n").encode() if lines else b""


__all__ = ["BitmapArtifact", "write_retimed_bitmap"]
