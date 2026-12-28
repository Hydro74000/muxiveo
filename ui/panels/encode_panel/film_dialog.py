"""ui/panels/encode_panel/film_dialog.py — fenêtre « Améliorations MVO-Film » du panneau Encodage.

Mise en page seule : les réglages (cases, listes) et leur logique appartiennent au panneau, qui rouvre la même fenêtre.
Grisé : sans effet pour l'instant. Barré : impossible ici, avec la raison en infobulle.
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QStandardItemModel
from PySide6.QtWidgets import QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from ui.design_system import font_px as _font_px, scale as _scale
from ui.panels.encode_panel.theme import _C, _primary_button, _secondary_button, _separator


def radio_style() -> str:
    side = _scale(14)
    return (
        f"QRadioButton {{ color: {_C.TEXT_PRI}; font-size: {_font_px(12)}px; font-weight: 600; spacing: {_scale(8)}px; "
        "background: transparent; }"
        f"QRadioButton::indicator {{ width: {side}px; height: {side}px; border-radius: {side // 2 + 1}px; "
        f"border: 1px solid {_C.CHECKBOX_BORDER}; background: {_C.CHECKBOX_BG}; }}"
        f"QRadioButton::indicator:hover {{ border-color: {_C.ACCENT}; }}"
        f"QRadioButton::indicator:checked {{ border-color: {_C.ACCENT}; background: qradialgradient(cx:0.5, cy:0.5, "
        f"radius:0.5, fx:0.5, fy:0.5, stop:0 {_C.ACCENT}, stop:0.55 {_C.ACCENT}, stop:0.62 {_C.CHECKBOX_BG}, "
        f"stop:1 {_C.CHECKBOX_BG}); }}"
        f"QRadioButton::indicator:disabled {{ border-color: {_C.BORDER}; background: {_C.BG_DEEP}; }}"
        f"QRadioButton:disabled {{ color: {_C.TEXT_DIM}; }}"
    )


def set_available(widget: QWidget, available: bool, tooltip: str) -> None:
    """Option possible ou non ici : grisée **et barrée** sinon ; ``tooltip`` : aide, ou raison du refus."""
    widget.setEnabled(available)
    font = widget.font()
    font.setStrikeOut(not available)
    widget.setFont(font)
    widget.setToolTip(tooltip)


def set_item_available(combo: QComboBox, row: int, available: bool, tooltip: str) -> None:
    """Même règle pour une entrée de liste."""
    model = combo.model()
    item = model.item(row) if isinstance(model, QStandardItemModel) else None
    if item is None:
        return
    item.setEnabled(available)
    font = QFont(combo.font())
    font.setStrikeOut(not available)
    item.setFont(font)
    item.setToolTip(tooltip)


class FilmEnhancementsDialog(QDialog):
    """Image (automatique, manuelle, inchangée) et fluidité ; ``Annuler`` : au panneau de rétablir les réglages."""

    def __init__(self, parent: QWidget, *, notice: QWidget, automatic: Sequence[QWidget], manual: Sequence[QWidget],
                 untouched: QWidget, motion: Sequence[QWidget]) -> None:
        super().__init__(parent)
        self.setWindowTitle("Améliorations MVO-Film")
        self.setModal(True)
        self.setStyleSheet(f"QDialog{{background:{_C.BG_DEEP};}}")
        root = QVBoxLayout(self)
        root.setContentsMargins(*(_scale(20),) * 4)
        root.setSpacing(_scale(14))
        root.addWidget(notice)

        image, box = self._section("Image")
        for head, *details in (automatic, manual, (untouched,)):
            box.addWidget(head)
            for detail in details:
                line = QHBoxLayout()
                line.setContentsMargins(_scale(26), 0, 0, 0)
                line.addWidget(detail)
                box.addLayout(line)
            if head is not untouched:
                box.addSpacing(_scale(4))
        root.addWidget(image)

        fluidity, box = self._section("Fluidité")
        for widget in motion:
            box.addWidget(widget)
        root.addWidget(fluidity)

        root.addStretch()
        root.addWidget(_separator())
        buttons = QHBoxLayout()
        buttons.addStretch()
        self.cancel_button = _secondary_button("Annuler", raised=True)
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.clicked.connect(self.reject)
        self.ok_button = _primary_button("Valider", height=30)
        self.ok_button.setDefault(True)
        self.ok_button.clicked.connect(self.accept)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.ok_button)
        root.addLayout(buttons)

        dim = f"QComboBox:disabled{{color:{_C.TEXT_DIM};}}"
        for combo in self.findChildren(QComboBox):
            combo.setStyleSheet(combo.styleSheet() + dim)

    def _section(self, title: str) -> tuple[QFrame, QVBoxLayout]:
        frame = QFrame()
        frame.setObjectName("filmSection")
        frame.setStyleSheet(f"QFrame#filmSection{{background:{_C.BG_CARD};border:1px solid {_C.BORDER};"
                            f"border-radius:{_scale(8)}px;}}")
        box = QVBoxLayout(frame)
        box.setContentsMargins(_scale(16), _scale(12), _scale(16), _scale(14))
        box.setSpacing(_scale(8))
        label = QLabel(title)
        label.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:{_font_px(11)}px;font-weight:700;background:transparent;")
        label.setAlignment(Qt.AlignmentFlag.AlignLeft)
        box.addWidget(label)
        return frame, box


__all__ = ["FilmEnhancementsDialog", "radio_style", "set_available", "set_item_available"]
