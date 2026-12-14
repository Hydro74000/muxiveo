"""Widget de visualisation et de superposition d'enveloppes audio haute précision avec zoom et défilement."""
from __future__ import annotations

from types import ModuleType
from typing import Any

try:
    import numpy as _numpy
except ImportError:
    np: ModuleType | None = None
else:
    np = _numpy

from PySide6.QtCore import QLineF, QRect, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QMouseEvent, QPainter, QPainterPath, QPen, QWheelEvent
from PySide6.QtWidgets import QWidget

from core.i18n import translate_text
from ui.design_system import colors as _C, font_px as _font_px, scale as _scale
from ui.widgets.timeline_axis import TimelineAxis, format_time_tick

def _alpha(color: str, alpha: int) -> QColor:
    """Couleur du thème avec transparence."""
    qcolor = QColor(color)
    qcolor.setAlpha(alpha)
    return qcolor


def column_peaks(raw_samples: Any, sample_rate: int, origin_ms: float, t_start_ms: float, t_end_ms: float,
                 width_px: int) -> Any:
    """Crête d'amplitude (maximum absolu) de chaque colonne de pixels sur [t_start_ms, t_end_ms] ; ``origin_ms`` :
    instant du premier échantillon ; zéros hors des échantillons."""
    if np is None:
        return []
    if len(raw_samples) == 0 or width_px <= 0:
        return np.zeros(max(1, width_px), dtype=np.float32)

    sr = sample_rate
    origin = float(origin_ms)
    # Indices dans le tampon raw_samples (plage demandée, débordements comptés comme du silence)
    idx_start = int((t_start_ms - origin) / 1000.0 * sr)
    idx_end = int((t_end_ms - origin) / 1000.0 * sr)
    total_samples = len(raw_samples)
    valid_start = max(0, min(total_samples, idx_start))
    valid_end = max(0, min(total_samples, idx_end))
    if valid_end <= valid_start:
        # Aucun recouvrement : silence, sans allouer la distance qui sépare la plage du tampon.
        return np.zeros(width_px, dtype=np.float32)

    # Plage complétée de zéros : n échantillons, le premier valide au rang `offset`.
    dtype = np.result_type(np.float32, np.asarray(raw_samples[:1]).dtype)
    offset = valid_start - idx_start
    n = idx_end - idx_start
    chunk_size = n // width_px
    if chunk_size == 0:
        return np.zeros(width_px, dtype=np.float32)

    if chunk_size > 1:
        # Réduction par max absolu de chaque sous-fenêtre ; seules les colonnes qui touchent le tampon sont
        # construites (zéros de bord limités à une colonne).
        usable = chunk_size * width_px
        peaks = np.zeros(width_px, dtype=dtype)
        last = min(offset + (valid_end - valid_start), usable)
        if last <= offset:
            return peaks
        first_col, last_col = offset // chunk_size, -(-last // chunk_size)
        parts = []
        if offset > first_col * chunk_size:
            parts.append(np.zeros(offset - first_col * chunk_size, dtype=dtype))
        parts.append(np.abs(raw_samples[valid_start:valid_start + (last - offset)]))
        if last_col * chunk_size > last:
            parts.append(np.zeros(last_col * chunk_size - last, dtype=dtype))
        block = np.concatenate(parts) if len(parts) > 1 else parts[0]
        peaks[first_col:last_col] = np.max(block.reshape(last_col - first_col, chunk_size), axis=1)
        return peaks
    # Cas d'un zoom extrême (moins de deux échantillons par colonne) : interpolation pour couvrir tous les pixels
    chunk = np.zeros(n, dtype=dtype)
    chunk[offset:offset + (valid_end - valid_start)] = raw_samples[valid_start:valid_end]
    indices = np.linspace(0, n - 1, width_px).astype(int)
    return np.abs(chunk[indices])


class WaveformView(QWidget):
    """Enveloppes audio superposables avec zoom milliseconde et décalage interactif."""

    zoom_changed = Signal(float, float)
    pan_changed = Signal(float, float, float)
    mode_changed = Signal(str)
    # Clic droit : instant de l'axe de sortie (ms), position globale (QPoint).
    context_requested = Signal(float, object)
    # Section déplacée à la souris : début, fin (ms, axe de sortie).
    section_changed = Signal(float, float)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        reference_label: str = "Référence (VO)",
        target_label: str = "Cible (VF)",
    ) -> None:
        super().__init__(parent)
        self.setMinimumHeight(_scale(180))
        self.reference_label = reference_label
        self.target_label = target_label
        self.display_mode: str = "split"  # "split" (scindé) ou "overlay" (superposé)

        # Données audio
        if np is not None:
            self._ref_samples: Any = np.array([], dtype=np.float32)
            self._tgt_samples: Any = np.array([], dtype=np.float32)
        else:
            self._ref_samples = []
            self._tgt_samples = []
        self.sample_rate: int = 16000
        self.cut_time_ms: float | None = None
        self.shift_ms: float = 0.0

        # Données historiques de repli
        self.series: tuple[list[float], ...] = ([], [])

        # Données de sous-titres (start_ms, end_ms, text)
        self._ref_cues: list[tuple[float, float, str]] = []
        self._tgt_cues: list[tuple[float, float, str]] = []

        # Axe partagé : fenêtre, zoom, défilement, section éditée, jonctions, tête de lecture (signaux relayés).
        self.axis = TimelineAxis(self)
        self.axis.zoom_changed.connect(self.zoom_changed)
        self.axis.pan_changed.connect(self.pan_changed)
        self.axis.section_changed.connect(self.section_changed)

        # Calibration multi-segments : morceaux (début, fin, décalage) sur l'axe de sortie ; jonctions sur l'axe.
        # Vide : décalage unique `shift_ms`.
        self._pieces: tuple[tuple[float, float, float], ...] = ()
        self.stretch_ratio: float = 1.0
        # Extraits de la cible (instant cible d'origine en ms, échantillons) : un par plage
        # de la piste cible nécessaire à la fenêtre (coupes, silences et cadence compris).
        self._tgt_chunks: list[tuple[float, Any]] = []

        self.loading_text: str = ""
        self.setMouseTracking(True)
        self.setStyleSheet(f"""
            QWidget {{
                background: {_C.BG_DEEP};
                border: 1px solid {_C.BORDER};
                border-radius: {_scale(6)}px;
            }}
        """)

    # ── Axe (état porté par TimelineAxis) ──────────────────────────────────────────────────────────────────
    @property
    def visible_duration_ms(self) -> float:
        return self.axis.visible_duration_ms

    @property
    def start_time_ms(self) -> float:
        return self.axis.start_time_ms

    @property
    def window_duration_ms(self) -> float:
        return self.axis.window_duration_ms

    @property
    def zoom_factor(self) -> float:
        return self.axis.zoom_factor

    @property
    def pan_offset_ms(self) -> float:
        return self.axis.pan_offset_ms

    @property
    def section(self) -> tuple[float, float] | None:
        return self.axis.section

    @property
    def section_kind(self) -> str:
        return self.axis.section_kind

    @property
    def _junctions(self) -> tuple[tuple[float, int], ...]:
        return self.axis.junctions

    @property
    def _playhead_ms(self) -> float | None:
        return self.axis.playhead_ms

    def set_loading(self, text: str) -> None:
        self.loading_text = text
        self.update()

    def set_series(self, series: tuple[list[float], list[float]] | list[list[float]]) -> None:
        """Compatibilité avec HybridStudio ou affichages simplifiés."""
        self.series = tuple(series) if series else ([], [])
        if np is not None:
            self._ref_samples = np.array([], dtype=np.float32)
            self._tgt_samples = np.array([], dtype=np.float32)
        else:
            self._ref_samples = []
            self._tgt_samples = []
        self._tgt_chunks = []
        self.loading_text = ""
        self.update()

    def set_audio_data(
        self,
        ref_samples: Any,
        tgt_samples: Any,
        sample_rate: int = 16000,
        start_time_ms: float = 0.0,
        cut_time_ms: float | None = None,
        target_chunks: list[tuple[float, Any]] | None = None,
        window_duration_ms: float | None = None,
    ) -> None:
        """Définit les échantillons 16kHz haute précision pour un zoom au millimètre.

        `target_chunks` : extraits de la cible repérés par leur instant cible (ms), à la place
        de `tgt_samples` lu au même instant que la référence.
        """
        if np is not None:
            self._ref_samples = (
                np.asarray(ref_samples, dtype=np.float32)
                if ref_samples is not None and len(ref_samples) > 0
                else np.array([], dtype=np.float32)
            )
            self._tgt_samples = (
                np.asarray(tgt_samples, dtype=np.float32)
                if tgt_samples is not None and len(tgt_samples) > 0
                else np.array([], dtype=np.float32)
            )
        else:
            self._ref_samples = list(ref_samples) if ref_samples is not None else []
            self._tgt_samples = list(tgt_samples) if tgt_samples is not None else []
        self.sample_rate = max(1, sample_rate)
        start_ms = float(start_time_ms)
        self.cut_time_ms = float(cut_time_ms) if cut_time_ms is not None else None
        if target_chunks is not None and np is not None:
            self._tgt_chunks = [
                (float(origin), np.asarray(samples, dtype=np.float32))
                for origin, samples in target_chunks
                if samples is not None and len(samples) > 0
            ]
        else:
            self._tgt_chunks = [(start_ms, self._tgt_samples)] if len(self._tgt_samples) > 0 else []

        max_len = max(len(self._ref_samples), len(self._tgt_samples))
        if window_duration_ms is not None and window_duration_ms > 0:
            duration_ms = float(window_duration_ms)
        elif max_len > 0:
            duration_ms = float(max_len / self.sample_rate * 1000.0)
        else:
            duration_ms = 20000.0
        self.axis.set_window(start_ms, duration_ms)
        self.loading_text = ""
        self.update()

    def set_shift(self, shift_ms: float) -> None:
        self.shift_ms = float(shift_ms)
        self.update()

    def set_calibration_view(
        self,
        pieces: list[tuple[float, float, float]] | tuple[tuple[float, float, float], ...],
        junctions: list[tuple[float, int]] | tuple[tuple[float, int], ...] = (),
        stretch_ratio: float = 1.0,
    ) -> None:
        """Dessine la cible morceau par morceau : coupes et silences de la calibration visibles."""
        self._pieces = tuple((float(a), float(b), float(shift)) for a, b, shift in pieces)
        self.stretch_ratio = float(stretch_ratio) if stretch_ratio > 0 else 1.0
        self.axis.set_junctions(junctions)

    def set_section(self, start_ms: float | None, end_ms: float | None = None) -> None:
        self.axis.set_section(start_ms, end_ms)

    def set_section_kind(self, kind: str) -> None:
        self.axis.set_section_kind(kind)

    def time_at_x(self, x: float) -> float:
        """Instant de l'axe de sortie (ms) sous l'abscisse `x`."""
        return self.axis.time_at_x(x)

    def x_at_time(self, time_ms: float) -> float:
        return self.axis.x_at_time(time_ms)

    def junction_near(self, x: float) -> int | None:
        """Index du segment dont la jonction est sous l'abscisse `x`, sinon None."""
        return self.axis.junction_near(x)

    def contextMenuEvent(self, event) -> None:
        self.context_requested.emit(self.time_at_x(event.pos().x()), event.globalPos())
        event.accept()

    def set_playhead_pos_ms(self, pos_ms: float | None) -> None:
        self.axis.set_playhead(pos_ms)

    def set_subtitle_cues(
        self,
        ref_cues: list[Any] | None = None,
        tgt_cues: list[Any] | None = None,
    ) -> None:
        def _norm(cues):
            out = []
            for c in cues or []:
                if hasattr(c, "start_ms") and hasattr(c, "end_ms"):
                    out.append((float(c.start_ms), float(c.end_ms), str(getattr(c, "text", "") or "")))
                elif isinstance(c, (tuple, list)) and len(c) >= 2:
                    txt = str(c[2]) if len(c) > 2 else ""
                    out.append((float(c[0]), float(c[1]), txt))
            return out

        self._ref_cues = _norm(ref_cues)
        self._tgt_cues = _norm(tgt_cues)
        if self._ref_cues or self._tgt_cues:
            self.loading_text = ""
        self.update()

    def set_display_mode(self, mode: str) -> None:
        mode = "overlay" if mode == "overlay" else "split"
        if mode != self.display_mode:
            self.display_mode = mode
            self.mode_changed.emit(self.display_mode)
            self.update()

    def toggle_display_mode(self) -> str:
        new_mode = "overlay" if self.display_mode == "split" else "split"
        self.set_display_mode(new_mode)
        return self.display_mode

    def set_zoom(self, zoom_factor: float, center_ratio: float = 0.5) -> None:
        self.axis.set_zoom(zoom_factor, center_ratio)

    def zoom_in(self, center_ratio: float = 0.5) -> None:
        self.axis.zoom_in(center_ratio)

    def zoom_out(self, center_ratio: float = 0.5) -> None:
        self.axis.zoom_out(center_ratio)

    def reset_zoom(self) -> None:
        self.axis.reset_zoom()

    def set_pan_offset_ms(self, offset_ms: float) -> None:
        self.axis.set_pan_offset_ms(offset_ms)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if not self.axis.wheel(event):
            super().wheelEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self.axis.press(event.button(), event.position()):
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self.axis.move(event.position()):
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self.axis.release(event.button()):
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _extract_column_peaks(
        self, raw_samples: Any, t_start_ms: float, t_end_ms: float, width_px: int, origin_ms: float | None = None,
    ) -> Any:
        """Crêtes d'amplitude de chaque colonne de pixels (`origin_ms` : instant du premier échantillon, défaut :
        début de la fenêtre)."""
        origin = self.start_time_ms if origin_ms is None else float(origin_ms)
        return column_peaks(raw_samples, self.sample_rate, origin, t_start_ms, t_end_ms, width_px)

    def _piecewise_target_peaks(self, t_start_ms: float, t_end_ms: float, width_px: int) -> Any:
        """Crêtes de la cible telle qu'elle sortira : chaque morceau avec son décalage, rien dans les silences."""
        if np is None:
            return []
        peaks = np.zeros(max(1, width_px), dtype=np.float32)
        visible = max(1e-9, t_end_ms - t_start_ms)
        for out_a, out_b, shift in self._pieces:
            a, b = max(out_a, t_start_ms), min(out_b, t_end_ms)
            if b <= a:
                continue
            xa = max(0, int(round((a - t_start_ms) / visible * width_px)))
            xb = min(width_px, int(round((b - t_start_ms) / visible * width_px)))
            if xb <= xa:
                continue
            ratio = self.stretch_ratio
            donor_a, donor_b = (a - shift) / ratio, (b - shift) / ratio
            chunk = self._target_chunk_for(donor_a, donor_b)
            if chunk is not None:
                peaks[xa:xb] = self._extract_column_peaks(chunk[1], donor_a, donor_b, xb - xa, origin_ms=chunk[0])
        return peaks

    def _target_cue_intervals(self, start_ms: float, end_ms: float) -> list[tuple[float, float]]:
        """Plages de sortie d'une réplique cible (instants cible) d'après la calibration dessinée."""
        if not self._pieces:
            return [(start_ms + self.shift_ms, end_ms + self.shift_ms)]
        ratio = self.stretch_ratio
        intervals = []
        for out_a, out_b, shift in self._pieces:
            donor_a = (out_a - shift) / ratio
            donor_b = (out_b - shift) / ratio
            low, high = max(start_ms, donor_a), min(end_ms, donor_b)
            if high > low:
                intervals.append((low * ratio + shift, high * ratio + shift))
        return intervals

    def _target_chunk_for(self, donor_a: float, donor_b: float) -> tuple[float, Any] | None:
        """Extrait de la cible recouvrant le mieux la plage cible [donor_a, donor_b] (ms)."""
        best, best_overlap = None, 0.0
        for origin, samples in self._tgt_chunks:
            end = origin + len(samples) / self.sample_rate * 1000.0
            overlap = min(end, donor_b) - max(origin, donor_a)
            if overlap > best_overlap:
                best, best_overlap = (origin, samples), overlap
        return best

    def _draw_section_label(self, painter: QPainter, w: int, h: int, is_overlay: bool) -> None:
        """Nature et longueur de la section, sur fond, au-dessus des formes d'onde."""
        if self.section is None:
            return
        x1 = int(self.x_at_time(self.section[0]))
        if x1 > w or int(self.x_at_time(self.section[1])) < 0:
            return
        is_silence = self.section_kind == "silence"
        length = f"{(self.section[1] - self.section[0]) / 1000.0:.3f}"
        text = (
            translate_text("Silence {length} s", length=length)
            if is_silence
            else translate_text("Coupe {length} s", length=length)
        )
        font = QFont()
        font.setPixelSize(_font_px(9))
        font.setBold(True)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        pad = _scale(4)
        box_w, box_h = metrics.horizontalAdvance(text) + 2 * pad, metrics.height() + pad
        y_center = h - _scale(34) if is_overlay else int(h * 0.50)
        box = QRect(max(0, min(w - box_w, x1 + pad)), y_center - box_h // 2, box_w, box_h)
        background = QColor(_C.BG_DEEP)
        background.setAlpha(225)
        painter.setPen(QPen(QColor(_C.OK if is_silence else _C.ERROR), _scale(1.0)))
        painter.setBrush(QBrush(background))
        painter.drawRoundedRect(box, _scale(3), _scale(3))
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter, text)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        painter.fillRect(self.rect(), QColor(_C.BG_DEEP))

        if np is None:
            painter.setPen(QColor(_C.TEXT_SEC))
            font = QFont()
            font.setPixelSize(_font_px(11))
            painter.setFont(font)
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Waveform non disponible (numpy manquant)")
            return

        # Message d'attente / chargement
        has_audio = (len(self._ref_samples) > 0 or len(self._tgt_samples) > 0 or bool(self._tgt_chunks))
        has_series = (self.series and any(self.series))
        has_subtitles = (len(self._ref_cues) > 0 or len(self._tgt_cues) > 0)
        if self.loading_text and not has_audio and not has_series and not has_subtitles:
            painter.setPen(QColor(_C.TEXT_SEC))
            font = QFont()
            font.setPixelSize(_font_px(11))
            painter.setFont(font)
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.loading_text)
            return

        is_overlay = (self.display_mode == "overlay")

        if is_overlay:
            y_ref_center = int(h * 0.50)
            y_tgt_center = int(h * 0.50)
            max_amp = h * 0.36

            # Guide horizontal central
            pen_guide = QPen(QColor(_C.BORDER))
            pen_guide.setStyle(Qt.PenStyle.DashLine)
            pen_guide.setWidthF(_scale(0.8))
            painter.setPen(pen_guide)
            painter.drawLine(0, y_ref_center, w, y_ref_center)
        else:
            y_ref_center = int(h * 0.28)
            y_tgt_center = int(h * 0.72)
            max_amp = h * 0.20

            # Ligne de séparation médiane
            pen_sep = QPen(QColor(_C.BORDER))
            pen_sep.setStyle(Qt.PenStyle.SolidLine)
            pen_sep.setWidthF(_scale(1.0))
            painter.setPen(pen_sep)
            painter.drawLine(0, int(h * 0.50), w, int(h * 0.50))

            # Guides horizontaux pointillés
            pen_guide = QPen(QColor(_C.BORDER))
            pen_guide.setStyle(Qt.PenStyle.DashLine)
            pen_guide.setWidthF(_scale(0.8))
            painter.setPen(pen_guide)
            painter.drawLine(0, y_ref_center, w, y_ref_center)
            painter.drawLine(0, y_tgt_center, w, y_tgt_center)

        # Calcul de la plage temporelle visible
        t_start_ms, t_end_ms = self.axis.visible_range()

        # Grille, section éditée et jonctions de la calibration (axe partagé).
        self.axis.paint_grid(painter, w, h)
        self.axis.paint_section(painter, w, h)
        self.axis.paint_junctions(painter, h)

        # Marqueur vertical de coupure (si présent dans la plage visible)
        if not self._junctions and self.cut_time_ms is not None and t_start_ms <= self.cut_time_ms <= t_end_ms:
            x_cut = int((self.cut_time_ms - t_start_ms) / self.visible_duration_ms * w)
            pen_cut = QPen(QColor(_C.SYNC_CUT))
            pen_cut.setStyle(Qt.PenStyle.DashDotLine)
            pen_cut.setWidthF(_scale(1.8))
            painter.setPen(pen_cut)
            painter.drawLine(x_cut, 0, x_cut, h)

            # Badge de coupure
            cut_lbl = f"✂ Coupure ({format_time_tick(self.cut_time_ms, True)})"
            painter.setPen(QColor(_C.SYNC_CUT))
            font_cut = QFont()
            font_cut.setPixelSize(_font_px(9))
            font_cut.setBold(True)
            painter.setFont(font_cut)
            painter.drawText(x_cut + _scale(4), _scale(16), cut_lbl)

        # Repère central vertical (réticule d'alignement)
        pen_reticule = QPen(QColor(_C.BORDER_LT))
        pen_reticule.setStyle(Qt.PenStyle.DashLine)
        pen_reticule.setWidthF(_scale(1.0))
        painter.setPen(pen_reticule)
        painter.drawLine(int(w * 0.5), 0, int(w * 0.5), h)

        # Rendu des formes d'onde
        color_ref = QColor(_C.WAVE_REF)
        if is_overlay:
            color_ref.setAlpha(190)
        color_tgt = QColor(_C.ACCENT)
        if is_overlay:
            color_tgt.setAlpha(190)
        stroke_w = _scale(1.2) if is_overlay else _scale(1.0)

        if has_audio:
            # 1. Forme d'onde de Référence (VO)
            peaks_ref = self._extract_column_peaks(self._ref_samples, t_start_ms, t_end_ms, w)
            scale_ref = max(float(np.max(peaks_ref)), 1e-4) if len(peaks_ref) > 0 else 1.0

            pen_ref = QPen(color_ref)
            pen_ref.setWidthF(stroke_w)
            painter.setPen(pen_ref)
            lines_ref = []
            for x in range(w):
                amp = (peaks_ref[x] / scale_ref) * max_amp
                if amp > 0.5:
                    lines_ref.append(QLineF(x, y_ref_center - amp, x, y_ref_center + amp))
                else:
                    lines_ref.append(QLineF(x, y_ref_center, x, y_ref_center))
            painter.drawLines(lines_ref)

            # 2. Forme d'onde Cible (VF) avec décalage interactif
            # Le calage de shift_ms décale temporellement la piste cible
            if self._pieces:
                peaks_tgt = self._piecewise_target_peaks(t_start_ms, t_end_ms, w)
            else:
                tgt_t_start = t_start_ms - self.shift_ms
                tgt_t_end = t_end_ms - self.shift_ms
                peaks_tgt = self._extract_column_peaks(self._tgt_samples, tgt_t_start, tgt_t_end, w)
            scale_tgt = max(float(np.max(peaks_tgt)), 1e-4) if len(peaks_tgt) > 0 else 1.0

            pen_tgt = QPen(color_tgt)
            pen_tgt.setWidthF(stroke_w)
            painter.setPen(pen_tgt)
            lines_tgt = []
            for x in range(w):
                amp = (peaks_tgt[x] / scale_tgt) * max_amp
                if amp > 0.5:
                    lines_tgt.append(QLineF(x, y_tgt_center - amp, x, y_tgt_center + amp))
                else:
                    lines_tgt.append(QLineF(x, y_tgt_center, x, y_tgt_center))
            painter.drawLines(lines_tgt)

        elif has_series:
            # Rendu de repli à base de listes de points (HybridStudio)
            centers = [y_ref_center, y_tgt_center]
            colors = [color_ref, color_tgt]
            for row, values in enumerate(self.series):
                if not values:
                    continue
                middle = centers[row]
                path = QPainterPath()
                scale_val = max(max(values), 1e-9)
                delta = (self.shift_ms / self.window_duration_ms * w) if row else 0.0

                for i, value in enumerate(values):
                    px = i * w / max(1, len(values) - 1) + delta
                    y = middle - (value / scale_val * max_amp)
                    if i == 0:
                        path.moveTo(px, y)
                    else:
                        path.lineTo(px, y)

                pen = QPen(colors[row % len(colors)])
                pen.setWidthF(_scale(1.5))
                painter.setPen(pen)
                painter.drawPath(path)

        # Rendu visuel des répliques de sous-titres
        if self._ref_cues or self._tgt_cues:
            font_sub = QFont()
            font_sub.setPixelSize(_font_px(9))
            painter.setFont(font_sub)

            # 1. Sous-titres de référence
            if self._ref_cues:
                sub_ref_y = int(h * 0.18) if is_overlay else int(h * 0.40)
                sub_ref_h = int(_scale(15))
                for s_ms, e_ms, txt in self._ref_cues:
                    x1 = int((s_ms - t_start_ms) / self.visible_duration_ms * w)
                    x2 = int((e_ms - t_start_ms) / self.visible_duration_ms * w)
                    if x2 >= 0 and x1 <= w:
                        cue_w = max(_scale(4), x2 - x1)
                        painter.setPen(QPen(_alpha(_C.WAVE_REF, 220), _scale(1.0)))
                        painter.setBrush(QBrush(_alpha(_C.WAVE_REF, 70)))
                        r = QRect(x1, sub_ref_y, cue_w, sub_ref_h)
                        painter.drawRoundedRect(r, _scale(3), _scale(3))
                        if cue_w > _scale(35) and txt:
                            painter.setPen(QColor(_C.TEXT_PRI))
                            text_r = r.adjusted(_scale(3), 0, -_scale(3), 0)
                            elided = painter.fontMetrics().elidedText(txt, Qt.TextElideMode.ElideRight, text_r.width())
                            painter.drawText(text_r, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)

            # 2. Sous-titres de la cible (placés selon la calibration dessinée)
            if self._tgt_cues:
                if is_overlay:
                    sub_tgt_y = int(h * 0.74)
                    sub_tgt_h = int(_scale(15))
                else:
                    sub_tgt_y = int(h * 0.84) if has_audio else int(h * 0.65)
                    sub_tgt_h = int(_scale(15)) if has_audio else int(_scale(24))

                for s_ms, e_ms, txt in self._tgt_cues:
                    # Placée comme à la réécriture : morceaux coupés retirés, silences et cadence suivis.
                    rects = []
                    for out_start, out_end in self._target_cue_intervals(s_ms, e_ms):
                        x1 = int((out_start - t_start_ms) / self.visible_duration_ms * w)
                        x2 = int((out_end - t_start_ms) / self.visible_duration_ms * w)
                        if x2 >= 0 and x1 <= w:
                            rects.append(QRect(x1, sub_tgt_y, max(_scale(4), x2 - x1), sub_tgt_h))
                    painter.setPen(QPen(_alpha(_C.ACCENT, 230), _scale(1.0)))
                    painter.setBrush(QBrush(_alpha(_C.ACCENT, 80)))
                    for r in rects:
                        painter.drawRoundedRect(r, _scale(3), _scale(3))
                    widest = max(rects, key=lambda rect: rect.width(), default=None)
                    if widest is not None and widest.width() > _scale(35) and txt:
                        painter.setPen(QColor(_C.TEXT_PRI))
                        text_r = widest.adjusted(_scale(3), 0, -_scale(3), 0)
                        elided = painter.fontMetrics().elidedText(txt, Qt.TextElideMode.ElideRight, text_r.width())
                        painter.drawText(text_r, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)
        if self.section is not None:
            self._draw_section_label(painter, w, h, is_overlay)

        # ── Curseur de tête de lecture (Playhead) ─────────────────────────
        self.axis.paint_playhead(painter, w, h)

        # Légendes d'en-tête
        font_lbl = QFont()
        font_lbl.setPixelSize(_font_px(10))
        font_lbl.setBold(True)
        painter.setFont(font_lbl)

        # Légende Référence
        painter.setPen(QColor(_C.WAVE_REF))
        painter.drawText(_scale(8), _scale(15), f"● {self.reference_label}")

        # Légende Cible avec décalage
        painter.setPen(QColor(_C.ACCENT))
        shift_text = f" ({self.shift_ms:+.1f} ms)" if self.shift_ms else " (0.0 ms)"
        if is_overlay:
            painter.drawText(_scale(175), _scale(15), f"● {self.target_label}{shift_text}")
        else:
            painter.drawText(_scale(8), int(h * 0.50) + _scale(15), f"● {self.target_label}{shift_text}")

        # Badge de niveau de zoom en haut à droite
        painter.setPen(QColor(_C.TEXT_SEC))
        font_zoom = QFont()
        font_zoom.setPixelSize(_font_px(9))
        painter.setFont(font_zoom)
        zoom_text = f"Zoom : {self.zoom_factor:.1f}x (Fenêtre : {int(self.visible_duration_ms)} ms)"
        painter.drawText(w - _scale(210), _scale(15), zoom_text)
