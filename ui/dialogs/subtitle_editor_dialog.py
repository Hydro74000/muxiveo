"""Éditeur des répliques ouvert depuis le Synchro Studio : retouches et corrections rendues au brouillon du studio."""
from __future__ import annotations

from typing import Any

from PySide6.QtWidgets import QDialog, QHBoxLayout, QMessageBox, QVBoxLayout, QWidget

from core.i18n import translate_text
from core.subtitles.cue_edits import CuePlan
from core.subtitles.editor_source import EditorSource
from ui.design_system import colors as _C, scale as _scale
from ui.styles import _primary_button, _secondary_button
from ui.widgets.subtitle_editor import SubtitleEditor


class SubtitleEditorDialog(QDialog):
    """``options`` : celles de :meth:`SubtitleEditor.open` ; :attr:`plan` après acceptation."""

    def __init__(self, parent: QWidget | None, source: EditorSource, plan: CuePlan, *, title: str = "",
                 **options: Any) -> None:
        super().__init__(parent)
        self.setWindowTitle(" — ".join(filter(None, (translate_text("Répliques"), title))))
        self.setModal(True)
        self.resize(_scale(1120), _scale(720))
        self.setStyleSheet(f"QDialog{{background:{_C.BG_DEEP};}}")
        self._initial = plan
        layout = QVBoxLayout(self)
        layout.setSpacing(_scale(10))
        self.editor = SubtitleEditor(self)
        layout.addWidget(self.editor, 1)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = _secondary_button(translate_text("Annuler"))
        self.accept_button = _primary_button(translate_text("Valider"))
        self.accept_button.setEnabled(False)
        self.accept_button.clicked.connect(self.accept)
        cancel.clicked.connect(self.reject)
        for button in (cancel, self.accept_button):
            button.setAutoDefault(False)  # Entrée dans un champ (recherche, horaire) ne ferme jamais l'éditeur
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.editor.ready.connect(lambda: self.accept_button.setEnabled(True))
        self.editor.open(source, plan, **options)

    @property
    def plan(self) -> CuePlan:
        return self.editor.plan

    def reject(self) -> None:
        """Échap, « Annuler » ou fermeture : retouches abandonnées après confirmation."""
        if self.plan != self._initial and QMessageBox.question(
                self, translate_text("Répliques"), translate_text("Abandonner les modifications de l'éditeur ?"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        super().reject()

    def done(self, result: int) -> None:
        self.editor.shutdown()
        super().done(result)


__all__ = ["SubtitleEditorDialog"]
