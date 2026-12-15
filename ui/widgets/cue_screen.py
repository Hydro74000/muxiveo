"""Écran des répliques pendant une écoute : référence au-dessus de la cible, comme la sortie les affichera."""
from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import QSizePolicy, QWidget

from core.i18n import translate_text
from core.subtitles.cues import SubtitleCue
from ui.design_system import colors as _C, font_px as _font_px, scale as _scale
from ui.widgets.subtitle_pairs_view import cue_text

#: Hauteur (px, avant mise à l'échelle) : une ligne par piste.
HEIGHT_PX = 52


class CueScreen(QWidget):
    """Deux lignes : répliques de la référence et de la cible affichées à un instant de la sortie. Italiques rendues ;
    réplique placée en haut de l'image : « ▲ »."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(_scale(HEIGHT_PX))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._cues: tuple[tuple[SubtitleCue, ...], tuple[SubtitleCue, ...]] = ((), ())
        self.has_reference = True

    def sizeHint(self) -> QSize:
        return QSize(_scale(400), _scale(HEIGHT_PX))

    def show_cues(self, reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue]) -> None:
        cues = (tuple(reference), tuple(target))
        if cues != self._cues:
            self._cues = cues
            self.update()

    @property
    def texts(self) -> tuple[str, str]:
        """Textes affichés (référence, cible)."""
        return cue_text(self._cues[0]), cue_text(self._cues[1])

    def paintEvent(self, _event: object) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(_C.BG_DEEP))
        rows = [(translate_text("Cible"), self._cues[1], _C.ACCENT)]
        if self.has_reference:
            rows.insert(0, (translate_text("Référence"), self._cues[0], _C.WAVE_REF))
        height, margin = self.height() // len(rows), _scale(8)
        for number, (label, cues, color) in enumerate(rows):
            row = QRect(margin, number * height, self.width() - 2 * margin, height)
            font = QFont(self.font())
            font.setPixelSize(_font_px(10))
            painter.setFont(font)
            painter.setPen(QColor(color))
            painter.drawText(row, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)
            if not cues:
                continue
            font.setPixelSize(_font_px(14))
            font.setItalic(all(cue.italic for cue in cues))
            painter.setFont(font)
            painter.setPen(QColor(_C.TEXT_PRI))
            side = _scale(80)  # même retrait des deux côtés : texte centré sur l'écran
            room = row.adjusted(side, 0, -side, 0)
            text = ("▲ " if all(cue.position == "top" for cue in cues) else "") + cue_text(cues)
            painter.drawText(room, Qt.AlignmentFlag.AlignCenter,
                             painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, room.width()))
        painter.end()
