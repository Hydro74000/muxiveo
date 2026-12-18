"""Relecture de la conversion OCR d'une piste image (B14, étape 4) : images à relire (douteuses, sans texte) ou toutes,
image et texte côte à côte, texte modifiable ; « Valider » rend les corrections à garder sur la piste."""
from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPlainTextEdit, QVBoxLayout, QWidget,
)

from core.i18n import translate_text
from core.ocr.engine import OcrSession
from core.subtitles.ocr_review import ReviewItem, merged_corrections, normalized_text, review_items
from ui.design_system import colors as _C
from ui.styles import _checkbox_style, _primary_button, _secondary_button
from ui.widgets.subtitle_images import SubtitleImages

_IMAGE_WIDTH = 620
_IMAGE_HEIGHT = 96


def _release(bitmap: Any) -> None:
    from core.subtitles.store import shared_store

    if getattr(bitmap, "key", None) is not None:
        shared_store().unpin(bitmap.key)


class _Holder:
    """Ressources du dialogue libérées une seule fois, à sa fermeture comme à sa destruction : piste lue par le fil de
    travail (rendue au magasin, par le fil lui-même s'il finit après), exécuteur, images rendues."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._bitmap: Any = None
        self.closed = threading.Event()  # aussi annulation de la lecture et de l'OCR
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ocr-review")
        self.images = SubtitleImages()

    def offer(self, bitmap: Any) -> bool:
        """Piste confiée au dialogue ; fermé entre-temps : rendue tout de suite, ``False``."""
        with self._lock:
            if not self.closed.is_set():
                self._bitmap = bitmap
                return True
        _release(bitmap)
        return False

    @property
    def bitmap(self) -> Any:
        with self._lock:
            return self._bitmap

    def close(self) -> None:
        with self._lock:
            self.closed.set()
            bitmap, self._bitmap = self._bitmap, None
        if bitmap is not None:
            _release(bitmap)
        self.executor.shutdown(wait=False, cancel_futures=True)
        self.images = SubtitleImages()  # rendus et états lâchés avec la piste


def _clock(ms: float) -> str:
    total = max(0, int(ms))
    return f"{total // 3_600_000:02d}:{total // 60_000 % 60:02d}:{total // 1000 % 60:02d}.{total % 1000 // 100}"


class OcrReviewDialog(QDialog):
    """Relecture d'une piste image convertie en texte ; :meth:`corrections` après acceptation."""

    _loaded = Signal(object)  # éléments (piste lue : détenteur)
    _failed = Signal(str)

    def __init__(self, parent: QWidget | None, *, path: Path, stream: int | None, language: str,
                 corrections: Mapping[str, str], ffmpeg: str, ffprobe: str,
                 session_factory: Callable[[], OcrSession] | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(translate_text("Relecture de la conversion OCR"))
        self.setModal(True)
        self.resize(940, 620)
        self.setStyleSheet(f"QDialog{{background:{_C.BG_DEEP};}}")
        self._existing = dict(corrections)
        self._edited: dict[str, str] = {}
        self._items: list[ReviewItem] = []
        self._current: ReviewItem | None = None
        self._holder = _Holder()
        holder = self._holder
        self.destroyed.connect(lambda *_args: holder.close())  # détruit sans fermeture : tout libéré quand même

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        self._status = QLabel(translate_text("Lecture de la piste et reconnaissance du texte…"))
        self._status.setWordWrap(True)
        self._status.setStyleSheet(f"color:{_C.TEXT_SEC};background:transparent;")
        layout.addWidget(self._status)
        self._only_doubtful = QCheckBox(translate_text("Seulement les répliques à relire"))
        self._only_doubtful.setChecked(True)
        self._only_doubtful.setStyleSheet(_checkbox_style())
        self._only_doubtful.toggled.connect(self._fill_list)
        layout.addWidget(self._only_doubtful)

        body = QHBoxLayout()
        self._list = QListWidget()
        self._list.setFixedWidth(300)
        self._list.currentItemChanged.connect(self._on_current_changed)
        body.addWidget(self._list)
        detail = QVBoxLayout()
        self._image = QLabel()
        self._image.setMinimumHeight(160)
        self._image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._image.setStyleSheet(f"background:{_C.SUBTITLE_IMAGE_BG};border-radius:6px;")
        detail.addWidget(self._image)
        self._recognized = QLabel()
        self._recognized.setWordWrap(True)
        self._recognized.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._recognized.setStyleSheet(f"color:{_C.TEXT_SEC};background:transparent;")
        detail.addWidget(self._recognized)
        self._editor = QPlainTextEdit()
        self._editor.setPlaceholderText(translate_text("Texte vide : réplique supprimée"))
        self._editor.textChanged.connect(self._on_text_changed)
        detail.addWidget(self._editor, 1)
        row = QHBoxLayout()
        self._restore = _secondary_button(translate_text("Texte reconnu"))
        self._restore.clicked.connect(self._restore_recognized)
        self._remove = _secondary_button(translate_text("Supprimer la réplique"))
        self._remove.clicked.connect(self._editor.clear)
        for button in (self._restore, self._remove):
            button.setAutoDefault(False)  # Entrée ne doit jamais effacer une correction
        row.addWidget(self._restore)
        row.addWidget(self._remove)
        row.addStretch()
        detail.addLayout(row)
        body.addLayout(detail, 1)
        layout.addLayout(body, 1)

        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = _secondary_button(translate_text("Annuler"))
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        self._accept = _primary_button(translate_text("Valider"))
        self._accept.setEnabled(False)
        self._accept.setDefault(True)
        self._accept.clicked.connect(self.accept)
        buttons.addWidget(cancel)
        buttons.addWidget(self._accept)
        layout.addLayout(buttons)
        self._set_detail_enabled(False)

        self._loaded.connect(self._on_loaded, Qt.ConnectionType.QueuedConnection)
        self._failed.connect(self._on_failed, Qt.ConnectionType.QueuedConnection)
        self._holder.executor.submit(_load, self._holder, self._loaded, self._failed, Path(path), stream, language,
                                     ffmpeg, ffprobe, session_factory)

    # ── chargement ────────────────────────────────────────────────────────────────────────────────────────────────
    def _on_loaded(self, items: list[ReviewItem]) -> None:
        bitmap = self._holder.bitmap
        if bitmap is None:  # fermé entre-temps : piste déjà rendue
            return
        self._holder.images.add_track(bitmap)
        self._items = items
        doubtful = sum(item.doubtful for item in items)
        self._status.setText(translate_text("{count} image(s) distincte(s), {doubtful} à relire ; corrections : "
                                            "{corrected}.", count=len(items), doubtful=doubtful,
                                            corrected=len(self._existing)))
        self._accept.setEnabled(True)
        self._fill_list()

    def _on_failed(self, message: str) -> None:
        self._status.setText(translate_text("Relecture impossible : {error}", error=translate_text(message)))

    # ── liste et détail ───────────────────────────────────────────────────────────────────────────────────────────
    def _text_of(self, item: ReviewItem) -> str:
        if item.key in self._edited:
            return self._edited[item.key]
        return self._existing.get(item.key, item.recognized)

    def _label(self, item: ReviewItem) -> str:
        changed = normalized_text(self._text_of(item)) != item.recognized
        text = (normalized_text(self._text_of(item)).replace("\n", " / ")
                or translate_text("(supprimée)" if changed or item.lines else "(aucun texte)"))
        mark = "✎ " if changed else ("⚠ " if item.doubtful else "")
        repeat = f" ×{item.count}" if item.count > 1 else ""
        return f"{_clock(item.start_ms)}{repeat}  {mark}{text}"

    def _fill_list(self) -> None:
        current = self._current.key if self._current is not None else None
        self._list.blockSignals(True)
        self._list.clear()
        selected = None
        for item in self._items:
            if self._only_doubtful.isChecked() and not (item.doubtful or item.key in self._existing
                                                         or item.key in self._edited):
                continue
            row = QListWidgetItem(self._label(item))
            row.setData(Qt.ItemDataRole.UserRole, item.key)
            self._list.addItem(row)
            if item.key == current:
                selected = row
        self._list.blockSignals(False)
        if selected is None and self._list.count():
            selected = self._list.item(0)
        if selected is not None:
            self._list.setCurrentItem(selected)
            self._on_current_changed(selected, None)
        else:
            self._show(None)

    def _on_current_changed(self, current: QListWidgetItem | None, _previous: QListWidgetItem | None) -> None:
        key = current.data(Qt.ItemDataRole.UserRole) if current is not None else None
        self._show(next((item for item in self._items if item.key == key), None))

    def _show(self, item: ReviewItem | None) -> None:
        self._current = None  # pas d'édition enregistrée pendant le remplissage
        self._set_detail_enabled(item is not None)
        if item is None:
            self._image.clear()
            self._recognized.clear()
            self._editor.clear()
            return
        image = self._holder.images.thumbnail(item.key, _IMAGE_HEIGHT)  # recadrée sur le texte : lisible en UHD
        if image is not None and image.width() > _IMAGE_WIDTH:
            image = image.scaledToWidth(_IMAGE_WIDTH, Qt.TransformationMode.SmoothTransformation)
        self._image.setPixmap(QPixmap.fromImage(image) if image is not None else QPixmap())
        self._recognized.setText(
            translate_text("Reconnu : {value} (confiance du caractère le plus faible : {weakest})",
                           value=item.recognized.replace("\n", " / "), weakest=f"{item.weakest:.2f}")
            if item.lines else translate_text("Reconnu : aucun texte"))
        self._editor.setPlainText(self._text_of(item))
        self._current = item

    def _set_detail_enabled(self, enabled: bool) -> None:
        for widget in (self._editor, self._restore, self._remove):
            widget.setEnabled(enabled)

    def _on_text_changed(self) -> None:
        item = self._current
        if item is None:
            return
        self._edited[item.key] = self._editor.toPlainText()
        row = self._list.currentItem()
        if row is not None:
            row.setText(self._label(item))

    def _restore_recognized(self) -> None:
        if self._current is not None:
            self._editor.setPlainText(self._current.recognized)

    # ── résultat et fermeture ─────────────────────────────────────────────────────────────────────────────────────
    def corrections(self) -> dict[str, str]:
        """Corrections à garder sur la piste (clé d'image → texte ; vide : réplique supprimée)."""
        return merged_corrections(self._existing, self._items, self._edited)

    def done(self, result: int) -> None:
        self._holder.close()
        super().done(result)


def _load(holder: _Holder, loaded: Any, failed: Any, path: Path, stream: int | None, language: str, ffmpeg: str,
          ffprobe: str, session_factory: Callable[[], OcrSession] | None) -> None:
    """Fil de travail : piste lue et épinglée, texte de chaque image ; piste confiée au détenteur (jamais par le
    signal), signaux émis seulement si le dialogue est encore ouvert."""
    from core.ocr import engine as ocr_engine
    from core.subtitles.sources import load_bitmap_track
    from core.subtitles.store import shared_store

    session = session_factory() if session_factory else ocr_engine.OcrSession(ocr_engine.installed_engine_factory())
    try:
        bitmap = load_bitmap_track(path, stream, store=shared_store(), pin=True, cancel_event=holder.closed,
                                   ffmpeg=ffmpeg, ffprobe=ffprobe)
        try:
            items = review_items(bitmap, session, language or bitmap.language, cancel=holder.closed.is_set)
        except BaseException:
            _release(bitmap)
            raise
        if holder.offer(bitmap):
            _emit(holder, loaded, items)
    except Exception as exc:
        _emit(holder, failed, str(getattr(exc, "reason", "") or exc))
    finally:
        session.close()


def _emit(holder: _Holder, signal: Any, value: Any) -> None:
    """Signal vers le dialogue s'il est encore ouvert (détruit entre-temps : rien)."""
    if holder.closed.is_set():
        return
    try:
        signal.emit(value)
    except RuntimeError:  # objet Qt détruit pendant l'émission
        pass
