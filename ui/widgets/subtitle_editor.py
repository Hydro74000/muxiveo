"""Éditeur des répliques d'une piste (page « Sous-titres Studio », Synchro Studio) : « Sortie prévue » à gauche, réplique
choisie à droite (image, texte, horaires). Lecture en arrière-plan ; éditions : ``core.subtitles.editor.CueEditor``."""
from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

from PySide6.QtCore import (
    QAbstractTableModel, QItemSelection, QItemSelectionModel, QModelIndex, QPersistentModelIndex, Qt, QTimer, Signal,
)
from PySide6.QtGui import QColor, QFont, QKeyEvent, QKeySequence, QPainter, QPixmap, QShortcut, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPlainTextEdit, QSplitter,
    QTableView, QVBoxLayout, QWidget,
)

from core.i18n import translate_text
from core.subtitles.cue_edits import CueEditError, CuePlan, tidy_text
from core.subtitles.editor import CueEditor, EditorLine
from core.subtitles.editor_source import EditorSource, EditorTrack, load_editor_track, release
from core.workflows.cue_gestures import MIN_CUE_MS
from core.workflows.cue_preview import Moment
from core.workflows.sync_calibration import SyncCalibration
from ui.design_system import colors as _C, font_px as _font_px, scale as _scale
from ui.styles import _checkbox_style, _combo_style, _input_style, _secondary_button
from ui.widgets.cue_preview import CuePreview, PlanReader
from ui.widgets.subtitle_images import SubtitleImages
from ui.widgets.timeline_axis import format_time_tick, parse_time_ms

FILTER_ALL, FILTER_DOUBTFUL, FILTER_CHANGED, FILTER_DELETED = "all", "doubtful", "changed", "deleted"
COL_MARK, COL_NUMBER, COL_START, COL_END, COL_DURATION, COL_TEXT = range(6)
#: Hauteur d'une image du détail et de leur ensemble (réplique fusionnée), px.
_IMAGE_PX, _IMAGES_PX = 84, 200


# ── Lecture en arrière-plan ─────────────────────────────────────────────────────────────────────────────────────
class _Reading:
    """Une lecture : piste image rendue au magasin une seule fois, à sa fermeture ou par le fil qui finit après."""

    def __init__(self) -> None:
        self.closed = threading.Event()  # aussi annulation de la lecture et de la reconnaissance
        self._lock = threading.Lock()
        self._bitmap: Any = None

    def offer(self, bitmap: Any) -> bool:
        with self._lock:
            if not self.closed.is_set():
                self._bitmap = bitmap
                return True
        release(bitmap)
        return False

    def close(self) -> None:
        with self._lock:
            self.closed.set()
            bitmap, self._bitmap = self._bitmap, None
        release(bitmap)


class _Resources:
    """Lecture en cours, exécuteur et images, sans lien vers le widget : libérés à sa fermeture comme à sa
    destruction."""

    def __init__(self) -> None:
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="subtitle-editor")
        self.reading: _Reading | None = None
        self.images = SubtitleImages()

    def begin(self) -> _Reading:
        self.release()
        self.reading = _Reading()
        return self.reading

    def release(self) -> None:
        if self.reading is not None:
            self.reading.close()
        self.reading, self.images = None, SubtitleImages()

    def close(self) -> None:
        self.release()
        self.executor.shutdown(wait=False)  # travaux en attente : annulés d'eux-mêmes, sauf l'effacement de l'aperçu


def _read(reading: _Reading, done: Any, load: Callable[[threading.Event], EditorTrack]) -> None:
    """Fil de travail : piste lue, confiée à la lecture ; signal seulement si elle est encore attendue."""
    result: EditorTrack | str
    try:
        loaded = load(reading.closed)
        if not reading.offer(loaded.bitmap):
            return
        result = loaded
    except Exception as exc:  # diagnostic montré dans l'éditeur
        result = str(getattr(exc, "reason", "") or exc)
    if reading.closed.is_set():
        return
    try:
        done.emit(reading, result)
    except RuntimeError:  # widget détruit pendant l'émission
        pass


# ── Liste ───────────────────────────────────────────────────────────────────────────────────────────────────────
class _LinesModel(QAbstractTableModel):
    """Lignes montrées : rangs dans ``CueEditor.lines``."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self._editor: CueEditor | None = None
        self.ranks: list[int] = []

    def show(self, editor: CueEditor | None, ranks: list[int]) -> bool:
        """Lignes à montrer ; vrai si la liste a changé de composition (sélection à reposer)."""
        if editor is self._editor and ranks == self.ranks:
            if ranks:
                self.dataChanged.emit(self.index(0, 0), self.index(len(ranks) - 1, COL_TEXT))
            return False
        self.beginResetModel()
        self._editor, self.ranks = editor, ranks
        self.endResetModel()
        return True

    def line_at(self, position: int) -> EditorLine | None:
        if self._editor is None or not 0 <= position < len(self.ranks):
            return None
        return self._editor.lines[self.ranks[position]]

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.ranks)

    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else 6

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.TextAlignmentRole:
            side = Qt.AlignmentFlag.AlignLeft if section == COL_TEXT else Qt.AlignmentFlag.AlignRight
            return int(side | Qt.AlignmentFlag.AlignVCenter)
        if orientation != Qt.Orientation.Horizontal or role != Qt.ItemDataRole.DisplayRole:
            return None
        return ("", "n°", translate_text("Début"), translate_text("Fin"), translate_text("Durée"),
                translate_text("Texte"))[section]

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        line = self.line_at(index.row()) if index.isValid() else None
        if line is None or self._editor is None:
            return None
        column = index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            return self._text(line, index.row(), column)
        if role == Qt.ItemDataRole.ForegroundRole:
            if line.deleted or not line.placed:
                return QColor(_C.TEXT_DIM)
            if column == COL_MARK:
                return QColor(_C.WARN if line.doubtful else _C.ACCENT)
            return QColor(_C.TEXT_PRI if column == COL_TEXT else _C.TEXT_SEC)
        if role == Qt.ItemDataRole.FontRole and line.deleted and column == COL_TEXT:
            font = QFont()
            font.setStrikeOut(True)
            return font
        if role == Qt.ItemDataRole.ToolTipRole:
            return line_state(line) if column == COL_MARK else line.text or None if column == COL_TEXT else None
        if role == Qt.ItemDataRole.TextAlignmentRole and column != COL_TEXT:
            side = Qt.AlignmentFlag.AlignHCenter if column == COL_MARK else Qt.AlignmentFlag.AlignRight
            return int(side | Qt.AlignmentFlag.AlignVCenter)
        return None

    def _text(self, line: EditorLine, position: int, column: int) -> str:
        assert self._editor is not None
        if column == COL_MARK:
            return "×" if line.deleted else "–" if not line.placed else "!" if line.doubtful else (
                "•" if line.changed else "")
        if column == COL_NUMBER:
            return str(self.ranks[position] + 1)
        if column == COL_START:
            return format_time_tick(self._editor.position_ms(line), True)
        if column == COL_END:
            return format_time_tick(line.placed[-1][1], True) if line.placed else ""
        if column == COL_DURATION:
            return f"{sum(end - start for start, end in line.placed) / 1000:.3f} s" if line.placed else ""
        text = line.text or self._editor.original_text(line)
        return text.replace("\n", " / ") or translate_text("(aucun texte)" if self._editor.plan.converted else "Image")


def line_state(line: EditorLine) -> str | None:
    """État d'une réplique, en clair (infobulle de sa marque)."""
    if line.deleted:
        return translate_text("Supprimée")
    if not line.placed:
        return translate_text("Retirée par la synchro")
    if line.doubtful:
        return translate_text("À relire : reconnaissance incertaine")
    return translate_text("Modifiée") if line.changed else None


class _TextEdit(QPlainTextEdit):
    """Texte d'une réplique : annulation confiée à l'éditeur (celle du champ ne verrait pas les autres réglages)."""

    undo_requested = Signal()
    redo_requested = Signal()
    left = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setUndoRedoEnabled(False)
        self.setTabChangesFocus(True)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.matches(QKeySequence.StandardKey.Undo):
            self.undo_requested.emit()
        elif event.matches(QKeySequence.StandardKey.Redo):
            self.redo_requested.emit()
        else:
            super().keyPressEvent(event)

    def focusOutEvent(self, event: Any) -> None:
        super().focusOutEvent(event)
        self.left.emit()


# ── Éditeur ─────────────────────────────────────────────────────────────────────────────────────────────────────
class SubtitleEditor(QWidget):
    """Répliques d'une piste ouverte par :meth:`open` ; :attr:`plan` : ce que la sortie écrira."""

    ready = Signal()
    failed = Signal(str)
    changed = Signal()  # plan modifié
    current_changed = Signal()  # autre réplique choisie, ou réplique choisie modifiée
    _done = Signal(object, object)  # lecture, piste lue ou motif d'échec

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._editor: CueEditor | None = None
        self._plan = CuePlan()
        self._options: dict[str, Any] = {}
        self._filter = FILTER_ALL
        self._held: set[int] = set()  # répliques modifiées depuis le choix du filtre : toujours montrées
        self._everywhere: tuple[Any, bool] | None = None  # choix « toutes les apparitions » de la réplique choisie
        self._shown_key: Any = None  # réplique dont le champ porte le texte
        self._filling = False
        self._resources = _Resources()
        resources = self._resources
        self.destroyed.connect(lambda *_args: resources.close())
        self._done.connect(self._on_done, Qt.ConnectionType.QueuedConnection)
        self._build()
        self._refresh()

    # ── Construction ────────────────────────────────────────────────────────────────────────────────────────────
    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(_scale(8))
        layout.addLayout(self._build_toolbar())
        splitter = self._splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self._build_table())
        splitter.addWidget(self._build_detail())
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([_scale(640), _scale(420)])
        layout.addWidget(splitter, 1)
        self._status = QLabel()
        self._status.setWordWrap(True)
        self._status.setMinimumHeight(_scale(18))  # place gardée : la liste ne bouge pas à chaque message
        layout.addWidget(self._status)
        for keys, slot in ((QKeySequence.StandardKey.Undo, self.undo), (QKeySequence.StandardKey.Redo, self.redo),
                           (QKeySequence.StandardKey.Find, self._focus_search),
                           (QKeySequence.StandardKey.FindNext, self._find_next)):
            shortcut = QShortcut(QKeySequence(keys), self, slot)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        delete = QShortcut(QKeySequence(Qt.Key.Key_Delete), self._table, self._delete)
        delete.setContext(Qt.ShortcutContext.WidgetShortcut)

    def set_stacked(self, stacked: bool) -> None:
        """Détail sous la liste (place étroite), sinon à sa droite."""
        orientation = Qt.Orientation.Vertical if stacked else Qt.Orientation.Horizontal
        if self._splitter.orientation() != orientation:
            self._splitter.setOrientation(orientation)
            self._splitter.setSizes([_scale(260), _scale(300)] if stacked else [_scale(640), _scale(420)])

    def _build_toolbar(self) -> QVBoxLayout:
        rows = QVBoxLayout()
        rows.setSpacing(_scale(6))
        first = QHBoxLayout()
        self._filter_combo = QComboBox()
        self._filter_combo.setStyleSheet(_combo_style())
        for name in (FILTER_ALL, FILTER_DOUBTFUL, FILTER_CHANGED, FILTER_DELETED):
            self._filter_combo.addItem("", name)
        self._filter_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self._filter_combo.currentIndexChanged.connect(self._on_filter)
        self._next_doubtful = self._button("À relire suivante ▶", self._select_next_doubtful)
        self._undo_button = self._button("↶", self.undo, "Annuler la dernière modification (Ctrl+Z)")
        self._redo_button = self._button("↷", self.redo, "Rétablir la modification annulée (Ctrl+Maj+Z)")
        for button in (self._undo_button, self._redo_button):
            button.setFixedWidth(_scale(30))
            button.setStyleSheet(button.styleSheet() + f"QPushButton{{font-size:{_font_px(16)}px;padding:0;}}")
        self._restore_all_button = self._button("Tout rétablir", self._restore_all,
                                                "Rend la piste telle que lue dans le fichier")
        first.addWidget(self._filter_combo)
        first.addWidget(self._next_doubtful)
        first.addStretch()
        for button in (self._undo_button, self._redo_button, self._restore_all_button):
            first.addWidget(button)
        second = QHBoxLayout()
        self._query, self._replacement = QLineEdit(), QLineEdit()
        for field, hint in ((self._query, "Rechercher"), (self._replacement, "Remplacer par")):
            field.setPlaceholderText(translate_text(hint))
            field.setStyleSheet(_input_style())
            field.setClearButtonEnabled(True)
            field.setMaximumWidth(_scale(260))
            second.addWidget(field, 1)
        self._query.textChanged.connect(self._on_query)
        self._query.returnPressed.connect(self._find_next)
        self._replacement.returnPressed.connect(self._replace_current)
        self._match_case = QCheckBox("Aa")
        self._match_case.setToolTip(translate_text("Majuscules et minuscules distinctes"))
        self._match_case.setStyleSheet(_checkbox_style())
        self._match_case.toggled.connect(self._on_query)
        self._find_button = self._button("Suivant", self._find_next)
        self._replace_button = self._button("Remplacer celle-ci", self._replace_current)
        self._replace_all_button = self._button("Tout remplacer", self._replace_everywhere)
        self._found = QLabel()
        self._found.setStyleSheet(self._hint_style())
        for widget in (self._match_case, self._find_button, self._replace_button, self._replace_all_button,
                       self._found):
            second.addWidget(widget)
        second.addStretch()
        rows.addLayout(first)
        rows.addLayout(second)
        return rows

    def _build_table(self) -> QTableView:
        self._model = _LinesModel(self)
        table = self._table = QTableView()
        table.setModel(self._model)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setShowGrid(False)
        table.setWordWrap(False)
        table.setTabKeyNavigation(False)
        table.verticalHeader().hide()
        table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        table.verticalHeader().setDefaultSectionSize(_scale(26))
        header = table.horizontalHeader()
        header.setHighlightSections(False)
        metrics = table.fontMetrics()
        for column, sample in ((COL_MARK, "×"), (COL_NUMBER, "00000"), (COL_START, "00:00:00.000"),
                               (COL_END, "00:00:00.000"), (COL_DURATION, "000.000 s")):
            table.setColumnWidth(column, metrics.horizontalAdvance(sample) + _scale(18))
        header.setSectionResizeMode(COL_TEXT, QHeaderView.ResizeMode.Stretch)
        table.setMinimumSize(_scale(420), _scale(180))
        table.setStyleSheet(
            f"QTableView{{background:{_C.BG_CARD};color:{_C.TEXT_PRI};border:1px solid {_C.BORDER};"
            f"border-radius:{_scale(6)}px;font-size:{_font_px(11)}px;selection-background-color:{_C.ACCENT_DIM};"
            f"selection-color:{_C.TEXT_PRI};}}"
            f"QHeaderView::section{{background:{_C.BG_PANEL};color:{_C.TEXT_SEC};border:none;"
            f"border-bottom:1px solid {_C.BORDER};padding:{_scale(4)}px;font-size:{_font_px(10)}px;}}")
        table.selectionModel().currentRowChanged.connect(self._on_current)
        table.selectionModel().selectionChanged.connect(lambda *_args: self._update_buttons())
        return table

    def _build_detail(self) -> QWidget:
        pane = QWidget()
        column = QVBoxLayout(pane)
        column.setContentsMargins(_scale(8), 0, 0, 0)
        column.setSpacing(_scale(8))
        self._image = QLabel()
        self._image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._image.setMinimumWidth(1)
        self._image.setStyleSheet(f"background:{_C.SUBTITLE_IMAGE_BG};border-radius:{_scale(6)}px;"
                                  f"padding:{_scale(6)}px;")
        self._original = QLabel()
        self._original.setWordWrap(True)
        self._original.setTextFormat(Qt.TextFormat.PlainText)
        self._original.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._original.setStyleSheet(self._hint_style())
        self._text = _TextEdit()
        self._text.setStyleSheet(
            f"QPlainTextEdit{{background:{_C.BG_CARD};color:{_C.TEXT_PRI};border:1px solid {_C.BORDER};"
            f"border-radius:{_scale(6)}px;padding:{_scale(6)}px;font-size:{_font_px(15)}px;}}"
            f"QPlainTextEdit:focus{{border-color:{_C.ACCENT};}}"
            f"QPlainTextEdit:disabled{{background:{_C.BG_DEEP};color:{_C.TEXT_DIM};}}")
        self._text.setFixedHeight(_scale(110))
        self._text.textChanged.connect(self._on_text)
        self._text.cursorPositionChanged.connect(self._update_buttons)
        self._text.undo_requested.connect(self.undo)
        self._text.redo_requested.connect(self.redo)
        self._text.left.connect(self._end_typing)
        self._repeat_box = QCheckBox()
        self._repeat_box.setStyleSheet(_checkbox_style())
        self._repeat_box.clicked.connect(self._on_repeat)
        times = QHBoxLayout()
        self._start, self._end = QLineEdit(), QLineEdit()
        for label, field, edge in (("Début", self._start, "start_ms"), ("Fin", self._end, "end_ms")):
            caption = QLabel(translate_text(label))
            caption.setStyleSheet(self._hint_style())
            field.setStyleSheet(_input_style())
            field.setFixedWidth(_scale(115))
            field.editingFinished.connect(lambda field=field, edge=edge: self._on_time(field, edge))
            times.addWidget(caption)
            times.addWidget(field)
        self._top = QCheckBox(translate_text("En haut de l'image"))
        self._top.setStyleSheet(_checkbox_style())
        self._top.clicked.connect(lambda checked: self._edit(lambda editor, line: editor.set_top(line, checked)))
        times.addWidget(self._top)
        times.addStretch()
        actions = QHBoxLayout()
        self._split_button = self._button("Scinder au curseur", self._split,
                                          "Coupe la réplique en deux à l'endroit du curseur dans le texte")
        self._merge_button = self._button("Fusionner", self._merge,
                                          "Réunit les répliques choisies, ou celle-ci et la suivante")
        self._delete_button = self._button("Supprimer", self._delete, "Retire les répliques choisies de la sortie")
        self._restore_button = self._button("Rétablir", self._restore, "Rend les répliques choisies telles que lues")
        for button in (self._split_button, self._merge_button, self._delete_button, self._restore_button):
            actions.addWidget(button)
        actions.addStretch()
        for widget in (self._image, self._original, self._text, self._repeat_box):
            column.addWidget(widget)
        column.addLayout(times)
        column.addLayout(actions)
        self.preview = CuePreview(self, self._resources.executor)
        column.addWidget(self.preview)
        self._note = QLabel()
        self._note.setWordWrap(True)
        self._note.setStyleSheet(self._hint_style())
        column.addWidget(self._note)
        column.addStretch()
        return pane

    @staticmethod
    def _hint_style() -> str:
        return f"color:{_C.TEXT_SEC};font-size:{_font_px(11)}px;background:transparent;"

    def _button(self, text: str, slot: Callable[[], None], tip: str = "") -> Any:
        button = _secondary_button(translate_text(text))
        button.setAutoDefault(False)  # Entrée dans un champ ne déclenche aucune édition
        if tip:
            button.setToolTip(translate_text(tip))
        button.clicked.connect(lambda *_args: slot())
        return button

    # ── Ouverture ───────────────────────────────────────────────────────────────────────────────────────────────
    def open(self, source: EditorSource, plan: CuePlan, *, calibration: SyncCalibration | None = None,
             standalone: bool = False, minimum_ms: float = MIN_CUE_MS, at_ms: float | None = None,
             preview: PlanReader | None = None, session: Any = None, cache: Any = None, ffmpeg: str = "ffmpeg",
             ffprobe: str = "ffprobe") -> None:
        """Lit la piste en arrière-plan puis montre ses répliques. ``calibration`` : vers la sortie ; ``standalone`` :
        horaires d'un fichier autonome (extraction) ; ``at_ms`` : instant (axe source) de la réplique à montrer ;
        ``preview`` : sortie prévue de l'aperçu vidéo."""
        reading = self._resources.begin()
        self._editor, self._plan = None, plan
        self._options = {"calibration": calibration, "standalone": standalone, "minimum_ms": minimum_ms,
                         "at_ms": at_ms}
        self._held.clear()
        self._everywhere = None
        self.preview.open(preview, ffmpeg=ffmpeg, ffprobe=ffprobe, images=self._resources.images)
        self._refresh()
        self._say(translate_text("Lecture de la piste et reconnaissance du texte…") if source.image and plan.converted
                  else translate_text("Lecture de la piste…"))
        self._resources.executor.submit(_read, reading, self._done, lambda cancel: load_editor_track(
            source, converted=plan.converted, session=session, cancel_event=cancel, ffmpeg=ffmpeg, ffprobe=ffprobe,
            cache=cache))

    def close_track(self) -> None:
        """Piste rendue ; éditeur vide."""
        self.preview.close_track()
        self._resources.release()
        self._editor, self._plan = None, CuePlan()
        self._refresh()
        self._say("")

    def shutdown(self) -> ThreadPoolExecutor:
        """Lecture et aperçu arrêtés, piste rendue ; l'exécuteur est à attendre par l'appelant."""
        self.preview.close_track()
        self._resources.close()
        return self._resources.executor

    def _on_done(self, reading: _Reading, result: EditorTrack | str) -> None:
        if reading is not self._resources.reading:
            return
        if isinstance(result, str):
            message = translate_text(result)
            self._say(translate_text("Lecture impossible : {error}", error=message), _C.ERROR)
            self.failed.emit(message)
            return
        calibration = (SyncCalibration.linear(result.media_shift_ms) if self._options["standalone"]
                       else self._options["calibration"])
        if result.bitmap is not None:
            self._resources.images.add_track(result.bitmap)
        self._editor = editor = CueEditor(result.track, self._plan, confidences=result.confidences,
                                          calibration=calibration, minimum_ms=self._options["minimum_ms"])
        self._say("")
        self._refresh()
        at_ms = self._options["at_ms"]
        ranks = [rank for rank, line in enumerate(editor.lines) if at_ms is None or line.row.cue.end_ms > at_ms]
        self._select(ranks[0] if ranks else len(editor.lines) - 1)
        self.ready.emit()

    # ── État ────────────────────────────────────────────────────────────────────────────────────────────────────
    @property
    def loaded(self) -> bool:
        return self._editor is not None

    @property
    def plan(self) -> CuePlan:
        """Retouches et corrections à garder sur la piste (celles reçues tant que la lecture n'a pas abouti)."""
        return self._plan if self._editor is None else self._editor.plan

    @property
    def editor(self) -> CueEditor | None:
        return self._editor

    @property
    def current(self) -> EditorLine | None:
        """Réplique choisie."""
        return self._model.line_at(self._table.currentIndex().row())

    def _say(self, message: str, color: str | None = None) -> None:
        self._status.setText(message)
        self._status.setStyleSheet(f"color:{color or _C.TEXT_SEC};font-size:{_font_px(11)}px;background:transparent;")

    # ── Liste ───────────────────────────────────────────────────────────────────────────────────────────────────
    def _matches(self, line: EditorLine) -> bool:
        if self._filter == FILTER_ALL or self._held & set(line.row.units):
            return True
        return {FILTER_DOUBTFUL: line.doubtful, FILTER_CHANGED: line.changed, FILTER_DELETED: line.deleted}[self._filter]

    def _refresh(self) -> None:
        """Compteurs, lignes montrées et détail remis en accord avec l'éditeur."""
        lines: Sequence[EditorLine] = self._editor.lines if self._editor is not None else ()
        counts = {FILTER_ALL: len(lines), FILTER_DOUBTFUL: sum(line.doubtful for line in lines),
                  FILTER_CHANGED: sum(line.changed for line in lines), FILTER_DELETED: sum(line.deleted for line in lines)}
        for position, label in enumerate(("Toutes ({count})", "À relire ({count})", "Modifiées ({count})",
                                          "Supprimées ({count})")):
            self._filter_combo.setItemText(position, translate_text(label,
                                                                    count=counts[self._filter_combo.itemData(position)]))
        ranks = [rank for rank, line in enumerate(lines) if self._matches(line)]
        self._filling = True
        reset = self._model.show(self._editor, ranks)
        self._filling = False
        self._next_doubtful.setEnabled(counts[FILTER_DOUBTFUL] > 0)
        self._on_query(quiet=True)
        if reset:
            self._show_current()
        else:
            self._update_buttons()

    def _select(self, rank: int | None, *, extend: Sequence[int] = ()) -> None:
        """Réplique ``rank`` choisie et visible ; ``extend`` : autres répliques gardées dans la sélection."""
        if rank is None or rank not in self._model.ranks:
            self._show_current()
            return
        position = self._model.ranks.index(rank)
        selection = QItemSelection()
        shown = {value: place for place, value in enumerate(self._model.ranks)}
        for other in {rank, *extend}:
            if other in shown:
                index = self._model.index(shown[other], 0)
                selection.select(index, index)
        flags = QItemSelectionModel.SelectionFlag
        model = self._table.selectionModel()
        self._filling = True
        model.setCurrentIndex(self._model.index(position, 0), flags.NoUpdate)
        model.select(selection, flags.ClearAndSelect | flags.Rows)
        self._filling = False
        self._table.scrollTo(self._model.index(position, 0))
        self._show_current()

    def _selected(self) -> list[EditorLine]:
        """Répliques choisies, dans l'ordre du fichier."""
        rows = sorted(index.row() for index in self._table.selectionModel().selectedRows())
        return [line for line in map(self._model.line_at, rows) if line is not None]

    def _on_current(self, _current: QModelIndex, _previous: QModelIndex) -> None:
        if not self._filling:
            self._end_typing()
            self._show_current()

    def _on_filter(self, _index: int) -> None:
        self._filter = self._filter_combo.currentData()
        self._held.clear()
        rank = self._rank(self.current)
        self._refresh()
        shown = self._model.ranks
        self._select(rank if rank in shown else next((value for value in shown if value >= (rank or 0)),
                                                     shown[-1] if shown else None))

    def _rank(self, line: EditorLine | None) -> int | None:
        return None if line is None or self._editor is None else self._editor.find(line)

    def _show_all(self, rank: int) -> None:
        """Réplique masquée par le filtre : filtre levé."""
        if rank not in self._model.ranks:
            self._filter_combo.setCurrentIndex(0)

    def _select_next_doubtful(self) -> None:
        if self._editor is None:
            return
        doubtful = [rank for rank, line in enumerate(self._editor.lines) if line.doubtful]
        if doubtful:
            here = self._rank(self.current)
            rank = next((value for value in doubtful if here is None or value > here), doubtful[0])
            self._show_all(rank)
            self._select(rank)
            self._text.setFocus()

    # ── Recherche ───────────────────────────────────────────────────────────────────────────────────────────────
    def _hits(self) -> list[int]:
        return [] if self._editor is None else self._editor.search(self._query.text(),
                                                                   match_case=self._match_case.isChecked())

    def _on_query(self, *_args: Any, quiet: bool = False) -> None:
        hits = self._hits()
        searching = bool(self._query.text().strip()) and self._editor is not None
        self._found.setText(translate_text("{count} réplique(s) trouvée(s)", count=len(hits)) if searching else "")
        writable = self._editor is not None and self._editor.composed
        self._find_button.setEnabled(bool(hits))
        self._replacement.setEnabled(writable)
        self._replace_all_button.setEnabled(bool(hits) and writable)
        self._replace_button.setEnabled(bool(hits) and writable)
        if hits and not quiet and self._rank(self.current) not in hits:
            self._find_next()

    def _focus_search(self) -> None:
        self._query.setFocus()
        self._query.selectAll()

    def _find_next(self) -> None:
        hits = self._hits()
        if hits:
            here = self._rank(self.current)
            rank = next((value for value in hits if here is None or value > here), hits[0])
            self._show_all(rank)
            self._select(rank)

    def _replace_current(self) -> None:
        """Remplace dans la réplique choisie si elle contient le texte cherché, puis passe à la suivante."""
        editor, here = self._editor, self._rank(self.current)
        if editor is None or not editor.composed:
            return
        if here is not None and here in self._hits():
            self._edit(lambda editor, _line: editor.replace_all(self._query.text(), self._replacement.text(),
                                                               match_case=self._match_case.isChecked(), within=[here]))
        self._find_next()

    def _replace_everywhere(self) -> None:
        editor = self._editor
        if editor is None or not editor.composed:
            return
        counts: list[int] = []
        self._edit(lambda editor, _line: counts.append(editor.replace_all(
            self._query.text(), self._replacement.text(), match_case=self._match_case.isChecked())))
        if counts:
            self._say(translate_text("{count} réplique(s) modifiée(s).", count=counts[0]))

    # ── Détail ──────────────────────────────────────────────────────────────────────────────────────────────────
    def _show_current(self) -> None:
        """Détail de la réplique choisie ; le texte en cours de frappe n'est pas réécrit."""
        line, editor = self.current, self._editor
        self._filling = True
        try:
            composed = editor is not None and editor.composed
            images = editor.images(line) if editor is not None and line is not None else []
            self._show_images(images)
            text = line.text if line is not None else ""
            original = editor.original_text(line) if editor is not None and line is not None else ""
            self._original.setText(translate_text("Texte lu : {value}", value=original.replace("\n", " / ")))
            self._original.setVisible(bool(original) and original != text)
            key = line.key if line is not None else None
            if key != self._shown_key or tidy_text(self._text.toPlainText()) != text:
                self._shown_key = key
                self._text.setPlainText(text)
                self._text.moveCursor(QTextCursor.MoveOperation.End)
            self._show_repeats(line)
            placed = line.placed if line is not None else ()
            self._start.setText(format_time_tick(placed[0][0], True) if placed else "")
            self._end.setText(format_time_tick(placed[-1][1], True) if placed else "")
            self._top.setChecked(line is not None and line.row.cue.position == "top")
            self._top.setVisible(composed)
            notes = [] if line is None else [line_state(line) or ""]
            if editor is not None and not composed:
                notes.append(translate_text("Piste gardée en image : horaires et suppression seulement. Convertissez-la "
                                            "en SRT pour retoucher le texte."))
            self._note.setText("\n".join(filter(None, notes)))
        finally:
            self._filling = False
        self._update_buttons()
        self._show_preview(line)
        self.current_changed.emit()

    def _show_preview(self, line: EditorLine | None) -> None:
        """Réplique choisie et celles de la sortie remises à l'aperçu ; piste convertie : texte seul."""
        editor = self._editor
        if editor is None or line is None:
            self.preview.show_cue(None, None, self.plan, ())
            return
        cues = [row.cue for row in editor.view.rows if row.cue.lines or not editor.composed]
        if self.plan.converted:
            cues = [replace(cue, image=None) for cue in cues]
        self.preview.show_cue(line.key, Moment(line.row.cue.start_ms, line.row.cue.end_ms, editor.tick_ms), self.plan,
                              cues)

    def _show_images(self, keys: Sequence[str]) -> None:
        height = min(_scale(_IMAGE_PX), _scale(_IMAGES_PX) // max(1, len(keys)))
        images = [image for key in keys if (image := self._resources.images.thumbnail(key, height)) is not None]
        self._image.setVisible(bool(images))
        if not images:
            self._image.clear()
            return
        limit = max(_scale(280), self._image.width() - _scale(16))
        images = [image if image.width() <= limit else
                  image.scaledToWidth(limit, Qt.TransformationMode.SmoothTransformation) for image in images]
        gap = _scale(6)
        sheet = QPixmap(max(image.width() for image in images), sum(image.height() + gap for image in images) - gap)
        sheet.fill(QColor(_C.SUBTITLE_IMAGE_BG))
        painter, y = QPainter(sheet), 0
        for image in images:
            painter.drawImage((sheet.width() - image.width()) // 2, y, image)
            y += image.height() + gap
        painter.end()
        self._image.setPixmap(sheet)

    def _show_repeats(self, line: EditorLine | None) -> None:
        """Case « toutes les apparitions » : cochée tant que la réplique montre le texte commun de son image."""
        shown = line is not None and line.repeats > 1 and not line.deleted
        self._repeat_box.setVisible(shown)
        if line is None or not shown or self._editor is None:
            return
        chosen = (self._everywhere[1] if self._everywhere is not None and self._everywhere[0] == line.key
                  else self._editor.shares_text(line))
        self._everywhere = (line.key, chosen)
        self._repeat_box.setText(translate_text("Corriger les {count} apparitions de cette image", count=line.repeats))
        self._repeat_box.setChecked(chosen)

    def _update_buttons(self) -> None:
        editor, line = self._editor, self.current
        selected = self._selected() if editor is not None else []
        composed = editor is not None and editor.composed
        present = line is not None and not line.deleted
        editable = editor is not None and line is not None and editor.view.editable(line.row)
        typing = editor is not None and line is not None and editor.typing(line)
        self._text.setEnabled(composed and editable and (present or typing))
        for field in (self._start, self._end):
            field.setEnabled(present and editable and line is not None and bool(line.placed))
        self._top.setEnabled(composed and present and editable)
        before, after = self._halves()
        self._split_button.setEnabled(composed and present and editable and bool(before) and bool(after))
        self._merge_button.setEnabled(composed and len(self._to_merge(selected)) > 1)
        self._delete_button.setEnabled(any(not item.deleted for item in selected))
        self._restore_button.setEnabled(any(item.changed for item in selected))
        self._undo_button.setEnabled(editor is not None and editor.can_undo)
        self._redo_button.setEnabled(editor is not None and editor.can_redo)
        self._restore_all_button.setEnabled(editor is not None and any(item.changed for item in editor.lines))

    def _halves(self) -> tuple[str, str]:
        text = self._text.toPlainText()
        position = self._text.textCursor().position()
        # Position Qt en unités UTF-16 ; texte Python en points de code.
        before = text.encode("utf-16-le")[:2 * position].decode("utf-16-le", "ignore")
        return tidy_text(before), tidy_text(text[len(before):])

    def _to_merge(self, selected: list[EditorLine]) -> list[EditorLine]:
        """Répliques choisies, ou celle-ci et la suivante de la sortie."""
        present = [line for line in selected if not line.deleted]
        if len(present) != 1 or self._editor is None:
            return present
        rank = self._rank(present[0])
        following = [line for line in self._editor.lines[(rank or 0) + 1:] if not line.deleted]
        return present + following[:1] if rank is not None else present

    # ── Éditions ────────────────────────────────────────────────────────────────────────────────────────────────
    def _edit(self, action: Callable[[CueEditor, EditorLine], Any], *, on: EditorLine | None = None) -> bool:
        """Applique ``action`` à la réplique choisie ; refus : motif affiché, rien de changé."""
        editor, line = self._editor, on or self.current
        if editor is None or line is None:
            return False
        before = editor.plan
        self._say("")
        try:
            action(editor, line)
        except (CueEditError, ValueError) as exc:
            self._say(translate_text(str(exc)), _C.WARN)
            self._show_current()
            return False
        self._after(before, [line], line)
        return True

    def _after(self, before: CuePlan, touched: Sequence[EditorLine], line: EditorLine | None) -> None:
        for item in touched:
            self._held.update(item.row.units)
        self._refresh()
        self._select(self._rank(line))
        if self.plan != before:
            self.changed.emit()

    def _on_text(self) -> None:
        editor, line = self._editor, self.current
        if self._filling or editor is None or line is None:
            return
        before = editor.plan
        everywhere = self._repeat_box.isChecked() if line.repeats > 1 else True
        try:
            editor.set_text(line, self._text.toPlainText(), everywhere=everywhere, typing=True)
        except CueEditError as exc:
            self._say(translate_text(str(exc)), _C.WARN)
            return
        self._after(before, [line], line)

    def _end_typing(self) -> None:
        editor = self._editor
        if editor is None:
            return
        if editor.emptied:  # une ligne part : pas pendant le clic qui en choisit une autre
            QTimer.singleShot(0, self, self._drop_emptied)
            return
        editor.end_typing()
        self._update_buttons()

    def _drop_emptied(self) -> None:
        editor, line = self._editor, self.current
        if editor is not None and editor.emptied:
            editor.end_typing()
            self._refresh()
            self._select(self._rank(line))

    def _on_repeat(self, checked: bool) -> None:
        line = self.current
        if line is None:
            return
        self._everywhere = (line.key, checked)
        if checked:
            self._edit(lambda editor, line: editor.set_text(line, line.text, everywhere=True))

    def _on_time(self, field: QLineEdit, edge: str) -> None:
        line = self.current
        if self._filling or not field.isModified() or line is None or not line.placed:
            return
        field.setModified(False)
        wanted = parse_time_ms(field.text())
        if wanted is None:
            self._show_current()
            self._say(translate_text("Horaire illisible (attendu : hh:mm:ss.mmm)."), _C.WARN)
            return
        reached: list[bool] = []
        self._edit(lambda editor, line: reached.append(
            editor.set_times(line, start_ms=wanted if edge == "start_ms" else None,
                             end_ms=wanted if edge == "end_ms" else None)))
        if reached == [False]:
            self._say(translate_text("Horaire borné : réplique voisine, coupe ou durée minimale."), _C.WARN)

    def _split(self) -> None:
        before, after = self._halves()
        self._edit(lambda editor, line: editor.split(line, before, after))

    def _merge(self) -> None:
        lines = self._to_merge(self._selected())
        if len(lines) > 1:
            self._edit(lambda editor, _line: editor.merge(lines), on=lines[0])

    def _delete(self) -> None:
        self._on_selection(lambda editor, lines: editor.delete(lines))

    def _restore(self) -> None:
        self._on_selection(lambda editor, lines: editor.restore(lines))

    def _restore_all(self) -> None:
        self._everywhere = None
        self._edit(lambda editor, _line: editor.restore_all())

    def _on_selection(self, action: Callable[[CueEditor, list[EditorLine]], None]) -> None:
        editor, lines, line = self._editor, self._selected(), self.current
        if editor is None or not lines:
            return
        before = editor.plan
        self._everywhere = None
        self._say("")
        try:
            action(editor, lines)
        except CueEditError as exc:
            self._say(translate_text(str(exc)), _C.WARN)
            return
        self._after(before, lines, line)
        self._select(self._rank(line), extend=[rank for item in lines if (rank := editor.find(item)) is not None])

    def undo(self) -> None:
        if self._editor is not None and self._editor.can_undo:
            self._step(self._editor.undo)

    def redo(self) -> None:
        if self._editor is not None and self._editor.can_redo:
            self._step(self._editor.redo)

    def _step(self, action: Callable[[], None]) -> None:
        """Annule ou rétablit, et montre la réplique qui vient de changer."""
        editor = self._editor
        assert editor is not None
        plan, old, line = editor.plan, set(editor.lines), self.current
        self._everywhere = None
        action()
        changed = [item for item in editor.lines if item not in old]
        rank = self._rank(line)
        if changed and (rank is None or editor.lines[rank] not in changed):
            line = changed[0]
        self._say("")
        self._after(plan, changed, line)


__all__ = ["SubtitleEditor", "line_state"]
