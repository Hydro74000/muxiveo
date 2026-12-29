"""Piste image (PGS, VobSub) convertie en texte par OCR : une réplique par état d'écran, projetée par une calibration
comme une réplique texte réécrite, écrite en Matroska ``S_TEXT/UTF8`` (artefact de muxage) ou en ``.srt``."""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from core.matroska.content_encoding import entry_without
from core.matroska.ebml import string_element
from core.matroska.ids import (
    CODEC_ID_ID, CODEC_PRIVATE_ID, CONTENT_ENCODINGS_ID, DEFAULT_DURATION_ID, LANGUAGE_BCP47_ID, LANGUAGE_ID,
)
from core.matroska.mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack
from core.matroska.reader import MatroskaBlock, MatroskaTrack
from core.ocr.engine import OcrSession, OcrUnavailable

from .cue_edits import CueEdits, EditedTrack
from .cues import CANCELLED_MESSAGE, SubtitleSyncError
from .ocr import OcrText, recognize_states
from .sources import BitmapTrack, load_bitmap_track
from .store import shared_store
from .text_retouch import typed_text

#: Réplique douteuse : un caractère reconnu sous cette confiance (mesure du 2026-12-17 sur le corpus réel du banc B5 :
#: une réplique signalée sur deux est fausse, 0,8 % des répliques justes signalées).
DOUBT_CHAR_CONFIDENCE = 0.5
TEXT_CODEC_ID = "S_TEXT/UTF8"
ITALICS_WARNING = "OCR : italiques non restitués (les modèles ne les reconnaissent pas)."


@dataclass(frozen=True)
class OcrCue:
    """Réplique reconnue sur l'axe source (ms) : texte (lignes de haut en bas), position haute, confiance du caractère
    le plus faible, clé d'image (relecture)."""

    start_ms: float
    end_ms: float
    lines: tuple[str, ...]
    top: bool
    weakest: float
    image: str

    @property
    def doubtful(self) -> bool:
        return self.weakest < DOUBT_CHAR_CONFIDENCE

    def payload(self) -> str:
        """Texte d'un bloc SRT : ``{\\an8}`` en tête d'une réplique en haut de l'image."""
        return ("{\\an8}" if self.top else "") + typed_text("\n".join(self.lines), ".srt")


@dataclass(frozen=True)
class OcrTrackText:
    """Répliques reconnues d'une piste ; images sans texte (début, ms) ; avertissements."""

    cues: tuple[OcrCue, ...]
    empty_ms: tuple[float, ...]
    warnings: tuple[str, ...]

    @property
    def doubtful(self) -> tuple[OcrCue, ...]:
        return tuple(cue for cue in self.cues if cue.doubtful)


@dataclass(frozen=True)
class TextArtifact:
    """Conversion écrite : chemin (``None`` : aucune réplique, rien d'écrit), répliques, avertissements."""

    path: Path | None
    text: OcrTrackText
    warnings: tuple[str, ...]


def _clock(ms: float) -> str:
    total = max(0, int(round(ms)))
    return f"{total // 3_600_000:02d}:{total // 60_000 % 60:02d}:{total // 1000 % 60:02d}"


Corrections = Mapping[str, str] | Iterable[tuple[str, str]]


def correction_items(corrections: Corrections | None) -> tuple[tuple[str, str], ...]:
    """Corrections de relecture (clé d'image → texte, lignes séparées par ``\n`` ; vide : réplique supprimée), triées
    et immuables (transport jusqu'à la conversion)."""
    pairs = corrections.items() if isinstance(corrections, Mapping) else (corrections or ())
    return tuple(sorted((str(key), str(text)) for key, text in pairs))


def ocr_track_text(bitmap: BitmapTrack, session: OcrSession, language: str, *,
                   observation_end_ms: float | None = None,
                   cancel: Callable[[], bool] | None = None,
                   corrections: Corrections | None = None, edits: CueEdits | None = None) -> OcrTrackText:
    """Texte de chaque état d'écran : OCR de la session (indisponible → :class:`OcrUnavailable`, la conversion étant
    demandée) ; ``corrections`` (clé d'image → texte relu) : texte remplacé dans toutes ses apparitions, jamais douteux,
    vide = réplique supprimée ; puis ``edits`` : retouches d'une apparition, qui l'emportent. État resté sans texte omis,
    et signalé avec son horodatage s'il n'a pas été relu."""
    fixes = dict(correction_items(corrections))
    with session.use:  # un seul appel au moteur à la fois
        texts: dict[str, OcrText] = recognize_states(bitmap, session.engine(), language, cancel=cancel)
    states = []
    for cue in bitmap.cues(observation_end_ms=observation_end_ms):
        key = cue.image or ""
        found = texts.get(key)
        lines = (tuple(line.strip() for line in fixes[key].splitlines() if line.strip()) if key in fixes
                 else found.lines if found is not None else ())
        # États sans texte compris : une retouche peut leur en donner un.
        states.append(replace(cue, text="\n".join(lines), plain=" ".join(lines), lines=lines))
    track = EditedTrack(tuple(states), edits or CueEdits())
    edited = {row.cue.cue_id: row for row in track.rows if row.edited}
    cues: list[OcrCue] = []
    empty: list[float] = []
    for cue in track.cues:
        row = edited.get(cue.cue_id)
        origins = track.origins(row) if row is not None else (cue,)
        unread = [origin for origin in origins if origin.image not in fixes]  # jamais relues
        if not cue.lines:
            empty += [origin.start_ms if len(origins) > 1 else cue.start_ms for origin in unread if not origin.lines]
            continue
        if cue.lines == tuple(line for origin in origins for line in origin.lines):  # réunie sans texte saisi
            empty += [origin.start_ms for origin in unread if not origin.lines]
        # Confiance des textes reconnus restés entiers ; un texte saisi n'est jamais douteux.
        weakest = min((texts[origin.image or ""].weakest for origin in unread
                       if origin.lines and holds_lines(cue.lines, origin.lines)), default=1.0)
        cues.append(OcrCue(cue.start_ms, cue.end_ms, cue.lines, cue.position == "top", weakest, origins[0].image or ""))
    warnings = [ITALICS_WARNING] if cues else []
    if empty:
        shown = ", ".join(_clock(ms) for ms in empty[:10]) + (" …" if len(empty) > 10 else "")
        warnings.append(f"OCR : {len(empty)} image(s) sans texte reconnu, réplique(s) omise(s) ({shown}).")
    if orphans := len(set(fixes) - {cue.image for cue in states}):
        warnings.append(f"OCR : {orphans} correction(s) sans image correspondante dans la piste, ignorée(s).")
    warnings += [group.warning for group in track.ignored]
    return OcrTrackText(tuple(cues), tuple(empty), tuple(warnings))


def holds_lines(lines: tuple[str, ...], part: tuple[str, ...]) -> bool:
    """Vrai si ``part`` se retrouve telle quelle dans ``lines``."""
    return any(lines[rank:rank + len(part)] == part for rank in range(len(lines) - len(part) + 1))


def projected(text: OcrTrackText, calibration) -> list[tuple[int, int, OcrCue]]:
    """Répliques placées en sortie (ms entières) : morceaux de ``calibration.source_intervals``, règle de la
    réécriture texte (coupes, silences, cadence, départ négatif rogné) ; ``None`` : identité (rognée à zéro aussi)."""
    from core.workflows.sync_calibration import SyncCalibration

    calibration = calibration or SyncCalibration.linear(0.0)
    out: list[tuple[int, int, OcrCue]] = []
    for cue in text.cues:
        pieces = calibration.source_intervals(cue.start_ms, cue.end_ms)
        for start, end, _source in pieces:
            a, b = int(round(start)), int(round(end))
            if b > a:
                out.append((a, b, cue))
    out.sort(key=lambda item: (item[0], item[1]))
    return out


def srt_content(placed: list[tuple[int, int, OcrCue]]) -> str:
    """Fichier SRT (UTF-8, fins de ligne ``\\n``) des répliques placées."""
    def stamp(ms: int) -> str:
        return f"{ms // 3_600_000:02d}:{ms // 60_000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"

    blocks = [f"{rank}\n{stamp(a)} --> {stamp(b)}\n{cue.payload()}\n" for rank, (a, b, cue) in enumerate(placed, 1)]
    return "\n".join(blocks)


def doubt_warning(text: OcrTrackText) -> str | None:
    """Avertissement des répliques douteuses (caractère sous :data:`DOUBT_CHAR_CONFIDENCE`), toutes horodatées : le
    journal sert de rapport de relecture."""
    doubtful = text.doubtful
    if not doubtful:
        return None
    shown = ", ".join(_clock(cue.start_ms) for cue in doubtful)
    return f"OCR : {len(doubtful)} réplique(s) douteuse(s) à relire ({shown})."


def emptied_track_entry(track: MatroskaTrack, *, convert: bool) -> MatroskaTrack:
    """TrackEntry d'un sous-titre dont plus rien ne reste : texte s'il est converti par OCR, image décodée comme celle
    d'un artefact recalé, texte inchangé."""
    from .bitmap_artifact import bitmap_track_entry

    return text_track_entry(track) if convert else bitmap_track_entry(track)


def text_track_entry(track: MatroskaTrack, language: str = "") -> MatroskaTrack:
    """TrackEntry de la piste convertie : celle de la source (langue, nom, drapeaux) en ``S_TEXT/UTF8``, sans
    CodecPrivate, ContentEncodings ni DefaultDuration ; ``language`` (ISO 639-2) : langue posée à la place de la
    sienne (source sans langue : ``.sup``, lecture unique d'une playlist)."""
    removed = {CODEC_ID_ID, CODEC_PRIVATE_ID, CONTENT_ENCODINGS_ID, DEFAULT_DURATION_ID}
    if language:
        removed |= {LANGUAGE_ID, LANGUAGE_BCP47_ID}
    entry = entry_without(track.raw_entry, frozenset(removed)) + string_element(CODEC_ID_ID, TEXT_CODEC_ID)
    if language:
        entry += string_element(LANGUAGE_ID, language)
        track = replace(track, language=language, language_bcp47="")
    return replace(track, codec_id=TEXT_CODEC_ID, codec_private=b"", default_duration_ns=0, raw_entry=entry)


def write_ocr_text(source: Path, stream: int | str | None, calibration, destination: Path, *, session: OcrSession,
                   language: str, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
                   observation_end_ms: float | None = None, cancel_event: threading.Event | None = None,
                   keep_origin: bool = False, srt: bool | None = None, entry_language: str = "",
                   corrections: Corrections | None = None, edits: CueEdits | None = None,
                   origin_ns: int | None = None) -> TextArtifact:
    """Piste image de ``source`` reconnue par OCR et écrite dans ``destination`` : Matroska ``S_TEXT/UTF8`` placé
    comme l'artefact image recalé (axe source de la piste → sortie par ``calibration``), ou SRT (``srt``, défaut :
    extension ``.srt``). ``keep_origin`` : fichier autonome, comme
    :func:`core.subtitles.bitmap_artifact.write_retimed_bitmap` (instants relatifs au départ du média ;
    ``observation_end_ms`` sur ce même axe) ;
    ``entry_language`` : langue imposée à la piste écrite ; ``corrections`` et ``edits`` : textes relus et
    retouches, sur l'axe source (:func:`ocr_track_text`) ; ``origin_ns`` : comme pour
    :func:`~core.subtitles.bitmap_artifact.write_retimed_bitmap`. OCR indisponible : :class:`OcrUnavailable` ;
    annulation : ``SubtitleSyncError``."""
    from core.workflows.sync_calibration import SyncCalibration

    from .bitmap_artifact import source_track

    store = shared_store()
    bitmap = load_bitmap_track(Path(source), stream, store=store, pin=True, cancel_event=cancel_event,
                               ffmpeg=ffmpeg, ffprobe=ffprobe)
    pinned = bitmap.key
    if origin_ns is not None:
        bitmap = replace(bitmap, origin_ns=int(origin_ns))
    try:
        if keep_origin and bitmap.standalone_origin_ns:
            base = calibration or SyncCalibration.linear(0.0)
            calibration = base.with_start_offset(base.segments[0].shift_ms + bitmap.standalone_origin_ns / 1_000_000)
            if observation_end_ms is not None:  # fin du média → axe de la piste
                observation_end_ms -= bitmap.standalone_origin_ns / 1_000_000
        cancel = None if cancel_event is None else cancel_event.is_set
        text = ocr_track_text(bitmap, session, language or bitmap.language, observation_end_ms=observation_end_ms,
                              cancel=cancel, corrections=corrections, edits=edits)
        placed = projected(text, calibration)
        if not placed:
            return TextArtifact(None, text, text.warnings)
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.suffix.lower() == ".srt" if srt is None else srt:
            destination.write_text(srt_content(placed), encoding="utf-8", newline="\n")
            return TextArtifact(destination, text, text.warnings)
        # Langue posée sur la piste écrite : ``entry_language`` (modifiée dans le tableau), sinon celle de la piste
        # demandée pour une source qui n'en porte pas (.sup, .sup de la lecture unique).
        override = entry_language or ("" if bitmap.reader == "matroska" or not language or language == "und"
                                      else language)
        _write_matroska(Path(source), bitmap, placed, destination, cancel_event, source_track, override)
        return TextArtifact(destination, text, text.warnings)
    finally:
        if pinned is not None:
            store.unpin(pinned)


def _write_matroska(source: Path, bitmap: BitmapTrack, placed: list[tuple[int, int, OcrCue]], destination: Path,
                    cancel_event: threading.Event | None, source_track: Callable, language: str) -> None:
    from core.matroska.writer import MatroskaWriteCancelled, MatroskaWriter

    track = text_track_entry(source_track(source, bitmap), language)

    def packets():
        for rank, (start, end, cue) in enumerate(placed):
            if cancel_event is not None and cancel_event.is_set():
                raise MatroskaWriteCancelled()
            block = MatroskaBlock(1, start, 0x80, cue.payload().encode("utf-8"), duration_ms=end - start,
                                  timestamp_ns=start * 1_000_000, duration_ns=(end - start) * 1_000_000)
            yield MatroskaMuxPacket(1, block, rank)

    try:
        MatroskaWriter().write(MatroskaMuxPlan(
            output=destination, packets=packets(),
            tracks=(MatroskaMuxTrack(source, track, 1, track.uid or 1, patch_language=False, patch_name=False,
                                     patch_flags=False),)),
            cancel_cb=None if cancel_event is None else cancel_event.is_set)
    except MatroskaWriteCancelled as exc:
        raise SubtitleSyncError(CANCELLED_MESSAGE) from exc


__all__ = ["DOUBT_CHAR_CONFIDENCE", "ITALICS_WARNING", "OcrCue", "OcrTrackText", "OcrUnavailable", "TEXT_CODEC_ID",
           "doubt_warning",
           "TextArtifact", "ocr_track_text", "projected", "srt_content", "text_track_entry", "write_ocr_text"]
