"""Piste image (PGS, VobSub) recalée sous une calibration et écrite en Matroska mono-piste par le writer natif (ou en
``.sup``) : lecture B4 sous le magasin, recalage B6 / B7, TrackEntry décodée (ni ContentEncodings ni
DefaultDuration), blocs produits au fil de l'écriture."""
from __future__ import annotations

import math
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from core.matroska.content_encoding import decoded_track_entry, entry_without
from core.matroska.ebml import binary_element, string_element, uint_element
from core.matroska.ids import (
    CODEC_ID_ID, CODEC_PRIVATE_ID, DEFAULT_DURATION_ID, FLAG_COMMENTARY_ID, FLAG_DEFAULT_ID, FLAG_FORCED_ID,
    FLAG_HEARING_IMPAIRED_ID, FLAG_ORIGINAL_ID, FLAG_VISUAL_IMPAIRED_ID, LANGUAGE_ID, NAME_ID, TRACK_NUMBER_ID,
    TRACK_TYPE_ID, TRACK_UID_ID,
)
from core.matroska.mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack
from core.matroska.reader import MatroskaBlock, MatroskaReader, MatroskaTrack
from core.matroska.writer import MatroskaWriter
from core.workflows.subtitle_sync import format_time

from .bitmap_retime import BitmapRetimeError, PgsRetime, Span, VobSubRetime, edited_spans, retime_pgs, retime_vobsub
from .cue_edits import REASON_IMAGE, REASON_INCOMPLETE, CueEdits, EditedTrack, unapplied
from .cues import CANCELLED_MESSAGE, SubtitleSyncError, to_source_axis
from .pgs import PGS_CODEC_ID, PgsScreenState, PgsTrack
from .sources import PGS_CODEC, BitmapTrack, load_bitmap_track
from .store import shared_store
from .vobsub import VOBSUB_CODEC_ID, VobSubParams, VobSubScreenState, VobSubTrack

_SUBTITLE_TRACK_TYPE = 0x11
_BITMAP_CODEC_IDS = frozenset({PGS_CODEC_ID, VOBSUB_CODEC_ID})
_SUP_PTS_MAX = 0xFFFFFFFF
#: Dispositions FFprobe et leur drapeau Matroska.
_FLAG_IDS = {"forced": FLAG_FORCED_ID, "hearing_impaired": FLAG_HEARING_IMPAIRED_ID,
             "visual_impaired": FLAG_VISUAL_IMPAIRED_ID, "original": FLAG_ORIGINAL_ID, "comment": FLAG_COMMENTARY_ID}


@dataclass(frozen=True)
class BitmapArtifact:
    """Recalage écrit : chemin (``None`` : aucune image ne reste, rien d'écrit), premier instant (ns, arrondi à
    l'échelle écrite), avertissements du recalage (gardés même sans artefact)."""

    path: Path | None
    start_ns: int
    warnings: tuple[str, ...]


def write_retimed_bitmap(source: Path, stream: int | str | None, calibration, destination: Path, *,
                         ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
                         cancel_event: threading.Event | None = None,
                         check: Callable[[], None] | None = None, keep_origin: bool = False,
                         origin_ns: int | None = None, edits: CueEdits = CueEdits(),
                         sup: bool | None = None) -> BitmapArtifact:
    """Piste image de ``source`` recalée par ``calibration`` (axe source de la piste → sortie) dans ``destination``
    (Matroska, ou ``.sup`` : ``sup``, défaut l'extension de la destination) ; ``keep_origin`` : fichier autonome, origine
    ``BitmapTrack.standalone_origin_ns`` ajoutée avant tout écrêtage (instants relatifs au départ du média) ;
    ``origin_ns`` : origine de l'axe de la mesure quand ``source`` ne la porte pas (copie Matroska d'un TS) ;
    ``edits`` : retouches (axe source ; durées et suppressions, le reste sans effet et signalé). Refus du
    recalage (image incomplète…) : exception du moteur ; annulation : ``SubtitleSyncError``."""
    store = shared_store()
    bitmap = load_bitmap_track(Path(source), stream, store=store, pin=True, cancel_event=cancel_event,
                               ffmpeg=ffmpeg, ffprobe=ffprobe)
    try:
        if keep_origin and bitmap.standalone_origin_ns:
            calibration = calibration.with_start_offset(calibration.segments[0].shift_ms
                                                        + bitmap.standalone_origin_ns / 1_000_000)
        placed = bitmap if origin_ns is None else replace(bitmap, origin_ns=int(origin_ns))
        return _write(Path(source), placed, calibration, Path(destination), check, cancel_event, edits,
                      Path(destination).suffix.lower() == ".sup" if sup is None else sup)
    finally:
        if bitmap.key is not None:
            store.unpin(bitmap.key)


def _write(source: Path, bitmap: BitmapTrack, calibration, destination: Path,
           check: Callable[[], None] | None, cancel_event: threading.Event | None, edits: CueEdits,
           sup: bool) -> BitmapArtifact:
    items: list[tuple[int, int | None, Callable[[], bytes]]]
    result, notes = _retimed(bitmap, calibration, check, edits)
    warnings = (*notes, *result.warnings)
    if isinstance(result, PgsRetime):
        items = [(item.time_ns, item.duration_ns, item.payload) for item in result.display_sets]
    else:
        items = [(packet.time_ns, packet.duration_ns, packet.payload) for packet in result.packets]
    if not items or (isinstance(result, PgsRetime) and not result.has_images):
        return BitmapArtifact(None, 0, warnings)
    destination.parent.mkdir(parents=True, exist_ok=True)
    start = _ms(min(time_ns for time_ns, _duration, _payload in items))
    if sup:
        if not isinstance(bitmap.track, PgsTrack):
            raise SubtitleSyncError("Sortie .sup réservée aux sous-titres PGS.")
        _write_sup(destination, items, check)
        return BitmapArtifact(destination, start, warnings)
    track = bitmap_track_entry(source_track(source, bitmap))

    def packets() -> Iterator[MatroskaMuxPacket]:
        for rank, (time_ns, duration, payload) in enumerate(items):
            if check is not None:
                check()
            yield _packet(rank, time_ns, duration, payload())

    from core.matroska.writer import MatroskaWriteCancelled

    try:
        MatroskaWriter().write(MatroskaMuxPlan(
            output=destination, packets=packets(),
            tracks=(MatroskaMuxTrack(source, track, 1, track.uid or 1, patch_language=False, patch_name=False,
                                     patch_flags=False),)),
            cancel_cb=None if cancel_event is None else cancel_event.is_set)
    except MatroskaWriteCancelled as exc:
        raise SubtitleSyncError(CANCELLED_MESSAGE) from exc
    return BitmapArtifact(destination, start, warnings)


def asked_spans(bitmap: BitmapTrack, edits: CueEdits) -> tuple[dict[int, Span | None], list[str]]:
    """Retouches applicables aux états d'une piste gardée en image (rang → bornes brutes, ``None`` : supprimé), et
    avertissements des autres. Image incomplète : jamais régénérée, donc ni déplacée ni recouverte."""
    if not edits:
        return {}, []
    states: Sequence[PgsScreenState | VobSubScreenState] = bitmap.track.states
    track = EditedTrack(tuple(replace(cue, end_ms=math.inf) if state.end_ns is None else cue
                              for cue, state in zip(bitmap.cues(), states)), edits, composed=False)
    notes = [item.warning for item in track.ignored]
    notes += [unapplied(group.origins[0].key.starts[0], REASON_IMAGE) for group in track.inactive]
    asked: dict[int, Span | None] = {}
    for rank, bounds in track.image_bounds().items():
        state = states[rank]
        if bounds is None:
            asked[rank] = None
        elif not state.complete:
            notes.append(_incomplete(bitmap, rank))
        else:
            start, end = (None if bound is None else round(bound * 1_000_000) + bitmap.origin_ns for bound in bounds)
            asked[rank] = (state.start_ns if start is None else start, state.end_ns if end is None else end)
    while (broken := next((rank for rank in edited_spans(states, asked)
                           if rank not in asked and not states[rank].complete), None)) is not None:
        for rank in sorted(_causes(states, asked, [broken])):
            del asked[rank]
            notes.append(_incomplete(bitmap, rank))
    return asked, notes


def _incomplete(bitmap: BitmapTrack, rank: int) -> str:
    return unapplied(to_source_axis(bitmap.track.states[rank].start_ns, bitmap.origin_ns), REASON_INCOMPLETE)


def _retimed(bitmap: BitmapTrack, calibration, check: Callable[[], None] | None,
             edits: CueEdits) -> tuple[PgsRetime | VobSubRetime, list[str]]:
    """Recalage sous les retouches, et leurs avertissements (images entièrement recouvertes comprises) ; celles qui
    obligeraient à régénérer une image incomplète sont abandonnées et signalées."""
    states: Sequence[PgsScreenState | VobSubScreenState] = bitmap.track.states
    asked, notes = asked_spans(bitmap, edits)
    while True:
        spans = edited_spans(states, asked)
        try:
            result: PgsRetime | VobSubRetime = (
                retime_pgs(bitmap.track, calibration, origin_ns=bitmap.origin_ns, check=check, spans=spans)
                if isinstance(bitmap.track, PgsTrack) else
                retime_vobsub(bitmap.track, calibration, origin_ns=bitmap.origin_ns, check=check, spans=spans))
            break
        except BitmapRetimeError as exc:
            if not asked:
                raise
            for rank in sorted(_causes(states, asked, exc.states) or asked):
                del asked[rank]
                notes.append(_incomplete(bitmap, rank))
    notes += [f"Image de {format_time(max(0.0, to_source_axis(states[rank].start_ns, bitmap.origin_ns)))} non écrite : "
              "entièrement recouverte par une autre." for rank, span in spans.items()
              if span is None and asked.get(rank, states) is not None]
    return result, notes


def _causes(states: Sequence[PgsScreenState | VobSubScreenState], asked: dict[int, Span | None],
            ranks: Iterable[int]) -> set[int]:
    """Retouches à l'origine de ces états réécrits : la leur, sinon celles qui les recouvrent."""
    found: set[int] = set()
    for rank in ranks:
        if rank in asked:
            found.add(rank)
            continue
        state = states[rank]
        found |= {other for other, span in asked.items() if span is not None
                  and (state.end_ns is None or span[0] < state.end_ns)
                  and (span[1] is None or span[1] > state.start_ns)}
    return found


def bitmap_track_entry(track: MatroskaTrack) -> MatroskaTrack:
    """TrackEntry d'une piste image réécrite (artefact ou piste vidée) : décodée (ni ContentEncodings, CodecPrivate en
    clair), sans DefaultDuration (un état ouvert garde sa fin ouverte) ; autre piste : inchangée."""
    if track.codec_id not in _BITMAP_CODEC_IDS:
        return track
    entry = entry_without(decoded_track_entry(track), frozenset({DEFAULT_DURATION_ID}))
    return replace(track, raw_entry=entry, default_duration_ns=0)


def source_track(source: Path, bitmap: BitmapTrack) -> MatroskaTrack:
    """TrackEntry de la source Matroska lue en natif, sinon construite (codec, langue, titre, drapeaux,
    CodecPrivate VobSub)."""
    if bitmap.reader == "matroska":
        return MatroskaReader(source).tracks()[bitmap.stream_index]
    pgs = bitmap.codec == PGS_CODEC
    codec_id = PGS_CODEC_ID if pgs else VOBSUB_CODEC_ID
    private = _idx_header(bitmap.track.params) if isinstance(bitmap.track, VobSubTrack) else b""
    raw = (uint_element(TRACK_NUMBER_ID, 1) + uint_element(TRACK_UID_ID, 1)
           + uint_element(TRACK_TYPE_ID, _SUBTITLE_TRACK_TYPE) + string_element(CODEC_ID_ID, codec_id)
           + (binary_element(CODEC_PRIVATE_ID, private) if private else b"")
           + string_element(LANGUAGE_ID, bitmap.language or "und")
           + (string_element(NAME_ID, bitmap.title) if bitmap.title else b"")
           # Toujours écrit : absent, une piste Matroska est « par défaut ».
           + uint_element(FLAG_DEFAULT_ID, int("default" in bitmap.flags))
           + b"".join(uint_element(flag_id, 1) for name, flag_id in _FLAG_IDS.items() if name in bitmap.flags))
    return MatroskaTrack(
        1, 1, _SUBTITLE_TRACK_TYPE, codec_id, private, "", bitmap.language or "und", bitmap.title, raw,
        flag_default="default" in bitmap.flags, flag_forced="forced" in bitmap.flags,
        flag_hearing_impaired="hearing_impaired" in bitmap.flags,
        flag_visual_impaired="visual_impaired" in bitmap.flags,
        flag_original="original" in bitmap.flags, flag_commentary="comment" in bitmap.flags)


def _idx_header(params: VobSubParams) -> bytes:
    """CodecPrivate VobSub (en-tête ``.idx``) : taille du plan et palette, seules clés lues par ``dvdsubdec``."""
    lines = []
    if params.size is not None:
        lines.append(f"size: {params.size[0]}x{params.size[1]}")
    if params.palette is not None:
        lines.append("palette: " + ", ".join(f"{colour:06x}" for colour in params.palette))
    return ("\n".join(lines) + "\n").encode() if lines else b""


def _write_sup(destination: Path, items, check: Callable[[], None] | None) -> None:
    """Jeux d'affichage en ``.sup``, écrits l'un après l'autre : segments précédés de l'en-tête « PG », PTS à
    90 kHz (DTS nul) ; PTS au-delà de 32 bits : refus."""
    with destination.open("wb") as handle:
        for time_ns, _duration, payload in items:
            if check is not None:
                check()
            pts = (time_ns * 90_000 + 500_000_000) // 1_000_000_000  # grille du .sup, sans arrondi intermédiaire
            if not 0 <= pts <= _SUP_PTS_MAX:
                raise SubtitleSyncError(f"Instant {time_ns / 1e9:.3f} s hors de la plage d'un .sup (PTS 32 bits).")
            stamp = b"PG" + pts.to_bytes(4, "big") + bytes(4)
            data = payload()
            position = 0
            while position + 3 <= len(data):
                size = int.from_bytes(data[position + 1:position + 3], "big")
                handle.write(stamp + data[position:position + 3 + size])
                position += 3 + size


def _ms(time_ns: int) -> int:
    """Instant arrondi à la milliseconde (échelle de l'artefact), à la demi-unité supérieure."""
    return (time_ns + 500_000) // 1_000_000 * 1_000_000


def _packet(rank: int, time_ns: int, duration_ns: int | None, payload: bytes) -> MatroskaMuxPacket:
    """Bloc à l'échelle de 1 ms : extrémités arrondies chacune (comme l'assemblage natif), ordre du recalage gardé ;
    durée devenue nulle à l'arrondi : une unité (jamais une durée absente, qui laisserait l'image ouverte)."""
    start = _ms(time_ns)
    duration = None if duration_ns is None else max(1_000_000, _ms(time_ns + duration_ns) - start)
    return MatroskaMuxPacket(1, MatroskaBlock(1, start // 1_000_000, 0x80, payload,
                                              duration_ms=None if duration is None else duration // 1_000_000,
                                              timestamp_ns=start, duration_ns=duration), rank)


__all__ = ["BitmapArtifact", "asked_spans", "bitmap_track_entry", "source_track", "write_retimed_bitmap"]
