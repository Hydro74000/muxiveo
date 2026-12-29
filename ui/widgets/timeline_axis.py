"""Axe temporel partagé des vues du Synchro Studio (forme d'onde, répliques) : zoom, défilement, conversion
abscisse ↔ instant, grille graduée, section éditée, jonctions, tête de lecture et leurs signaux.

L'axe ne dessine rien de lui-même : la vue hôte appelle ses méthodes ``paint_*`` dans son ``paintEvent`` et lui
confie la molette et la souris (``wheel``, ``press``, ``move``, ``release``), qui rendent vrai quand l'évènement
est consommé. Instants en millisecondes sur l'axe de sortie de la vue.
"""
from __future__ import annotations

import math

from typing import Callable

from PySide6.QtCore import QObject, QPointF, QRect, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPen, QWheelEvent
from PySide6.QtWidgets import QWidget

from ui.design_system import colors as _C, font_px as _font_px, scale as _scale

#: Distance (px) sous laquelle un bord de section ou une jonction est « attrapé » à la souris.
GRAB_PX = 6
#: Hauteur (px, avant mise à l'échelle) de la bande des graduations, en bas de la vue.
TICKS_BAND_PX = 16
#: Facteurs de zoom : bornes, pas des boutons, pas de la molette.
MIN_ZOOM, MAX_ZOOM = 1.0, 400.0
BUTTON_ZOOM_STEP, WHEEL_ZOOM_STEP = 1.5, 1.25
#: Durée d'une fenêtre sans données (ms).
DEFAULT_WINDOW_MS = 20000.0


def format_time_tick(ms: float, is_subsecond: bool) -> str:
    """Libellé d'une graduation (heures seulement si besoin ; millisecondes pour un pas inférieur à la seconde)."""
    # Instant arrondi à la milliseconde avant décomposition (1999,8 ms → 00:02.000, jamais 00:01.1000).
    total_ms = int(round(max(0.0, ms)))
    hours, rest = divmod(total_ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, millis = divmod(rest, 1000)
    if is_subsecond:
        if hours > 0:
            return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"
        return f"{minutes:02d}:{seconds:02d}.{millis:03d}"
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    if minutes > 0:
        return f"{minutes:02d}:{seconds:02d}"
    return f"{seconds}s"


def parse_time_ms(text: str) -> float | None:
    """Convertit « hh:mm:ss.mmm », « mm:ss » ou « ss.s » en millisecondes."""
    parts = text.strip().replace(",", ".").split(":")
    if not parts or len(parts) > 3 or not all(parts):
        return None
    try:
        values = [float(part) for part in parts]
    except ValueError:
        return None
    if any(v < 0 for v in values) or any(v >= 60 for v in values[1:]):
        return None
    seconds = 0.0
    for value in values:
        seconds = seconds * 60 + value
    return seconds * 1000.0


def choose_time_step(dur_ms: float) -> tuple[float, bool]:
    """Pas de la grille (ms) pour une durée visible, et s'il est inférieur à la seconde."""
    if dur_ms >= 10000:
        return 2000.0, False
    if dur_ms >= 4000:
        return 1000.0, False
    if dur_ms >= 1500:
        return 500.0, True
    if dur_ms >= 600:
        return 200.0, True
    if dur_ms >= 200:
        return 50.0, True
    if dur_ms >= 60:
        return 20.0, True
    if dur_ms >= 20:
        return 5.0, True
    return 1.0, True


def choose_long_time_step(dur_ms: float) -> tuple[float, bool]:
    """Pas de la grille d'une vue qui montre jusqu'à plusieurs minutes : au-delà de 30 s visibles, 5 à 30 s ;
    en deçà, :func:`choose_time_step`."""
    for threshold_ms, step_ms in ((180_000, 30_000.0), (90_000, 15_000.0), (60_000, 10_000.0), (30_000, 5_000.0)):
        if dur_ms >= threshold_ms:
            return step_ms, False
    return choose_time_step(dur_ms)


class TimelineAxis(QObject):
    """État et interactions de l'axe temporel d'une vue hôte (largeur lue sur l'hôte, redessin demandé à l'hôte)."""

    #: Zoom changé : facteur, décalage (ms).
    zoom_changed = Signal(float, float)
    #: Défilement changé : décalage, durée visible, durée de la fenêtre (ms).
    pan_changed = Signal(float, float, float)
    #: Section déplacée à la souris : début, fin (ms).
    section_changed = Signal(float, float)

    def __init__(self, host: QWidget, *,
                 step_for: Callable[[float], tuple[float, bool]] = choose_time_step) -> None:
        super().__init__(host)
        self._host = host
        self._step_for = step_for
        # Durées visibles extrêmes (ms) ; None : zoom de 1 (fenêtre entière) à MAX_ZOOM.
        self.min_visible_ms: float | None = None
        self.max_visible_ms: float | None = None
        self.start_time_ms: float = 0.0
        self.window_duration_ms: float = DEFAULT_WINDOW_MS
        self.zoom_factor: float = MIN_ZOOM
        self.pan_offset_ms: float = 0.0
        # Section en cours d'édition et nature : "cut" (coupe) ou "silence".
        self.section: tuple[float, float] | None = None
        self.section_kind: str = "cut"
        # Jonctions de la calibration : (instant, index du segment).
        self.junctions: tuple[tuple[float, int], ...] = ()
        self.playhead_ms: float | None = None
        self._drag_edge: int | None = None
        self._is_dragging: bool = False
        self._drag_start_x: float = 0.0
        self._drag_start_pan: float = 0.0

    # ── Géométrie ──────────────────────────────────────────────────────────────────────────────────────────────
    @property
    def visible_duration_ms(self) -> float:
        return self.window_duration_ms / max(1.0, self.zoom_factor)

    def visible_range(self) -> tuple[float, float]:
        """Début et fin (ms) de la plage visible."""
        start = self.start_time_ms + self.pan_offset_ms
        return start, start + self.visible_duration_ms

    def time_at_x(self, x: float) -> float:
        """Instant (ms) sous l'abscisse ``x``."""
        return self.start_time_ms + self.pan_offset_ms + x / max(1, self._host.width()) * self.visible_duration_ms

    def x_at_time(self, time_ms: float) -> float:
        return (time_ms - self.start_time_ms - self.pan_offset_ms) / self.visible_duration_ms * self._host.width()

    def set_window(self, start_time_ms: float, duration_ms: float, *, keep_visible: bool = False) -> None:
        """Fenêtre affichée (début, durée en ms) ; zoom et décalage ramenés dans leurs nouvelles limites, début de
        la plage visible conservé (défilement inchangé, borné). ``keep_visible`` : durée visible conservée (bornée)
        plutôt que le facteur de zoom."""
        visible_ms = self.visible_duration_ms
        self.start_time_ms = float(start_time_ms)
        self.window_duration_ms = float(duration_ms)
        if keep_visible and visible_ms > 0:
            # Facteur recalculé appliqué exactement : la tolérance du zoom interactif laisserait dériver la durée
            # visible au fil de petits changements de fenêtre.
            self.set_zoom(self.window_duration_ms / visible_ms, center_ratio=0.0, exact=True)
        else:
            self.set_zoom(self.zoom_factor, center_ratio=0.0)
        self.set_pan_offset_ms(self.pan_offset_ms)
        # Origine seule changée (zoom et décalage identiques) : les instants affichés changent quand même.
        self._host.update()

    def set_visible_limits(self, min_ms: float | None, max_ms: float | None) -> None:
        """Durée visible bornée (ms) : au plus ``max_ms`` (zoom minimal relevé d'autant), au moins ``min_ms``."""
        self.min_visible_ms = float(min_ms) if min_ms else None
        self.max_visible_ms = float(max_ms) if max_ms else None
        self.set_zoom(self.zoom_factor)

    def zoom_bounds(self) -> tuple[float, float]:
        """Facteurs de zoom admis pour la fenêtre courante (durées visibles extrêmes comprises)."""
        low = MIN_ZOOM if self.max_visible_ms is None else max(MIN_ZOOM, self.window_duration_ms / self.max_visible_ms)
        high = MAX_ZOOM if self.min_visible_ms is None else self.window_duration_ms / self.min_visible_ms
        return low, max(low, high)

    # ── Zoom et défilement ─────────────────────────────────────────────────────────────────────────────────────
    def set_zoom(self, zoom_factor: float, center_ratio: float = 0.5, *, exact: bool = False) -> None:
        """Zoom borné ; l'instant sous ``center_ratio`` (0 = bord gauche, 1 = bord droit) reste en place.
        ``exact`` : facteur appliqué dès qu'il diffère (sans la tolérance du zoom interactif)."""
        low, high = self.zoom_bounds()
        new_zoom = max(low, min(high, float(zoom_factor)))
        if new_zoom == self.zoom_factor:
            return
        # Tolérance réservée à un facteur déjà admis : hors bornes (fenêtre agrandie), il est toujours ramené.
        if not exact and abs(new_zoom - self.zoom_factor) < 1e-4 and low <= self.zoom_factor <= high:
            return
        old_visible_ms = self.visible_duration_ms
        new_visible_ms = self.window_duration_ms / new_zoom
        t_fixed = self.pan_offset_ms + center_ratio * old_visible_ms
        new_pan = t_fixed - center_ratio * new_visible_ms
        max_pan = max(0.0, self.window_duration_ms - new_visible_ms)
        self.pan_offset_ms = max(0.0, min(max_pan, new_pan))
        self.zoom_factor = new_zoom
        self.zoom_changed.emit(self.zoom_factor, self.pan_offset_ms)
        self.pan_changed.emit(self.pan_offset_ms, self.visible_duration_ms, self.window_duration_ms)
        self._host.update()

    def zoom_in(self, center_ratio: float = 0.5) -> None:
        self.set_zoom(self.zoom_factor * BUTTON_ZOOM_STEP, center_ratio)

    def zoom_out(self, center_ratio: float = 0.5) -> None:
        self.set_zoom(self.zoom_factor / BUTTON_ZOOM_STEP, center_ratio)

    def reset_zoom(self) -> None:
        self.set_zoom(self.zoom_bounds()[0], 0.5)
        self.set_pan_offset_ms(0.0)

    def set_pan_offset_ms(self, offset_ms: float) -> None:
        max_pan = max(0.0, self.window_duration_ms - self.visible_duration_ms)
        new_pan = max(0.0, min(max_pan, float(offset_ms)))
        if abs(new_pan - self.pan_offset_ms) > 1e-3:
            self.pan_offset_ms = new_pan
            self.pan_changed.emit(self.pan_offset_ms, self.visible_duration_ms, self.window_duration_ms)
            self._host.update()

    def begin_pan(self, x: float) -> None:
        """Défilement à la main commencé à l'abscisse ``x`` (curseur main fermée)."""
        self._drag_start_x = x
        self._drag_start_pan = self.pan_offset_ms
        self._is_dragging = True
        self._host.setCursor(Qt.CursorShape.ClosedHandCursor)

    def pan_to(self, x: float) -> None:
        """Défilement à la main : l'instant saisi suit l'abscisse ``x``."""
        dt_ms = -(x - self._drag_start_x) * (self.visible_duration_ms / max(1, self._host.width()))
        self.set_pan_offset_ms(self._drag_start_pan + dt_ms)

    def end_pan(self) -> None:
        self._is_dragging = False
        self._host.setCursor(self._idle_cursor())

    @property
    def is_panning(self) -> bool:
        return self._is_dragging

    @property
    def can_pan(self) -> bool:
        """Vrai si la fenêtre dépasse la durée visible (défilement possible)."""
        return self.zoom_factor > 1.0

    def _idle_cursor(self) -> Qt.CursorShape:
        return Qt.CursorShape.OpenHandCursor if self.can_pan else Qt.CursorShape.ArrowCursor

    # ── Section, jonctions, tête ───────────────────────────────────────────────────────────────────────────────
    def set_section(self, start_ms: float | None, end_ms: float | None = None) -> None:
        if start_ms is None or end_ms is None:
            self.section = None
        else:
            start, end = sorted((float(start_ms), float(end_ms)))
            self.section = (start, end)
        self._host.update()

    def set_section_kind(self, kind: str) -> None:
        self.section_kind = "silence" if kind == "silence" else "cut"
        self._host.update()

    def set_junctions(self, junctions: list[tuple[float, int]] | tuple[tuple[float, int], ...]) -> None:
        self.junctions = tuple((float(t), int(index)) for t, index in junctions)
        self._host.update()

    def junction_near(self, x: float) -> int | None:
        """Index du segment dont la jonction est sous l'abscisse ``x``, sinon None."""
        near = [(abs(self.x_at_time(t) - x), index) for t, index in self.junctions]
        near = [item for item in near if item[0] <= _scale(GRAB_PX)]
        return min(near)[1] if near else None

    def section_edge_near(self, x: float) -> int | None:
        """Bord de la section (0 = début, 1 = fin) sous l'abscisse ``x``, sinon None."""
        if self.section is None:
            return None
        distances = [abs(self.x_at_time(edge) - x) for edge in self.section]
        best = min(range(2), key=lambda i: distances[i])
        return best if distances[best] <= _scale(GRAB_PX) else None

    def set_playhead(self, pos_ms: float | None) -> None:
        self.playhead_ms = float(pos_ms) if pos_ms is not None else None
        self._host.update()

    # ── Molette et souris ──────────────────────────────────────────────────────────────────────────────────────
    def wheel(self, event: QWheelEvent) -> bool:
        """Ctrl/Cmd + molette : zoom autour du pointeur ; molette seule (zoomé) : défilement horizontal."""
        mods = event.modifiers()
        is_zoom = bool(mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier))
        angle_y = event.angleDelta().y()
        angle_x = event.angleDelta().x()
        if is_zoom:
            if angle_y != 0:
                ratio = max(0.0, min(1.0, event.position().x() / max(1, self._host.width())))
                factor = WHEEL_ZOOM_STEP if angle_y > 0 else (1.0 / WHEEL_ZOOM_STEP)
                self.set_zoom(self.zoom_factor * factor, center_ratio=ratio)
                event.accept()
                return True
        else:
            delta = angle_x if angle_x != 0 else -angle_y
            if delta != 0 and self.can_pan:
                dt_ms = (delta / 120.0) * (self.visible_duration_ms * 0.12)
                self.set_pan_offset_ms(self.pan_offset_ms + dt_ms)
                event.accept()
                return True
        return False

    def press(self, button: Qt.MouseButton, pos: QPointF) -> bool:
        """Bouton gauche : bord de section saisi, sinon défilement à la main."""
        if button != Qt.MouseButton.LeftButton:
            return False
        edge = self.section_edge_near(pos.x())
        if edge is not None:
            self._drag_edge = edge
            return True
        self.begin_pan(pos.x())
        return True

    def move(self, pos: QPointF) -> bool:
        """Bord de section suivi (bords croisés : l'autre prend le relais), défilement, sinon curseur de survol."""
        if self._drag_edge is not None and self.section is not None:
            bounds = list(self.section)
            bounds[self._drag_edge] = self.time_at_x(pos.x())
            start, end = bounds
            if end - start < 1.0:
                self._drag_edge = 1 - self._drag_edge
                start, end = sorted(bounds)
            self.section = (start, max(end, start + 1.0))
            self.section_changed.emit(*self.section)
            self._host.update()
            return True
        if not self._is_dragging:
            near_edge = self.section_edge_near(pos.x()) is not None
            self._host.setCursor(Qt.CursorShape.SizeHorCursor if near_edge else self._idle_cursor())
            return False
        self.pan_to(pos.x())
        return True

    def release(self, button: Qt.MouseButton) -> bool:
        if button != Qt.MouseButton.LeftButton:
            return False
        if self._drag_edge is not None:
            self._drag_edge = None
            return True
        if self._is_dragging:
            self.end_pan()
            return True
        return False

    # ── Dessin ─────────────────────────────────────────────────────────────────────────────────────────────────
    def paint_grid(self, painter: QPainter, w: int, h: int) -> None:
        """Grille verticale pointillée et graduations libellées dans la bande du bas."""
        t_start_ms, t_end_ms = self.visible_range()
        step_ms, is_subsec = self._step_for(self.visible_duration_ms)
        pen_grid = QPen(QColor(_C.BORDER))
        pen_grid.setStyle(Qt.PenStyle.DotLine)
        font_tick = QFont()
        font_tick.setPixelSize(_font_px(9))
        font_tick.setBold(True)
        painter.setFont(font_tick)
        cur_tick = math.floor(t_start_ms / step_ms) * step_ms
        while cur_tick <= t_end_ms + step_ms:
            x = int((cur_tick - t_start_ms) / self.visible_duration_ms * w)
            if 0 <= x <= w:
                painter.setPen(pen_grid)
                painter.drawLine(x, 0, x, h - _scale(TICKS_BAND_PX))
                painter.setPen(QColor(_C.BORDER_LT))
                painter.drawLine(x, h - _scale(14), x, h)
                painter.setPen(QColor(_C.TEXT_DIM))
                painter.drawText(x + _scale(3), h - _scale(3), format_time_tick(cur_tick, is_subsec))
            cur_tick += step_ms

    def paint_section(self, painter: QPainter, w: int, h: int) -> None:
        """Section éditée : coupe (rouge) ou silence inséré (vert), bords à glisser."""
        if self.section is None:
            return
        x1 = int(self.x_at_time(self.section[0]))
        x2 = int(self.x_at_time(self.section[1]))
        if x2 < 0 or x1 > w:
            return
        base = QColor(_C.OK if self.section_kind == "silence" else _C.ERROR)
        fill = QColor(base)
        fill.setAlpha(55)
        painter.fillRect(QRect(x1, 0, max(1, x2 - x1), h - _scale(TICKS_BAND_PX)), fill)
        painter.setPen(QPen(base, _scale(2.0)))
        for x_edge in (x1, x2):
            painter.drawLine(x_edge, 0, x_edge, h - _scale(TICKS_BAND_PX))

    def paint_junctions(self, painter: QPainter, h: int) -> None:
        """Jonctions visibles : trait mixte et numéro du segment qui reprend, avec son instant."""
        if not self.junctions:
            return
        t_start_ms, t_end_ms = self.visible_range()
        pen_junction = QPen(QColor(_C.SYNC_CUT))
        pen_junction.setStyle(Qt.PenStyle.DashDotLine)
        pen_junction.setWidthF(_scale(1.8))
        font_cut = QFont()
        font_cut.setPixelSize(_font_px(9))
        font_cut.setBold(True)
        painter.setFont(font_cut)
        for t_junction, index in self.junctions:
            if not t_start_ms <= t_junction <= t_end_ms:
                continue
            x_cut = int(self.x_at_time(t_junction))
            painter.setPen(pen_junction)
            painter.drawLine(x_cut, 0, x_cut, h)
            painter.setPen(QColor(_C.SYNC_CUT))
            painter.drawText(x_cut + _scale(4), _scale(16), f"✂ {index + 1} ({format_time_tick(t_junction, True)})")

    def paint_playhead(self, painter: QPainter, w: int, h: int) -> None:
        """Tête de lecture : trait vertical et triangle en haut."""
        if self.playhead_ms is None:
            return
        t_start_ms, _t_end_ms = self.visible_range()
        x_play = int((self.playhead_ms - t_start_ms) / self.visible_duration_ms * w)
        if not 0 <= x_play <= w:
            return
        painter.setPen(QPen(QColor(255, 220, 50, 240), _scale(1.5)))
        painter.drawLine(x_play, 0, x_play, h)
        path = QPainterPath()
        head_w = _scale(5)
        head_h = _scale(6)
        path.moveTo(x_play - head_w, 0)
        path.lineTo(x_play + head_w, 0)
        path.lineTo(x_play, head_h)
        path.closeSubpath()
        painter.setBrush(QBrush(QColor(255, 220, 50, 240)))
        painter.drawPath(path)
