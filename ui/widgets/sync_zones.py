"""Zones de synchro de la frise des répliques : blancs et coupes de la calibration, poignées, dessin.

Un blanc occupe sa durée dans le couloir Cible. Une coupe n'en occupe aucune : repère vertical ; choisie, elle montre
au-dessus du couloir la partie retirée (bande de sa durée, répliques grisées) et ses deux poignées.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRect, Qt
from PySide6.QtGui import QColor, QPainter, QPen

from core.i18n import translate_text
from core.workflows.sync_calibration import SyncCalibration, SyncJunction
from core.workflows.sync_gestures import JunctionHandle
from ui.design_system import colors as _C, scale as _scale
from ui.widgets.timeline_axis import GRAB_PX, TimelineAxis

BLANK, CUT = "blank", "cut"
#: Hauteur (px, avant mise à l'échelle) de la bande d'une coupe choisie.
CUT_BAND_PX = 18
#: Durée (ms) sous laquelle une discontinuité n'est pas montrée (arrondi).
_MIN_ZONE_MS = 0.05


@dataclass(frozen=True)
class SyncZone:
    """Blanc ou coupe, sur l'axe de sortie ; coupe : bande de la durée retirée, à partir de son instant."""
    kind: str
    junction: SyncJunction
    start_ms: float
    end_ms: float


def zones_of(calibration: SyncCalibration) -> list[SyncZone]:
    """Zones de la calibration ; le début rogné ou retiré de la piste n'en est pas une, son blanc oui."""
    zones: list[SyncZone] = []
    for junction in calibration.junctions():
        at = junction.output_ms
        if junction.before is not None and junction.removed_ms > _MIN_ZONE_MS:
            zones.append(SyncZone(CUT, junction, at, at + junction.removed_ms * calibration.stretch_ratio))
        if junction.silence_ms > _MIN_ZONE_MS:
            zones.append(SyncZone(BLANK, junction, at, at + junction.silence_ms))
    return zones


def _fixed_start(zone: SyncZone) -> bool:
    """Bord gauche d'un blanc sans poignée : début de la piste, ou bord commun avec une coupe (le repère de la coupe,
    au même endroit, reste à portée du pointeur)."""
    return zone.junction.before is None or zone.junction.removed_ms > _MIN_ZONE_MS


class SyncZones:
    """Zones affichées, choix de l'une d'elles et recherche sous le pointeur."""

    def __init__(self, axis: TimelineAxis) -> None:
        self._axis = axis
        self.zones: list[SyncZone] = []
        self.selected: SyncZone | None = None
        self._calibration = SyncCalibration.linear(0)

    def set_calibration(self, calibration: SyncCalibration) -> None:
        """Zones recalculées ; le choix reste sur la zone de même nature au même endroit."""
        self._calibration = calibration
        self.zones = zones_of(calibration)
        if self.selected is not None:
            self.select_near(self.selected.kind, self.selected.start_ms)

    def select_near(self, kind: str, start_ms: float) -> None:
        """Zone de cette nature qui commence à cet instant (à la milliseconde), sinon aucune."""
        self.selected = next((zone for zone in self.zones
                              if zone.kind == kind and abs(zone.start_ms - start_ms) <= 1.0), None)

    # ── Géométrie ──────────────────────────────────────────────────────────────────────────────────────────────
    def cut_band(self, zone: SyncZone, lanes: dict[str, QRect]) -> QRect:
        """Bande de la partie retirée : juste au-dessus du couloir Cible, ou en haut de celui-ci sans gouttière."""
        x1, x2 = int(self._axis.x_at_time(zone.start_ms)), int(self._axis.x_at_time(zone.end_ms))
        height, target = _scale(CUT_BAND_PX), lanes["target"]
        top = target.top() - height if "links" in lanes else target.top()
        return QRect(x1, top, max(2, x2 - x1), height)

    def handle_at(self, pos: QPointF, lanes: dict[str, QRect]) -> tuple[SyncZone, JunctionHandle] | None:
        """Poignée sous le pointeur : zone choisie d'abord, puis bords des autres blancs."""
        x, y, reach = pos.x(), pos.y(), _scale(GRAB_PX)
        in_target = lanes["target"].top() <= y < lanes["target"].top() + lanes["target"].height()
        others = [zone for zone in self.zones if zone.kind == BLANK and zone != self.selected]
        for zone in [self.selected, *others] if self.selected is not None else others:
            if zone.kind == CUT:
                band = self.cut_band(zone, lanes)
                if not band.top() <= y < band.top() + band.height():
                    continue
                handles = (JunctionHandle.CUT_START, JunctionHandle.CUT_END)
            elif in_target:
                handles = (JunctionHandle.BLANK_START, JunctionHandle.BLANK_END)
            else:
                continue
            x1, x2 = self._axis.x_at_time(zone.start_ms), self._axis.x_at_time(zone.end_ms)
            near = [(abs(edge - x), edge, handle) for edge, handle in zip((x1, x2), handles)
                    if abs(edge - x) <= reach and not (handle is JunctionHandle.BLANK_START and _fixed_start(zone))]
            if near:
                # Zone étroite : le côté du pointeur départage les deux poignées.
                if len(near) == 2:
                    return zone, handles[0] if x < (x1 + x2) / 2 else handles[1]
                return zone, near[0][2]
        return None

    def zone_at(self, pos: QPointF, lanes: dict[str, QRect]) -> SyncZone | None:
        """Repère ou bande d'une coupe, puis blanc, sous le pointeur."""
        x, y = pos.x(), pos.y()
        if self.selected is not None and self.selected.kind == CUT:
            band = self.cut_band(self.selected, lanes)
            if band.left() <= x <= band.left() + band.width() and band.top() <= y < band.top() + band.height():
                return self.selected
        target = lanes["target"]
        if not target.top() <= y < target.top() + target.height():
            return None
        near = [(abs(self._axis.x_at_time(zone.start_ms) - x), rank) for rank, zone in enumerate(self.zones)
                if zone.kind == CUT and abs(self._axis.x_at_time(zone.start_ms) - x) <= _scale(GRAB_PX)]
        if near:
            return self.zones[min(near)[1]]
        moment = self._axis.time_at_x(x)
        return next((zone for zone in self.zones if zone.kind == BLANK and zone.start_ms <= moment < zone.end_ms), None)

    def label(self, zone: SyncZone) -> str:
        """Durée de la zone, en temps de sortie."""
        seconds = (zone.end_ms - zone.start_ms) / 1000.0
        return f"{'−' if zone.kind == CUT else '+'}{seconds:.3f}".rstrip("0").rstrip(".,") + " s"

    def tooltip(self, zone: SyncZone) -> str:
        length = self.label(zone)[1:]
        if zone.kind == CUT:
            return translate_text("Coupe de {length} : clic pour la choisir, bords de la partie retirée à glisser, "
                                  "corps pour la déplacer, Suppr pour la retirer.", length=length)
        if zone.junction.before is None:
            return translate_text("Blanc de {length} au début de la piste : bord droit à glisser.", length=length)
        return translate_text("Blanc de {length} : bords à glisser pour l'allonger ou le raccourcir, corps pour le "
                              "déplacer, Suppr pour le retirer.", length=length)

    # ── Dessin ─────────────────────────────────────────────────────────────────────────────────────────────────
    def paint(self, painter: QPainter, lanes: dict[str, QRect], removed: Iterable[tuple[float, float, str]]) -> None:
        """Blancs et repères de coupe ; ``removed`` : répliques (début, fin sur la cible, texte) grisées dans la bande
        de la coupe choisie."""
        target = lanes["target"]
        start, end = self._axis.visible_range()
        for zone in self.zones:
            chosen = zone == self.selected
            if zone.kind == BLANK:
                if zone.end_ms < start or zone.start_ms > end:
                    continue
                self._paint_blank(painter, zone, target, chosen)
            elif start <= zone.start_ms <= end or chosen:
                self._paint_cut(painter, zone, target)
        if self.selected is not None and self.selected.kind == CUT:
            self._paint_removed(painter, self.selected, lanes, removed)

    def _paint_blank(self, painter: QPainter, zone: SyncZone, target: QRect, chosen: bool) -> None:
        x1, x2 = int(self._axis.x_at_time(zone.start_ms)), int(self._axis.x_at_time(zone.end_ms))
        rect = QRect(x1, target.top() + 1, max(2, x2 - x1), target.height() - 2)
        base = QColor(_C.OK)
        fill = QColor(base)
        fill.setAlpha(70 if chosen else 32)
        painter.fillRect(rect, fill)
        painter.setPen(QPen(base, _scale(2.0 if chosen else 1.0)))
        for x in (rect.left(), rect.left() + rect.width()):
            painter.drawLine(x, rect.top(), x, rect.bottom())
        shown = rect.intersected(QRect(0, rect.top(), target.width(), rect.height()))
        text = self.label(zone)
        if painter.fontMetrics().horizontalAdvance(text) + _scale(6) <= shown.width():
            painter.drawText(shown, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom, text)

    def _paint_cut(self, painter: QPainter, zone: SyncZone, target: QRect) -> None:
        x = int(self._axis.x_at_time(zone.start_ms))
        painter.setPen(QPen(QColor(_C.ERROR), _scale(3.0 if zone == self.selected else 2.0)))
        painter.drawLine(x, target.top(), x, target.bottom())
        painter.drawText(x + _scale(4), target.bottom() - _scale(2), self.label(zone))

    def _paint_removed(self, painter: QPainter, zone: SyncZone, lanes: dict[str, QRect],
                       removed: Iterable[tuple[float, float, str]]) -> None:
        band = self.cut_band(zone, lanes)
        painter.fillRect(band, QColor(_C.BG_PANEL))
        fill = QColor(_C.ERROR)
        fill.setAlpha(60)
        painter.fillRect(band, fill)
        ratio, donor = self._calibration.stretch_ratio, zone.junction.donor_ms
        for start, end, text in removed:
            left = max(zone.start_ms, zone.start_ms + (start - donor) * ratio)
            right = min(zone.end_ms, zone.start_ms + (end - donor) * ratio)
            if right <= left:
                continue
            x1, x2 = int(self._axis.x_at_time(left)), int(self._axis.x_at_time(right))
            box = QRect(x1, band.top() + 2, max(2, x2 - x1), band.height() - 4)
            grey = QColor(_C.TEXT_DIM)
            grey.setAlpha(90)
            painter.fillRect(box, grey)
            painter.setPen(QColor(_C.TEXT_SEC))
            inner = box.adjusted(_scale(2), 0, -_scale(2), 0).intersected(QRect(0, box.top(), band.right() + 1, box.height()))
            if inner.width() > _scale(20):
                painter.drawText(inner, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                                 painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, inner.width()))
        painter.setPen(QPen(QColor(_C.ERROR), _scale(3.0)))
        for x in (band.left(), band.left() + band.width()):
            painter.drawLine(x, band.top(), x, band.bottom())
