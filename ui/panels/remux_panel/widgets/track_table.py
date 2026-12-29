"""Tableau des pistes pour RemuxPanel."""

from __future__ import annotations

import copy
from collections.abc import Callable

from PySide6.QtCore import QRect, QSize, QTimer, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetrics, QIcon, QPainter, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QMenu,
    QMessageBox,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from core.i18n import translate_text
from core.lang_tags import Rfc5646LanguageTags
from core.subtitle_codec import plan_subtitle_codec
from core.workflows.common.sync_rewrite import (
    sync_rewrite_forced_offset,
    ui_sync_rewrite_can_toggle,
    ui_sync_rewrite_label_for_track,
    ui_sync_rewrite_preview_for_track,
)
from core.workflows.remux_models import TrackEntry
from core.workflows.sync_calibration import SyncCalibration, format_calibration_summary
from core.workflows.sync_ownership import subtitle_kind
from core.workflows.sync_panel_state import track_sync_active
from ui.panels.remux_panel.models import (
    _TRACK_INFO_CUTS_COLOR,
    _TRACK_INFO_CUTS_LABEL_ROLE,
    _TRACK_INFO_DISABLED_LABEL_ROLE,
    _TRACK_INFO_OFFSET_NEG_COLOR,
    _TRACK_INFO_OFFSET_POS_COLOR,
    _TRACK_INFO_OFFSET_VALUE_ROLE,
    _TRACK_INFO_SYNC_LABEL_ROLE,
)
from ui.panels.remux_panel.theme import (
    _C,
    _scale,
    _convert_icon,
    _pencil_icon,
    _refresh_icon,
    _scissors_icon,
    _waveform_icon,
    _x_icon,
)
from ui.panels.track_edit_dialog import TrackEditDialog


class _TrackInfoDelegate(QStyledItemDelegate):
    _SYNC_LABEL_COLOR = QColor(_C.ACCENT)
    _DISABLED_LABEL_COLOR = QColor(_C.ERROR)

    @staticmethod
    def _offset_color(offset_value: str) -> QColor:
        return (
            _TRACK_INFO_OFFSET_NEG_COLOR
            if str(offset_value or "").strip().startswith("-")
            else _TRACK_INFO_OFFSET_POS_COLOR
        )

    @staticmethod
    def _find_next_marker(text: str, cursor: int, markers: dict[str, str]) -> tuple[int, str, str] | None:
        best: tuple[int, str, str] | None = None
        for kind, marker in markers.items():
            if not marker:
                continue
            position = text.find(marker, cursor)
            if position < 0:
                continue
            if best is None or position < best[0]:
                best = (position, kind, marker)
        return best

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        value = index.data(_TRACK_INFO_OFFSET_VALUE_ROLE)
        offset_value = str(value).strip() if value is not None else ""
        cuts_value = index.data(_TRACK_INFO_CUTS_LABEL_ROLE)
        cuts_label = str(cuts_value).strip() if cuts_value is not None else ""
        sync_value = index.data(_TRACK_INFO_SYNC_LABEL_ROLE)
        sync_label = str(sync_value).strip() if sync_value is not None else ""
        disabled_value = index.data(_TRACK_INFO_DISABLED_LABEL_ROLE)
        disabled_label = str(disabled_value).strip() if disabled_value is not None else ""
        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        markers = {
            "offset": offset_value if offset_value and offset_value in text else "",
            "cuts": cuts_label if cuts_label and cuts_label in text else "",
            "sync": sync_label if sync_label and sync_label in text else "",
            "disabled": disabled_label if disabled_label and disabled_label in text else "",
        }
        if not text or not any(markers.values()):
            super().paint(painter, option, index)
            return

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        widget = opt.widget

        def get_style(obj):
            return obj.style() if isinstance(obj, QWidget) else None

        style = get_style(widget) or get_style(self.parent())

        if style is None:
            super().paint(painter, option, index)
            return

        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, widget)
        text_rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, widget)
        if text_rect.width() <= 0 or text_rect.height() <= 0:
            return

        fg_value = index.data(Qt.ItemDataRole.ForegroundRole)
        if isinstance(fg_value, QBrush):
            normal = fg_value.color()
        elif isinstance(fg_value, QColor):
            normal = fg_value
        else:
            normal = opt.palette.color(QPalette.ColorRole.Text)
        if opt.state & QStyle.StateFlag.State_Selected:
            normal = opt.palette.color(QPalette.ColorRole.HighlightedText)

        painter.save()
        painter.setClipRect(text_rect)
        metrics = QFontMetrics(opt.font)
        baseline = text_rect.y() + (text_rect.height() + metrics.ascent() - metrics.descent()) // 2

        x = text_rect.x()
        cursor = 0
        while cursor < len(text):
            marker = self._find_next_marker(text, cursor, markers)
            if marker is None:
                chunk = text[cursor:]
                painter.setFont(opt.font)
                painter.setPen(normal)
                painter.drawText(x, baseline, chunk)
                x += metrics.horizontalAdvance(chunk)
                break

            position, kind, marker_text = marker
            if position > cursor:
                chunk = text[cursor:position]
                painter.setFont(opt.font)
                painter.setPen(normal)
                painter.drawText(x, baseline, chunk)
                x += metrics.horizontalAdvance(chunk)

            if kind == "offset":
                painter.setFont(opt.font)
                painter.setPen(self._offset_color(marker_text))
            elif kind == "cuts":
                cuts_font = QFont(opt.font)
                cuts_font.setBold(True)
                painter.setFont(cuts_font)
                painter.setPen(_TRACK_INFO_CUTS_COLOR)
            elif kind == "disabled":
                # Police inchangée : les avances de texte restent calculées
                # avec ``metrics`` pour les fragments suivants.
                painter.setFont(opt.font)
                painter.setPen(self._DISABLED_LABEL_COLOR)
            else:
                sync_font = QFont(opt.font)
                sync_font.setUnderline(True)
                painter.setFont(sync_font)
                painter.setPen(self._SYNC_LABEL_COLOR)
            painter.drawText(x, baseline, marker_text)
            x += metrics.horizontalAdvance(marker_text)
            cursor = position + len(marker_text)

        painter.restore()


class _CheckAllHeader(QHeaderView):
    """En-tête horizontal : la colonne des cases porte une case « tout cocher » à trois états."""

    check_all_requested = Signal(bool)  # True : tout cocher, False : tout décocher

    def __init__(self, check_column: int, table: QTableWidget) -> None:
        super().__init__(Qt.Orientation.Horizontal, table)
        self._check_column = check_column
        self._table = table
        # Comportement de l'en-tête par défaut de QTableView.
        self.setSectionsClickable(True)
        self.setHighlightSections(True)

    def check_state(self) -> Qt.CheckState:
        """Cochée si toutes les pistes le sont, partielle si certaines seulement."""
        states = {
            item.checkState()
            for row in range(self._table.rowCount())
            if (item := self._table.item(row, self._check_column)) is not None
        }
        if states == {Qt.CheckState.Checked}:
            return Qt.CheckState.Checked
        if Qt.CheckState.Checked in states:
            return Qt.CheckState.PartiallyChecked
        return Qt.CheckState.Unchecked

    def paintSection(self, painter: QPainter, rect, logical_index: int) -> None:
        super().paintSection(painter, rect, logical_index)
        if logical_index != self._check_column or self._table.rowCount() == 0:
            return
        style = self._table.style()
        option = QStyleOptionViewItem()
        option.initFrom(self._table)
        width = style.pixelMetric(QStyle.PixelMetric.PM_IndicatorWidth, None, self._table)
        height = style.pixelMetric(QStyle.PixelMetric.PM_IndicatorHeight, None, self._table)
        option.rect = QRect(self._indicator_left(rect, width), rect.center().y() - height // 2, width, height)
        option.state = QStyle.StateFlag.State_Enabled | {
            Qt.CheckState.Checked: QStyle.StateFlag.State_On,
            Qt.CheckState.PartiallyChecked: QStyle.StateFlag.State_NoChange,
        }.get(self.check_state(), QStyle.StateFlag.State_Off)
        painter.save()
        # Même primitive que les cases des lignes : rendu identique dans les deux thèmes.
        style.drawPrimitive(QStyle.PrimitiveElement.PE_IndicatorItemViewItemCheck, option, painter, self._table)
        painter.restore()

    def _indicator_left(self, section: QRect, width: int) -> int:
        """Abscisse des cases des lignes de la colonne (marges du style et de la feuille de style)."""
        style = self._table.style()
        for row in range(self._table.rowCount()):
            cell = self._table.visualRect(self._table.model().index(row, self._check_column))
            if not cell.isValid():
                continue
            option = QStyleOptionViewItem()
            option.initFrom(self._table)
            option.rect = cell
            option.features = QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
            check = style.subElementRect(QStyle.SubElement.SE_ItemViewItemCheckIndicator, option, self._table)
            if check.isValid():
                return section.left() + check.left() - cell.left()
        return section.center().x() - width // 2

    def mousePressEvent(self, event) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self._table.rowCount()
            and self.logicalIndexAt(event.position().toPoint()) == self._check_column
        ):
            self.check_all_requested.emit(self.check_state() != Qt.CheckState.Checked)
            event.accept()
            return
        super().mousePressEvent(event)


class _TrackTable(QTableWidget):
    order_changed = Signal()
    check_all_requested = Signal(bool)  # case « tout cocher » de l'en-tête
    extract_requested = Signal(object, str)  # TrackEntry, couche (stream | el | bl | rpu | hdr10plus | ocr)
    cue_editor_requested = Signal(object)  # TrackEntry — ses répliques dans « Sous-titres Studio »
    audio_sync_requested = Signal(object)  # TrackEntry
    audio_deep_sync_requested = Signal(object)  # TrackEntry — analyse continue forcée
    subtitle_sync_requested = Signal(object)  # TrackEntry
    sync_studio_requested = Signal(object)  # TrackEntry
    auto_sync_cancel_requested = Signal(object)  # TrackEntry
    sync_rewrite_toggle_requested = Signal(object)  # TrackEntry
    hdr_inspect_requested = Signal(object)  # TrackEntry (vidéo)
    time_shift_edited = Signal(object)  # TrackEntry — décalage saisi dans le dialogue d'édition

    _TYPE_ORDER: dict[str, int] = {"video": 0, "audio": 1, "subtitle": 2}
    _MAX_VISIBLE_ROWS = 15
    _ROW_H_DEFAULT = 28
    _NEW_TRACK_COLOR = QColor(_C.ERROR)
    _VIDEO_ENCODE_COLOR = QColor(_C.ACCENT)
    _VIDEO_ENCODE_CODEC_COLOR = QColor(_C.ERROR)
    _VIDEO_CODEC_SHORT_LABELS: dict[str, str] = {
        "libx265": "HEVC",
        "hevc_nvenc": "HEVC",
        "hevc_amf": "HEVC",
        "hevc_qsv": "HEVC",
        "hevc_vaapi": "HEVC",
        "nvencc_hevc": "HEVC",
        "libx264": "H264",
        "h264_nvenc": "H264",
        "h264_amf": "H264",
        "h264_qsv": "H264",
        "h264_vaapi": "H264",
        "nvencc_h264": "H264",
        "libsvtav1": "AV1",
        "av1_nvenc": "AV1",
        "av1_amf": "AV1",
        "av1_qsv": "AV1",
        "av1_vaapi": "AV1",
        "nvencc_av1": "AV1",
    }

    COL_SOURCE = 0
    COL_CHECK = 1
    COL_TYPE = 2
    COL_CODEC = 3
    COL_LANG = 4
    COL_TITLE = 5
    COL_INFO = 6
    COL_EDIT = 7

    _HEADERS = ["", "", "Type", "Codec", "Langue", "Titre", "Info", ""]

    _FLAG_RO = (
        Qt.ItemFlag.ItemIsEnabled
        | Qt.ItemFlag.ItemIsSelectable
        | Qt.ItemFlag.ItemIsDragEnabled
    )
    _FLAG_RW = _FLAG_RO | Qt.ItemFlag.ItemIsEditable

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(0, len(self._HEADERS), parent)
        self._filter_selected = False
        self._audio_sync_available = False
        # Pistes recalées face à une piste de leur fichier : annulables même à 0 ms (lien actif).
        self._linked_sync_entry_ids: set[str] = set()
        # Couches extractibles d'une piste vidéo [(couche, libellé)], fournies par le panneau.
        self._extract_layers: Callable[[TrackEntry], list[tuple[str, str]]] = lambda _entry: []
        # Conversion OCR d'une piste image : ``None`` (piste non image), « » (possible) ou raison de l'impossibilité.
        self._ocr_conversion: Callable[[TrackEntry], str | None] = lambda _entry: None
        self._auto_sync_cancelable_entry_ids: set[str] = set()
        self._sync_rewrite_enabled = False
        self._sync_rewrite_advanced_audio_enabled = False
        self._prev_lang: dict[int, str] = {}
        self._last_order_changed_track_types: frozenset[str] | None = None
        self._setup_ui()
        self._adjust_height()
        self.itemChanged.connect(self._on_item_changed)
        self.cellClicked.connect(self._on_cell_clicked)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_menu)

    def _setup_ui(self) -> None:
        header = _CheckAllHeader(self.COL_CHECK, self)
        self.setHorizontalHeader(header)
        header.check_all_requested.connect(self.check_all_requested)
        self.setHorizontalHeaderLabels(self._HEADERS)
        check_header = self.horizontalHeaderItem(self.COL_CHECK)
        if check_header is not None:
            check_header.setToolTip(translate_text("Tout cocher / tout décocher"))
        # État de la case d'en-tête suivi même quand les signaux du tableau sont bloqués.
        model = self.model()
        for model_signal in (model.dataChanged, model.rowsInserted, model.rowsRemoved, model.modelReset):
            model_signal.connect(lambda *_args: header.updateSection(self.COL_CHECK))
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.setDragDropOverwriteMode(False)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)

        self.setShowGrid(False)
        self.setAlternatingRowColors(True)
        self.verticalHeader().setVisible(False)
        self.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.SelectedClicked
        )

        hh = self.horizontalHeader()
        hh.setSectionResizeMode(self.COL_SOURCE, QHeaderView.ResizeMode.Fixed)
        hh.setSectionResizeMode(self.COL_CHECK, QHeaderView.ResizeMode.Fixed)
        hh.setSectionResizeMode(self.COL_TYPE, QHeaderView.ResizeMode.Fixed)
        hh.setSectionResizeMode(self.COL_CODEC, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(self.COL_LANG, QHeaderView.ResizeMode.Fixed)
        hh.setSectionResizeMode(self.COL_INFO, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(self.COL_TITLE, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(self.COL_EDIT, QHeaderView.ResizeMode.Fixed)
        self.setColumnWidth(self.COL_SOURCE, 20)
        self.setColumnWidth(self.COL_CHECK, 32)
        self.setColumnWidth(self.COL_TYPE, 48)
        self.setColumnWidth(self.COL_LANG, 70)
        self.setColumnWidth(self.COL_EDIT, 82)

        self.setItemDelegateForColumn(self.COL_INFO, _TrackInfoDelegate(self))

        mono = QFont("JetBrains Mono", 10)
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self.setFont(mono)

        self.setStyleSheet(f"""
            QTableWidget {{
                background: {_C.BG_CARD};
                alternate-background-color: {_C.BG_DEEP};
                color: {_C.TEXT_PRI};
                border: 1px solid {_C.BORDER};
                border-radius: 6px;
                gridline-color: transparent;
            }}
            QTableWidget::item {{
                padding: 4px 6px;
                border: none;
            }}
            QTableWidget::item:selected {{
                background: {_C.ACCENT_DIM};
                color: {_C.TEXT_PRI};
            }}
            QHeaderView::section {{
                background: {_C.BG_PANEL};
                color: {_C.TEXT_DIM};
                font-size: 9px;
                font-weight: 700;
                letter-spacing: 1px;
                border: none;
                border-bottom: 1px solid {_C.BORDER};
                padding: 4px 6px;
            }}
            QScrollBar:vertical {{
                background: {_C.BG_DEEP};
                width: 6px;
                border: none;
            }}
            QScrollBar::handle:vertical {{
                background: {_C.BORDER_LT};
                border-radius: 3px;
                min-height: 20px;
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
        """)

    def append_tracks(self, source_color: str, tracks: list[TrackEntry]) -> None:
        rows = []
        for track in tracks:
            rows.append(track)
            if track.is_video and track.has_closed_captions:
                if track.remove_closed_captions is None:
                    track.remove_closed_captions = True
                rows.append(TrackEntry(
                    track.mkv_tid, "subtitle", "EIA-608/708",
                    translate_text("Sous-titre embarqué EIA-608/708"), "", "",
                    enabled=not track.remove_closed_captions, file_id=track.file_id,
                    entry_id=track.entry_id + ":cc", embedded_caption_parent_id=track.entry_id,
                ))
        existing_ids = {
            entry.entry_id
            for entry in self.current_tracks(include_embedded=True)
        }
        updates_enabled = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        self.blockSignals(True)
        try:
            for entry in rows:
                if entry.entry_id in existing_ids:
                    continue
                existing_ids.add(entry.entry_id)
                order = {"video": 0, "audio": 1, "subtitle": 2}.get(entry.track_type, 2)
                pos = self._find_insert_position(order)
                self.insertRow(pos)
                self._fill_row(pos, entry, source_color)
        finally:
            self.blockSignals(False)
            self.setUpdatesEnabled(updates_enabled)
        self._rebuild_prev_lang()
        self.refresh_filter()
        self._adjust_height()

    def has_entry_id(self, entry_id: str) -> bool:
        for row in range(self.rowCount()):
            item = self.item(row, self.COL_CHECK)
            if item is None:
                continue
            entry = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(entry, TrackEntry) and entry.entry_id == entry_id:
                return True
        return False

    @staticmethod
    def _row_type_order(data) -> int:
        if isinstance(data, TrackEntry):
            return {"video": 0, "audio": 1, "subtitle": 2}.get(data.track_type, 2)
        return 3

    def _find_insert_position(self, order: int) -> int:
        for row in range(self.rowCount()):
            item = self.item(row, self.COL_CHECK)
            if item is None:
                continue
            data = item.data(Qt.ItemDataRole.UserRole)
            if data is None:
                continue
            if self._row_type_order(data) > order:
                return row
        return self.rowCount()

    def _adjust_height(self) -> None:
        n = self.rowCount()
        row_h = self.rowHeight(0) if n > 0 else self._ROW_H_DEFAULT
        header_h = self.horizontalHeader().height()
        visible = min(n, self._MAX_VISIBLE_ROWS)
        h = visible * row_h + header_h + 4 if n > 0 else 80 + header_h
        self.setFixedHeight(h)

    def remove_tracks_by_file_id(self, file_id: str) -> None:
        self.blockSignals(True)
        row = self.rowCount() - 1
        while row >= 0:
            item = self.item(row, self.COL_CHECK)
            if item is not None:
                data = item.data(Qt.ItemDataRole.UserRole)
                if data is not None and getattr(data, "file_id", None) == file_id:
                    entry_id = str(getattr(data, "entry_id", "") or "")
                    if entry_id:
                        self._auto_sync_cancelable_entry_ids.discard(entry_id)
                    self.removeRow(row)
            row -= 1
        self.blockSignals(False)
        self._rebuild_prev_lang()
        self._adjust_height()

    def remove_track_by_entry_id(self, entry_id: str) -> bool:
        if not entry_id:
            return False
        self.blockSignals(True)
        removed = False
        try:
            for row in range(self.rowCount() - 1, -1, -1):
                item = self.item(row, self.COL_CHECK)
                if item is None:
                    continue
                entry = item.data(Qt.ItemDataRole.UserRole)
                if isinstance(entry, TrackEntry) and (entry.entry_id == entry_id or entry.embedded_caption_parent_id == entry_id):
                    self._auto_sync_cancelable_entry_ids.discard(entry.entry_id)
                    self.removeRow(row)
                    removed = True
        finally:
            self.blockSignals(False)
            self._rebuild_prev_lang()
            self._adjust_height()
        return removed

    def clear_all(self) -> None:
        self.setRowCount(0)
        self._prev_lang.clear()
        self._auto_sync_cancelable_entry_ids.clear()
        self._adjust_height()

    def _rebuild_prev_lang(self) -> None:
        self._prev_lang.clear()
        for row in range(self.rowCount()):
            lang_item = self.item(row, self.COL_LANG)
            if lang_item is not None:
                self._prev_lang[row] = lang_item.text()

    def _fill_row(self, row: int, entry: TrackEntry, source_color: str) -> None:
        self._update_entry_sync_rewrite_label(entry)
        src_item = QTableWidgetItem("█")
        src_item.setFlags(self._FLAG_RO & ~Qt.ItemFlag.ItemIsDragEnabled)
        src_item.setForeground(QColor(source_color))
        src_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        src_item.setFont(QFont("Arial", 11))
        src_item.setData(Qt.ItemDataRole.UserRole, source_color)
        self.setItem(row, self.COL_SOURCE, src_item)

        chk = QTableWidgetItem()
        chk.setData(Qt.ItemDataRole.UserRole, entry)
        chk.setFlags(
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsUserCheckable
            | Qt.ItemFlag.ItemIsDragEnabled
        )
        chk.setCheckState(Qt.CheckState.Checked if entry.enabled else Qt.CheckState.Unchecked)
        chk.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setItem(row, self.COL_CHECK, chk)

        type_item = QTableWidgetItem(entry.type_label)
        type_item.setFlags(self._FLAG_RO)
        type_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        match entry.track_type:
            case "video":
                type_item.setForeground(QColor(_C.TRACK_VIDEO))
            case "audio":
                type_item.setForeground(QColor(_C.TRACK_AUDIO))
            case "subtitle":
                type_item.setForeground(QColor(_C.TRACK_SUBTITLE))
        self.setItem(row, self.COL_TYPE, type_item)

        codec_item = QTableWidgetItem(entry.codec)
        codec_item.setFlags(self._FLAG_RO)
        self._apply_subtitle_conversion_hint(codec_item, entry)
        self.setItem(row, self.COL_CODEC, codec_item)

        lang_item = QTableWidgetItem(entry.language)
        lang_item.setFlags(self._FLAG_RO if entry.embedded_caption_parent_id else self._FLAG_RW)
        self._prev_lang[row] = entry.language
        self.setItem(row, self.COL_LANG, lang_item)

        info_item = QTableWidgetItem(entry.full_info_label)
        info_item.setFlags(self._FLAG_RO)
        info_item.setForeground(QColor(_C.TEXT_SEC))
        info_item.setData(_TRACK_INFO_OFFSET_VALUE_ROLE, entry.time_shift_value_label)
        info_item.setData(
            _TRACK_INFO_SYNC_LABEL_ROLE,
            entry.sync_rewrite_label if self._can_toggle_sync_rewrite(entry) else "",
        )
        info_item.setData(
            _TRACK_INFO_DISABLED_LABEL_ROLE,
            "" if entry.flag_enabled else TrackEntry.DISABLED_LABEL,
        )
        self.setItem(row, self.COL_INFO, info_item)
        self._update_info_tooltip(row, entry)

        title_item = QTableWidgetItem(entry.title)
        title_item.setFlags(self._FLAG_RO if entry.embedded_caption_parent_id else self._FLAG_RW)
        self.setItem(row, self.COL_TITLE, title_item)

        if entry.is_new:
            self._apply_new_track_style(row)
        self._apply_video_encode_style(row, entry)

        self._set_action_cell(row, entry)
        if entry.embedded_caption_parent_id:
            tooltip = translate_text("Cocher pour conserver les sous-titres dans la vidéo ; décocher pour les retirer sans réencodage.")
            chk.setToolTip(tooltip)
            info_item.setToolTip(tooltip)

    @staticmethod
    def _apply_subtitle_conversion_hint(item: QTableWidgetItem, entry: TrackEntry) -> None:
        """Picto + infobulle si le sous-titre sera converti pour Matroska (ex. MOV_TEXT → SRT) ou en SRT par OCR."""
        if entry.track_type != "subtitle" or entry.embedded_caption_parent_id:
            return
        if entry.subtitle_convert:
            item.setIcon(_convert_icon(_C.ACCENT, 13))
            item.setToolTip(translate_text("Converti en SRT par OCR à la sortie (extension mvo-ocr)"))
            return
        try:
            target, _warning = plan_subtitle_codec(entry.orig_codec or entry.codec)
        except ValueError:
            return
        if target == "copy":
            return
        item.setIcon(_convert_icon(_C.ACCENT, 13))
        item.setToolTip(translate_text(
            "Converti automatiquement en {target} (codec {codec} non supporté par Matroska)",
            target=target.upper(),
            codec=entry.orig_codec or entry.codec,
        ))

    @staticmethod
    def _small_action_button_style() -> str:
        return f"""
            QPushButton {{
                background: transparent;
                border: 1px solid {_C.BORDER};
                border-radius: 4px;
                padding: 0;
            }}
            QPushButton:hover {{
                border-color: {_C.ACCENT};
                background: {_C.ACCENT_DIM};
            }}
            QPushButton:pressed {{
                background: {_C.BG_ACTIVE};
            }}
        """

    def _make_action_button(self, *, tooltip: str, icon) -> QPushButton:
        btn = QPushButton()
        btn.setIcon(icon)
        btn.setIconSize(QSize(_scale(13), _scale(13)))
        btn.setFixedSize(_scale(22), _scale(22))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(tooltip)
        btn.setStyleSheet(self._small_action_button_style())
        return btn

    def _set_action_cell(self, row: int, entry: TrackEntry) -> None:
        if entry.embedded_caption_parent_id:
            return
        container = QWidget()
        container.setAutoFillBackground(False)
        container.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        container.setStyleSheet("background: transparent;")
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(_scale(3))
        layout.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        if entry.cuts_count > 0 and entry.sync_calibration:
            lines = format_calibration_summary(entry.sync_calibration)
            summary_text = "\n".join(f"• {line}" for line in lines)
            tip = translate_text(
                "Synchronisation multi-segments ({count} coupures) :\n{summary}",
                count=entry.cuts_count,
                summary=summary_text,
            )
            cuts_btn = self._make_action_button(
                tooltip=tip,
                icon=_scissors_icon(_C.SYNC_CUT, 13),
            )
            cuts_btn.clicked.connect(lambda _=None, e=entry: self._open_sync_studio(e))
            layout.addWidget(cuts_btn)
        elif self._has_cancelable_auto_sync(entry) and entry.track_type in {"audio", "subtitle"}:
            tip = (
                translate_text("Ouvrir le Synchro Studio (forme d'onde, sous-titres, écoute, ajustement)")
                if entry.track_type == "subtitle"
                else translate_text("Ouvrir le Synchro Studio (forme d'onde, écoute, ajustement)")
            )
            studio_btn = self._make_action_button(
                tooltip=tip,
                icon=_waveform_icon(_C.ACCENT, 13),
            )
            studio_btn.clicked.connect(lambda _=None, e=entry: self._open_sync_studio(e))
            layout.addWidget(studio_btn)

        if self._has_cancelable_auto_sync(entry):
            cancel_btn = self._make_action_button(
                tooltip=translate_text("Annuler la synchro"),
                icon=_x_icon(_C.ERROR, 13),
            )
            cancel_btn.clicked.connect(
                lambda _=None, e=entry: self.auto_sync_cancel_requested.emit(e)
            )
            layout.addWidget(cancel_btn)
        elif entry.track_type == "audio" and self._audio_sync_available:
            sync_btn = self._make_action_button(
                tooltip="Synchronisation améliorée de cette piste audio",
                icon=_refresh_icon(_C.TEXT_SEC, 13),
            )
            sync_btn.clicked.connect(lambda _=None, e=entry: self.audio_sync_requested.emit(e))
            layout.addWidget(sync_btn)
        elif entry.track_type == "subtitle" and self._audio_sync_available:
            sync_btn = self._make_action_button(
                tooltip=translate_text("Synchroniser cette piste de sous-titres"),
                icon=_refresh_icon(_C.OK, 13),
            )
            sync_btn.clicked.connect(lambda _=None, e=entry: self.subtitle_sync_requested.emit(e))
            layout.addWidget(sync_btn)
        elif entry.track_type in {"audio", "subtitle"} and not (entry.cuts_count > 0 and entry.sync_calibration):
            # Fichier seul : pas de synchro automatique, recalage dans le Synchro Studio.
            studio_btn = self._make_action_button(
                tooltip=translate_text("Ouvrir le Synchro Studio (forme d'onde, sous-titres, écoute, ajustement)")
                if entry.track_type == "subtitle"
                else translate_text("Ouvrir le Synchro Studio (forme d'onde, écoute, ajustement)"),
                icon=_waveform_icon(_C.ACCENT, 13),
            )
            studio_btn.clicked.connect(lambda _=None, e=entry: self._open_sync_studio(e))
            layout.addWidget(studio_btn)

        edit_btn = self._make_action_button(
            tooltip="Éditer les métadonnées de cette piste",
            icon=_pencil_icon(_C.TEXT_SEC, 13),
        )
        edit_btn.clicked.connect(lambda _=None, e=entry: self._open_edit_dialog(e))
        layout.addWidget(edit_btn)
        self.setCellWidget(row, self.COL_EDIT, container)

    def _open_sync_studio(self, entry: TrackEntry) -> None:
        self.sync_studio_requested.emit(entry)

    def _show_sync_cuts_dialog(self, entry: TrackEntry) -> None:
        if not entry.sync_calibration:
            return
        from PySide6.QtWidgets import (
            QDialog,
            QVBoxLayout,
            QLabel,
            QTableWidget,
            QTableWidgetItem,
            QDialogButtonBox,
            QHeaderView,
        )
        dialog = QDialog(self)
        dialog.setWindowTitle(translate_text("Détail des coupures de synchronisation"))
        dialog.setMinimumWidth(560)
        vbox = QVBoxLayout(dialog)
        vbox.setContentsMargins(16, 16, 16, 16)
        vbox.setSpacing(12)

        title_lbl = QLabel(
            translate_text(
                "Piste #{idx} ({type} {codec}) — {count} coupure(s) détectée(s)",
                idx=entry.mkv_tid,
                type=entry.track_type,
                codec=entry.codec,
                count=entry.cuts_count,
            )
        )
        title_lbl.setStyleSheet(f"font-weight: 700; font-size: 13px; color: {_C.TEXT_PRI};")
        vbox.addWidget(title_lbl)

        segments = entry.sync_calibration.get("segments", [])
        table = QTableWidget(len(segments), 4, dialog)
        table.setHorizontalHeaderLabels([
            translate_text("Segment"),
            translate_text("Position"),
            translate_text("Décalage"),
            translate_text("Saut relatif"),
        ])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.verticalHeader().setVisible(False)
        table.setShowGrid(True)
        table.setAlternatingRowColors(True)

        prev_shift = 0.0
        for i, s in enumerate(segments):
            start_ms = float(s.get("start_ms", 0.0))
            shift_ms = float(s.get("shift_ms", 0.0))
            ts = SyncCalibration.format_timestamp(start_ms)
            pos_label = (
                translate_text("Départ ({ts})", ts=ts)
                if i == 0
                else translate_text("Coupure à {ts}", ts=ts)
            )
            delta_label = "-" if i == 0 else f"{shift_ms - prev_shift:+.1f} ms"

            item_seg = QTableWidgetItem(f"Segment {i + 1}")
            item_pos = QTableWidgetItem(pos_label)
            item_shift = QTableWidgetItem(f"{shift_ms:+.1f} ms")
            item_delta = QTableWidgetItem(delta_label)

            for item in (item_seg, item_pos, item_shift, item_delta):
                item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)

            table.setItem(i, 0, item_seg)
            table.setItem(i, 1, item_pos)
            table.setItem(i, 2, item_shift)
            table.setItem(i, 3, item_delta)
            prev_shift = shift_ms

        vbox.addWidget(table)
        btn_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        btn_box.rejected.connect(dialog.reject)
        vbox.addWidget(btn_box)
        dialog.exec()

    def _has_cancelable_auto_sync(self, entry: TrackEntry) -> bool:
        if entry.track_type not in {"audio", "subtitle"}:
            return False
        if entry.entry_id in self._linked_sync_entry_ids:
            return True
        if entry.entry_id not in self._auto_sync_cancelable_entry_ids:
            return False
        # Coupures sans décalage de départ : la synchro reste annulable.
        return track_sync_active(entry)

    def _sync_rewrite_preview(self, entry: TrackEntry):
        return ui_sync_rewrite_preview_for_track(
            entry,
            enabled=self._sync_rewrite_enabled,
            advanced_audio_enabled=self._sync_rewrite_advanced_audio_enabled,
        )

    def _can_toggle_sync_rewrite(self, entry: TrackEntry) -> bool:
        return ui_sync_rewrite_can_toggle(
            entry,
            enabled=self._sync_rewrite_enabled,
            advanced_audio_enabled=self._sync_rewrite_advanced_audio_enabled,
        )

    def _update_entry_sync_rewrite_label(self, entry: TrackEntry) -> None:
        entry.sync_rewrite_label = ui_sync_rewrite_label_for_track(
            entry,
            enabled=self._sync_rewrite_enabled,
            advanced_audio_enabled=self._sync_rewrite_advanced_audio_enabled,
        )

    def _update_info_tooltip(self, row: int, entry: TrackEntry) -> None:
        info_item = self.item(row, self.COL_INFO)
        if info_item is None:
            return
        tooltips: list[str] = []
        if entry.cuts_count > 0 and entry.sync_calibration:
            lines = format_calibration_summary(entry.sync_calibration)
            if lines:
                summary_text = "\n".join(f"• {line}" for line in lines)
                tooltips.append(
                    translate_text(
                        "Synchronisation multi-segments ({count} coupures) :\n{summary}",
                        count=entry.cuts_count,
                        summary=summary_text,
                    )
                )
        preview = self._sync_rewrite_preview(entry)
        if preview.is_advanced and preview.warning_tooltip and not sync_rewrite_forced_offset(entry):
            # Hors de la colonne d'actions : studio, annulation et édition seulement.
            tooltips.insert(0, "⚠ " + translate_text(preview.warning_tooltip))
        if self._can_toggle_sync_rewrite(entry):
            tooltips.append(
                translate_text("Cliquer pour basculer entre sync réelle et sync offset")
            )
        info_item.setToolTip("\n\n".join(tooltips))

    def _refresh_info_cell(self, row: int, entry: TrackEntry) -> None:
        self._update_entry_sync_rewrite_label(entry)
        info_item = self.item(row, self.COL_INFO)
        if info_item:
            info_item.setText(entry.full_info_label)
            info_item.setData(_TRACK_INFO_OFFSET_VALUE_ROLE, entry.time_shift_value_label)
            info_item.setData(_TRACK_INFO_CUTS_LABEL_ROLE, entry.cuts_label)
            info_item.setData(
                _TRACK_INFO_SYNC_LABEL_ROLE,
                entry.sync_rewrite_label if self._can_toggle_sync_rewrite(entry) else "",
            )
            info_item.setData(
                _TRACK_INFO_DISABLED_LABEL_ROLE,
                "" if entry.flag_enabled else TrackEntry.DISABLED_LABEL,
            )
        self._update_info_tooltip(row, entry)


    def _apply_new_track_style(self, row: int) -> None:
        for col in (self.COL_CODEC, self.COL_LANG, self.COL_TITLE, self.COL_INFO):
            item = self.item(row, col)
            if item is None:
                continue
            item.setForeground(self._NEW_TRACK_COLOR)
            font = item.font()
            font.setBold(True)
            item.setFont(font)

    def _apply_video_encode_style(self, row: int, entry: TrackEntry) -> None:
        codec_item = self.item(row, self.COL_CODEC)
        if entry.track_type != "video":
            if codec_item is not None:
                codec_item.setText(entry.codec)
            return

        override_codec = str(entry.encode_plan_codec or "").strip().lower()
        has_encode_override = bool(override_codec and override_codec != "copy")
        display_codec = entry.orig_codec or entry.codec
        if has_encode_override:
            display_codec = self._VIDEO_CODEC_SHORT_LABELS.get(
                override_codec,
                override_codec.upper(),
            )
        if codec_item is not None:
            codec_item.setText(display_codec)

        highlight = has_encode_override
        color = self._VIDEO_ENCODE_COLOR if highlight else None
        columns = (self.COL_TYPE, self.COL_CODEC, self.COL_LANG, self.COL_TITLE, self.COL_INFO)
        for col in columns:
            item = self.item(row, col)
            if item is None:
                continue
            font = item.font()
            font.setBold(highlight)
            item.setFont(font)
            if color is None:
                if col == self.COL_TYPE:
                    item.setForeground(QColor(_C.TRACK_VIDEO))
                elif col == self.COL_INFO:
                    item.setForeground(QColor(_C.TEXT_SEC))
                else:
                    item.setForeground(QColor(_C.TEXT_PRI))
            else:
                # Ligne encodée mise en avant en bleu, mais codec explicite en rouge.
                if col == self.COL_CODEC:
                    item.setForeground(self._VIDEO_ENCODE_CODEC_COLOR)
                else:
                    item.setForeground(color)

    def current_tracks(self, *, include_embedded: bool = False) -> list[TrackEntry]:
        """Pistes du tableau, dans l'ordre ; valeurs saisies (case, langue, titre) reportées sur elles."""
        return self._read_tracks(lambda entry: entry, include_embedded=include_embedded)

    def snapshot_tracks(self) -> list[TrackEntry]:
        """Copies des pistes portant les valeurs saisies du tableau : aucune piste du tableau n'est modifiée."""
        return self._read_tracks(copy.copy)

    def _read_tracks(self, target: Callable[[TrackEntry], TrackEntry], *,
                     include_embedded: bool = False) -> list[TrackEntry]:
        """Valeurs saisies du tableau reportées sur ``target(piste)`` (la piste elle-même, ou sa copie)."""
        tracks: list[TrackEntry] = []
        for row in range(self.rowCount()):
            item0 = self.item(row, self.COL_CHECK)
            if item0 is None:
                continue
            entry = item0.data(Qt.ItemDataRole.UserRole)
            if not isinstance(entry, TrackEntry):
                continue

            entry = target(entry)
            entry.enabled = item0.checkState() == Qt.CheckState.Checked
            lang_item = self.item(row, self.COL_LANG)
            if lang_item:
                entry.language = lang_item.text().strip()
            title_item = self.item(row, self.COL_TITLE)
            if title_item:
                entry.title = title_item.text().strip()
            tracks.append(entry)
        by_id = {track.entry_id: track for track in tracks}
        for track in tracks:
            if track.embedded_caption_parent_id and track.embedded_caption_parent_id in by_id:
                by_id[track.embedded_caption_parent_id].remove_closed_captions = not track.enabled
        return tracks if include_embedded else [track for track in tracks if not track.embedded_caption_parent_id]

    def _open_edit_dialog(self, entry: TrackEntry) -> None:
        if entry.embedded_caption_parent_id:
            return
        previous_shift = int(entry.time_shift_ms or 0)
        dlg = TrackEditDialog(entry, parent=self)
        if dlg.exec() == TrackEditDialog.DialogCode.Accepted:
            row = self._find_row_for_entry(entry)
            if row is not None:
                self.blockSignals(True)
                lang_item = self.item(row, self.COL_LANG)
                if lang_item:
                    lang_item.setText(entry.language)
                title_item = self.item(row, self.COL_TITLE)
                if title_item:
                    title_item.setText(entry.title)
                self._refresh_info_cell(row, entry)
                self._set_action_cell(row, entry)
                self.blockSignals(False)
                if lang_item is not None:
                    self.itemChanged.emit(lang_item)
            if int(entry.time_shift_ms or 0) != previous_shift:
                self.time_shift_edited.emit(entry)

    def update_audio_meta(
        self,
        file_id: str,
        mkv_tid: int,
        lang: str,
        title: str,
        *,
        entry_id: str | None = None,
    ) -> None:
        self.blockSignals(True)
        try:
            for row in range(self.rowCount()):
                item0 = self.item(row, self.COL_CHECK)
                if item0 is None:
                    continue
                entry = item0.data(Qt.ItemDataRole.UserRole)
                if not isinstance(entry, TrackEntry):
                    continue
                if entry_id:
                    if entry.entry_id != entry_id:
                        continue
                elif entry.file_id != file_id or entry.mkv_tid != mkv_tid:
                    continue
                if entry.file_id == file_id and entry.mkv_tid == mkv_tid:
                    lang_item = self.item(row, self.COL_LANG)
                    if lang_item:
                        lang_item.setText(lang)
                        self._prev_lang[row] = lang
                    title_item = self.item(row, self.COL_TITLE)
                    if title_item:
                        title_item.setText(title)
                    entry.language = lang
                    entry.title = title
                    self._refresh_info_cell(row, entry)
                    self._set_action_cell(row, entry)
                    break
        finally:
            self.blockSignals(False)

    def update_audio_encoding(
        self,
        entry_id: str,
        codec: str,
        display_info: str,
    ) -> bool:
        if not entry_id:
            return False
        self.blockSignals(True)
        try:
            for row in range(self.rowCount()):
                item0 = self.item(row, self.COL_CHECK)
                if item0 is None:
                    continue
                entry = item0.data(Qt.ItemDataRole.UserRole)
                if not isinstance(entry, TrackEntry) or entry.entry_id != entry_id:
                    continue

                entry.codec = codec
                entry.display_info = display_info
                codec_item = self.item(row, self.COL_CODEC)
                if codec_item:
                    codec_item.setText(codec)
                self._refresh_info_cell(row, entry)
                self._set_action_cell(row, entry)
                if entry.is_new:
                    self._apply_new_track_style(row)
                return True
        finally:
            self.blockSignals(False)
        return False

    def update_time_shift(self, entry_id: str, offset_ms: int) -> bool:
        if not entry_id:
            return False
        self.blockSignals(True)
        try:
            for row in range(self.rowCount()):
                item0 = self.item(row, self.COL_CHECK)
                if item0 is None:
                    continue
                entry = item0.data(Qt.ItemDataRole.UserRole)
                if not isinstance(entry, TrackEntry) or entry.entry_id != entry_id:
                    continue

                entry.time_shift_ms = int(offset_ms)
                self._refresh_info_cell(row, entry)
                if entry.track_type in {"audio", "subtitle"}:
                    self._set_action_cell(row, entry)
                return True
        finally:
            self.blockSignals(False)
        return False

    def set_sync_rewrite_enabled(self, enabled: bool, *, advanced_audio_enabled: bool | None = None) -> None:
        self._sync_rewrite_enabled = bool(enabled)
        if advanced_audio_enabled is not None:
            self._sync_rewrite_advanced_audio_enabled = bool(advanced_audio_enabled)
        self.blockSignals(True)
        try:
            for row in range(self.rowCount()):
                item0 = self.item(row, self.COL_CHECK)
                if item0 is None:
                    continue
                entry = item0.data(Qt.ItemDataRole.UserRole)
                if not isinstance(entry, TrackEntry):
                    continue
                self._refresh_info_cell(row, entry)
                self._set_action_cell(row, entry)
        finally:
            self.blockSignals(False)

    def set_sync_rewrite_advanced_audio_enabled(self, enabled: bool) -> None:
        self.set_sync_rewrite_enabled(
            self._sync_rewrite_enabled,
            advanced_audio_enabled=enabled,
        )

    def refresh_entry_info(self, entry_id: str) -> bool:
        if not entry_id:
            return False
        self.blockSignals(True)
        try:
            for row in range(self.rowCount()):
                item0 = self.item(row, self.COL_CHECK)
                if item0 is None:
                    continue
                entry = item0.data(Qt.ItemDataRole.UserRole)
                if not isinstance(entry, TrackEntry) or entry.entry_id != entry_id:
                    continue
                self._refresh_info_cell(row, entry)
                self._set_action_cell(row, entry)
                codec_item = self.item(row, self.COL_CODEC)
                if codec_item is not None:  # picto de conversion (OCR choisie ou retirée)
                    codec_item.setIcon(QIcon())
                    codec_item.setToolTip("")
                    self._apply_subtitle_conversion_hint(codec_item, entry)
                return True
        finally:
            self.blockSignals(False)
        return False

    def refresh_all_entries_info(self) -> None:
        self.blockSignals(True)
        try:
            for row in range(self.rowCount()):
                item0 = self.item(row, self.COL_CHECK)
                if item0 is None:
                    continue
                entry = item0.data(Qt.ItemDataRole.UserRole)
                if not isinstance(entry, TrackEntry):
                    continue
                self._refresh_info_cell(row, entry)
                self._set_action_cell(row, entry)
        finally:
            self.blockSignals(False)


    def set_ocr_conversion_provider(self, provider: Callable[[TrackEntry], str | None]) -> None:
        """Disponibilité de « Extraire en SRT (OCR)… » pour une piste."""
        self._ocr_conversion = provider

    def set_extract_layers_provider(self, provider: Callable[[TrackEntry], list[tuple[str, str]]]) -> None:
        """Couches proposées dans « Extraire » d'une piste vidéo (RPU, HDR10+, EL / BL d'un profil 7)."""
        self._extract_layers = provider

    def set_audio_sync_available(self, available: bool) -> None:
        available = bool(available)
        if self._audio_sync_available == available:
            return
        self._audio_sync_available = available
        for row in range(self.rowCount()):
            item0 = self.item(row, self.COL_CHECK)
            if item0 is None:
                continue
            entry = item0.data(Qt.ItemDataRole.UserRole)
            if isinstance(entry, TrackEntry):
                self._set_action_cell(row, entry)

    def set_auto_sync_cancelable_entries(
        self,
        entry_ids: set[str] | list[str] | tuple[str, ...],
        linked_entry_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    ) -> None:
        """`linked_entry_ids` : pistes recalées dans leur fichier, annulables même sans décalage."""
        normalized = {str(entry_id) for entry_id in entry_ids if str(entry_id or "").strip()}
        linked = (self._linked_sync_entry_ids if linked_entry_ids is None
                  else {str(entry_id) for entry_id in linked_entry_ids if str(entry_id or "").strip()})
        if self._auto_sync_cancelable_entry_ids == normalized and self._linked_sync_entry_ids == linked:
            return
        self._auto_sync_cancelable_entry_ids = normalized
        self._linked_sync_entry_ids = linked
        for row in range(self.rowCount()):
            item0 = self.item(row, self.COL_CHECK)
            if item0 is None:
                continue
            entry = item0.data(Qt.ItemDataRole.UserRole)
            if isinstance(entry, TrackEntry):
                self._set_action_cell(row, entry)

    def update_video_encoding_plans(
        self,
        plans: dict[str, str],
        *,
        clear_missing: bool = False,
    ) -> bool:
        changed = False
        self.blockSignals(True)
        try:
            for row in range(self.rowCount()):
                item0 = self.item(row, self.COL_CHECK)
                if item0 is None:
                    continue
                entry = item0.data(Qt.ItemDataRole.UserRole)
                if not isinstance(entry, TrackEntry) or entry.track_type != "video":
                    continue
                target_codec = str(plans.get(entry.entry_id, "") or "").strip().lower()
                if not target_codec and not clear_missing:
                    continue
                modified = bool(target_codec and target_codec != "copy")
                if entry.encode_plan_codec == target_codec and entry.encode_plan_modified == modified:
                    continue
                entry.encode_plan_codec = target_codec
                entry.encode_plan_summary = ""
                entry.encode_plan_hdr_badges = ()
                entry.encode_plan_modified = modified
                self._apply_video_encode_style(row, entry)
                changed = True
        finally:
            self.blockSignals(False)
        return changed

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if item.column() != self.COL_LANG:
            return
        if not Rfc5646LanguageTags.validate_item(item, self._prev_lang):
            prev = self._prev_lang.get(item.row(), "")
            self.blockSignals(True)
            item.setText(prev)
            self.blockSignals(False)
            QTimer.singleShot(
                0,
                lambda: QMessageBox.warning(
                    self,
                    translate_text("Erreur"),
                    translate_text("Erreur : code langue non reconnu"),
                ),
            )

    def _on_cell_clicked(self, row: int, column: int) -> None:
        if column != self.COL_INFO:
            return
        item0 = self.item(row, self.COL_CHECK)
        if item0 is None:
            return
        entry = item0.data(Qt.ItemDataRole.UserRole)
        if isinstance(entry, TrackEntry) and self._can_toggle_sync_rewrite(entry):
            self.sync_rewrite_toggle_requested.emit(entry)

    def _on_context_menu(self, pos) -> None:
        index = self.indexAt(pos)
        if not index.isValid():
            return
        chk = self.item(index.row(), self.COL_CHECK)
        if chk is None:
            return
        entry = chk.data(Qt.ItemDataRole.UserRole)
        if not isinstance(entry, TrackEntry) or entry.embedded_caption_parent_id:
            return

        if entry.track_type == "video":
            menu = QMenu(self)
            action_hdr = menu.addAction(translate_text("Inspecter le HDR…"))
            action_base = None
            if entry.bluray_dolby_vision is not None:
                action_base = menu.addAction(translate_text("Remux HDR10, base seule"))
                action_base.setCheckable(True)
                action_base.setChecked(bool(entry.bluray_base_only))
            extract_menu = menu.addMenu(translate_text("Extraire"))
            layer_actions = {extract_menu.addAction(translate_text("Flux vidéo…")): "stream"}
            for layer, label in self._extract_layers(entry):
                layer_actions[extract_menu.addAction(label)] = layer
            chosen = menu.exec(self.viewport().mapToGlobal(pos))
            if chosen is action_hdr:
                self.hdr_inspect_requested.emit(entry)
            elif action_base is not None and chosen is action_base:
                entry.bluray_base_only = action_base.isChecked()
                self.refresh_entry_info(entry.entry_id)
                self.order_changed.emit()
            elif chosen in layer_actions:
                self.extract_requested.emit(entry, layer_actions[chosen])
        elif entry.track_type == "subtitle":
            menu = QMenu(self)
            action_extract = menu.addAction(translate_text("Extraire…"))
            action_ocr = None
            action_convert = None
            action_edit = None
            if subtitle_kind(entry.orig_codec or entry.codec) is not None:
                action_edit = menu.addAction(translate_text("Éditer les répliques…"))
            ocr_reason = self._ocr_conversion(entry)
            if ocr_reason is not None:
                action_ocr = menu.addAction(translate_text("Extraire en SRT (OCR)…"))
                action_ocr.setEnabled(not ocr_reason)
                action_convert = menu.addAction(translate_text("Convertir en SRT par OCR à la sortie"))
                action_convert.setCheckable(True)
                action_convert.setChecked(bool(entry.subtitle_convert))
                action_convert.setEnabled(not ocr_reason or bool(entry.subtitle_convert))  # décochable toujours
                if ocr_reason:
                    menu.setToolTipsVisible(True)
                    action_ocr.setToolTip(ocr_reason)
                    action_convert.setToolTip(ocr_reason)
            action_studio = None
            action_sync = None
            action_cancel = None

            if self._has_cancelable_auto_sync(entry) or entry.sync_calibration:
                action_studio = menu.addAction(translate_text("Synchro Studio…"))
                action_cancel = menu.addAction(translate_text("Annuler la synchro"))
            else:
                if self._audio_sync_available:
                    action_sync = menu.addAction(translate_text("Synchroniser cette piste de sous-titres…"))
                # Studio toujours proposé : recalage face à une autre piste, du même fichier compris.
                action_studio = menu.addAction(translate_text("Synchro Studio…"))

            chosen = menu.exec(self.viewport().mapToGlobal(pos))
            if chosen is action_extract:
                self.extract_requested.emit(entry, "stream")
            elif action_ocr is not None and chosen is action_ocr:
                self.extract_requested.emit(entry, "ocr")
            elif action_convert is not None and chosen is action_convert:
                entry.subtitle_convert = "srt" if action_convert.isChecked() else ""
                self.refresh_entry_info(entry.entry_id)
                self.order_changed.emit()
            elif action_edit is not None and chosen is action_edit:
                self.cue_editor_requested.emit(entry)
            elif action_studio is not None and chosen is action_studio:
                self._open_sync_studio(entry)
            elif action_cancel is not None and chosen is action_cancel:
                self.auto_sync_cancel_requested.emit(entry)
            elif action_sync is not None and chosen is action_sync:
                self.subtitle_sync_requested.emit(entry)
        elif entry.track_type == "audio":
            menu = QMenu(self)
            action_extract = menu.addAction(translate_text("Extraire…"))
            action_studio = None
            action_sync = None
            action_deep = None
            action_cancel = None

            if self._has_cancelable_auto_sync(entry) or entry.sync_calibration:
                action_studio = menu.addAction(translate_text("Synchro Studio…"))
                action_cancel = menu.addAction(translate_text("Annuler la synchro"))
            else:
                if self._audio_sync_available:
                    action_sync = menu.addAction(translate_text("Synchronisation automatique…"))
                    action_deep = menu.addAction(translate_text("Synchronisation approfondie…"))
                # Studio toujours proposé : recalage face à une autre piste, du même fichier compris.
                action_studio = menu.addAction(translate_text("Synchro Studio…"))

            if not menu.isEmpty():
                chosen = menu.exec(self.viewport().mapToGlobal(pos))
                if chosen is action_extract:
                    self.extract_requested.emit(entry, "stream")
                elif action_studio is not None and chosen is action_studio:
                    self._open_sync_studio(entry)
                elif action_cancel is not None and chosen is action_cancel:
                    self.auto_sync_cancel_requested.emit(entry)
                elif action_sync is not None and chosen is action_sync:
                    self.audio_sync_requested.emit(entry)
                elif action_deep is not None and chosen is action_deep:
                    self.audio_deep_sync_requested.emit(entry)

    def _find_row_for_entry(self, entry: TrackEntry) -> int | None:
        for row in range(self.rowCount()):
            item = self.item(row, self.COL_CHECK)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) is entry:
                return row
        return None

    def set_all_enabled(self, enabled: bool) -> None:
        self.blockSignals(True)
        state = Qt.CheckState.Checked if enabled else Qt.CheckState.Unchecked
        for row in range(self.rowCount()):
            item = self.item(row, self.COL_CHECK)
            if item:
                item.setCheckState(state)
        self.blockSignals(False)

    def set_filter_selected(self, enabled: bool) -> None:
        self._filter_selected = enabled
        self.refresh_filter()

    def refresh_filter(self) -> None:
        for row in range(self.rowCount()):
            item = self.item(row, self.COL_CHECK)
            if item is None:
                self.setRowHidden(row, False)
                continue
            hidden = self._filter_selected and item.checkState() != Qt.CheckState.Checked
            self.setRowHidden(row, hidden)

    def consume_order_changed_track_types(self) -> frozenset[str] | None:
        """Retourne les projections Encode modifiées par le dernier drop.

        ``None`` représente une émission externe de ``order_changed`` dont
        l'origine n'est pas un glisser-déposer du tableau.
        """
        changed_types = self._last_order_changed_track_types
        self._last_order_changed_track_types = None
        return changed_types

    def dropEvent(self, event) -> None:
        if event.source() is not self:
            event.ignore()
            return

        src_rows = sorted(set(idx.row() for idx in self.selectedIndexes()))
        if not src_rows:
            event.ignore()
            return

        # La sélection est volontairement limitée à une ligne (voir
        # _setup_ui). Réutiliser ses items au lieu de reconstruire toutes les
        # lignes préserve les widgets d'action des autres pistes et évite un
        # coût proportionnel au nombre total de pistes à chaque drop.
        source_row = src_rows[0]
        all_entries = self.current_tracks(include_embedded=True)
        drop_row = self._drop_target_row(event)
        adjusted = drop_row - (1 if source_row < drop_row else 0)
        adjusted = max(0, min(adjusted, self.rowCount() - 1))
        if adjusted == source_row:
            event.setDropAction(Qt.DropAction.IgnoreAction)
            event.accept()
            return

        source_entry = all_entries[source_row]
        previous_type_order = [
            entry.entry_id
            for entry in all_entries
            if entry.track_type == source_entry.track_type
        ]

        updates_enabled = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        self.blockSignals(True)
        try:
            row_items = [self.takeItem(source_row, column) for column in range(self.columnCount())]
            self.removeCellWidget(source_row, self.COL_EDIT)
            self.removeRow(source_row)
            self.insertRow(adjusted)
            for column, item in enumerate(row_items):
                if item is not None:
                    self.setItem(adjusted, column, item)
            # Le widget de la cellule d'action est recréé uniquement pour la
            # ligne déplacée. Les widgets des autres lignes restent intacts.
            self._set_action_cell(adjusted, source_entry)
        finally:
            self.blockSignals(False)
            self.setUpdatesEnabled(updates_enabled)

        self._rebuild_prev_lang()
        self.refresh_filter()
        self.selectRow(adjusted)
        event.setDropAction(Qt.DropAction.IgnoreAction)
        event.accept()
        current_type_order = [
            entry.entry_id
            for entry in self.current_tracks(include_embedded=True)
            if entry.track_type == source_entry.track_type
        ]
        self._last_order_changed_track_types = frozenset(
            {source_entry.track_type}
            if current_type_order != previous_type_order
            else set()
        )
        self.order_changed.emit()

    def _drop_target_row(self, event) -> int:
        index = self.indexAt(event.position().toPoint())
        if not index.isValid():
            return self.rowCount()
        row = index.row()
        rect = self.visualRect(index)
        if event.position().toPoint().y() > rect.top() + rect.height() // 2:
            return row + 1
        return row


__all__ = ["_TrackInfoDelegate", "_TrackTable"]
