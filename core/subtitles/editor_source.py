"""Piste ouverte dans l'éditeur des répliques : répliques lues comme par le Synchro Studio, texte et confiance de ses
images (conversion en texte), décalage vers un fichier autonome. Sans Qt."""
from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.ocr.engine import OcrSession

from .cues import CANCELLED_MESSAGE, SubtitleCueTrack, SubtitleSyncError, cached_subtitle_payload, read_subtitle_cues

if TYPE_CHECKING:
    from core.workflows.preparation_cache import PreparationCache


@dataclass(frozen=True)
class EditorSource:
    """Piste à ouvrir : fichier, index FFmpeg, codec, langue (de la reconnaissance), nombre d'éléments connu."""

    path: Path
    stream: int
    codec: str
    language: str = ""
    element_count: int | None = None

    @property
    def image(self) -> bool:
        from core.workflows.sync_ownership import subtitle_kind

        return subtitle_kind(self.codec) == "image"


@dataclass(frozen=True)
class EditorTrack:
    """Piste lue. ``bitmap`` : piste image, épinglée dans le magasin (:func:`release`) ; ``confidences`` : image →
    confiance de son caractère le plus faible ; ``media_shift_ms`` : de ses horaires à ceux d'un fichier autonome."""

    track: SubtitleCueTrack
    bitmap: Any = None
    confidences: dict[str, float] = field(default_factory=dict)
    media_shift_ms: float = 0.0


def load_editor_track(source: EditorSource, *, converted: bool, session: OcrSession | None = None,
                      cancel_event: threading.Event | None = None, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
                      cache: PreparationCache | None = None) -> EditorTrack:
    """Répliques de la piste ; image à convertir (``converted``) : texte reconnu par ``session``, ou par l'extension
    installée. Piste vide, illisible ou annulée : ``SubtitleSyncError`` ; reconnaissance impossible : ``OcrError``."""
    from core.workflows.common.audio_timestamps import standalone_subtitle_shift

    payload = cached_subtitle_payload(source.path, ffprobe, cancel_event, cache)
    if not source.image:
        track = read_subtitle_cues(source.path, source.stream, codec=source.codec, element_count=source.element_count,
                                   ffmpeg=ffmpeg, ffprobe=ffprobe, cancel_event=cancel_event, cache=cache)
        return EditorTrack(track, media_shift_ms=1000 * standalone_subtitle_shift(payload, source.stream, ffmpeg=ffmpeg))

    from core.workflows.subtitle_sync_scan import bitmap_cue_track

    from .sources import load_bitmap_track
    from .store import shared_store

    bitmap = load_bitmap_track(source.path, source.stream, store=shared_store(), pin=True, cancel_event=cancel_event,
                               ffmpeg=ffmpeg, ffprobe=ffprobe, cache=cache)
    try:
        track, confidences = bitmap_cue_track(source.path, bitmap, payload), {}
        if converted:
            cancelled = None if cancel_event is None else cancel_event.is_set
            texts = _recognized(bitmap, source.language or bitmap.language, session, cancelled)
            from .ocr import with_ocr_text

            track = replace(track, cues=tuple(with_ocr_text(track.cues, texts)))
            confidences = {key: text.weakest for key, text in texts.items()}
        if cancel_event is not None and cancel_event.is_set():
            raise SubtitleSyncError(CANCELLED_MESSAGE)
        return EditorTrack(track, bitmap, confidences, bitmap.standalone_origin_ns / 1_000_000)
    except BaseException:
        release(bitmap)
        raise


def _recognized(bitmap: Any, language: str, session: OcrSession | None,
                cancel: Callable[[], bool] | None) -> dict[str, Any]:
    from core.ocr.engine import installed_engine_factory

    from .ocr import recognize_states

    own = OcrSession(installed_engine_factory()) if session is None else session
    try:
        with own.use:
            return recognize_states(bitmap, own.engine(), language, cancel=cancel)
    finally:
        if session is None:
            own.close()


def release(bitmap: Any) -> None:
    """Piste image rendue au magasin."""
    from .store import shared_store

    if getattr(bitmap, "key", None) is not None:
        shared_store().unpin(bitmap.key)


__all__ = ["EditorSource", "EditorTrack", "load_editor_track", "release"]
