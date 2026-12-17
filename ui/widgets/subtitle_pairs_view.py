"""Correspondances des répliques du Synchro Studio (mode sous-titres) : lignes, bilan, tableau et comparaison de textes.

Une ligne par couple ou par réplique seule, dans l'ordre de l'axe du studio. Les couples sont fixes ; leurs écarts suivent
les placements courants de la vue (``SubtitleCompareView.placed_spans``). Écart lisible sans la couleur : ✓ ≤ 1 image,
▲ ≤ 120 ms, ! au-delà. Tableau virtualisé (film entier : 1 500 lignes et plus), huit lignes visibles.
"""
from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
from html import escape
import re
from statistics import median
from typing import Any, Callable, Mapping, Sequence

from PySide6.QtCore import QAbstractTableModel, QItemSelectionModel, QModelIndex, QPersistentModelIndex, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPalette, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QHBoxLayout, QHeaderView, QLabel, QSizePolicy, QStyledItemDelegate,
    QStyleOptionViewItem, QTableView, QVBoxLayout, QWidget,
)

from core.i18n import translate_text
from core.subtitles.cues import SubtitleCue
from core.subtitles.match import CueId, CuePair
from ui.design_system import colors as _C, font_px as _font_px, scale as _scale
from ui.styles import _combo_style, _secondary_button, _section_label
from ui.widgets.subtitle_compare_view import link_style
from ui.widgets.timeline_axis import format_time_tick

#: Lignes visibles du tableau (au-delà : défilement).
VISIBLE_ROWS = 8
MIN_VISIBLE_ROWS = 3
#: Filtres du tableau.
FILTER_ALL, FILTER_GAPS, FILTER_UNMATCHED = "all", "gaps", "unmatched"
#: Colonnes du tableau.
COL_REF_START, COL_REF_TEXT, COL_TGT_START, COL_TGT_TEXT, COL_DELTA_START, COL_DELTA_END, COL_SCORE = range(7)
#: Symbole de chaque motif d'écart (:func:`ui.widgets.subtitle_compare_view.link_style`).
_SYMBOLS = {"fine": "✓", "dashed": "▲", "thick": "!"}
#: Ressemblance minimale (mots) pour surligner les différences : en deçà (autre langue), tout serait surligné.
_DIFF_MIN_RATIO = 0.35
_WORDS = re.compile(r"\s+|\w+|[^\w\s]")

Span = tuple[float, float]


# ── Lignes et bilan ─────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class PairRow:
    """Couple (``pair``) ou réplique seule ; plages jouées sur l'axe du studio (``None`` : non jouée sous la synchro).
    ``position_ms`` : instant de la ligne sur cet axe ; ``output_ms`` : début en sortie d'une cible que la synchro
    validée placerait autrement que la vue (``elsewhere``)."""

    pair: CuePair | None
    reference: tuple[SubtitleCue, ...]
    target: tuple[SubtitleCue, ...]
    reference_span: Span | None
    target_span: Span | None
    position_ms: float
    elsewhere: bool = False
    output_ms: float | None = None

    @property
    def key(self) -> tuple[CueId | None, ...]:
        """Identité de la ligne, indépendante des placements (sélection conservée)."""
        return tuple(cue.cue_id for cue in (*self.reference, *self.target))

    @property
    def placed(self) -> bool:
        """Couple dont les deux côtés sont joués."""
        return self.pair is not None and self.reference_span is not None and self.target_span is not None

    @property
    def delta_start_ms(self) -> float | None:
        return self._delta(0)

    @property
    def delta_end_ms(self) -> float | None:
        return self._delta(1)

    def _delta(self, side: int) -> float | None:
        if self.pair is None or self.reference_span is None or self.target_span is None:
            return None
        return self.target_span[side] - self.reference_span[side]

    def above_frame(self, frame_ms: float) -> bool:
        """Écart de début supérieur à une image."""
        delta = self.delta_start_ms
        return delta is not None and abs(delta) > frame_ms


@dataclass(frozen=True)
class PairSummary:
    """Bilan : couples joués, écart médian, part à une image près, répliques seules, placées autrement en sortie."""

    pairs: int
    median_ms: float | None
    within_frame: float | None
    unmatched: int
    elsewhere: int


def _union(spans: Mapping[CueId, Span], cue_ids: Sequence[CueId]) -> Span | None:
    played = [spans[cue_id] for cue_id in cue_ids if cue_id in spans]
    return (min(start for start, _end in played), max(end for _start, end in played)) if played else None


def build_rows(reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue], pairs: Sequence[CuePair],
               reference_spans: Mapping[CueId, Span], target_spans: Mapping[CueId, Span], *,
               reference_time: Callable[[float], float] = float, target_time: Callable[[float], float] = float,
               elsewhere: Mapping[CueId, float | None] | None = None) -> list[PairRow]:
    """Lignes triées sur l'axe du studio. ``reference_time`` / ``target_time`` : instant d'une réplique non jouée ;
    ``elsewhere`` : cibles placées autrement en sortie et leur début en sortie (``None`` : non jouées)."""
    references = {cue.cue_id: cue for cue in reference if cue.cue_id is not None}
    targets = {cue.cue_id: cue for cue in target if cue.cue_id is not None}
    moved = elsewhere or {}
    rows: list[PairRow] = []

    def add(pair: CuePair | None, ref_ids: Sequence[CueId], tgt_ids: Sequence[CueId]) -> None:
        ref_cues = tuple(references[cue_id] for cue_id in ref_ids if cue_id in references)
        tgt_cues = tuple(targets[cue_id] for cue_id in tgt_ids if cue_id in targets)
        ref_span, tgt_span = _union(reference_spans, ref_ids), _union(target_spans, tgt_ids)
        if ref_span is not None:
            position = ref_span[0]
        elif tgt_span is not None:
            position = tgt_span[0]
        else:
            position = reference_time(ref_cues[0].start_ms) if ref_cues else target_time(tgt_cues[0].start_ms)
        changed = [cue_id for cue_id in tgt_ids if cue_id in moved]
        rows.append(PairRow(pair, ref_cues, tgt_cues, ref_span, tgt_span, position, bool(changed),
                            moved[changed[0]] if changed else None))

    paired_references: set[CueId] = set()
    paired_targets: set[CueId] = set()
    for pair in pairs:
        if not all(cue_id in references for cue_id in pair.reference_ids) or not all(
                cue_id in targets for cue_id in pair.target_ids):
            continue
        add(pair, pair.reference_ids, pair.target_ids)
        paired_references.update(pair.reference_ids)
        paired_targets.update(pair.target_ids)
    for cue_id in references:
        if cue_id not in paired_references:
            add(None, (cue_id,), ())
    for cue_id in targets:
        if cue_id not in paired_targets:
            add(None, (), (cue_id,))
    rows.sort(key=lambda row: (row.position_ms, not row.reference))
    return rows


def summarize(rows: Sequence[PairRow], frame_ms: float, *, elsewhere: int = 0) -> PairSummary:
    """Bilan des couples joués des deux côtés (un couple non joué ou ignoré n'y compte pas)."""
    deltas = [row.delta_start_ms for row in rows if row.delta_start_ms is not None]
    return PairSummary(
        pairs=len(deltas), median_ms=median(deltas) if deltas else None,
        within_frame=sum(abs(delta) <= frame_ms for delta in deltas) / len(deltas) if deltas else None,
        unmatched=sum(row.pair is None for row in rows), elsewhere=elsewhere,
    )


def cue_text(cues: Sequence[SubtitleCue], separator: str = " / ") -> str:
    """Texte visible d'une réplique ou d'un groupe (réplique image sans texte reconnu : « Image »)."""
    return separator.join(translate_text("Image") if cue.image is not None and not cue.text
                          else separator.join(cue.lines) if cue.lines else cue.text.replace("\n", separator)
                          for cue in cues)


def diff_html(reference: str, target: str) -> tuple[str, str]:
    """Textes échappés, différences par mots surlignées : barrées dans la référence, soulignées dans la cible. Textes trop
    différents (autre langue) : sans surlignage."""
    left, right = _WORDS.findall(reference), _WORDS.findall(target)
    matcher = SequenceMatcher(None, left, right, autojunk=False)
    marked = matcher.ratio() >= _DIFF_MIN_RATIO

    def render(tokens: Sequence[str], decoration: str, color: str) -> str:
        text = escape("".join(tokens)).replace("\n", "<br>")
        if not marked or not text.strip():
            return text
        return (f"<span style='background-color:{_C.BG_ACTIVE}; color:{color}; "
                f"text-decoration:{decoration};'>{text}</span>")

    shown_left, shown_right = [], []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            plain = escape("".join(left[i1:i2])).replace("\n", "<br>")
            shown_left.append(plain)
            shown_right.append(plain)
            continue
        shown_left.append(render(left[i1:i2], "line-through", _C.ERROR))
        shown_right.append(render(right[j1:j2], "underline", _C.OK))
    return "".join(shown_left), "".join(shown_right)


# ── Tableau ─────────────────────────────────────────────────────────────────────────────────────────────────────
class PairsModel(QAbstractTableModel):
    """Lignes filtrées du tableau des correspondances."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self._rows: list[PairRow] = []
        self._shown: list[PairRow] = []
        self._filter = FILTER_ALL
        self.frame_ms = 1001.0 / 24.0

    def set_rows(self, rows: Sequence[PairRow]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self._apply_filter()
        self.endResetModel()

    def set_filter(self, name: str) -> None:
        self.beginResetModel()
        self._filter = name
        self._apply_filter()
        self.endResetModel()

    def _apply_filter(self) -> None:
        if self._filter == FILTER_GAPS:
            self._shown = [row for row in self._rows if row.above_frame(self.frame_ms)]
        elif self._filter == FILTER_UNMATCHED:
            self._shown = [row for row in self._rows if not row.placed]
        else:
            self._shown = list(self._rows)

    @property
    def rows(self) -> list[PairRow]:
        """Toutes les lignes, filtre ignoré."""
        return self._rows

    def row_at(self, index: int) -> PairRow | None:
        return self._shown[index] if 0 <= index < len(self._shown) else None

    def index_of(self, key: tuple[CueId | None, ...]) -> int:
        """Rang affiché de la ligne ``key`` (−1 : filtrée ou absente)."""
        return next((position for position, row in enumerate(self._shown) if row.key == key), -1)

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._shown)

    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else 7

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if orientation != Qt.Orientation.Horizontal or role != Qt.ItemDataRole.DisplayRole:
            return None
        return (translate_text("Début réf."), translate_text("Référence"), translate_text("Début cible"),
                translate_text("Cible"), translate_text("Écart début"), translate_text("Écart fin"),
                translate_text("Score"))[section]

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        row = self.row_at(index.row()) if index.isValid() else None
        if row is None:
            return None
        column = index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            return self._text(row, column)
        if role == Qt.ItemDataRole.ForegroundRole:
            return self._color(row, column)
        if role == Qt.ItemDataRole.ToolTipRole:
            return self._tooltip(row, column)
        if role == Qt.ItemDataRole.TextAlignmentRole and column in (COL_DELTA_START, COL_DELTA_END, COL_SCORE):
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return None

    def _text(self, row: PairRow, column: int) -> str:
        if column in (COL_REF_START, COL_TGT_START):
            cues, span = ((row.reference, row.reference_span) if column == COL_REF_START
                          else (row.target, row.target_span))
            if not cues:
                return "—"
            return format_time_tick(span[0], True) if span is not None else translate_text("non jouée")
        if column == COL_REF_TEXT:
            return cue_text(row.reference)
        if column == COL_TGT_TEXT:
            return cue_text(row.target)
        if column == COL_SCORE:
            return f"{row.pair.score:.0%}" if row.pair is not None else ""
        delta = row.delta_start_ms if column == COL_DELTA_START else row.delta_end_ms
        if delta is None:
            return translate_text("non appariée") if row.pair is None and column == COL_DELTA_START else ""
        return f"{_SYMBOLS[link_style(delta, self.frame_ms)]} {delta:+.0f} ms"

    def _color(self, row: PairRow, column: int) -> QColor | None:
        if column in (COL_DELTA_START, COL_DELTA_END):
            delta = row.delta_start_ms if column == COL_DELTA_START else row.delta_end_ms
            if delta is None:
                return QColor(_C.TEXT_DIM)
            return QColor({"fine": _C.OK, "dashed": _C.WARN, "thick": _C.ERROR}[link_style(delta, self.frame_ms)])
        if column == COL_TGT_START and row.elsewhere:
            return QColor(_C.INFO)
        return QColor(_C.TEXT_PRI if column in (COL_REF_TEXT, COL_TGT_TEXT) else _C.TEXT_SEC)

    @staticmethod
    def _tooltip(row: PairRow, column: int) -> str | None:
        if column == COL_REF_TEXT and row.reference:
            return cue_text(row.reference, "\n")
        if column == COL_TGT_TEXT and row.target:
            return cue_text(row.target, "\n")
        if column == COL_TGT_START and row.elsewhere:
            return (translate_text("Placée à {ts} en sortie.", ts=format_time_tick(row.output_ms, True))
                    if row.output_ms is not None else translate_text("Non jouée en sortie."))
        return None


class _KeepColors(QStyledItemDelegate):
    """Ligne choisie : couleurs des écarts conservées."""

    def initStyleOption(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> None:
        super().initStyleOption(option, index)
        option.palette.setBrush(QPalette.ColorRole.HighlightedText,
                                option.palette.brush(QPalette.ColorRole.Text))


class _PairsTable(QTableView):
    """Huit lignes visibles quelle que soit la longueur du film, moins (trois au minimum) si l'écran est trop petit."""

    def rows_height(self, rows: int) -> int:
        return (self.verticalHeader().defaultSectionSize() * rows + self.horizontalHeader().sizeHint().height()
                + 2 * self.frameWidth())

    def sizeHint(self) -> QSize:
        return QSize(super().sizeHint().width(), self.rows_height(VISIBLE_ROWS))

    def minimumSizeHint(self) -> QSize:
        return QSize(super().minimumSizeHint().width(), self.rows_height(MIN_VISIBLE_ROWS))


class SubtitlePairsPanel(QWidget):
    """Carte « Correspondances » : filtres, « Réapparier », « Écart suivant », tableau et bilan."""

    #: Ligne choisie dans le tableau (``PairRow`` ou ``None``).
    row_selected = Signal(object)
    #: Double-clic sur un couple joué : ``CuePair``.
    pair_activated = Signal(object)
    #: Clic droit sur une ligne : position globale, ``PairRow``.
    context_requested = Signal(object, object)
    rematch_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(_scale(6))
        header = QHBoxLayout()
        header.setSpacing(_scale(8))
        header.addWidget(_section_label(translate_text("CORRESPONDANCES"), _C.TEXT_DIM))
        self.status = QLabel("")
        self.status.setStyleSheet(f"color: {_C.TEXT_SEC}; font-size: {_font_px(10)}px;")
        header.addWidget(self.status, 1)
        self.filter_combo = QComboBox(self)
        self.filter_combo.setStyleSheet(_combo_style())
        for label, name in ((translate_text("Toutes les répliques"), FILTER_ALL),
                            (translate_text("Écarts > 1 image"), FILTER_GAPS),
                            (translate_text("Non appariées"), FILTER_UNMATCHED)):
            self.filter_combo.addItem(label, name)
        self.filter_combo.currentIndexChanged.connect(self._on_filter_changed)
        header.addWidget(self.filter_combo)
        self.rematch_btn = _secondary_button(translate_text("Réapparier"), padding_h=8)
        self.rematch_btn.setToolTip(translate_text(
            "Chercher de nouveau les couples sous le calage actuel, sans le modifier."))
        self.rematch_btn.clicked.connect(self.rematch_requested)
        header.addWidget(self.rematch_btn)
        self.next_btn = _secondary_button(translate_text("Écart suivant ▶"), padding_h=8)
        self.next_btn.setToolTip(translate_text("Couple suivant dont l'écart dépasse une image."))
        self.next_btn.clicked.connect(self.select_next_gap)
        header.addWidget(self.next_btn)
        layout.addLayout(header)

        self.model = PairsModel(self)
        self.table = _PairsTable(self)
        self.table.setModel(self.model)
        self.table.setItemDelegate(_KeepColors(self.table))
        self.table.setStyleSheet(
            f"QTableView {{ background: {_C.BG_DEEP}; color: {_C.TEXT_PRI}; border: 1px solid {_C.BORDER}; "
            f"border-radius: 4px; gridline-color: {_C.BORDER}; font-size: {_font_px(10)}px; }}"
            f"QTableView::item:selected {{ background: {_C.BG_ACTIVE}; }}"
            f"QHeaderView::section {{ background: {_C.BG_CARD}; color: {_C.TEXT_SEC}; border: none; "
            f"padding: {_scale(2)}px {_scale(4)}px; font-size: {_font_px(10)}px; }}")
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(_scale(20))
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        columns = self.table.horizontalHeader()
        for column, width in ((COL_REF_START, 84), (COL_TGT_START, 84), (COL_DELTA_START, 92), (COL_DELTA_END, 84),
                              (COL_SCORE, 48)):
            columns.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            columns.resizeSection(column, _scale(width))
        for column in (COL_REF_TEXT, COL_TGT_TEXT):
            columns.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        self.table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.table.setMaximumHeight(self.table.rows_height(VISIBLE_ROWS))
        self.table.selectionModel().currentRowChanged.connect(self._on_current_changed)
        self.table.doubleClicked.connect(self._on_double_clicked)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_context)
        layout.addWidget(self.table)

        # Une ligne, sans retour : une hauteur dépendant de la largeur figerait le tableau à sa hauteur idéale.
        self.summary = QLabel("")
        self.summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.summary.setStyleSheet(f"color: {_C.TEXT_SEC}; font-size: {_font_px(10)}px;")
        layout.addWidget(self.summary)
        self._refreshing = False

    # ── Données ────────────────────────────────────────────────────────────────────────────────────────────────
    def set_rows(self, rows: Sequence[PairRow], frame_ms: float) -> None:
        """Lignes recalculées ; sélection et défilement conservés, sans signal."""
        selected = self.current_row()
        self._refreshing = True
        try:
            scroll = self.table.verticalScrollBar().value()
            self.model.frame_ms = frame_ms
            self.model.set_rows(rows)
            self._restore(selected.key if selected is not None else None, scroll)
        finally:
            self._refreshing = False
        self.next_btn.setEnabled(any(row.above_frame(frame_ms) for row in self.model.rows))

    def set_summary(self, summary: PairSummary, segments: int) -> None:
        parts = [translate_text("{count} couple(s)", count=summary.pairs)]
        if summary.median_ms is not None and summary.within_frame is not None:
            parts += [translate_text("écart médian {delta} ms", delta=f"{summary.median_ms:+.0f}"),
                      translate_text("{share} à une image près", share=f"{summary.within_frame:.0%}")]
        parts.append(translate_text("{count} réplique(s) non appariée(s)", count=summary.unmatched))
        parts.append(translate_text("{count} segment(s)", count=segments))
        if summary.elsewhere:
            parts.append(translate_text("{count} placée(s) autrement en sortie", count=summary.elsewhere))
        self.summary.setText(" • ".join(parts))
        self.summary.setToolTip(self.summary.text())

    def _restore(self, key: tuple[CueId | None, ...] | None, scroll: int) -> None:
        position = self.model.index_of(key) if key is not None else -1
        if position >= 0:
            self._set_current(position)
        self.table.verticalScrollBar().setValue(scroll)

    def _set_current(self, position: int) -> None:
        self.table.selectionModel().setCurrentIndex(
            self.model.index(position, 0),
            QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows)

    # ── Sélection ──────────────────────────────────────────────────────────────────────────────────────────────
    def current_row(self) -> PairRow | None:
        index = self.table.selectionModel().currentIndex()
        return self.model.row_at(index.row()) if index.isValid() else None

    def select_pair(self, pair: CuePair | None) -> None:
        """Ligne du couple choisi dans la frise, sans signal (``None`` ou ligne filtrée : aucune)."""
        position = self.model.index_of((*pair.reference_ids, *pair.target_ids)) if pair is not None else -1
        self._refreshing = True
        try:
            if position < 0:
                self.table.selectionModel().clear()
            else:
                self._set_current(position)
                self.table.scrollTo(self.model.index(position, 0), QAbstractItemView.ScrollHint.PositionAtCenter)
        finally:
            self._refreshing = False

    def select_next_gap(self) -> None:
        """Couple suivant dont l'écart dépasse une image, après la ligne choisie (puis depuis le début)."""
        gaps = [row for row in self.model.rows if row.above_frame(self.model.frame_ms)]
        if not gaps:
            return
        current = self.current_row()
        # D'après le rang de la ligne (plusieurs couples peuvent commencer au même instant).
        ranks = {row.key: rank for rank, row in enumerate(self.model.rows)}
        after = ranks.get(current.key, -1) if current is not None else -1
        following = next((row for row in gaps if ranks[row.key] > after), gaps[0])
        if self.model.index_of(following.key) < 0:
            self.filter_combo.setCurrentIndex(self.filter_combo.findData(FILTER_ALL))
        position = self.model.index_of(following.key)
        self._set_current(position)
        self.table.scrollTo(self.model.index(position, 0), QAbstractItemView.ScrollHint.PositionAtCenter)

    def _on_filter_changed(self, _index: int) -> None:
        selected = self.current_row()
        self._refreshing = True
        try:
            self.model.set_filter(str(self.filter_combo.currentData()))
            self._restore(selected.key if selected is not None else None, 0)
        finally:
            self._refreshing = False
        if selected is not None and self.current_row() is None:
            self.row_selected.emit(None)
        elif self.current_row() is not None:
            self.table.scrollTo(self.table.currentIndex(), QAbstractItemView.ScrollHint.PositionAtCenter)

    def _on_current_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        if not self._refreshing:
            self.row_selected.emit(self.model.row_at(current.row()) if current.isValid() else None)

    def _on_double_clicked(self, index: QModelIndex) -> None:
        row = self.model.row_at(index.row())
        if row is not None and row.placed:
            self.pair_activated.emit(row.pair)

    def _on_context(self, pos: QPoint) -> None:
        index = self.table.indexAt(pos)
        row = self.model.row_at(index.row()) if index.isValid() else None
        if row is not None:
            self.context_requested.emit(self.table.viewport().mapToGlobal(pos), row)


# ── Comparaison ─────────────────────────────────────────────────────────────────────────────────────────────────
#: Largeur des images cadrées de la carte « Comparaison » (px, avant mise à l'échelle de l'interface).
IMAGE_WIDTH = 360


class SubtitleTextPanel(QWidget):
    """Carte « Comparaison » : textes du couple choisi côte à côte, différences surlignées ; réplique image : plan
    réduit avec l'image à sa place et à son échelle, texte indisponible sans OCR."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(_scale(12))
        self.labels: dict[str, tuple[QLabel, QLabel]] = {}
        self.pictures: dict[str, QLabel] = {}
        #: Images des répliques PGS / VobSub (``ui.widgets.subtitle_images.SubtitleImages``) ; ``None`` : aucune.
        self.images: Any = None
        for side, color in (("reference", _C.WAVE_REF), ("target", _C.ACCENT)):
            column = QVBoxLayout()
            column.setSpacing(_scale(2))
            title, text, picture = QLabel(""), QLabel(""), QLabel("")
            picture.hide()
            self.pictures[side] = picture
            title.setStyleSheet(f"color: {color}; font-size: {_font_px(10)}px; font-weight: 600;")
            text.setStyleSheet(f"color: {_C.TEXT_PRI}; font-size: {_font_px(12)}px;")
            text.setTextFormat(Qt.TextFormat.RichText)
            text.setWordWrap(True)
            text.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
            text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            column.addWidget(title)
            column.addWidget(picture)
            column.addWidget(text, 1)
            layout.addLayout(column, 1)
            self.labels[side] = (title, text)

    def show_row(self, row: PairRow, *, highlight: bool = True) -> None:
        """Textes et horaires de la ligne ; ``highlight`` faux (langues différentes) : aucune différence surlignée."""
        reference, target = cue_text(row.reference, "\n"), cue_text(row.target, "\n")
        images = any(cue.image is not None for cue in (*row.reference, *row.target))
        if row.reference and row.target and highlight and not images:
            html = diff_html(reference, target)
        else:
            html = (escape(reference).replace("\n", "<br>"), escape(target).replace("\n", "<br>"))
        for side, name, cues, span, shown in (
            ("reference", translate_text("Référence"), row.reference, row.reference_span, html[0]),
            ("target", translate_text("Cible"), row.target, row.target_span, html[1]),
        ):
            title, text = self.labels[side]
            picture = self.pictures[side]
            picture.hide()
            if not cues:
                title.setText(name)
                text.setText(escape(translate_text("Aucune réplique appariée.")))
                continue
            if cues[0].image is not None:
                framed = (self.images.framed(cues[0].image, _scale(IMAGE_WIDTH)) if self.images is not None
                          else None)
                if framed is not None:
                    picture.setPixmap(QPixmap.fromImage(framed))
                    picture.show()
                read = "\n".join(cue.text for cue in cues if cue.text)
                shown = (escape(read).replace("\n", "<br>") + " <i>" + escape(translate_text("(OCR)")) + "</i>"
                         if read else escape(translate_text("Texte indisponible (OCR non installé)")))
            moment = (f"{format_time_tick(span[0], True)} → {format_time_tick(span[1], True)}" if span is not None
                      else translate_text("non jouée"))
            title.setText(f"{name}  {moment}")
            text.setText(shown)
