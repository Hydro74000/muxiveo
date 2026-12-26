"""Low-code decision profile editor for RemuxPanel."""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QStyle,
    QStyleOptionFrame,
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from core.i18n import translate_text
from core.profiles.decision import (
    DecisionProfileManager,
    FLAG_NAMES,
    VIDEO_FLAG_DOLBY_VISION,
    VIDEO_FLAG_HDR,
    VIDEO_FLAG_HDR10PLUS,
    VIDEO_FLAG_HDR10PLUS_ADVANCED,
    build_video_flags_hex,
    apply_decision_profile,
    remux_config_to_decision_profile,
    validate_decision_profile,
)
from core.profiles.expressions import (
    CriteriaExpressionError as _CriteriaExpressionError,
    CriteriaExpressionParser as _CriteriaExpressionParser,
    criteria_ast_condition,
)
from core.profiles.keywords import KEYWORD_CATEGORIES, is_none_keyword, keyword_to_match_field, resolution_bucket
from core.workflows.remux_models import RemuxConfig, TrackEntry
from ui.design_system import font_px as _font_px, scale as _scale
from ui.panels.remux_panel.theme import _C
from ui.widgets.output_template_edit import OutputTemplateLineEdit, OutputTemplatePreview
from ui.widgets.token_line_edit import TokenChoice, TokenLineEdit, add_token_submenu, populate_token_menu

# Jetons de nommage, identiques dans toutes les langues.
_OUTPUT_TEMPLATE_EXAMPLE = "{title:release}.{year}.{video-resolution:best}-{group}"

# Champ de l'éditeur reconstruisant chaque type d'action gérée.
_ACTION_FIELDS = {
    "set_enabled": "enabled",
    "set_language": "language",
    "set_title": "title",
    "set_flags": "flags",
    "add_track_tags": "tags",
    "remove_track_tags": "tags",
    "set_order_priority": "order",
}
# Critères vidéo modifiés en place (valeur seule) : jamais reconstruits.
_VIDEO_IN_PLACE_GROUPS = frozenset({"width", "height", "resolution", "video_flags"})
# Critère « Langue » : langue courante ou langue lue dans le fichier (règles capturées).
_LANGUAGE_FIELDS = frozenset({"language", "file_language"})
_KEYWORD_MATCH_FIELDS = frozenset({
    "codec_atmos", "codec_dtsx", "video_hdr", "video_hdr10", "video_hdr10plus", "video_hdr10plus_advanced",
    "video_dolby_vision", "video_hlg", "video_sdr",
})


def _uses_field(node: Any, field: str) -> bool:
    """Le critère (ou un de ses sous-critères) porte sur ``field``."""
    if isinstance(node, dict):
        return node.get("field") == field or any(_uses_field(value, field) for value in node.values())
    if isinstance(node, list):
        return any(_uses_field(value, field) for value in node)
    return False

KEYWORD_CATEGORIES_FLAT = {
    keyword
    for _category, keywords in KEYWORD_CATEGORIES
    for keyword in keywords
}


def _decision_keyword_choices():
    return (TokenChoice((category,), "{" + keyword + "}", "{" + keyword + "}")
            for category, keywords in KEYWORD_CATEGORIES for keyword in keywords)


class KeywordLineEdit(TokenLineEdit):
    """Line edit that displays ``{keyword}`` tokens as badges when not editing."""

    _TOKEN_RE = re.compile(r"\{([^{}]+)\}")

    def __init__(self, *, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.textChanged.connect(lambda _text: self.update())

    def _populate_context_menu(self, menu: QMenu) -> None:
        keyword_menu = add_token_submenu(menu, "Insérer keyword")
        self._populate_keyword_menu(keyword_menu)
        operands_menu = add_token_submenu(menu, "Operands")
        self._populate_operands_menu(operands_menu)

    def _populate_keyword_menu(self, menu: QMenu) -> None:
        populate_token_menu(menu, _decision_keyword_choices(), self.insert)

    def _populate_operands_menu(self, menu: QMenu) -> None:
        and_action = menu.addAction("AND")
        and_action.triggered.connect(lambda _checked=False: self.insert(" & "))
        or_action = menu.addAction("OR")
        or_action.triggered.connect(lambda _checked=False: self.insert(" | "))
        group_action = menu.addAction("GROUP ()")
        group_action.triggered.connect(lambda _checked=False: self._group_selection())
        not_action = menu.addAction("NOT()")
        not_action.triggered.connect(lambda _checked=False: self._wrap_selection("NOT(", ")"))

    def _group_selection(self) -> None:
        self._wrap_selection("(", ")")

    def _wrap_selection(self, prefix: str, suffix: str) -> None:
        start = self.selectionStart()
        if start >= 0 and self.hasSelectedText():
            text = self.text()
            selected = self.selectedText()
            self.setText(text[:start] + prefix + selected + suffix + text[start + len(selected):])
            self.setCursorPosition(start + len(prefix) + len(selected) + len(suffix))
            return
        cursor = self.cursorPosition()
        self.insert(prefix + suffix)
        self.setCursorPosition(cursor + len(prefix))

    def keyPressEvent(self, event) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            key = event.key()
            if key == Qt.Key.Key_Plus:
                self.insert(" & ")
                event.accept()
                return
            if key in {Qt.Key.Key_Colon, Qt.Key.Key_Slash}:
                self.insert(" | ")
                event.accept()
                return
        super().keyPressEvent(event)

    def paintEvent(self, event) -> None:
        text = self.text()
        if self.hasFocus() or "{" not in text or "}" not in text:
            super().paintEvent(event)
            return
        segments = self._segments(text)
        if not any(is_keyword for is_keyword, _value in segments):
            super().paintEvent(event)
            return

        option = QStyleOptionFrame()
        self.initStyleOption(option)
        painter = QPainter(self)
        self.style().drawPrimitive(QStyle.PrimitiveElement.PE_PanelLineEdit, option, painter, self)

        rect = self.contentsRect().adjusted(_scale(7), _scale(3), -_scale(7), -_scale(3))
        x = rect.left()
        center_y = rect.center().y()
        gap = _scale(5)
        metrics = painter.fontMetrics()
        painter.setClipRect(rect)
        for is_keyword, value in segments:
            if not value:
                continue
            if is_keyword:
                label = value
                padding_x = _scale(7)
                badge_w = metrics.horizontalAdvance(label) + padding_x * 2
                badge_h = max(_scale(18), metrics.height() + _scale(4))
                badge_rect = rect.__class__(x, center_y - badge_h // 2, badge_w, badge_h)
                painter.setPen(QPen(QColor(_C.ACCENT), 1))
                painter.setBrush(QColor(_C.ACCENT_DIM))
                painter.drawRoundedRect(badge_rect, _scale(6), _scale(6))
                painter.setPen(QColor(_C.TEXT_PRI))
                painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, label)
                x += badge_w + gap
            else:
                label = value
                text_w = metrics.horizontalAdvance(label)
                painter.setPen(QColor(_C.TEXT_SEC))
                painter.drawText(x, center_y + metrics.ascent() // 2 - metrics.descent(), label)
                x += text_w + gap
            if x > rect.right():
                break
        painter.end()

    @classmethod
    def _segments(cls, text: str) -> list[tuple[bool, str]]:
        segments: list[tuple[bool, str]] = []
        cursor = 0
        for match in cls._TOKEN_RE.finditer(text):
            if match.start() > cursor:
                plain = text[cursor:match.start()].strip()
                if plain:
                    segments.append((False, plain))
            segments.append((True, match.group(1).strip()))
            cursor = match.end()
        if cursor < len(text):
            plain = text[cursor:].strip()
            if plain:
                segments.append((False, plain))
        return segments


def blank_decision_profile() -> dict[str, Any]:
    return {
        "version": 1,
        "kind": "decision-profile",
        "name": "Nouveau profil",
        "description": "",
        "tags": [],
        "groups": [
            {"id": "video", "label": "Video", "enabled": True, "priority": 300},
            {"id": "audio", "label": "Audio", "enabled": True, "priority": 200},
            {"id": "subtitle", "label": "Sous-titres", "enabled": True, "priority": 100},
            {"id": "order", "label": "Ordre", "enabled": True, "priority": 10},
        ],
        "variables": {"aliases": {}},
        "rules": [],
    }


class _AliasDialog(QDialog):
    def __init__(self, aliases: dict[str, dict[str, str]], *, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(translate_text("Aliases"))
        self.setModal(True)
        self.resize(_scale(520), _scale(340))
        root = QVBoxLayout(self)
        root.setContentsMargins(_scale(14), _scale(14), _scale(14), _scale(10))
        root.setSpacing(_scale(8))
        root.addWidget(QLabel(translate_text("Une ligne par alias :")))
        self._edit = QPlainTextEdit()
        self._edit.setPlaceholderText(translate_text("EAC3=DDP\nlang_name:French=Français\naudio_object:Atmos=Dolby Atmos"))
        self._edit.setPlainText(DecisionProfileEditorDialog._format_aliases(aliases))
        root.addWidget(self._edit, stretch=1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def aliases(self) -> dict[str, dict[str, str]]:
        return DecisionProfileEditorDialog._parse_aliases(self._edit.toPlainText())


class DecisionProfileEditorDialog(QDialog):
    def __init__(
        self,
        *,
        manager: DecisionProfileManager,
        current_config: RemuxConfig | None = None,
        current_tracks: list[TrackEntry] | None = None,
        source_index_by_file_id: dict[str, int] | None = None,
        profile: dict[str, Any] | None = None,
        output_context: Callable[[list[TrackEntry], dict[str, Any]], dict[str, Any] | None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._manager = manager
        self._output_context = output_context
        self._current_config = current_config
        self._current_tracks = current_tracks or []
        self._source_index_by_file_id = source_index_by_file_id or {}
        self._profile = copy.deepcopy(profile) if profile else blank_decision_profile()
        self._aliases: dict[str, dict[str, str]] = {}
        self._match_error = ""
        self._selected_rule_index = -1
        # Règle affichée telle que chargée : critères et actions repris à l'identique pour ce qui n'est pas modifié.
        self._loaded_match: dict[str, Any] | None = None
        self._loaded_match_groups: dict[str, Any] = {}
        self._loaded_actions: list[dict[str, Any]] | None = None
        self._loaded_action_state: dict[str, Any] = {}
        self._match_language_field = "language"
        self._loaded_rule_meta: dict[str, Any] = {}
        self._loaded_rule_raw: dict[str, tuple[bool, Any]] = {}

        self.setWindowTitle(translate_text("Éditeur de profil"))
        self.setModal(True)
        self.resize(_scale(1180), _scale(720))
        self.setStyleSheet(f"""
            QDialog {{ background: {_C.BG_DEEP}; color: {_C.TEXT_PRI}; }}
            QLabel, QCheckBox {{ color: {_C.TEXT_SEC}; background: transparent; }}
            QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QListWidget {{
                background: {_C.BG_CARD};
                color: {_C.TEXT_PRI};
                border: 1px solid {_C.BORDER};
                border-radius: {_scale(5)}px;
                padding: {_scale(5)}px {_scale(7)}px;
                font-size: {_font_px(11)}px;
            }}
            QListWidget::item:selected {{ background: {_C.ACCENT_DIM}; color: {_C.TEXT_PRI}; }}
            QGroupBox {{
                color: {_C.TEXT_DIM};
                border: 1px solid {_C.BORDER};
                border-radius: {_scale(6)}px;
                margin-top: {_scale(10)}px;
                padding-top: {_scale(8)}px;
            }}
            QGroupBox::title {{
                subcontrol-origin: margin;
                left: {_scale(8)}px;
                padding: 0 {_scale(4)}px;
                background: {_C.BG_DEEP};
            }}
            QPushButton {{
                background: {_C.BG_CARD};
                color: {_C.TEXT_SEC};
                border: 1px solid {_C.BORDER};
                border-radius: {_scale(5)}px;
                padding: {_scale(5)}px {_scale(9)}px;
            }}
            QPushButton:hover {{ color: {_C.TEXT_PRI}; border-color: {_C.ACCENT}; }}
        """)
        self._build_ui()
        self._load_profile_to_ui()
        self._refresh_rule_list()
        self._refresh_preview()

    def profile(self) -> dict[str, Any]:
        self._store_current_rule()
        if self._match_error:
            raise ValueError(translate_text("Expression critères invalide : {err}", err=self._match_error))
        self._profile["name"] = self._name_edit.text().strip() or "Nouveau profil"
        self._profile["description"] = self._description_edit.text().strip()
        self._profile["tags"] = [item.strip() for item in self._tags_edit.text().split(",") if item.strip()]
        output_template = self._output_template_edit.text().strip()
        if output_template:
            self._profile["output_template"] = output_template
        else:
            self._profile.pop("output_template", None)
        variables = copy.deepcopy(self._profile.get("variables", {}))
        if not isinstance(variables, dict):
            variables = {}
        aliases = self._normalized_aliases(self._aliases)
        variables.pop("codec_names", None)
        if aliases:
            variables["aliases"] = aliases
        else:
            variables.pop("aliases", None)
        if variables:
            self._profile["variables"] = variables
        else:
            self._profile.pop("variables", None)
        return copy.deepcopy(self._profile)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(_scale(14), _scale(14), _scale(14), _scale(10))
        root.setSpacing(_scale(10))

        header = QGridLayout()
        header.addWidget(QLabel(translate_text("Nom")), 0, 0)
        self._name_edit = QLineEdit()
        header.addWidget(self._name_edit, 0, 1)
        header.addWidget(QLabel(translate_text("Tags")), 0, 2)
        self._tags_edit = QLineEdit()
        self._tags_edit.setPlaceholderText("film, vf, vo")
        header.addWidget(self._tags_edit, 0, 3)
        header.addWidget(QLabel(translate_text("Description")), 1, 0)
        self._description_edit = QLineEdit()
        header.addWidget(self._description_edit, 1, 1, 1, 3)
        header.addWidget(QLabel(translate_text("Nom de sortie")), 2, 0)
        self._output_template_edit = OutputTemplateLineEdit()
        self._output_template_edit.setPlaceholderText(_OUTPUT_TEMPLATE_EXAMPLE)
        header.addWidget(self._output_template_edit, 2, 1, 1, 3)
        self._output_preview = OutputTemplatePreview(self._output_template_edit)
        header.addWidget(self._output_preview, 3, 1, 1, 3)
        root.addLayout(header)

        mode_row = QHBoxLayout()
        blank_btn = QPushButton(translate_text("Profil vide"))
        capture_btn = QPushButton(translate_text("Capturer l'état courant"))
        self._profile_selector = QComboBox()
        self._profile_selector.setMinimumWidth(_scale(190))
        load_profile_btn = QPushButton(translate_text("Charger"))
        delete_profile_btn = QPushButton(translate_text("Supprimer profil"))
        aliases_btn = QPushButton(translate_text("Aliases"))
        self._aliases_status = QLabel()
        blank_btn.clicked.connect(self._use_blank_profile)
        capture_btn.clicked.connect(self._capture_current_config)
        load_profile_btn.clicked.connect(self._load_selected_profile)
        delete_profile_btn.clicked.connect(self._delete_selected_profile)
        aliases_btn.clicked.connect(self._edit_aliases)
        mode_row.addWidget(blank_btn)
        mode_row.addWidget(capture_btn)
        mode_row.addWidget(QLabel(translate_text("Profil existant")))
        mode_row.addWidget(self._profile_selector)
        mode_row.addWidget(load_profile_btn)
        mode_row.addWidget(delete_profile_btn)
        mode_row.addWidget(aliases_btn)
        mode_row.addWidget(self._aliases_status)
        mode_row.addStretch()
        root.addLayout(mode_row)
        self._refresh_profile_selector(select_name=str(self._profile.get("name") or ""))

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._build_left_panel())
        splitter.addWidget(self._build_center_panel())
        splitter.addWidget(self._build_preview_panel())
        splitter.setSizes([260, 500, 420])
        root.addWidget(splitter, stretch=1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save_profile)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _build_left_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(QLabel(translate_text("Règles")))
        self._rule_list = QListWidget()
        self._rule_list.currentRowChanged.connect(self._select_rule)
        layout.addWidget(self._rule_list, stretch=1)

        add_group = QGroupBox(translate_text("Modèles"))
        add_layout = QVBoxLayout(add_group)
        for label, kind in (
            (translate_text("Sélection vidéo"), "video"),
            (translate_text("Garder langue"), "language"),
            (translate_text("Exclure commentaire"), "no_commentary"),
            (translate_text("Renommer par pattern"), "rename"),
            (translate_text("Appliquer flags"), "flags"),
            (translate_text("Ordre"), "order"),
            (translate_text("Variante audio"), "variant"),
            (translate_text("Tagger piste"), "tag"),
        ):
            btn = QPushButton(label)
            btn.clicked.connect(lambda _=None, k=kind: self._add_template_rule(k))
            add_layout.addWidget(btn)
        layout.addWidget(add_group)

        row = QHBoxLayout()
        delete_btn = QPushButton(translate_text("Supprimer"))
        up_btn = QPushButton("↑")
        down_btn = QPushButton("↓")
        delete_btn.clicked.connect(self._delete_current_rule)
        up_btn.clicked.connect(lambda: self._move_current_rule(-1))
        down_btn.clicked.connect(lambda: self._move_current_rule(1))
        row.addWidget(delete_btn)
        row.addWidget(up_btn)
        row.addWidget(down_btn)
        layout.addLayout(row)
        self._move_note = QLabel()
        self._move_note.setWordWrap(True)
        self._move_note.setVisible(False)
        layout.addWidget(self._move_note)
        return panel

    def _build_center_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(_scale(8), 0, _scale(8), 0)
        layout.addWidget(QLabel(translate_text("Critères et actions")))

        rule_box = QGroupBox(translate_text("Règle"))
        grid = QGridLayout(rule_box)
        self._rule_enabled = QCheckBox(translate_text("Activée"))
        self._rule_label = QLineEdit()
        self._rule_group = QComboBox()
        for group_id in ("video", "audio", "subtitle", "order"):
            self._rule_group.addItem(group_id, group_id)
        self._rule_priority = QSpinBox()
        self._rule_priority.setRange(-100000, 100000)
        self._rule_scope = QComboBox()
        for scope in ("best", "all", "first"):
            self._rule_scope.addItem(scope, scope)
        self._rule_write_mode = QComboBox()
        self._rule_write_mode.addItem(translate_text("Priorité"), "priority")
        self._rule_write_mode.addItem(translate_text("Remplacer"), "override")
        self._rule_write_mode.addItem(translate_text("Compléter"), "add")
        grid.addWidget(self._rule_enabled, 0, 0)
        grid.addWidget(QLabel(translate_text("Nom")), 1, 0)
        grid.addWidget(self._rule_label, 1, 1, 1, 3)
        grid.addWidget(QLabel(translate_text("Groupe")), 2, 0)
        grid.addWidget(self._rule_group, 2, 1)
        grid.addWidget(QLabel(translate_text("Priorité")), 2, 2)
        grid.addWidget(self._rule_priority, 2, 3)
        grid.addWidget(QLabel(translate_text("Portée")), 3, 0)
        grid.addWidget(self._rule_scope, 3, 1)
        grid.addWidget(QLabel(translate_text("Écriture")), 3, 2)
        grid.addWidget(self._rule_write_mode, 3, 3)
        layout.addWidget(rule_box)

        match_box = QGroupBox(translate_text("Critères simples"))
        match_grid = QGridLayout(match_box)
        self._match_type = QComboBox()
        self._match_type.addItem("—", "")
        for track_type in ("video", "audio", "subtitle"):
            self._match_type.addItem(track_type, track_type)
        self._match_language = KeywordLineEdit()
        self._match_codec = KeywordLineEdit()
        self._match_codec_required = QCheckBox(translate_text("Obligatoire"))
        self._match_title = KeywordLineEdit()
        self._match_flags = KeywordLineEdit()
        self._match_flags.setPlaceholderText("forced, commentary, default")
        self._match_width = QSpinBox()
        self._match_width.setRange(0, 20000)
        self._match_width.setSpecialValueText("—")
        self._match_height = QSpinBox()
        self._match_height.setRange(0, 20000)
        self._match_height.setSpecialValueText("—")
        self._video_hdr = QCheckBox(translate_text("HDR"))
        self._video_hdr10plus = QCheckBox(translate_text("HDR10+"))
        self._video_hdr10plus_advanced = QCheckBox(translate_text("HDR10+ Adv"))
        self._video_dolby_vision = QCheckBox(translate_text("Dolby Vision"))
        self._match_keywords = KeywordLineEdit()
        self._match_keywords.setPlaceholderText(translate_text("{flag_visual_impaired}, {codec_atmos}"))
        self._match_preferred_keywords = KeywordLineEdit()
        self._match_preferred_keywords.setPlaceholderText(translate_text("{atmos}, {dtsx}"))
        match_grid.addWidget(QLabel("Type"), 0, 0)
        match_grid.addWidget(self._match_type, 0, 1)
        match_grid.addWidget(QLabel(translate_text("Langue")), 1, 0)
        match_grid.addWidget(self._match_language, 1, 1)
        codec_row = QHBoxLayout()
        codec_row.addWidget(self._match_codec, stretch=1)
        codec_row.addWidget(self._match_codec_required)
        match_grid.addWidget(QLabel("Codec"), 2, 0)
        match_grid.addLayout(codec_row, 2, 1)
        match_grid.addWidget(QLabel(translate_text("Titre contient")), 3, 0)
        match_grid.addWidget(self._match_title, 3, 1)
        match_grid.addWidget(QLabel("Flags"), 4, 0)
        match_grid.addWidget(self._match_flags, 4, 1)
        video_size_row = QHBoxLayout()
        video_size_row.addWidget(self._match_width)
        video_size_row.addWidget(QLabel("x"))
        video_size_row.addWidget(self._match_height)
        match_grid.addWidget(QLabel(translate_text("Vidéo")), 5, 0)
        match_grid.addLayout(video_size_row, 5, 1)
        video_flags_row = QHBoxLayout()
        video_flags_row.addWidget(self._video_hdr)
        video_flags_row.addWidget(self._video_hdr10plus)
        video_flags_row.addWidget(self._video_hdr10plus_advanced)
        video_flags_row.addWidget(self._video_dolby_vision)
        video_flags_row.addStretch()
        match_grid.addWidget(QLabel("HDR"), 6, 0)
        match_grid.addLayout(video_flags_row, 6, 1)
        match_grid.addWidget(QLabel(translate_text("Keywords critères")), 7, 0)
        match_grid.addWidget(self._match_keywords, 7, 1)
        match_grid.addWidget(QLabel(translate_text("Keywords préférés")), 8, 0)
        match_grid.addWidget(self._match_preferred_keywords, 8, 1)
        layout.addWidget(match_box)

        action_box = QGroupBox(translate_text("Actions"))
        action_grid = QGridLayout(action_box)
        self._action_enabled = QComboBox()
        self._action_enabled.addItem("—", None)
        self._action_enabled.addItem(translate_text("Activer"), True)
        self._action_enabled.addItem(translate_text("Désactiver"), False)
        self._action_language = KeywordLineEdit()
        self._title_pattern = KeywordLineEdit()
        self._title_pattern.setPlaceholderText("{lang_name} {codec} {channels} {audio_object}")
        # Effacement explicite (action à valeur vide) : distinct d'un champ vide (aucune action).
        self._action_language_clear = QCheckBox(translate_text("Effacer"))
        self._title_clear = QCheckBox(translate_text("Effacer"))
        self._action_language_clear.toggled.connect(self._sync_clear_fields)
        self._title_clear.toggled.connect(self._sync_clear_fields)
        self._action_flags = KeywordLineEdit()
        self._action_flags.setPlaceholderText("default, !forced")
        self._action_tag = KeywordLineEdit()
        self._action_tag.setPlaceholderText("vf_main, forced_sub")
        self._action_order = QSpinBox()
        self._action_order.setRange(0, 100000)
        self._action_order.setSpecialValueText("—")
        action_grid.addWidget(QLabel(translate_text("Sélection")), 0, 0)
        action_grid.addWidget(self._action_enabled, 0, 1)
        action_grid.addWidget(QLabel(translate_text("Langue")), 1, 0)
        action_grid.addWidget(self._action_language, 1, 1)
        action_grid.addWidget(self._action_language_clear, 1, 2)
        action_grid.addWidget(QLabel(translate_text("Titre pattern")), 2, 0)
        action_grid.addWidget(self._title_pattern, 2, 1)
        action_grid.addWidget(self._title_clear, 2, 2)
        action_grid.addWidget(QLabel("Flags"), 3, 0)
        action_grid.addWidget(self._action_flags, 3, 1)
        action_grid.addWidget(QLabel(translate_text("Tags piste")), 4, 0)
        action_grid.addWidget(self._action_tag, 4, 1)
        action_grid.addWidget(QLabel(translate_text("Ordre")), 5, 0)
        action_grid.addWidget(self._action_order, 5, 1)
        layout.addWidget(action_box)
        layout.addStretch()

        for widget in (
            self._rule_enabled,
            self._rule_label,
            self._rule_group,
            self._rule_priority,
            self._rule_scope,
            self._rule_write_mode,
            self._match_type,
            self._match_language,
            self._match_codec,
            self._match_codec_required,
            self._match_title,
            self._match_flags,
            self._match_width,
            self._match_height,
            self._video_hdr,
            self._video_hdr10plus,
            self._video_hdr10plus_advanced,
            self._video_dolby_vision,
            self._match_keywords,
            self._match_preferred_keywords,
            self._action_enabled,
            self._action_language,
            self._action_language_clear,
            self._title_pattern,
            self._title_clear,
            self._action_flags,
            self._action_tag,
            self._action_order,
        ):
            signal = getattr(widget, "textChanged", None) or getattr(widget, "currentIndexChanged", None) or getattr(widget, "valueChanged", None) or getattr(widget, "stateChanged", None)
            if signal is not None:
                signal.connect(self._editor_changed)
        return panel

    def _build_preview_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        row.addWidget(QLabel(translate_text("Preview")))
        refresh = QPushButton(translate_text("Rafraîchir"))
        refresh.clicked.connect(self._refresh_preview)
        row.addWidget(refresh)
        layout.addLayout(row)
        self._preview = QPlainTextEdit()
        self._preview.setReadOnly(True)
        layout.addWidget(self._preview, stretch=1)
        tokens_box = QGroupBox(translate_text("Keywords"))
        tokens_layout = QVBoxLayout(tokens_box)
        self._keyword_button = QPushButton(translate_text("Insérer keyword"))
        self._keyword_button.setMenu(self._build_keyword_menu())
        tokens_layout.addWidget(self._keyword_button)
        layout.addWidget(tokens_box)
        return panel

    def _load_profile_to_ui(self) -> None:
        self._name_edit.setText(str(self._profile.get("name") or ""))
        self._description_edit.setText(str(self._profile.get("description") or ""))
        self._tags_edit.setText(", ".join(str(tag) for tag in self._profile.get("tags", []) if str(tag).strip()))
        output_template = self._profile.get("output_template")
        self._output_template_edit.setText(output_template if isinstance(output_template, str) else "")
        variables = self._profile.get("variables", {})
        aliases = variables.get("aliases", {}) if isinstance(variables, dict) else {}
        self._aliases = self._parse_aliases(self._format_aliases(aliases))
        codec_names = variables.get("codec_names", {}) if isinstance(variables, dict) else {}
        self._merge_legacy_codec_names(codec_names)
        self._refresh_alias_status()

    def _edit_aliases(self) -> None:
        dialog = _AliasDialog(self._aliases, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self._aliases = dialog.aliases()
        self._refresh_alias_status()
        self._refresh_preview()

    def _refresh_alias_status(self) -> None:
        if not hasattr(self, "_aliases_status"):
            return
        count = sum(len(section) for section in self._normalized_aliases(self._aliases).values())
        if count:
            self._aliases_status.setText(translate_text("{count} alias", count=count))
        else:
            self._aliases_status.setText("")

    @staticmethod
    def _alias_scope_key(text: str) -> str:
        return str(text or "").strip().strip("{}")

    @classmethod
    def _is_alias_scope(cls, text: str) -> bool:
        scope = cls._alias_scope_key(text)
        # Graphies des noms de sortie comprises : {video-hdr10plus-advanced}, hdr10plus_advanced.
        name = scope.replace("-", "_")
        return scope == "*" or name in KEYWORD_CATEGORIES_FLAT or f"video_{name}" in KEYWORD_CATEGORIES_FLAT

    @classmethod
    def _parse_aliases(cls, text: str) -> dict[str, dict[str, str]]:
        aliases: dict[str, dict[str, str]] = {}
        for raw_line in str(text or "").replace(";", "\n").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key_part, value = line.split("=", 1)
            key_part = key_part.strip()
            value = value.strip()
            scope = "*"
            key = key_part
            if ":" in key_part:
                possible_scope, possible_key = key_part.split(":", 1)
                if cls._is_alias_scope(possible_scope):
                    scope = cls._alias_scope_key(possible_scope) or "*"
                    key = possible_key.strip()
            if key and value:
                aliases.setdefault(scope, {})[key] = value
        return cls._normalized_aliases(aliases)

    @staticmethod
    def _format_aliases(aliases: Any) -> str:
        if not isinstance(aliases, dict):
            return ""
        lines: list[str] = []
        normalized = DecisionProfileEditorDialog._normalized_aliases(aliases)
        for scope in sorted(normalized, key=lambda item: (item != "*", item)):
            for key in sorted(normalized[scope]):
                value = normalized[scope][key]
                prefix = "" if scope == "*" else f"{scope}:"
                lines.append(f"{prefix}{key}={value}")
        return "\n".join(lines)

    @staticmethod
    def _normalized_aliases(aliases: Any) -> dict[str, dict[str, str]]:
        if not isinstance(aliases, dict):
            return {}
        normalized: dict[str, dict[str, str]] = {}
        flat_values = all(not isinstance(value, dict) for value in aliases.values())
        if flat_values:
            aliases = {"*": aliases}
        for raw_scope, raw_items in aliases.items():
            scope = str(raw_scope or "*").strip().strip("{}") or "*"
            if not isinstance(raw_items, dict):
                continue
            for raw_key, raw_value in raw_items.items():
                key = str(raw_key or "").strip()
                value = str(raw_value or "").strip()
                if key and value:
                    normalized.setdefault(scope, {})[key] = value
        return normalized

    def _merge_legacy_codec_names(self, codec_names: Any) -> None:
        if not isinstance(codec_names, dict):
            return
        for key, value in codec_names.items():
            source = str(key or "").strip()
            replacement = str(value or "").strip()
            if not source or not replacement:
                continue
            self._aliases.setdefault("codec", {}).setdefault(source, replacement)
            self._aliases.setdefault("codec_name", {}).setdefault(source, replacement)
        self._aliases = self._normalized_aliases(self._aliases)

    # Backward-compatible names used by a few older tests/plugins.
    _parse_codec_aliases = _parse_aliases
    _format_codec_aliases = _format_aliases
    _refresh_codec_alias_status = _refresh_alias_status

    def _refresh_profile_selector(self, *, select_name: str = "") -> None:
        if not hasattr(self, "_profile_selector"):
            return
        selected = str(select_name or self._profile_selector.currentData() or "")
        self._profile_selector.blockSignals(True)
        self._profile_selector.clear()
        self._profile_selector.addItem("—", "")
        for name in self._manager.names():
            self._profile_selector.addItem(name, name)
        index = self._profile_selector.findData(selected)
        self._profile_selector.setCurrentIndex(index if index >= 0 else 0)
        self._profile_selector.blockSignals(False)

    def _refresh_rule_list(self) -> None:
        self._rule_list.blockSignals(True)
        self._rule_list.clear()
        for rule in self._rules():
            item = QListWidgetItem(str(rule.get("label") or rule.get("id") or "rule"))
            item.setData(Qt.ItemDataRole.UserRole, rule.get("id"))
            self._rule_list.addItem(item)
        self._rule_list.blockSignals(False)
        if self._rules() and self._selected_rule_index < 0:
            self._rule_list.setCurrentRow(0)

    def _rules(self) -> list[dict[str, Any]]:
        rules = self._profile.setdefault("rules", [])
        return rules if isinstance(rules, list) else []

    def _select_rule(self, row: int) -> None:
        self._store_current_rule()
        self._selected_rule_index = row
        rule = self._rules()[row] if 0 <= row < len(self._rules()) else None
        self._load_rule(rule)

    def _load_rule(self, rule: dict[str, Any] | None) -> None:
        enabled = rule is not None
        for widget in (
            self._rule_enabled,
            self._rule_label,
            self._rule_group,
            self._rule_priority,
            self._rule_scope,
            self._rule_write_mode,
            self._match_type,
            self._match_language,
            self._match_codec,
            self._match_codec_required,
            self._match_title,
            self._match_flags,
            self._match_width,
            self._match_height,
            self._video_hdr,
            self._video_hdr10plus,
            self._video_hdr10plus_advanced,
            self._video_dolby_vision,
            self._match_keywords,
            self._match_preferred_keywords,
            self._action_enabled,
            self._action_language,
            self._action_language_clear,
            self._title_pattern,
            self._title_clear,
            self._action_flags,
            self._action_tag,
            self._action_order,
        ):
            widget.blockSignals(True)
            widget.setEnabled(enabled)
        if rule is None:
            self._rule_label.clear()
            self._set_combo_data(self._rule_group, "audio")
            self._rule_priority.setValue(0)
            self._set_combo_data(self._rule_scope, "best")
            self._set_combo_data(self._rule_write_mode, "priority")
            self._match_language.clear()
            self._match_codec.clear()
            self._match_codec_required.setChecked(False)
            self._match_title.clear()
            self._match_flags.clear()
            self._match_width.setValue(0)
            self._match_height.setValue(0)
            self._video_hdr.setChecked(False)
            self._video_hdr10plus.setChecked(False)
            self._video_hdr10plus_advanced.setChecked(False)
            self._video_dolby_vision.setChecked(False)
            self._match_keywords.clear()
            self._match_preferred_keywords.clear()
            self._action_language.clear()
            self._action_language_clear.setChecked(False)
            self._title_pattern.clear()
            self._title_clear.setChecked(False)
            self._action_flags.clear()
            self._action_tag.clear()
            self._action_order.setValue(0)
        else:
            self._rule_enabled.setChecked(bool(rule.get("enabled", True)))
            self._rule_label.setText(str(rule.get("label") or ""))
            self._set_combo_data(self._rule_group, str(rule.get("group_id") or "audio"))
            self._rule_priority.setValue(int(rule.get("priority") or 0))
            self._set_combo_data(self._rule_scope, str(rule.get("scope") or "best"))
            self._set_combo_data(self._rule_write_mode, str(rule.get("write_mode") or "priority"))
            flat = self._flatten_simple_match(rule.get("match", {}))
            self._set_combo_data(self._match_type, str(flat.get("type") or ""))
            self._match_language.setText(str(flat.get("language") or ""))
            self._match_codec.setText(str(flat.get("codec") or ""))
            self._match_codec_required.setChecked(bool(flat.get("codec_required")))
            self._match_title.setText(str(flat.get("title_contains") or ""))
            self._match_flags.setText(", ".join(flat.get("flags", [])))
            self._match_width.setValue(int(flat.get("width") or 0))
            self._match_height.setValue(int(flat.get("height") or 0))
            self._video_hdr.setChecked(bool(flat.get("video_hdr")))
            self._video_hdr10plus.setChecked(bool(flat.get("video_hdr10plus")))
            self._video_hdr10plus_advanced.setChecked(bool(flat.get("video_hdr10plus_advanced")))
            self._video_dolby_vision.setChecked(bool(flat.get("video_dolby_vision")))
            self._match_keywords.setText(", ".join(flat.get("keywords", [])))
            self._match_preferred_keywords.setText(", ".join(flat.get("preferred_keywords", [])))
            actions = rule.get("actions", []) if isinstance(rule.get("actions"), list) else []
            enabled_action = next((action for action in actions if action.get("type") == "set_enabled"), None)
            self._set_combo_data(self._action_enabled, enabled_action.get("value") if isinstance(enabled_action, dict) else None)
            lang_action = next((action for action in actions if action.get("type") == "set_language"), None)
            self._action_language.setText(str(lang_action.get("value") or "") if isinstance(lang_action, dict) else "")
            self._action_language_clear.setChecked(
                isinstance(lang_action, dict) and not str(lang_action.get("value") or ""))
            title_action = next((action for action in actions if action.get("type") == "set_title"), None)
            self._title_pattern.setText(str(title_action.get("pattern") or title_action.get("value") or "") if isinstance(title_action, dict) else "")
            self._title_clear.setChecked(
                isinstance(title_action, dict)
                and not str(title_action.get("pattern") or title_action.get("value") or ""))
            flag_action = next((action for action in actions if action.get("type") == "set_flags"), None)
            self._action_flags.setText(self._format_flag_action_values(flag_action.get("value", flag_action.get("flags", {})) if isinstance(flag_action, dict) else {}))
            tag_action = next((action for action in actions if action.get("type") == "add_track_tags"), None)
            remove_tag_action = next((action for action in actions if action.get("type") == "remove_track_tags"), None)
            self._action_tag.setText(self._format_track_tag_action_values(tag_action, remove_tag_action))
            order_action = next((action for action in actions if action.get("type") == "set_order_priority"), None)
            self._action_order.setValue(max(0, int(order_action.get("value") or 0)) if isinstance(order_action, dict) else 0)
        for widget in (
            self._rule_enabled,
            self._rule_label,
            self._rule_group,
            self._rule_priority,
            self._rule_scope,
            self._rule_write_mode,
            self._match_type,
            self._match_language,
            self._match_codec,
            self._match_codec_required,
            self._match_title,
            self._match_flags,
            self._match_width,
            self._match_height,
            self._video_hdr,
            self._video_hdr10plus,
            self._video_hdr10plus_advanced,
            self._video_dolby_vision,
            self._match_keywords,
            self._match_preferred_keywords,
            self._action_enabled,
            self._action_language,
            self._action_language_clear,
            self._title_pattern,
            self._title_clear,
            self._action_flags,
            self._action_tag,
            self._action_order,
        ):
            widget.blockSignals(False)
        self._sync_clear_fields()
        self._loaded_rule_meta = self._rule_meta_state() if rule is not None else {}
        self._loaded_rule_raw = {
            name: (name in rule, copy.deepcopy(rule.get(name))) for name in self._loaded_rule_meta
        } if rule is not None else {}
        if rule is None:
            self._loaded_match = self._loaded_actions = None
            self._loaded_match_groups = {}
            self._loaded_action_state = {}
            self._match_language_field = "language"
        else:
            match = rule.get("match", {})
            self._loaded_match = copy.deepcopy(match) if isinstance(match, dict) else {"all": []}
            self._loaded_match_groups = self._match_group_state()
            actions = rule.get("actions", [])
            self._loaded_actions = copy.deepcopy(actions) if isinstance(actions, list) else []
            self._loaded_action_state = self._action_ui_state()
            self._match_language_field = (
                "file_language" if _uses_field(self._loaded_match, "file_language") else "language")

    def _rule_meta_state(self) -> dict[str, Any]:
        """Valeurs des contrôles de métadonnées de la règle (comparées à celles du chargement)."""
        return {
            "label": self._rule_label.text(),
            "enabled": self._rule_enabled.isChecked(),
            "group_id": self._rule_group.currentData(),
            "priority": self._rule_priority.value(),
            "scope": self._rule_scope.currentData(),
            "write_mode": self._rule_write_mode.currentData(),
        }

    def _action_ui_state(self) -> dict[str, Any]:
        """Valeurs des actions affichées, par champ (comparées à celles du chargement)."""
        return {
            "enabled": self._action_enabled.currentData(),
            "language": (self._action_language.text(), self._action_language_clear.isChecked()),
            "title": (self._title_pattern.text(), self._title_clear.isChecked()),
            "flags": self._action_flags.text(),
            "tags": self._action_tag.text(),
            "order": self._action_order.value(),
        }

    def _sync_clear_fields(self, *_args: Any) -> None:
        """Champ grisé quand « Effacer » est coché (la valeur saisie n'est pas écrite)."""
        for check, field in ((self._action_language_clear, self._action_language),
                             (self._title_clear, self._title_pattern)):
            field.setEnabled(check.isEnabled() and not check.isChecked())

    @staticmethod
    def _set_combo_data(combo: QComboBox, value: Any) -> None:
        for index in range(combo.count()):
            if combo.itemData(index) == value:
                combo.setCurrentIndex(index)
                return
        if isinstance(value, str) and value:
            # Valeur hors liste (groupe personnalisé, alias de mode d'écriture…) : affichée telle quelle, gardée.
            combo.addItem(value, value)
            combo.setCurrentIndex(combo.count() - 1)
            return
        combo.setCurrentIndex(0)

    def _store_current_rule(self) -> None:
        if self._selected_rule_index < 0 or self._selected_rule_index >= len(self._rules()):
            return
        rule = self._rules()[self._selected_rule_index]
        # Métadonnées de règle réécrites seulement si leur contrôle a changé (groupe personnalisé, alias de mode
        # d'écriture, clé absente : conservés tels quels).
        meta = self._rule_meta_state()
        changed = {name for name, value in meta.items() if value != self._loaded_rule_meta.get(name)}
        for name, (present, value) in self._loaded_rule_raw.items():
            if name not in changed:  # contrôle revenu (ou resté) à sa valeur de chargement : valeur d'origine
                if present:
                    rule[name] = copy.deepcopy(value)
                else:
                    rule.pop(name, None)
        if "label" in changed:
            rule["label"] = self._rule_label.text().strip() or str(rule.get("id") or "rule")
        if "enabled" in changed:
            rule["enabled"] = self._rule_enabled.isChecked()
        if "group_id" in changed:
            rule["group_id"] = str(self._rule_group.currentData() or "")
        if "priority" in changed:
            rule["priority"] = int(self._rule_priority.value())
        if "scope" in changed:
            rule["scope"] = str(self._rule_scope.currentData() or "best")
        if "write_mode" in changed:
            rule["write_mode"] = str(self._rule_write_mode.currentData() or "priority")
        try:
            rule["match"] = self._simple_match_payload()
            rule["actions"] = self._simple_actions_payload(rule)
            self._match_error = ""
        except _CriteriaExpressionError as exc:
            self._match_error = str(exc)
        self._refresh_rule_list_item(self._selected_rule_index)

    def _refresh_rule_list_item(self, index: int) -> None:
        item = self._rule_list.item(index)
        if item is None or index >= len(self._rules()):
            return
        rule = self._rules()[index]
        item.setText(str(rule.get("label") or rule.get("id") or "rule"))

    def _rebuilt_conditions_by_group(self) -> dict[str, list[dict[str, Any]]]:
        """Conditions reconstruites depuis les contrôles affichés, par groupe (ordre historique)."""
        by_group: dict[str, list[dict[str, Any]]] = {}
        items: list[dict[str, Any]] = []
        by_group["type"] = items
        track_type = str(self._match_type.currentData() or "")
        if track_type:
            items.append({"field": "type", "op": "is", "value": track_type, "required": True})
        items = by_group["language"] = []
        language = self._match_language.text().strip()
        if language:
            items.append(
                self._criteria_expression_condition(
                    language,
                    lambda atom: self._text_or_keyword_condition(
                        atom, field=self._match_language_field, op="is", required=True),
                    label=translate_text("Langue"),
                )
            )
        items = by_group["codec"] = []
        codec = self._match_codec.text().strip()
        if codec:
            codec_required = self._match_codec_required.isChecked()
            items.append(
                self._criteria_expression_condition(
                    codec,
                    lambda atom: self._text_or_keyword_condition(atom, field="codec", op="is", required=codec_required),
                    label="Codec",
                )
            )
        items = by_group["title"] = []
        title = self._match_title.text().strip()
        if title:
            items.append(
                self._criteria_expression_condition(
                    title,
                    lambda atom: self._text_or_keyword_condition(atom, field="source_title", op="contains", required=True),
                    label=translate_text("Titre contient"),
                )
            )
        items = by_group["flags"] = []
        flags = self._match_flags.text().strip()
        if flags:
            items.append(
                self._criteria_expression_condition(
                    self._normalize_list_expression(flags),
                    lambda atom: self._flag_condition(atom, required=False),
                    label="Flags",
                )
            )
        items = by_group["width"] = []
        width = int(self._match_width.value())
        height = int(self._match_height.value())
        if width > 0:
            items.append(
                {
                    "field": "width",
                    "op": "is",
                    "value": width,
                    "required": False,
                }
            )
        items = by_group["height"] = []
        if height > 0:
            items.append(
                {
                    "field": "height",
                    "op": "is",
                    "value": height,
                    "required": False,
                }
            )
        items = by_group["video_flags"] = []
        if any(box.isChecked() for box in (self._video_hdr, self._video_hdr10plus, self._video_hdr10plus_advanced,
                                           self._video_dolby_vision)):
            items.append(
                {
                    "field": "video_flags_hex",
                    "op": "is",
                    "value": build_video_flags_hex(
                        width=width,
                        height=height,
                        hdr=self._video_hdr.isChecked(),
                        hdr10plus=self._video_hdr10plus.isChecked(),
                        hdr10plus_advanced=self._video_hdr10plus_advanced.isChecked(),
                        dolby_vision=self._video_dolby_vision.isChecked(),
                    ),
                    "required": False,
                }
            )
        by_group["resolution"] = []  # mise à jour en place (``_edited_video_condition``)
        items = by_group["keywords"] = []
        keywords = self._match_keywords.text().strip()
        if keywords:
            items.append(
                self._criteria_expression_condition(
                    self._normalize_list_expression(keywords),
                    lambda atom: self._keyword_condition(atom, required=True),
                    label=translate_text("Keywords critères"),
                )
            )
        items = by_group["preferred"] = []
        preferred_keywords = self._match_preferred_keywords.text().strip()
        if preferred_keywords:
            items.append(
                self._criteria_expression_condition(
                    self._normalize_list_expression(preferred_keywords),
                    lambda atom: self._keyword_condition(atom, required=False),
                    label=translate_text("Keywords préférés"),
                )
            )
        return by_group

    def _simple_match_payload(self) -> dict[str, Any]:
        """Critères de la règle : seuls les groupes de contrôles modifiés depuis le chargement sont réécrits.

        Groupe inchangé → ses conditions reprises telles quelles (``required``, ``weight``, opérateurs, doublons), à
        leur place ; groupe modifié → conditions reconstruites à la place de la première, les autres retirées ;
        conditions non représentées (sous-arbre mixte, canaux d'une règle capturée…) conservées.
        """
        rebuilt = self._rebuilt_conditions_by_group()
        if self._loaded_match is None:
            return {"all": [condition for group in rebuilt.values() for condition in group]}
        state = self._match_group_state()
        changed = {group for group in rebuilt if state.get(group) != self._loaded_match_groups.get(group)}
        if not changed:
            return copy.deepcopy(self._loaded_match)
        items: list[dict[str, Any]] = []
        placed: set[str] = set()
        owners = self._match_owners(self._loaded_match)
        represented = {group for _item, group in owners if group}
        if "resolution" in represented:
            represented |= {"width", "height"}
        for item, group in owners:
            if group is None or group not in changed:
                items.append(copy.deepcopy(item))
            elif group in _VIDEO_IN_PLACE_GROUPS:
                edited = self._edited_video_condition(item, group)  # valeur mise à jour, métadonnées gardées
                if edited is not None:
                    items.append(edited)
                placed.add(group)
            elif group not in placed:
                items.extend(rebuilt[group])
                placed.add(group)
        for group, conditions in rebuilt.items():
            if group in changed and group not in placed and group not in represented:
                items.extend(conditions)
        return {"all": items}

    def _edited_video_condition(self, item: dict[str, Any], group: str) -> dict[str, Any] | None:
        """Condition vidéo modifiée en place : seule la valeur éditée change (``required``, ``weight``, opérateur et
        bits non édités conservés) ; None si la valeur est vidée."""
        edited = copy.deepcopy(item)
        width, height = int(self._match_width.value()), int(self._match_height.value())
        if group in {"width", "height"}:
            size = width if group == "width" else height
            if size <= 0:
                return None
            edited["value"] = size
        elif group == "resolution":
            # Seule la dimension modifiée change (l'autre garde la valeur de la condition, même si un critère
            # indépendant affiche une autre valeur) ; dimension vidée → condition sur l'autre dimension.
            resolution = dict(item["value"]) if isinstance(item.get("value"), dict) else {}
            if self._match_width.value() != self._loaded_match_groups.get("width"):
                resolution["width"] = width
            if self._match_height.value() != self._loaded_match_groups.get("height"):
                resolution["height"] = height
            kept_width, kept_height = int(resolution.get("width") or 0), int(resolution.get("height") or 0)
            if kept_width <= 0 and kept_height <= 0:
                return None
            if kept_width <= 0 or kept_height <= 0:
                field = "width" if kept_width > 0 else "height"
                single = {key: value for key, value in item.items() if key not in {"field", "value"}}
                return {"field": field, **single, "value": kept_width if kept_width > 0 else kept_height}
            resolution.update(bucket=resolution_bucket(kept_width, kept_height))
            edited["value"] = resolution
        elif group == "video_flags":
            # Seules les cases modifiées depuis le chargement basculent leur bit (masques multiples : les autres bits
            # de chaque masque restent les siens).
            bits = self._parse_video_flags(item.get("value"))
            loaded = self._loaded_match_groups.get("video_flags") or (None, None, None, None)
            for flag, checked, initial in zip(
                    (VIDEO_FLAG_HDR, VIDEO_FLAG_HDR10PLUS, VIDEO_FLAG_HDR10PLUS_ADVANCED, VIDEO_FLAG_DOLBY_VISION),
                    (self._video_hdr.isChecked(), self._video_hdr10plus.isChecked(),
                     self._video_hdr10plus_advanced.isChecked(), self._video_dolby_vision.isChecked()),
                    loaded):
                if checked != initial:
                    bits = bits | flag if checked else bits & ~flag
            if bits & VIDEO_FLAG_HDR10PLUS_ADVANCED:  # mêmes bits qu'une règle neuve
                bits |= VIDEO_FLAG_HDR10PLUS | VIDEO_FLAG_HDR
            if not bits:
                return None
            edited["value"] = f"0x{bits:08X}"
        return edited

    def _match_owners(self, match: Any) -> list[tuple[Any, str | None]]:
        """Conditions chargées et groupe de contrôles qui les représente (None : non représentée)."""
        if isinstance(match, dict) and isinstance(match.get("all"), list) and set(match) <= {"all"}:
            return list(self._flatten_simple_match(match)["owners"])
        return [(match, None)] if match else []  # racine any / condition seule : conservée telle quelle

    def _match_group_state(self) -> dict[str, Any]:
        """Valeurs des contrôles de critères, par groupe (comparées à celles du chargement)."""
        return {
            "type": self._match_type.currentData(),
            "language": self._match_language.text(),
            "codec": (self._match_codec.text(), self._match_codec_required.isChecked()),
            "title": self._match_title.text(),
            "flags": self._match_flags.text(),
            "width": self._match_width.value(),
            "height": self._match_height.value(),
            "resolution": (self._match_width.value(), self._match_height.value()),
            "video_flags": (self._video_hdr.isChecked(), self._video_hdr10plus.isChecked(),
                            self._video_hdr10plus_advanced.isChecked(), self._video_dolby_vision.isChecked()),
            "keywords": self._match_keywords.text(),
            "preferred": self._match_preferred_keywords.text(),
        }


    def _criteria_expression_condition(self, text: str, atom_builder, *, label: str) -> dict[str, Any]:
        try:
            ast = _CriteriaExpressionParser(text).parse()
            return criteria_ast_condition(ast, atom_builder)
        except _CriteriaExpressionError as exc:
            raise _CriteriaExpressionError(f"{label}: {exc}") from exc

    def _criteria_ast_condition(self, ast: tuple[str, Any], atom_builder) -> dict[str, Any]:
        return criteria_ast_condition(ast, atom_builder)

    @staticmethod
    def _normalize_list_expression(text: str) -> str:
        output = []
        quote = ""
        escaped = False
        for char in str(text or ""):
            if escaped:
                output.append(char)
                escaped = False
                continue
            if char == "\\" and quote:
                output.append(char)
                escaped = True
                continue
            if char in {"'", '"'}:
                quote = "" if quote == char else (char if not quote else quote)
                output.append(char)
                continue
            output.append("&" if char == "," and not quote else char)
        return "".join(output)

    def _text_or_keyword_condition(self, atom: str, *, field: str, op: str, required: bool) -> dict[str, Any]:
        if is_none_keyword(atom):
            return {"field": field, "op": "missing", "required": required}
        keyword_field = self._keyword_to_match_field(atom)
        if keyword_field:
            return {"field": keyword_field, "op": "is", "value": True, "required": required}
        return {"field": field, "op": op, "value": self._unwrapped_atom(atom), "required": required}

    def _flag_condition(self, atom: str, *, required: bool) -> dict[str, Any]:
        if is_none_keyword(atom):
            return {"field": "flags", "op": "missing", "required": required}
        key = self._unwrapped_atom(atom).removeprefix("flag_")
        if key not in FLAG_NAMES:
            raise _CriteriaExpressionError(translate_text("flag inconnu : {value}", value=atom))
        return {"field": f"flag_{key}", "op": "is", "value": True, "required": required}

    def _keyword_condition(self, atom: str, *, required: bool) -> dict[str, Any]:
        field = self._keyword_to_match_field(atom)
        if not field:
            raise _CriteriaExpressionError(translate_text("keyword inconnu : {value}", value=atom))
        return {"field": field, "op": "is", "value": True, "required": required}

    @staticmethod
    def _unwrapped_atom(atom: str) -> str:
        return str(atom or "").strip().strip("{}").strip()

    def _build_keyword_menu(self) -> QMenu:
        menu = QMenu(self)
        populate_token_menu(menu, _decision_keyword_choices(), lambda text: self._insert_keyword_token(text[1:-1]))
        return menu

    def _keyword_conditions_if_field_is_tokens(self, text: str, *, required: bool = True) -> list[dict[str, Any]]:
        tokens = self._decision_keyword_tokens(text)
        if not tokens:
            return []
        residue = re.sub(r"\{[^{}]+\}", "", str(text or ""))
        residue = residue.replace(",", "").strip()
        if residue:
            return []
        conditions = self._keyword_match_conditions(text, required=required)
        return conditions if len(conditions) == len(tokens) else []

    def _keyword_match_conditions(self, text: str, *, required: bool) -> list[dict[str, Any]]:
        conditions: list[dict[str, Any]] = []
        for token in self._decision_keyword_tokens(text):
            field = self._keyword_to_match_field(token)
            if not field:
                continue
            conditions.append({"field": field, "op": "is", "value": True, "required": required})
        return conditions

    @staticmethod
    def _decision_keyword_tokens(text: str) -> list[str]:
        tokens = [match.strip() for match in re.findall(r"\{([^{}]+)\}", str(text or ""))]
        if tokens:
            return tokens
        return [part.strip().strip("{}") for part in str(text or "").split(",") if part.strip()]

    @staticmethod
    def _keyword_to_match_field(keyword: str) -> str:
        return keyword_to_match_field(keyword)

    @staticmethod
    def _split_action_tokens(text: str) -> list[str]:
        return [value.strip() for value in re.split(r"[,;]", str(text or "")) if value.strip()]

    @staticmethod
    def _format_flag_action_values(flags: Any) -> str:
        if not isinstance(flags, dict):
            return ""
        parts: list[str] = []
        for name in FLAG_NAMES:
            if name not in flags:
                continue
            parts.append(name if bool(flags.get(name)) else f"!{name}")
        return ", ".join(parts)

    @staticmethod
    def _format_track_tag_action_values(add_action: Any, remove_action: Any) -> str:
        parts: list[str] = []
        if isinstance(add_action, dict):
            values = add_action.get("value", [])
            if isinstance(values, str):
                values = [values]
            if isinstance(values, list):
                parts.extend(str(value) for value in values if str(value or "").strip())
        if isinstance(remove_action, dict):
            values = remove_action.get("value", [])
            if isinstance(values, str):
                values = [values]
            if isinstance(values, list):
                parts.extend("!" + str(value).strip().lstrip("!") for value in values if str(value or "").strip())
        return ", ".join(parts)

    def _parse_flag_action_values(self, text: str) -> dict[str, bool]:
        flags: dict[str, bool] = {}
        for token in self._split_action_tokens(text):
            enabled = not token.startswith("!")
            key = token[1:] if token.startswith("!") else token
            key = self._unwrapped_atom(key).removeprefix("flag_")
            if key not in FLAG_NAMES:
                raise _CriteriaExpressionError(translate_text("flag inconnu : {value}", value=token))
            flags[key] = enabled
        return flags

    def _parse_track_tag_action_values(self, text: str) -> tuple[list[str], list[str]]:
        add_tags: list[str] = []
        remove_tags: list[str] = []
        for token in self._split_action_tokens(text):
            if token.startswith("!"):
                value = token[1:].strip()
                if value:
                    remove_tags.append(value)
            else:
                add_tags.append(token)
        return add_tags, remove_tags

    def _simple_actions_payload(self, existing_rule: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        managed = {
            "set_enabled",
            "set_language",
            "set_title",
            "set_flags",
            "add_track_tags",
            "remove_track_tags",
            "set_order_priority",
        }
        loaded = self._loaded_actions is not None
        existing_actions = (
            self._loaded_actions if loaded
            else existing_rule.get("actions", []) if isinstance(existing_rule, dict) else []
        )
        rebuilt = self._rebuilt_actions_by_field()
        state = self._action_ui_state()
        changed = {
            field for field in rebuilt
            if not loaded or state.get(field) != self._loaded_action_state.get(field)
        }
        actions: list[dict[str, Any]] = []
        placed: set[str] = set()
        for action in existing_actions or []:
            if not isinstance(action, dict):
                continue
            action_type = str(action.get("type") or "")
            field = _ACTION_FIELDS.get(action_type) if action_type in managed else None
            if field is None or field not in changed:
                actions.append(copy.deepcopy(action))  # champ non modifié : occurrence reprise telle quelle
            elif field not in placed:
                actions.extend(rebuilt[field])  # champ modifié : à la place de sa première occurrence
                placed.add(field)
        for field, field_actions in rebuilt.items():
            if field in changed and field not in placed:
                actions.extend(field_actions)
        return actions

    def _rebuilt_actions_by_field(self) -> dict[str, list[dict[str, Any]]]:
        """Actions reconstruites depuis les champs affichés, par champ (ordre d'ajout historique)."""
        by_field: dict[str, list[dict[str, Any]]] = {}
        actions: list[dict[str, Any]] = []
        by_field["enabled"] = actions
        enabled_value = self._action_enabled.currentData()
        if enabled_value is not None:
            actions.append({"type": "set_enabled", "value": bool(enabled_value)})
        actions = by_field["language"] = []
        language = self._action_language.text().strip()
        if self._action_language_clear.isChecked():
            actions.append({"type": "set_language", "value": ""})
        elif language:
            actions.append({"type": "set_language", "value": language})
        actions = by_field["title"] = []
        pattern = self._title_pattern.text().strip()
        if self._title_clear.isChecked():
            actions.append({"type": "set_title", "value": ""})
        elif pattern:
            action = {"type": "set_title"}
            if "{" in pattern and "}" in pattern:
                action["pattern"] = pattern
            else:
                action["value"] = pattern
            actions.append(action)
        actions = by_field["flags"] = []
        flags = self._parse_flag_action_values(self._action_flags.text())
        if flags:
            actions.append({"type": "set_flags", "value": flags})
        actions = by_field["tags"] = []
        add_tags, remove_tags = self._parse_track_tag_action_values(self._action_tag.text())
        if remove_tags:
            actions.append({"type": "remove_track_tags", "value": remove_tags})
        if add_tags:
            actions.append({"type": "add_track_tags", "value": add_tags})
        actions = by_field["order"] = []
        order_priority = int(self._action_order.value())
        if order_priority > 0:
            actions.append({"type": "set_order_priority", "value": order_priority})
        return by_field

    def _flatten_simple_match(self, match: Any) -> dict[str, Any]:
        flat: dict[str, Any] = {
            "flags": [], "keywords": [], "preferred_keywords": [], "codec_required": False, "unmanaged": [],
            "owners": [],
        }
        items = match.get("all", []) if isinstance(match, dict) else []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            expression = self._condition_expression(item, self._language_atom)
            if expression:
                flat["language"] = expression
                flat["owners"].append((item, "language"))
                continue
            expression = self._condition_expression(item, self._codec_atom)
            if expression:
                flat["codec"] = expression
                flat["codec_required"] = self._condition_required(item)
                flat["owners"].append((item, "codec"))
                continue
            expression = self._condition_expression(item, self._title_atom)
            if expression:
                flat["title_contains"] = expression
                flat["owners"].append((item, "title"))
                continue
            expression = self._condition_expression(item, self._flag_atom)
            if expression:
                flat["flags"].append(expression)
                flat["owners"].append((item, "flags"))
                continue
            expression = self._condition_expression(item, lambda leaf: self._keyword_atom(leaf, required=True))
            if expression:
                flat["keywords"].append(expression)
                flat["owners"].append((item, "keywords"))
                continue
            expression = self._condition_expression(item, lambda leaf: self._keyword_atom(leaf, required=False))
            if expression:
                flat["preferred_keywords"].append(expression)
                flat["owners"].append((item, "preferred"))
                continue
            field = str(item.get("field") or "")
            value = item.get("value")
            if not self._consumes_condition(field, value, item):
                flat["unmanaged"].append(item)
                flat["owners"].append((item, None))
                continue
            flat["owners"].append((item, self._condition_group(field, item)))
            if field == "type":
                flat["type"] = value
            elif field == "resolution" and isinstance(value, dict):
                flat["width"] = int(value.get("width") or 0)
                flat["height"] = int(value.get("height") or 0)
            elif field == "width":
                flat["width"] = int(value or 0)
            elif field == "height":
                flat["height"] = int(value or 0)
            elif field == "video_flags_hex":
                flags = self._parse_video_flags(value)
                flat["video_hdr"] = bool(flags & VIDEO_FLAG_HDR)
                flat["video_hdr10plus"] = bool(flags & VIDEO_FLAG_HDR10PLUS)
                flat["video_hdr10plus_advanced"] = bool(flags & VIDEO_FLAG_HDR10PLUS_ADVANCED)
                flat["video_dolby_vision"] = bool(flags & VIDEO_FLAG_DOLBY_VISION)
            elif field == "flags" and item.get("op") in {"missing", "not_exists"}:
                flat["flags"].append("{none}")
            elif field in {"title", "source_title"}:
                flat["title_contains"] = value
            elif field.startswith("flag_") and value is True:
                if bool(item.get("required", True)):
                    flat["keywords"].append("{" + field + "}")
                else:
                    flat["preferred_keywords"].append("{" + field + "}")
            elif field in {
                "codec_atmos",
                "codec_dtsx",
                "video_hdr",
                "video_hdr10",
                "video_hdr10plus",
                "video_hdr10plus_advanced",
                "video_dolby_vision",
                "video_hlg",
                "video_sdr",
            } and value is True:
                target = "keywords" if bool(item.get("required", True)) else "preferred_keywords"
                flat[target].append("{" + field + "}")
        return flat

    @staticmethod
    def _condition_group(field: str, item: dict[str, Any]) -> str:
        """Groupe de contrôles d'une condition simple représentée (voir ``_consumes_condition``)."""
        if field == "type":
            return "type"
        if field in {"resolution", "width", "height"}:
            return field
        if field == "video_flags_hex":
            return "video_flags"
        if field == "flags":
            return "flags"
        if field in {"title", "source_title"}:
            return "title"
        return "keywords" if bool(item.get("required", True)) else "preferred"

    @staticmethod
    def _consumes_condition(field: str, value: Any, item: dict[str, Any]) -> bool:
        """Condition simple représentée par un champ de l'éditeur (sinon conservée telle quelle)."""
        if field in {"type", "width", "height", "video_flags_hex", "title", "source_title"}:
            return True
        if field == "resolution":
            return isinstance(value, dict)
        if field == "flags":
            return item.get("op") in {"missing", "not_exists"}
        return value is True and (field.startswith("flag_") or field in _KEYWORD_MATCH_FIELDS)

    def _condition_expression(self, condition: Any, atom_builder) -> str:
        parsed = self._condition_expression_parts(condition, atom_builder)
        return parsed[0] if parsed else ""

    def _condition_expression_parts(self, condition: Any, atom_builder) -> tuple[str, str] | None:
        if not isinstance(condition, dict):
            return None
        if "all" in condition or "any" in condition:
            op = "all" if "all" in condition else "any"
            raw_items = condition.get(op)
            if not isinstance(raw_items, list) or not raw_items:
                return None
            parts: list[tuple[str, str]] = []
            for item in raw_items:
                parsed = self._condition_expression_parts(item, atom_builder)
                if not parsed:
                    return None
                parts.append(parsed)
            separator = " & " if op == "all" else " | "
            rendered_parts = []
            for text, child_op in parts:
                if op == "all" and child_op == "any":
                    rendered_parts.append(f"({text})")
                else:
                    rendered_parts.append(text)
            return separator.join(rendered_parts), op
        if "not" in condition:
            parsed = self._condition_expression_parts(condition.get("not"), atom_builder)
            if not parsed:
                return None
            text, child_op = parsed
            if child_op in {"all", "any"}:
                return f"!({text})", "not"
            return "!" + text, "not"
        atom = atom_builder(condition)
        if not atom:
            return None
        return self._quote_expression_atom(atom), "leaf"

    @staticmethod
    def _quote_expression_atom(atom: str) -> str:
        text = str(atom or "").strip()
        if not text:
            return ""
        if any(char in text for char in "&|()"):
            escaped = text.replace("\\", "\\\\").replace('"', '\\"')
            return f'"{escaped}"'
        return text

    @staticmethod
    def _condition_required(condition: Any) -> bool:
        if isinstance(condition, dict) and "required" in condition:
            return bool(condition.get("required", False))
        if isinstance(condition, dict):
            for key in ("all", "any"):
                items = condition.get(key)
                if isinstance(items, list):
                    return any(DecisionProfileEditorDialog._condition_required(item) for item in items)
            if "not" in condition:
                return DecisionProfileEditorDialog._condition_required(condition.get("not"))
        return False

    @staticmethod
    def _language_atom(condition: dict[str, Any]) -> str:
        if condition.get("field") in _LANGUAGE_FIELDS and condition.get("op") in {"missing", "not_exists"}:
            return "{none}"
        if condition.get("field") in _LANGUAGE_FIELDS and condition.get("op") == "is":
            return str(condition.get("value") or "")
        return ""

    @staticmethod
    def _codec_atom(condition: dict[str, Any]) -> str:
        if condition.get("field") == "codec" and condition.get("op") in {"missing", "not_exists"}:
            return "{none}"
        if condition.get("field") == "codec" and condition.get("op") == "is":
            return str(condition.get("value") or "")
        return ""

    @staticmethod
    def _title_atom(condition: dict[str, Any]) -> str:
        if condition.get("field") in {"title", "source_title"} and condition.get("op") in {"missing", "not_exists"}:
            return "{none}"
        if condition.get("field") in {"title", "source_title"} and condition.get("op") == "contains":
            return str(condition.get("value") or "")
        return ""

    @staticmethod
    def _flag_atom(condition: dict[str, Any]) -> str:
        field = str(condition.get("field") or "")
        if field == "flags" and condition.get("op") in {"missing", "not_exists"}:
            return "{none}"
        if field.startswith("flag_") and condition.get("value") is True and not bool(condition.get("required", True)):
            return field.removeprefix("flag_")
        return ""

    @staticmethod
    def _keyword_atom(condition: dict[str, Any], *, required: bool) -> str:
        field = str(condition.get("field") or "")
        if field in {
            "codec_atmos",
            "codec_dtsx",
            "video_hdr",
            "video_hdr10",
            "video_hdr10plus",
            "video_hdr10plus_advanced",
            "video_dolby_vision",
            "video_hlg",
            "video_sdr",
        } and condition.get("value") is True and bool(condition.get("required", True)) is required:
            return "{" + field + "}"
        if field.startswith("flag_") and condition.get("value") is True and bool(condition.get("required", True)) is required:
            return "{" + field + "}"
        return ""

    @staticmethod
    def _parse_video_flags(value: Any) -> int:
        try:
            text = str(value or "").strip()
            return int(text, 16 if text.lower().startswith("0x") else 10) if text else 0
        except ValueError:
            return 0

    def _editor_changed(self, *_args) -> None:
        self._store_current_rule()
        self._refresh_preview()

    def _insert_keyword_token(self, keyword: str) -> None:
        target = self.focusWidget()
        if not isinstance(target, QLineEdit) or target not in (
            self._match_language,
            self._match_codec,
            self._match_title,
            self._match_flags,
            self._match_keywords,
            self._action_language,
            self._title_pattern,
            self._action_flags,
            self._action_tag,
        ):
            target = self._title_pattern
        target.insert("{" + keyword + "}")
        target.setFocus()

    def _add_template_rule(self, kind: str) -> None:
        self._store_current_rule()
        index = len(self._rules()) + 1
        rule = self._template_rule(kind, index)
        self._rules().append(rule)
        self._refresh_rule_list()
        self._rule_list.setCurrentRow(len(self._rules()) - 1)
        self._refresh_preview()

    def _template_rule(self, kind: str, index: int) -> dict[str, Any]:
        base = {
            "id": f"{kind}_{index}",
            "label": kind.replace("_", " ").title(),
            "group_id": "audio",
            "tags": [kind],
            "enabled": True,
            "priority": 1000 - index,
            "scope": "best",
            "match": {"all": []},
            "actions": [],
        }
        if kind == "video":
            base.update(group_id="video", label=translate_text("Sélection vidéo"), match={"all": [{"field": "type", "op": "is", "value": "video", "required": True}]}, actions=[{"type": "set_enabled", "value": True}])
        elif kind == "language":
            base.update(label=translate_text("Garder langue"), scope="all", match={"all": [{"field": "language", "op": "is", "value": "fr-FR", "required": True}]}, actions=[{"type": "set_enabled", "value": True}])
        elif kind == "no_commentary":
            base.update(label=translate_text("Exclure commentaire"), scope="all", match={"all": [{"any": [{"field": "source_title", "op": "contains", "value": "comment", "required": True}, {"field": "source_title", "op": "contains", "value": "commentary", "required": True}]}]}, actions=[{"type": "set_enabled", "value": False}])
        elif kind == "rename":
            base.update(label=translate_text("Renommer par pattern"), scope="all", actions=[{"type": "set_title", "pattern": "{lang_name} {codec} {channels} {audio_object}"}])
        elif kind == "flags":
            base.update(label=translate_text("Appliquer flags"), actions=[{"type": "set_flags", "value": {"default": True}}])
        elif kind == "order":
            base.update(group_id="order", label=translate_text("Ordre"), actions=[{"type": "set_order_priority", "value": 1}])
        elif kind == "variant":
            base.update(label=translate_text("Variante audio"), match={"all": [{"field": "type", "op": "is", "value": "audio", "required": True}]}, actions=[{"type": "create_audio_variant", "codec": "ac3", "bitrate_kbps": 640, "title_pattern": "{lang_name} AC3 {channels}"}])
        elif kind == "tag":
            base.update(label=translate_text("Tagger piste"), actions=[{"type": "add_track_tags", "value": ["tag"]}])
        return base

    def _delete_current_rule(self) -> None:
        row = self._rule_list.currentRow()
        if row < 0 or row >= len(self._rules()):
            return
        self._rules().pop(row)
        self._selected_rule_index = -1
        self._refresh_rule_list()
        self._refresh_preview()

    def _move_current_rule(self, delta: int) -> None:
        row = self._rule_list.currentRow()
        new_row = row + delta
        if row < 0 or new_row < 0 or row >= len(self._rules()) or new_row >= len(self._rules()):
            return
        self._store_current_rule()
        rules = self._rules()
        rules[row], rules[new_row] = rules[new_row], rules[row]
        self._reorder_after_move(rules[new_row], rules[row], delta)
        # Priorité changée hors des contrôles : règle rechargée (contrôles et valeurs de référence à jour), sinon la
        # restauration des valeurs non modifiées annulerait l'ajustement.
        self._load_rule(rules[new_row])
        self._selected_rule_index = new_row
        self._refresh_rule_list()
        self._rule_list.setCurrentRow(new_row)
        self._refresh_preview()

    def _reorder_after_move(self, moved: dict[str, Any], neighbor: dict[str, Any], delta: int) -> None:
        """Ordre d'exécution des deux règles échangé, sans conflit possible.

        Les deux règles prennent chacune un niveau de priorité unique, juste sous l'ancien niveau le plus haut des
        deux (au-dessus de toutes les règles qu'elles dominaient) ; les règles plus basses du même groupe de priorité
        sont décalées si la place manque (ordre relatif et égalités conservés). Aucune égalité n'est créée et aucune
        règle ne passe sous une autre qu'elle dominait : un profil valide le reste. Groupes de priorités
        différentes : l'ordre d'exécution suit la priorité des groupes, seule la liste change (message).
        """
        group_priority = {str(group.get("id") or ""): int(group.get("priority") or 0)
                          for group in self._profile.get("groups", []) if isinstance(group, dict)}

        def class_of(rule: dict[str, Any]) -> int:
            return group_priority.get(str(rule.get("group_id") or ""), 0)

        def priority(rule: dict[str, Any]) -> int:
            return int(rule.get("priority") or 0)

        if class_of(moved) != class_of(neighbor):
            self._move_note.setText(translate_text(
                "Règles de groupes différents : l'ordre d'exécution suit la priorité des groupes ; seul l'ordre "
                "affiché change."))
            self._move_note.setVisible(True)
            return
        self._move_note.setVisible(False)
        upper, lower = (neighbor, moved) if delta > 0 else (moved, neighbor)
        top = max(priority(moved), priority(neighbor))
        same = [rule for rule in self._rules()
                if rule is not moved and rule is not neighbor and class_of(rule) == class_of(moved)]
        below = [priority(rule) for rule in same if priority(rule) < top]
        if below:
            missing = 2 - (top - max(below) - 1)
            if missing > 0:
                ceiling = max(below)
                for rule in same:
                    if priority(rule) <= ceiling:
                        rule["priority"] = priority(rule) - missing
        upper["priority"], lower["priority"] = top - 1, top - 2

    def _use_blank_profile(self) -> None:
        self._profile = blank_decision_profile()
        self._selected_rule_index = -1
        self._load_profile_to_ui()
        self._refresh_profile_selector(select_name="")
        self._refresh_rule_list()
        self._refresh_preview()

    def _load_selected_profile(self) -> None:
        name = str(self._profile_selector.currentData() or "").strip()
        if not name:
            return
        profile = self._manager.load(name)
        if not profile:
            QMessageBox.warning(
                self,
                translate_text("Profil introuvable"),
                translate_text("Impossible de charger le profil sélectionné."),
            )
            self._refresh_profile_selector(select_name="")
            return
        self._profile = copy.deepcopy(profile)
        self._selected_rule_index = -1
        self._load_profile_to_ui()
        self._refresh_profile_selector(select_name=name)
        self._refresh_rule_list()
        self._refresh_preview()

    def _delete_selected_profile(self) -> None:
        name = str(self._profile_selector.currentData() or "").strip()
        if not name:
            return
        reply = QMessageBox.question(
            self,
            translate_text("Supprimer profil"),
            translate_text("Supprimer le profil « {name} » ?", name=name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._manager.delete(name)
        if str(self._profile.get("name") or "") == name:
            self._profile = blank_decision_profile()
            self._selected_rule_index = -1
            self._load_profile_to_ui()
            self._refresh_rule_list()
        self._refresh_profile_selector(select_name="")
        self._refresh_preview()

    def _capture_current_config(self) -> None:
        if self._current_config is None:
            QMessageBox.information(self, translate_text("Profil"), translate_text("Aucune configuration à capturer."))
            return
        name = self._name_edit.text().strip() or "Profil capturé"
        output_template = self._output_template_edit.text().strip()
        self._profile = remux_config_to_decision_profile(self._current_config, name=name)
        # La capture porte sur les pistes : le nom de sortie saisi est conservé.
        if output_template:
            self._profile["output_template"] = output_template
        self._selected_rule_index = -1
        self._load_profile_to_ui()
        self._refresh_rule_list()
        self._refresh_preview()

    def _refresh_preview(self) -> None:
        try:
            profile = self.profile()
            validate_decision_profile(profile)
        except Exception as exc:
            self._preview.setPlainText(translate_text("Profil invalide : {err}", err=str(exc)))
            self._output_preview.set_context(None)
            return
        if not self._current_tracks:
            self._preview.setPlainText(translate_text("Aucune source chargée pour la preview."))
            self._output_preview.set_context(None, note=translate_text("Chargez une source pour voir le nom rendu."))
            return
        before = {track.entry_id: copy.deepcopy(track) for track in self._current_tracks}
        tracks = copy.deepcopy(self._current_tracks)
        result = apply_decision_profile(
            profile, tracks, source_index_by_file_id=self._source_index_by_file_id, from_current_state=True,
        )
        self._refresh_output_preview(profile, result.tracks)
        lines = [
            translate_text("Règles appliquées : {count}", count=int(result.report.get("applied_rules", 0) or 0)),
            translate_text("Conflits : {count}", count=len(result.report.get("conflicts", []))),
            translate_text("Écritures résolues : {count}", count=len(result.report.get("resolved_writes", []))),
            translate_text("Écritures ignorées : {count}", count=len(result.report.get("skipped_writes", []))),
            translate_text("Ambiguïtés : {count}", count=len(result.report.get("ambiguous_matches", []))),
            "",
        ]
        for track in result.tracks:
            old = before.get(track.entry_id)
            prefix = f"{track.type_label}{track.mkv_tid} {track.codec}"
            if old is None:
                lines.append(f"+ {prefix} {track.language} {track.title}")
                continue
            changes = []
            if old.enabled != track.enabled:
                changes.append(f"enabled {old.enabled}->{track.enabled}")
            if old.language != track.language:
                changes.append(f"lang {old.language}->{track.language}")
            if old.title != track.title:
                changes.append(f"title '{old.title}' -> '{track.title}'")
            flag_changes = self._flag_change_labels(old, track)
            if flag_changes:
                changes.append("flags " + ", ".join(flag_changes))
            if changes:
                lines.append(f"* {prefix}: " + "; ".join(changes))
        tags = result.report.get("track_tags", {})
        if tags:
            lines.extend(["", translate_text("Tags temporaires :")])
            for entry_id, values in tags.items():
                lines.append(f"- {entry_id[:8]}: {', '.join(values)}")
        self._preview.setPlainText("\n".join(lines).strip())

    def _refresh_output_preview(self, profile: dict[str, Any], tracks: list[TrackEntry]) -> None:
        from core.profiles.decision import profile_variables
        context = self._output_context(tracks, profile_variables(profile)) if self._output_context else None
        note = ""
        if context is None:
            note = translate_text("Chargez une source pour voir le nom rendu.")
        elif not context.get("title"):
            note = translate_text("Sans fiche TMDB, titre, année et épisode restent vides.")
        self._output_preview.set_context(context, note=note)

    @staticmethod
    def _flag_change_labels(old: TrackEntry, new: TrackEntry) -> list[str]:
        labels: list[str] = []
        for name in (
            "enabled",
            "default",
            "forced",
            "hearing_impaired",
            "visual_impaired",
            "original",
            "commentary",
        ):
            attr = "flag_enabled" if name == "enabled" else f"flag_{name}"
            if bool(getattr(old, attr, False)) != bool(getattr(new, attr, False)):
                labels.append(f"{name} {bool(getattr(old, attr, False))}->{bool(getattr(new, attr, False))}")
        return labels

    def _save_profile(self) -> None:
        try:
            profile = self.profile()
            path = self._manager.save(profile)
        except Exception as exc:
            QMessageBox.warning(self, translate_text("Sauvegarde impossible"), str(exc))
            return
        self._profile = profile
        self._refresh_profile_selector(select_name=str(profile.get("name") or ""))
        QMessageBox.information(self, translate_text("Profil sauvegardé"), str(path))
        self.accept()
