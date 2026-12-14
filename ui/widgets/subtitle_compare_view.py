"""Vue de comparaison des répliques du Synchro Studio (mode sous-titres).

Couloirs, de haut en bas : **Audio** (enveloppe, masquable), **Référence** (répliques à leurs temps), gouttière des
**liens** (début de la référence ↔ début de la cible placée), **Cible** (répliques placées par la calibration ``R``
morceau par morceau, ``R.source_intervals`` : coupes, silences et cadence suivis, chaque morceau garde son
``cue_id``), graduations, puis la **barre de densité** de toute la fenêtre (répliques, jonctions, écarts > 120 ms,
jonctions à relire ; clic = saut).

Écart d'un couple lisible sans la couleur : ≤ 1 image = trait plein fin (OK), ≤ 120 ms = tireté (avertissement),
au-delà = trait épais (erreur) ; réplique sans couple : hachures et bordure pointillée ; plus de 60 liens visibles :
seuls ceux dont l'écart dépasse une image. Axe partagé : :mod:`ui.widgets.timeline_axis` (Ctrl+molette jusqu'à
5 min visibles). Signaux émis par la vue seule : le studio les consomme (lot A9).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from PySide6.QtCore import QEvent, QLineF, QPoint, QPointF, QRect, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QContextMenuEvent, QFont, QHelpEvent, QMouseEvent, QPainter, QPen, QWheelEvent
from PySide6.QtWidgets import QApplication, QToolTip, QWidget

from core.i18n import translate_text
from core.subtitles.cues import SubtitleCue
from core.subtitles.match import CueId, CuePair
from core.workflows.sync_calibration import SyncCalibration
from ui.design_system import colors as _C, font_px as _font_px, scale as _scale
from ui.widgets.timeline_axis import TICKS_BAND_PX, TimelineAxis, choose_long_time_step, format_time_tick
from ui.widgets.waveform_view import column_peaks

#: Hauteurs des couloirs (px, avant mise à l'échelle).
AUDIO_LANE_PX, REFERENCE_LANE_PX, LINKS_LANE_PX, TARGET_LANE_PX, DENSITY_BAR_PX = 44, 52, 24, 56, 12
#: Largeur (px) sous laquelle le texte d'une réplique est masqué.
TEXT_MIN_PX = 26
#: Écart (ms) au-delà duquel un lien est épais (erreur) ; en deçà et au-delà d'une image : tireté.
LINK_WARN_MS = 120.0
#: Liens visibles au-delà desquels seuls les écarts supérieurs à une image sont tracés.
MAX_VISIBLE_LINKS = 60
#: Durées visibles extrêmes (ms) : 2 s à 5 min.
MIN_VISIBLE_MS, MAX_VISIBLE_MS = 2_000.0, 300_000.0
#: Marge (ms) après la dernière réplique dans la fenêtre.
WINDOW_TAIL_MS = 5_000.0
#: Durée d'image par défaut (ms, 23,976 i/s), remplacée par celle de la vidéo de sortie.
DEFAULT_FRAME_MS = 1001.0 / 24.0
#: Tolérance (px) du pointeur autour d'une réplique ou d'un lien.
_HIT_PX = 3


def link_style(delta_ms: float, frame_ms: float) -> str:
    """Motif d'un lien d'après l'écart : ``fine`` (≤ 1 image), ``dashed`` (≤ 120 ms), ``thick`` (au-delà)."""
    magnitude = abs(delta_ms)
    if magnitude <= frame_ms:
        return "fine"
    return "dashed" if magnitude <= LINK_WARN_MS else "thick"


@dataclass(frozen=True)
class TargetPiece:
    """Morceau joué d'une réplique cible : instants de sortie (axe du studio) et instant source de son début."""

    cue_id: CueId
    out_start_ms: float
    out_end_ms: float
    source_ms: float


@dataclass(frozen=True)
class CompareHit:
    """Élément sous le pointeur : couloir (``audio``, ``reference``, ``links``, ``target``, ``ticks``,
    ``density``), réplique et couple éventuels."""

    lane: str
    cue: SubtitleCue | None = None
    pair: CuePair | None = None


def _identified(cues: Sequence[SubtitleCue]) -> list[SubtitleCue]:
    """Répliques triées, identifiant de rang posé quand la lecture n'en donne pas (comme l'appariement)."""
    from dataclasses import replace

    ordered = sorted(cues, key=lambda cue: (cue.start_ms, cue.end_ms))
    return [cue if cue.cue_id is not None else replace(cue, cue_id=("", index)) for index, cue in enumerate(ordered)]


def _cue_label(cue: SubtitleCue) -> str:
    return " / ".join(cue.lines) if cue.lines else cue.text.replace("\n", " / ")


class SubtitleCompareView(QWidget):
    """Frise des répliques de référence et de la cible placée, liens des couples et barre de densité."""

    #: Couloir Cible glissé puis relâché : décalage voulu (ms, positif = cible plus tard).
    shift_dragged = Signal(float)
    #: Clic sur une réplique : son couple (``None`` : clic hors couple).
    pair_selected = Signal(object)
    #: Double-clic sur une réplique appariée : son couple.
    pair_activated = Signal(object)
    #: Clic droit : instant (ms), position globale (QPoint), couple sous le pointeur ou ``None``.
    context_requested = Signal(float, object, object)
    #: Clic dans la barre de densité : instant visé (ms), centré dans la vue.
    jumped = Signal(float)

    def __init__(self, parent: QWidget | None = None, *, reference_label: str | None = None,
                 target_label: str | None = None) -> None:
        super().__init__(parent)
        self.reference_label = reference_label or translate_text("Référence")
        self.target_label = target_label or translate_text("Cible")
        self.axis = TimelineAxis(self, step_for=choose_long_time_step)
        self.axis.set_visible_limits(MIN_VISIBLE_MS, MAX_VISIBLE_MS)
        self._reference: list[SubtitleCue] = []
        self._target: list[SubtitleCue] = []
        self._calibration = SyncCalibration.linear(0)
        self._pieces: tuple[TargetPiece, ...] = ()
        self._pairs: tuple[CuePair, ...] = ()
        self._pair_of_reference: dict[CueId, CuePair] = {}
        self._pair_of_target: dict[CueId, CuePair] = {}
        self._reference_by_id: dict[CueId, SubtitleCue] = {}
        self._target_by_id: dict[CueId, SubtitleCue] = {}
        self._selected: CuePair | None = None
        self._review_ranges: tuple[tuple[float, float], ...] = ()
        self.frame_ms: float = DEFAULT_FRAME_MS
        self._audio: Any = None
        self._audio_rate: int = 16000
        self._audio_origin_ms: float = 0.0
        self._audio_visible: bool = False
        self._window_fixed = False
        # Geste en cours : "target" (glisser de la cible), "pan" (axe), None ; aperçu du glisser de la cible.
        self._press_kind: str | None = None
        self._press_pos = QPointF()
        self._press_time_ms = 0.0
        self._dragging = False
        self._drag_shift_ms = 0.0
        self.setMouseTracking(True)
        self.setMinimumHeight(self._total_height())

    # ── Données ────────────────────────────────────────────────────────────────────────────────────────────────
    def set_cues(self, reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue]) -> None:
        """Répliques de référence (axe du studio) et de la cible (axe source de la cible), identifiants posés."""
        self._reference = _identified(reference)
        self._target = _identified(target)
        self._reference_by_id = {cue.cue_id: cue for cue in self._reference if cue.cue_id is not None}
        self._target_by_id = {cue.cue_id: cue for cue in self._target if cue.cue_id is not None}
        self._place_target()
        self._fit_window(grow_only=False)
        self.update()

    def set_calibration(self, calibration: SyncCalibration | None) -> None:
        """Calibration ``R`` de la cible vers l'axe du studio (``None`` : aucun décalage)."""
        self._calibration = calibration if calibration is not None else SyncCalibration.linear(0)
        self._place_target()
        self.axis.set_junctions([(start, index) for start, _end, index in self._calibration.output_ranges() if index])
        self._fit_window(grow_only=True)
        self.update()

    def set_pairs(self, pairs: Sequence[CuePair]) -> None:
        """Couples (fixes : leurs écarts suivent la calibration courante) ; sélection gardée si son couple reste."""
        self._pairs = tuple(pairs)
        self._pair_of_reference = {cue_id: pair for pair in self._pairs for cue_id in pair.reference_ids}
        self._pair_of_target = {cue_id: pair for pair in self._pairs for cue_id in pair.target_ids}
        if self._selected is not None and self._selected not in self._pairs:
            self._selected = None
        self.update()

    def set_selected_pair(self, pair: CuePair | None) -> None:
        self._selected = pair if pair in self._pairs else None
        self.update()

    @property
    def selected_pair(self) -> CuePair | None:
        return self._selected

    def set_review_ranges(self, ranges: Sequence[tuple[float, float]]) -> None:
        """Jonctions à relire (plages sur l'axe du studio)."""
        self._review_ranges = tuple((float(a), float(b)) for a, b in ranges)
        self.update()

    def set_frame_duration_ms(self, frame_ms: float) -> None:
        """Durée d'une image de la vidéo de sortie (seuil « ≤ 1 image » des liens)."""
        self.frame_ms = float(frame_ms) if frame_ms and frame_ms > 0 else DEFAULT_FRAME_MS
        self.update()

    def set_audio(self, samples: Any, sample_rate: int = 16000, origin_ms: float = 0.0) -> None:
        """Enveloppe audio du couloir Audio (``origin_ms`` : instant du premier échantillon) ; affichée."""
        self._audio = samples
        self._audio_rate = max(1, int(sample_rate))
        self._audio_origin_ms = float(origin_ms)
        self.set_audio_visible(samples is not None and len(samples) > 0)

    def set_audio_visible(self, visible: bool) -> None:
        self._audio_visible = bool(visible)
        self.setMinimumHeight(self._total_height())
        self.update()

    @property
    def audio_visible(self) -> bool:
        return self._audio_visible

    def set_window(self, start_ms: float, duration_ms: float) -> None:
        """Fenêtre imposée par l'appelant (sinon : de 0 à la dernière réplique + 5 s)."""
        self._window_fixed = True
        self.axis.set_window(start_ms, max(float(duration_ms), MIN_VISIBLE_MS))

    def set_playhead_pos_ms(self, pos_ms: float | None) -> None:
        self.axis.set_playhead(pos_ms)

    def _place_target(self) -> None:
        pieces = [TargetPiece(cue.cue_id, a, b, source)
                  for cue in self._target if cue.cue_id is not None
                  for a, b, source in self._calibration.source_intervals(cue.start_ms, cue.end_ms)]
        self._pieces = tuple(sorted(pieces, key=lambda piece: (piece.out_start_ms, piece.out_end_ms)))

    def _fit_window(self, *, grow_only: bool) -> None:
        if self._window_fixed:
            return
        ends = [cue.end_ms for cue in self._reference] + [piece.out_end_ms for piece in self._pieces]
        duration = max(MIN_VISIBLE_MS, (max(ends) if ends else 0.0) + WINDOW_TAIL_MS)
        if grow_only and duration <= self.axis.window_duration_ms:
            return
        self.axis.set_window(0.0, duration)

    # ── Lecture de l'état (tests, studio) ──────────────────────────────────────────────────────────────────────
    def target_pieces(self) -> tuple[TargetPiece, ...]:
        """Morceaux joués de la cible, triés par début de sortie."""
        return self._pieces

    def is_matched(self, side: str, cue_id: CueId) -> bool:
        """Vrai si la réplique (``reference`` ou ``target``) appartient à un couple."""
        return cue_id in (self._pair_of_reference if side == "reference" else self._pair_of_target)

    def pair_delta_ms(self, pair: CuePair) -> float | None:
        """Écart du couple sous la calibration courante : début de la cible placée − début de la référence
        (``None`` : référence inconnue ou cible plus jouée)."""
        starts = [self._reference_by_id[cue_id].start_ms for cue_id in pair.reference_ids
                  if cue_id in self._reference_by_id]
        target_ids = set(pair.target_ids)
        placed = [piece.out_start_ms for piece in self._pieces if piece.cue_id in target_ids]
        if not starts or not placed:
            return None
        return min(placed) - min(starts)

    def visible_links(self) -> list[tuple[CuePair, str]]:
        """Liens tracés et leur motif : couples dont le lien croise la plage visible ; au-delà de
        :data:`MAX_VISIBLE_LINKS`, seuls les écarts supérieurs à une image."""
        width = self.width()
        links: list[tuple[CuePair, str]] = []
        for pair in self._pairs:
            ends = self._link_ends(pair)
            if ends is None:
                continue
            x_ref, x_target, delta = ends
            if max(x_ref, x_target) < 0 or min(x_ref, x_target) > width:
                continue
            links.append((pair, link_style(delta + self._drag_shift_ms, self.frame_ms)))
        if len(links) > MAX_VISIBLE_LINKS:
            links = [(pair, style) for pair, style in links if style != "fine"]
        return links

    def density_marks(self) -> dict[str, list[Any]]:
        """Repères de la barre de densité (instants ou plages, ms) : débuts des répliques de référence et des
        morceaux de la cible, jonctions, couples d'écart > 120 ms (début de la référence), jonctions à relire."""
        large = []
        for pair in self._pairs:
            delta = self.pair_delta_ms(pair)
            if delta is not None and abs(delta) > LINK_WARN_MS:
                large.append(min(self._reference_by_id[cue_id].start_ms for cue_id in pair.reference_ids
                                 if cue_id in self._reference_by_id))
        return {
            "reference": [cue.start_ms for cue in self._reference],
            "target": [piece.out_start_ms for piece in self._pieces],
            "junctions": [time for time, _index in self.axis.junctions],
            "large_deltas": large,
            "review": list(self._review_ranges),
        }

    # ── Géométrie ──────────────────────────────────────────────────────────────────────────────────────────────
    def _total_height(self) -> int:
        lanes = REFERENCE_LANE_PX + LINKS_LANE_PX + TARGET_LANE_PX + TICKS_BAND_PX + DENSITY_BAR_PX
        return _scale(lanes + (AUDIO_LANE_PX if self._audio_visible else 0))

    def lane_rects(self) -> dict[str, QRect]:
        """Rectangles des couloirs, de haut en bas ; la hauteur restante va aux couloirs de répliques."""
        width, height = self.width(), self.height()
        spare = max(0, height - self._total_height())
        rects: dict[str, QRect] = {}
        y = 0
        layout = [("audio", AUDIO_LANE_PX, 0.0)] if self._audio_visible else []
        layout += [("reference", REFERENCE_LANE_PX, 0.4), ("links", LINKS_LANE_PX, 0.2),
                   ("target", TARGET_LANE_PX, 0.4), ("ticks", TICKS_BAND_PX, 0.0), ("density", DENSITY_BAR_PX, 0.0)]
        for name, base, share in layout:
            lane_height = _scale(base) + int(spare * share)
            rects[name] = QRect(0, y, width, lane_height)
            y += lane_height
        return rects

    def _frise_height(self) -> int:
        return self.lane_rects()["density"].top()

    def _link_ends(self, pair: CuePair) -> tuple[float, float, float] | None:
        delta = self.pair_delta_ms(pair)
        if delta is None:
            return None
        ref_start = min(self._reference_by_id[cue_id].start_ms for cue_id in pair.reference_ids
                        if cue_id in self._reference_by_id)
        return (self.axis.x_at_time(ref_start), self.axis.x_at_time(ref_start + delta + self._drag_shift_ms),
                delta)

    def hit(self, pos: QPointF | QPoint) -> CompareHit:
        """Couloir, réplique et couple sous ``pos``."""
        x, y = float(pos.x()), float(pos.y())
        lane = next((name for name, rect in self.lane_rects().items() if rect.top() <= y <= rect.bottom()), "")
        tolerance = _scale(_HIT_PX) * self.axis.visible_duration_ms / max(1, self.width())
        moment = self.axis.time_at_x(x)
        if lane == "reference":
            cue = self._cue_at(self._reference, moment, tolerance)
            return CompareHit(lane, cue, self._pair_of_reference.get(cue.cue_id) if cue and cue.cue_id else None)
        if lane == "target":
            piece = min((piece for piece in self._pieces
                         if piece.out_start_ms - tolerance <= moment <= piece.out_end_ms + tolerance),
                        key=lambda piece: abs(piece.out_start_ms - moment), default=None)
            if piece is None:
                return CompareHit(lane)
            return CompareHit(lane, self._target_by_id.get(piece.cue_id), self._pair_of_target.get(piece.cue_id))
        if lane == "links":
            rect = self.lane_rects()["links"]
            ratio = (y - rect.top()) / max(1, rect.height())
            best: tuple[float, CuePair] | None = None
            for pair, _style in self.visible_links():
                ends = self._link_ends(pair)
                assert ends is not None
                distance = abs(ends[0] + (ends[1] - ends[0]) * ratio - x)
                if distance <= _scale(_HIT_PX) + 1 and (best is None or distance < best[0]):
                    best = (distance, pair)
            return CompareHit(lane, None, best[1] if best else None)
        return CompareHit(lane)

    @staticmethod
    def _cue_at(cues: Sequence[SubtitleCue], moment: float, tolerance: float) -> SubtitleCue | None:
        return min((cue for cue in cues if cue.start_ms - tolerance <= moment <= cue.end_ms + tolerance),
                   key=lambda cue: abs(cue.start_ms - moment), default=None)

    def tooltip_text(self, pos: QPointF | QPoint) -> str:
        """Info-bulle : texte complet, horaires (axe du studio) et écart du couple, ou « Non appariée »."""
        found = self.hit(pos)
        if found.cue is None:
            return ""
        cue = found.cue
        if found.lane == "reference":
            title, start, end = self.reference_label, cue.start_ms, cue.end_ms
        else:
            spans = [piece for piece in self._pieces if piece.cue_id == cue.cue_id]
            title = self.target_label
            start = min((piece.out_start_ms for piece in spans), default=cue.start_ms)
            end = max((piece.out_end_ms for piece in spans), default=cue.end_ms)
        lines = [f"{title}  {format_time_tick(start, True)} → {format_time_tick(end, True)}", cue.text]
        delta = self.pair_delta_ms(found.pair) if found.pair is not None else None
        if delta is not None:
            lines.append(translate_text("Écart : {delta} ms", delta=f"{delta:+.0f}"))
        elif found.pair is None:
            lines.append(translate_text("Non appariée"))
        return "\n".join(lines)

    # ── Évènements ─────────────────────────────────────────────────────────────────────────────────────────────
    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.ToolTip and isinstance(event, QHelpEvent):
            text = self.tooltip_text(event.pos())
            if text:
                QToolTip.showText(event.globalPos(), text, self)
            else:
                QToolTip.hideText()
                event.ignore()
            return True
        return super().event(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if not self.axis.wheel(event):
            super().wheelEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        pos = event.position()
        rects = self.lane_rects()
        if rects["density"].contains(pos.toPoint()):
            self._jump_to(self.axis.start_time_ms + pos.x() / max(1, self.width()) * self.axis.window_duration_ms)
            event.accept()
            return
        self._press_pos, self._dragging = QPointF(pos), False
        if rects["target"].contains(pos.toPoint()):
            self._press_kind, self._press_time_ms = "target", self.axis.time_at_x(pos.x())
        else:
            self._press_kind = "pan"
            self.axis.press(event.button(), pos)
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        if self._press_kind == "target":
            if (pos - self._press_pos).manhattanLength() >= QApplication.startDragDistance():
                self._dragging = True
            if self._dragging:
                self._drag_shift_ms = self.axis.time_at_x(pos.x()) - self._press_time_ms
                self.update()
            event.accept()
            return
        if self._press_kind == "pan":
            if (pos - self._press_pos).manhattanLength() >= QApplication.startDragDistance():
                self._dragging = True
            self.axis.move(pos)
            event.accept()
            return
        if self.lane_rects()["target"].contains(pos.toPoint()):
            self.setCursor(Qt.CursorShape.SizeHorCursor)
            return
        if not self.axis.move(pos):
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton or self._press_kind is None:
            super().mouseReleaseEvent(event)
            return
        kind, dragged = self._press_kind, self._dragging
        self._press_kind, self._dragging = None, False
        if kind == "pan":
            self.axis.release(event.button())
        if kind == "target" and dragged:
            shift, self._drag_shift_ms = self._drag_shift_ms, 0.0
            self.update()
            if abs(shift) > 1e-9:
                self.shift_dragged.emit(round(shift, 3))
        elif not dragged:
            pair = self.hit(self._press_pos).pair
            if pair is not None or self._selected is not None:
                self._selected = pair
                self.update()
                self.pair_selected.emit(pair)
        event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseDoubleClickEvent(event)
            return
        self._press_kind = None
        pair = self.hit(event.position()).pair
        if pair is not None:
            self._selected = pair
            self.update()
            self.pair_activated.emit(pair)
        event.accept()

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        self.context_requested.emit(self.axis.time_at_x(event.pos().x()), event.globalPos(), self.hit(event.pos()).pair)
        event.accept()

    def _jump_to(self, moment_ms: float) -> None:
        """Instant centré dans la vue (clic dans la barre de densité)."""
        self.axis.set_pan_offset_ms(moment_ms - self.axis.start_time_ms - self.axis.visible_duration_ms / 2)
        self.jumped.emit(float(moment_ms))

    # ── Dessin ─────────────────────────────────────────────────────────────────────────────────────────────────
    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        width = self.width()
        rects = self.lane_rects()
        frise = self._frise_height()
        painter.fillRect(self.rect(), QColor(_C.BG_DEEP))
        for name in ("audio", "links"):
            if name in rects:
                painter.fillRect(rects[name], QColor(_C.BG_PANEL))
        self.axis.paint_grid(painter, width, frise)
        self._paint_review_ranges(painter, frise)
        if "audio" in rects:
            self._paint_audio(painter, rects["audio"])
        font = QFont()
        font.setPixelSize(_font_px(9))
        painter.setFont(font)
        self._paint_reference(painter, rects["reference"])
        self._paint_target(painter, rects["target"])
        self._paint_links(painter, rects["links"])
        self.axis.paint_section(painter, width, frise)
        self.axis.paint_junctions(painter, frise)
        self._paint_lane_labels(painter, rects)
        self.axis.paint_playhead(painter, width, frise)
        self._paint_density(painter, rects["density"])

    def _paint_review_ranges(self, painter: QPainter, height: int) -> None:
        fill = QColor(_C.WARN)
        fill.setAlpha(40)
        for start, end in self._review_ranges:
            x1, x2 = int(self.axis.x_at_time(start)), int(self.axis.x_at_time(end))
            if x2 >= 0 and x1 <= self.width():
                painter.fillRect(QRect(x1, 0, max(2, x2 - x1), height - _scale(TICKS_BAND_PX)), fill)

    def _paint_audio(self, painter: QPainter, rect: QRect) -> None:
        if self._audio is None or len(self._audio) == 0:
            return
        start, end = self.axis.visible_range()
        peaks = column_peaks(self._audio, self._audio_rate, self._audio_origin_ms, start, end, rect.width())
        if len(peaks) == 0:
            return
        top = max(float(max(peaks)), 1e-4)
        middle, amplitude = rect.center().y(), rect.height() * 0.42
        color = QColor(_C.WAVE_REF)
        color.setAlpha(150)
        painter.setPen(QPen(color, _scale(1.0)))
        painter.drawLines([QLineF(x, middle - peaks[x] / top * amplitude, x, middle + peaks[x] / top * amplitude)
                           for x in range(rect.width())])

    def _box_style(self, painter: QPainter, color: str, matched: bool, selected: bool) -> None:
        """Remplissage plein (apparié) ou hachuré à bordure pointillée (sans couple) ; couple choisi souligné."""
        base = QColor(color)
        fill = QColor(base)
        fill.setAlpha(80 if matched else 150)
        brush = QBrush(fill, Qt.BrushStyle.SolidPattern if matched else Qt.BrushStyle.BDiagPattern)
        pen = QPen(QColor(_C.TEXT_PRI) if selected else base, _scale(2.0 if selected else 1.0))
        pen.setStyle(Qt.PenStyle.SolidLine if matched else Qt.PenStyle.DotLine)
        painter.setPen(pen)
        painter.setBrush(brush)

    def _box_rect(self, start_ms: float, end_ms: float, lane: QRect) -> QRect:
        x1, x2 = int(self.axis.x_at_time(start_ms)), int(self.axis.x_at_time(end_ms))
        pad = _scale(5)
        return QRect(x1, lane.top() + pad, max(_scale(3), x2 - x1), lane.height() - 2 * pad)

    def _draw_cue_content(self, painter: QPainter, rect: QRect, cue: SubtitleCue) -> None:
        """Texte élidé de la réplique (masqué sous :data:`TEXT_MIN_PX`) ; phase B : vignette bitmap à sa place."""
        if rect.width() < _scale(TEXT_MIN_PX):
            return
        painter.setPen(QColor(_C.TEXT_PRI))
        inner = rect.adjusted(_scale(3), 0, -_scale(3), 0)
        font = painter.font()
        font.setItalic(cue.italic)
        painter.setFont(font)
        painter.drawText(inner, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                         painter.fontMetrics().elidedText(_cue_label(cue), Qt.TextElideMode.ElideRight, inner.width()))
        font.setItalic(False)
        painter.setFont(font)

    def _paint_reference(self, painter: QPainter, lane: QRect) -> None:
        start, end = self.axis.visible_range()
        for cue in self._reference:
            if cue.end_ms < start or cue.start_ms > end or cue.cue_id is None:
                continue
            pair = self._pair_of_reference.get(cue.cue_id)
            self._box_style(painter, _C.WAVE_REF, pair is not None, pair is not None and pair == self._selected)
            rect = self._box_rect(cue.start_ms, cue.end_ms, lane)
            painter.drawRoundedRect(rect, _scale(3), _scale(3))
            self._draw_cue_content(painter, rect, cue)

    def _paint_target(self, painter: QPainter, lane: QRect) -> None:
        start, end = self.axis.visible_range()
        shift = self._drag_shift_ms
        widest: dict[CueId, QRect] = {}
        for piece in self._pieces:
            if piece.out_end_ms + shift < start or piece.out_start_ms + shift > end:
                continue
            pair = self._pair_of_target.get(piece.cue_id)
            self._box_style(painter, _C.ACCENT, pair is not None, pair is not None and pair == self._selected)
            rect = self._box_rect(piece.out_start_ms + shift, piece.out_end_ms + shift, lane)
            painter.drawRoundedRect(rect, _scale(3), _scale(3))
            if piece.cue_id not in widest or rect.width() > widest[piece.cue_id].width():
                widest[piece.cue_id] = rect
        for cue_id, rect in widest.items():
            self._draw_cue_content(painter, rect, self._target_by_id[cue_id])

    def _paint_links(self, painter: QPainter, lane: QRect) -> None:
        colors = {"fine": _C.OK, "dashed": _C.WARN, "thick": _C.ERROR}
        widths = {"fine": 1.0, "dashed": 1.4, "thick": 2.6}
        for pair, style in self.visible_links():
            ends = self._link_ends(pair)
            assert ends is not None
            pen = QPen(QColor(colors[style]), _scale(widths[style] + (1.0 if pair == self._selected else 0.0)))
            pen.setStyle(Qt.PenStyle.DashLine if style == "dashed" else Qt.PenStyle.SolidLine)
            painter.setPen(pen)
            painter.drawLine(QLineF(ends[0], lane.top(), ends[1], lane.bottom()))

    def _paint_lane_labels(self, painter: QPainter, rects: dict[str, QRect]) -> None:
        font = QFont()
        font.setPixelSize(_font_px(9))
        font.setBold(True)
        painter.setFont(font)
        labels = [("audio", translate_text("Audio"), _C.TEXT_SEC), ("reference", self.reference_label, _C.WAVE_REF),
                  ("target", self.target_label, _C.ACCENT)]
        for name, text, color in labels:
            if name not in rects:
                continue
            painter.setPen(QColor(color))
            painter.drawText(rects[name].left() + _scale(6), rects[name].top() + _scale(11), f"● {text}")

    def _paint_density(self, painter: QPainter, rect: QRect) -> None:
        """Toute la fenêtre : répliques (haut : référence, bas : cible), écarts > 120 ms, jonctions, zones à relire,
        plage visible encadrée."""
        painter.fillRect(rect, QColor(_C.BG_PANEL))
        span = max(1e-9, self.axis.window_duration_ms)
        width = max(1, rect.width())

        def x_of(moment: float) -> int:
            return int((moment - self.axis.start_time_ms) / span * width)

        marks = self.density_marks()
        review = QColor(_C.WARN)
        review.setAlpha(90)
        for start, end in marks["review"]:
            painter.fillRect(QRect(x_of(start), rect.top(), max(2, x_of(end) - x_of(start)), rect.height()), review)
        half = rect.height() // 2
        for key, top, color in (("reference", rect.top(), _C.WAVE_REF), ("target", rect.top() + half, _C.ACCENT)):
            pen = QColor(color)
            pen.setAlpha(140)
            painter.setPen(pen)
            painter.drawLines([QLineF(x_of(moment), top, x_of(moment), top + half) for moment in marks[key]])
        painter.setPen(QPen(QColor(_C.ERROR), _scale(1.5)))
        painter.drawLines([QLineF(x_of(moment), rect.top(), x_of(moment), rect.bottom()) for moment in
                           marks["large_deltas"]])
        painter.setPen(QPen(QColor(_C.SYNC_CUT), _scale(2.0)))
        painter.drawLines([QLineF(x_of(moment), rect.top(), x_of(moment), rect.bottom()) for moment in
                           marks["junctions"]])
        start, end = self.axis.visible_range()
        painter.setPen(QPen(QColor(_C.BORDER_LT), _scale(1.0)))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(QRect(x_of(start), rect.top(), max(2, x_of(end) - x_of(start)), rect.height() - 1))
