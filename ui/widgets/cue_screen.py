"""Écran des répliques pendant une écoute : référence au-dessus de la cible, comme la sortie les affichera. Sous-titres
image : image de la vidéo de sortie (≤ 200 px de haut) avec les images des sous-titres incrustées à leur place."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from PySide6.QtCore import QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import QSizePolicy, QWidget

from core.i18n import translate_text
from core.subtitles.cues import SubtitleCue
from core.workflows.listen_video import fitted, overlay_rect
from ui.design_system import colors as _C, font_px as _font_px, scale as _scale
from ui.widgets.subtitle_pairs_view import cue_text

#: Hauteur (px, avant mise à l'échelle) : une ligne par piste ; écran vidéo des sous-titres image.
HEIGHT_PX = 52
VIDEO_HEIGHT_PX = 200
#: Côtés affichés en mode vidéo.
SIDES = ("both", "target", "reference")


class CueScreen(QWidget):
    """Deux lignes : répliques de la référence et de la cible affichées à un instant de la sortie. Italiques rendues ;
    réplique placée en haut de l'image : « ▲ ». Mode vidéo (:meth:`set_video_mode`) : image courante de l'extrait
    (noire sans vidéo ou avant son départ), images des sous-titres incrustées, texte d'une piste texte en légende ;
    piste image convertie : image d'origine, et texte prévu au bord opposé."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(_scale(HEIGHT_PX))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._cues: tuple[tuple[SubtitleCue, ...], tuple[SubtitleCue, ...]] = ((), ())
        self.has_reference = True
        #: Pistes image converties en texte (référence, cible).
        self.converted = (False, False)
        #: Images des sous-titres (``ui.widgets.subtitle_images.SubtitleImages``).
        self.images: Any = None
        self.video_mode = False
        self.side = "both"
        self._frame: QImage | None = None
        self._display: tuple[int, int] | None = None
        self._message = ""

    def sizeHint(self) -> QSize:
        return QSize(_scale(400), self.height())

    def set_video_mode(self, enabled: bool) -> None:
        """Écran vidéo (sous-titres image) ou lignes de texte ; image courante effacée."""
        self.video_mode = enabled
        self._frame = None
        self.setFixedHeight(_scale(VIDEO_HEIGHT_PX if enabled else HEIGHT_PX))
        self.update()

    def set_video(self, display: tuple[int, int] | None, message: str = "") -> None:
        """Taille affichée de la vidéo de l'extrait (``None`` : aucune, image noire au format du plan) et message
        (vidéo indisponible…)."""
        self._display, self._message, self._frame = display, message, None
        self.update()

    def set_frame(self, image: QImage | None) -> None:
        """Image courante de l'extrait (``None`` ou vide : noire)."""
        self._frame = image if image is not None and not image.isNull() else None
        self.update()

    def set_side(self, side: str) -> None:
        self.side = side if side in SIDES else "both"
        self.update()

    def show_cues(self, reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue]) -> None:
        cues = (tuple(reference), tuple(target))
        if cues != self._cues:
            self._cues = cues
            self.update()

    @property
    def texts(self) -> tuple[str, str]:
        """Textes affichés (référence, cible)."""
        return cue_text(self._cues[0]), cue_text(self._cues[1])

    def shown_sides(self) -> list[tuple[SubtitleCue, ...]]:
        """Répliques montrées en mode vidéo (côté choisi ; sans référence : la cible)."""
        return [self._cues[side] for side in self._sides()]

    def _sides(self) -> list[int]:
        if not self.has_reference or self.side == "target":
            return [1]
        return [0] if self.side == "reference" else [0, 1]

    def picture_rect(self) -> QRectF:
        """Image affichée (vidéo ajustée sans déformation, sinon plan des sous-titres)."""
        frame = self._display or self._plane() or (16, 9)
        x, y, width, height = fitted(frame, (self.width(), self.height()))
        return QRectF(x, y, width, height)

    def _plane(self) -> tuple[int, int] | None:
        for cues in self._cues:
            for cue in cues:
                found = self.images.overlay(cue.image) if self.images is not None and cue.image else None
                if found is not None:
                    return found[3]
        return None

    def paintEvent(self, _event: object) -> None:
        painter = QPainter(self)
        if self.video_mode:
            self._paint_video(painter)
        else:
            self._paint_text(painter)
        painter.end()

    def _paint_video(self, painter: QPainter) -> None:
        painter.fillRect(self.rect(), QColor(_C.VIDEO_BG))
        picture = self.picture_rect()
        if self._frame is not None:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawImage(picture, self._frame)
        captions: dict[bool, list[SubtitleCue]] = {True: [], False: []}  # au haut de l'image, au bas
        for side in self._sides():
            for cue in self._cues[side]:
                found = self.images.overlay(cue.image) if self.images is not None and cue.image else None
                if found is not None:
                    image, x, y, plane = found
                    left, top, width, height = overlay_rect((x, y, image.width(), image.height()), plane,
                                                            (picture.x(), picture.y(), picture.width(), picture.height()))
                    painter.drawImage(QRectF(left, top, width, height), image)
                if self.converted[side]:
                    if cue.text:
                        captions[cue.position != "top"].append(cue)
                elif cue.image is None:
                    captions[cue.position == "top"].append(cue)
        font = QFont(self.font())
        font.setPixelSize(max(_font_px(13), round(picture.height() * 0.06)))
        painter.setFont(font)
        room = picture.toRect().adjusted(_scale(8), _scale(6), -_scale(8), -_scale(6))
        for top_edge, shown in captions.items():
            if shown:
                edge = Qt.AlignmentFlag.AlignTop if top_edge else Qt.AlignmentFlag.AlignBottom
                self._paint_caption(painter, room, int(Qt.AlignmentFlag.AlignHCenter | edge | Qt.TextFlag.TextWordWrap),
                                    "\n".join(cue_text([cue], "\n") for cue in shown))
        if self._message:
            font.setPixelSize(_font_px(10))
            painter.setFont(font)
            painter.setPen(QColor(_C.WARN))
            painter.drawText(self.rect().adjusted(_scale(6), _scale(4), -_scale(6), 0),
                             int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop), self._message)

    @staticmethod
    def _paint_caption(painter: QPainter, room: QRect, flags: int, text: str) -> None:
        """Texte cerné de noir : lisible sur une image claire."""
        edge = max(1, _scale(1))
        painter.setPen(QColor(_C.VIDEO_BG))
        for x in (-edge, 0, edge):
            for y in (-edge, 0, edge):
                if x or y:
                    painter.drawText(room.translated(x, y), flags, text)
        painter.setPen(QColor(_C.VIDEO_TEXT))
        painter.drawText(room, flags, text)

    def _paint_text(self, painter: QPainter) -> None:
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
