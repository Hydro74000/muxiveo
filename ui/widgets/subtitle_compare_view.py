"""Vue de comparaison des répliques du Synchro Studio (mode sous-titres).

Couloirs, de haut en bas : **Audio** (enveloppe, masquable), **Référence** (répliques à leurs temps, ou projetées par
la position de la référence en mode absolu), gouttière des **liens** (début de la référence ↔ début de la cible
placée), **Cible** (répliques placées par la calibration ``R`` morceau par morceau, ``R.source_intervals`` : coupes,
silences et cadence suivis, chaque morceau garde son ``cue_id``), graduations, puis la **barre de densité** de toute
la fenêtre (répliques, jonctions, écarts > 120 ms, jonctions à relire ; clic = saut). Référence et liens masquables
(cible sans référence).

Écart d'un couple lisible sans la couleur : ≤ 1 image = trait plein fin (OK), ≤ 120 ms = tireté (avertissement),
au-delà = trait épais (erreur) ; réplique sans couple : hachures et bordure pointillée ; réplique dont le couple
n'est plus joué sous la synchro (l'autre côté entièrement retiré) : quadrillage et bordure tiretée, couple gardé
(il revient avec une autre calibration) ; plus de 60 liens visibles : seuls ceux dont l'écart dépasse une image.
Répliques que la sortie placerait autrement que la vue : liseré en bas de la barre de densité. Axe partagé :
:mod:`ui.widgets.timeline_axis` (Ctrl+molette jusqu'à 5 min visibles). Signaux consommés par le mode sous-titres du
studio (``ui/panels/remux_panel/widgets/sync_studio_subtitles.py``).

Gestes, par priorité : bord de section, poignées d'un blanc ou d'une coupe (:mod:`ui.widgets.sync_zones`), bords d'une
réplique (retouche : sa durée), corps des zones, réplique de la cible (elle et la suite, ou elle seule), fond du couloir
Cible ou Ctrl (tout le segment), défilement. Règles et butées : :mod:`core.workflows.sync_gestures` (synchro),
:mod:`core.workflows.cue_gestures` (retouches) ; aperçu en direct, une seule édition émise au relâchement.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Sequence

from PySide6.QtCore import QEvent, QLineF, QPoint, QPointF, QRect, Qt, Signal
from PySide6.QtGui import (
    QBrush, QColor, QContextMenuEvent, QFont, QHelpEvent, QKeyEvent, QMouseEvent, QPainter, QPen, QWheelEvent,
)
from PySide6.QtWidgets import QApplication, QToolTip, QWidget

from core.i18n import translate_text
from core.subtitles.cue_edits import CueEditError, EditedRow, EditedTrack
from core.subtitles.cues import SubtitleCue
from core.subtitles.match import CueId, CuePair
from core.workflows.cue_gestures import MIN_CUE_MS, CueSpan, cue_fragments, drag_cue, drag_cue_end, drag_cue_start
from core.workflows.sync_calibration import SyncCalibration
from core.workflows.sync_gestures import GestureResult, JunctionHandle, add_zone, drag_junction, slide_cue
from ui.design_system import colors as _C, font_px as _font_px, scale as _scale
from ui.widgets.sync_zones import BLANK, CUT, SyncZone, SyncZones
from ui.widgets.timeline_axis import GRAB_PX, TICKS_BAND_PX, TimelineAxis, choose_long_time_step, format_time_tick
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
#: Tolérance (px) du pointeur autour d'une réplique (hors de toute réplique) ou d'un lien.
_HIT_PX = 3
#: Largeur (px) sous laquelle une réplique n'a pas de bords à saisir.
_EDGE_MIN_PX = 24
#: Milieu du repère d'une coupe, gardé pour elle entre deux répliques qui s'y touchent (de part et d'autre).
_CUT_CORE_PX = 2
#: Partie saisie d'une réplique retouchée.
_START, _END, _BODY = "start", "end", "body"
#: Épaisseur (px) des liens selon leur motif.
_LINK_WIDTHS = {"fine": 1.0, "dashed": 1.4, "thick": 2.6}

#: États d'une réplique : appariée et placée, appariée mais l'autre côté non joué sous la synchro, sans couple.
MATCHED, UNPLACED, UNMATCHED = "matched", "unplaced", "unmatched"


def link_style(delta_ms: float, frame_ms: float) -> str:
    """Motif d'un lien d'après l'écart : ``fine`` (≤ 1 image), ``dashed`` (≤ 120 ms), ``thick`` (au-delà)."""
    magnitude = abs(delta_ms)
    if magnitude <= frame_ms:
        return "fine"
    return "dashed" if magnitude <= LINK_WARN_MS else "thick"


@dataclass(frozen=True)
class CuePiece:
    """Morceau joué d'une réplique : instants sur l'axe du studio et instant source de son début."""

    cue_id: CueId
    out_start_ms: float
    out_end_ms: float
    source_ms: float


@dataclass(frozen=True)
class CompareHit:
    """Élément sous le pointeur : couloir (``audio``, ``reference``, ``links``, ``target``, ``ticks``,
    ``density``), réplique, morceau touché et couple éventuels."""

    lane: str
    cue: SubtitleCue | None = None
    pair: CuePair | None = None
    piece: CuePiece | None = None


def _identified(cues: Sequence[SubtitleCue]) -> list[SubtitleCue]:
    """Répliques triées, identifiant de rang posé quand la lecture n'en donne pas (comme l'appariement)."""
    ordered = sorted(cues, key=lambda cue: (cue.start_ms, cue.end_ms))
    return [cue if cue.cue_id is not None else replace(cue, cue_id=("", index)) for index, cue in enumerate(ordered)]


def _placed(cues: Sequence[SubtitleCue], calibration: SyncCalibration | None) -> tuple[CuePiece, ...]:
    """Morceaux joués des répliques (``None`` : à leurs temps), triés par début puis fin (ordre de dessin)."""
    if calibration is None:
        pieces = [CuePiece(cue.cue_id, cue.start_ms, cue.end_ms, cue.start_ms) for cue in cues
                  if cue.cue_id is not None]
    else:
        pieces = [CuePiece(cue.cue_id, a, b, source) for cue in cues if cue.cue_id is not None
                  for a, b, source in calibration.source_intervals(cue.start_ms, cue.end_ms)]
    return tuple(sorted(pieces, key=lambda piece: (piece.out_start_ms, piece.out_end_ms)))


def _first_starts(pieces: Sequence[CuePiece]) -> dict[CueId, float]:
    """Début du premier morceau joué de chaque réplique."""
    starts: dict[CueId, float] = {}
    for piece in pieces:
        if piece.cue_id not in starts:
            starts[piece.cue_id] = piece.out_start_ms
    return starts


def _piece_at(pieces: Sequence[CuePiece], moment: float, tolerance: float,
              visible: tuple[float, float]) -> CuePiece | None:
    """Morceau visible (même critère que le dessin) qui contient l'instant (le dernier dessiné, au-dessus, s'ils
    se chevauchent) ; sinon le plus proche par ses bords à ``tolerance`` près, jamais un morceau hors de la vue."""
    shown = [piece for piece in pieces if piece.out_end_ms >= visible[0] and piece.out_start_ms <= visible[1]]
    best: CuePiece | None = None
    for piece in shown:
        if piece.out_start_ms <= moment <= piece.out_end_ms:
            best = piece
    if best is not None:
        return best
    nearest: tuple[float, CuePiece] | None = None
    for piece in shown:
        distance = piece.out_start_ms - moment if moment < piece.out_start_ms else moment - piece.out_end_ms
        if distance <= tolerance and (nearest is None or distance < nearest[0]):
            nearest = (distance, piece)
    return nearest[1] if nearest else None


def _segment_distance(line: QLineF, x: float, y: float) -> float:
    """Distance (px) du point au segment."""
    dx, dy = line.x2() - line.x1(), line.y2() - line.y1()
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 <= 0 else max(0.0, min(1.0, ((x - line.x1()) * dx + (y - line.y1()) * dy) / length2))
    px, py = line.x1() + t * dx, line.y1() + t * dy
    return float(((x - px) ** 2 + (y - py) ** 2) ** 0.5)


def _cue_label(cue: SubtitleCue) -> str:
    return " / ".join(cue.lines) if cue.lines else cue.text.replace("\n", " / ")


class SubtitleCompareView(QWidget):
    """Frise des répliques de référence et de la cible placée, liens des couples et barre de densité."""

    #: Couloir Cible glissé puis relâché : décalage voulu (ms, positif = cible plus tard) et segment saisi ; la suite
    #: de la cible suit (sauts conservés), ce qui précède reste en place, comme avec le champ « Décalage ».
    shift_dragged = Signal(float, int)
    #: Blanc, coupe ou réplique déplacés, zone dessinée ou retirée : calibration obtenue (un geste, une édition).
    calibration_edited = Signal(object)
    #: Bord d'une réplique, ou réplique seule, déplacés : retouches obtenues, synchro inchangée.
    edits_changed = Signal(object)
    #: Retouche impossible : raison.
    edit_refused = Signal(str)
    #: Zone à dessiner armée (``blank``, ``cut``) ou désarmée (vide).
    create_kind_changed = Signal(str)
    #: Clic sur une réplique : son couple (``None`` : clic hors couple).
    pair_selected = Signal(object)
    #: Double-clic sur une réplique dont le couple est placé (deux côtés joués) : son couple.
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
        self._reference_calibration: SyncCalibration | None = None
        self._reference_pieces: tuple[CuePiece, ...] = ()
        self._pieces: tuple[CuePiece, ...] = ()
        self._reference_starts: dict[CueId, float] = {}
        self._target_starts: dict[CueId, float] = {}
        self._pairs: tuple[CuePair, ...] = ()
        self._pair_of_reference: dict[CueId, CuePair] = {}
        self._pair_of_target: dict[CueId, CuePair] = {}
        # Couple → (début de la référence placée, écart de la cible placée) ; None : un côté n'est plus joué.
        self._geometry: dict[CuePair, tuple[float, float] | None] = {}
        self._density: dict[str, list[Any]] | None = None
        self._reference_by_id: dict[CueId, SubtitleCue] = {}
        self._target_by_id: dict[CueId, SubtitleCue] = {}
        self._selected: CuePair | None = None
        self._review_ranges: tuple[tuple[float, float], ...] = ()
        self._elsewhere_ranges: tuple[tuple[float, float], ...] = ()
        self._message: str = ""
        self.frame_ms: float = DEFAULT_FRAME_MS
        self._audio: Any = None
        self._audio_rate: int = 16000
        self._audio_origin_ms: float = 0.0
        self._audio_visible: bool = False
        self._reference_visible: bool = True
        self._window_fixed = False
        # Geste en cours : "target" (glisser de la cible), "pan" (défilement, commencé au seuil de glisser), "edge"
        # (bord de section saisi), None ; aperçu du glisser de la cible.
        self._press_kind: str | None = None
        self._press_pos = QPointF()
        self._gesture_pos = QPointF()
        self._press_time_ms = 0.0
        self._dragging = False
        self._drag_shift_ms = 0.0
        self._drag_segment = 0
        self._drag_from_ms = 0.0  # début de sortie du segment saisi : seule la suite bouge
        # Zones de synchro et geste sur elles ou sur une réplique : aperçu recalculé depuis la calibration d'avant.
        self.zones = SyncZones(self.axis)
        #: Édition admise (faux : synchro gérée ailleurs) ; zone sous le dernier clic droit.
        self.can_edit: Callable[[], bool] = lambda: True
        self.context_zone: SyncZone | None = None
        #: Répliques de la cible à retoucher (``None`` : synchro seule, ``retouch_notice`` dit alors où le faire) ;
        #: glisser une réplique : elle seule au lieu d'elle et la suite ; réplique sous le dernier clic droit.
        self.track: EditedTrack | None = None
        self.retouch_notice = ""
        self.move_alone = False
        self.minimum_ms = MIN_CUE_MS
        self.context_row: EditedRow | None = None
        self._rows: dict[CueId, EditedRow] = {}
        self._grabbed_row: tuple[EditedRow, str] | None = None
        self._row_preview: CueSpan | None = None
        self._hovered_edge_ms: float | None = None
        self._create_kind = ""
        self._grabbed: tuple[SyncZone, JunctionHandle] | None = None
        self._grabbed_cue = -1
        self._preview: GestureResult | None = None
        self._limit_ms: float | None = None
        self._gesture_kind = ""
        self._base_pieces: tuple[CuePiece, ...] = ()
        self._gesture_text = ""
        self._free_move = False  # Alt tenu : aucun aimant
        #: Images des répliques PGS / VobSub (vignettes) ; ``None`` : aucune.
        self.images: Any = None
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setMinimumHeight(self._total_height())

    # ── Données ────────────────────────────────────────────────────────────────────────────────────────────────
    def set_cues(self, reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue],
                 track: EditedTrack | None = None) -> None:
        """Répliques de référence (axe source de la référence) et de la cible (axe source de la cible),
        identifiants posés ; ``track`` : celles de la cible, à retoucher."""
        self._reference = _identified(reference)
        self._reference_by_id = {cue.cue_id: cue for cue in self._reference if cue.cue_id is not None}
        self._take_target(target, track)
        self._place_reference()
        self._place_target(self._calibration)
        self._fit_window(grow_only=False)
        self.update()

    def set_calibration(self, calibration: SyncCalibration | None) -> None:
        """Calibration ``R`` de la cible vers l'axe du studio (``None`` : aucun décalage)."""
        calibration = calibration if calibration is not None else SyncCalibration.linear(0)
        if calibration != self._calibration:
            self._abandon_gesture()
        self._calibration = calibration
        self._show_target(calibration)
        self._fit_window(grow_only=True)

    def set_target_cues(self, target: Sequence[SubtitleCue], track: EditedTrack | None = None) -> None:
        """Cible retouchée : seules ses répliques changent, la partie affichée reste en place."""
        self._abandon_gesture()
        self._take_target(target, track)
        self._show_target(self._calibration)
        self._fit_window(grow_only=True)

    def _take_target(self, target: Sequence[SubtitleCue], track: EditedTrack | None) -> None:
        self._target = _identified(target)
        self._target_by_id = {cue.cue_id: cue for cue in self._target if cue.cue_id is not None}
        self.track, self._hovered_edge_ms = track, None
        self._rows = {cue_id: row for cue_id, row in track.rows_by_cue().items()
                      if cue_id in self._target_by_id} if track is not None else {}

    def edited_row(self, cue_id: CueId | None) -> EditedRow | None:
        """Réplique de la cible à retoucher (``None`` : retouches non admises ici)."""
        return self._rows.get(cue_id) if cue_id is not None else None

    def _abandon_gesture(self) -> None:
        """Synchro (mesure terminée) ou répliques remplacées pendant un glisser : le geste ne vaut plus."""
        if self._press_kind in ("target", "zone", "cue", "create", "row"):
            if self._press_kind == "create":
                self.axis.set_section(None)
            self._press_kind, self._dragging, self._drag_shift_ms = "stale", False, 0.0
            self._clear_preview()

    def _show_target(self, calibration: SyncCalibration) -> None:
        """Cible, jonctions et zones dessinées sous cette calibration (courante, ou aperçu d'un geste)."""
        self._place_target(calibration)
        self.axis.set_junctions([(start, index) for start, _end, index in calibration.output_ranges() if index])
        self.zones.set_calibration(calibration)
        self.update()

    def set_reference_calibration(self, calibration: SyncCalibration | None) -> None:
        """Position de la référence sur l'axe du studio (mode absolu Hybrid : répliques projetées par ``P``,
        morceaux de même identifiant) ; ``None`` : répliques à leurs temps."""
        self._reference_calibration = calibration
        self._place_reference()
        self._fit_window(grow_only=True)
        self.update()

    @property
    def reference_calibration(self) -> SyncCalibration | None:
        return self._reference_calibration

    def set_pairs(self, pairs: Sequence[CuePair]) -> None:
        """Couples (fixes : leurs écarts suivent la calibration courante) ; sélection gardée si son couple reste."""
        self._pairs = tuple(pairs)
        self._pair_of_reference = {cue_id: pair for pair in self._pairs for cue_id in pair.reference_ids}
        self._pair_of_target = {cue_id: pair for pair in self._pairs for cue_id in pair.target_ids}
        if self._selected is not None and self._selected not in self._pairs:
            self._selected = None
        self._refresh_pairs()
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
        self._density = None
        self.update()

    def set_elsewhere_ranges(self, ranges: Sequence[tuple[float, float]]) -> None:
        """Répliques que la sortie placerait autrement que la vue (plages sur l'axe du studio)."""
        self._elsewhere_ranges = tuple((float(a), float(b)) for a, b in ranges)
        self._density = None
        self.update()

    def set_message(self, text: str) -> None:
        """Message affiché au centre de la frise (lecture en cours, aperçu impossible) ; vide : aucun."""
        self._message = str(text or "")
        self.update()

    @property
    def message(self) -> str:
        return self._message

    def center_on(self, moment_ms: float) -> None:
        """Instant centré dans la vue, durée visible conservée."""
        self.axis.set_pan_offset_ms(moment_ms - self.axis.start_time_ms - self.axis.visible_duration_ms / 2)

    def set_visible_duration(self, duration_ms: float) -> None:
        """Durée visible (ms, bornée), centre de la vue conservé."""
        self.axis.set_zoom(self.axis.window_duration_ms / max(1.0, float(duration_ms)))

    def set_frame_duration_ms(self, frame_ms: float) -> None:
        """Durée d'une image de la vidéo de sortie (seuil « ≤ 1 image » des liens)."""
        known = frame_ms is not None and frame_ms > 0
        self.frame_ms = float(frame_ms) if known else DEFAULT_FRAME_MS
        self.minimum_ms = self.frame_ms if known else MIN_CUE_MS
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

    def set_reference_visible(self, visible: bool) -> None:
        """Couloir Référence et gouttière des liens affichés (masqués : cible sans référence)."""
        self._reference_visible = bool(visible)
        self.setMinimumHeight(self._total_height())
        self.update()

    @property
    def reference_visible(self) -> bool:
        return self._reference_visible

    def set_window(self, start_ms: float, duration_ms: float) -> None:
        """Fenêtre imposée par l'appelant (sinon : de 0 à la dernière réplique + 5 s) ; durée visible conservée."""
        self._window_fixed = True
        self.axis.set_window(start_ms, max(float(duration_ms), MIN_VISIBLE_MS), keep_visible=True)
        self._density = None

    def set_playhead_pos_ms(self, pos_ms: float | None) -> None:
        self.axis.set_playhead(pos_ms)

    def _place_reference(self) -> None:
        self._reference_pieces = _placed(self._reference, self._reference_calibration)
        self._reference_starts = _first_starts(self._reference_pieces)
        self._refresh_pairs()

    def _place_target(self, calibration: SyncCalibration) -> None:
        self._pieces = _placed(self._target, calibration)
        self._target_starts = _first_starts(self._pieces)
        self._refresh_pairs()

    def _refresh_pairs(self) -> None:
        """Position de chaque couple sous les placements courants (indépendante du zoom) ; densité recalculée."""
        geometry: dict[CuePair, tuple[float, float] | None] = {}
        for pair in self._pairs:
            references = [self._reference_starts[cue_id] for cue_id in pair.reference_ids
                          if cue_id in self._reference_starts]
            targets = [self._target_starts[cue_id] for cue_id in pair.target_ids if cue_id in self._target_starts]
            geometry[pair] = (min(references), min(targets) - min(references)) if references and targets else None
        self._geometry = geometry
        self._density = None

    def _fit_window(self, *, grow_only: bool) -> None:
        """Fenêtre de 0 à la dernière réplique + 5 s (sauf fenêtre imposée). Nouvelles répliques : vue d'ensemble
        au début (5 min au plus) ; sinon (calibration) fenêtre seulement agrandie, début et durée visibles
        conservés."""
        self._density = None
        if not self._window_fixed:
            ends = [piece.out_end_ms for piece in self._reference_pieces] + [piece.out_end_ms for piece in self._pieces]
            duration = max(MIN_VISIBLE_MS, (max(ends) if ends else 0.0) + WINDOW_TAIL_MS)
            if not grow_only or duration > self.axis.window_duration_ms:
                self.axis.set_window(0.0, duration, keep_visible=True)
        if not grow_only:
            self.axis.reset_zoom()

    # ── Lecture de l'état (tests, studio) ──────────────────────────────────────────────────────────────────────
    def placed_spans(self, side: str) -> dict[CueId, tuple[float, float]]:
        """Début et fin joués de chaque réplique (``reference`` ou ``target``) sous les placements courants."""
        spans: dict[CueId, tuple[float, float]] = {}
        for piece in self._reference_pieces if side == "reference" else self._pieces:
            known = spans.get(piece.cue_id)
            spans[piece.cue_id] = ((piece.out_start_ms, piece.out_end_ms) if known is None
                                   else (min(known[0], piece.out_start_ms), max(known[1], piece.out_end_ms)))
        return spans

    def cues(self, side: str) -> list[SubtitleCue]:
        """Répliques d'un côté, triées, identifiants posés."""
        return list(self._reference if side == "reference" else self._target)

    def target_pieces(self) -> tuple[CuePiece, ...]:
        """Morceaux joués de la cible, triés par début de sortie."""
        return self._pieces

    def reference_pieces(self) -> tuple[CuePiece, ...]:
        """Morceaux joués de la référence (à ses temps sans position de référence), triés par début."""
        return self._reference_pieces

    def cue_state(self, side: str, cue_id: CueId) -> str:
        """État d'une réplique (``reference`` ou ``target``) : :data:`MATCHED` (couple placé), :data:`UNPLACED`
        (couple dont un côté n'est plus joué sous la synchro, gardé) ou :data:`UNMATCHED`."""
        pair = (self._pair_of_reference if side == "reference" else self._pair_of_target).get(cue_id)
        if pair is None:
            return UNMATCHED
        return MATCHED if self._geometry.get(pair) is not None else UNPLACED

    def is_matched(self, side: str, cue_id: CueId) -> bool:
        """Vrai si la réplique appartient à un couple placé sous la synchro courante."""
        return self.cue_state(side, cue_id) == MATCHED

    def pair_delta_ms(self, pair: CuePair) -> float | None:
        """Écart du couple sous les placements courants : début de la cible placée − début de la référence placée
        (``None`` : un côté n'est plus joué, ou couple inconnu)."""
        geometry = self._geometry.get(pair)
        return geometry[1] if geometry is not None else None

    def _link_lines(self, lane: QRect) -> list[tuple[CuePair, str, QLineF]]:
        """Liens tracés (couple, motif, segment dans la gouttière) : couples placés dont le lien croise la plage
        visible ; au-delà de :data:`MAX_VISIBLE_LINKS`, seuls les écarts supérieurs à une image."""
        width = self.width()
        links: list[tuple[CuePair, str, QLineF]] = []
        for pair in self._pairs:
            geometry = self._geometry.get(pair)
            if geometry is None:
                continue
            reference_start, delta = geometry
            dragged = self._drag_offset(reference_start + delta)
            x_ref = self.axis.x_at_time(reference_start)
            x_target = self.axis.x_at_time(reference_start + delta + dragged)
            if max(x_ref, x_target) < 0 or min(x_ref, x_target) > width:
                continue
            style = link_style(delta + dragged, self.frame_ms)
            links.append((pair, style, QLineF(x_ref, lane.top(), x_target, lane.bottom())))
        if len(links) > MAX_VISIBLE_LINKS:
            links = [link for link in links if link[1] != "fine"]
        return links

    def _drag_offset(self, out_start_ms: float) -> float:
        """Décalage du glisser en cours pour un morceau de la cible : nul avant le segment saisi."""
        return self._drag_shift_ms if out_start_ms >= self._drag_from_ms - 1e-6 else 0.0

    def visible_links(self) -> list[tuple[CuePair, str]]:
        """Liens tracés et leur motif (voir :meth:`_link_lines`)."""
        lane = self.lane_rects().get("links")
        return [(pair, style) for pair, style, _line in self._link_lines(lane)] if lane is not None else []

    def density_marks(self) -> dict[str, list[Any]]:
        """Repères de la barre de densité (instants ou plages, ms) : débuts des morceaux de la référence et de la
        cible, jonctions, couples d'écart > 120 ms (début de la référence), jonctions à relire, répliques placées
        autrement en sortie ; calculés une fois par changement de données."""
        if self._density is None:
            large = sorted(geometry[0] for geometry in self._geometry.values()
                           if geometry is not None and abs(geometry[1]) > LINK_WARN_MS)
            self._density = {
                "reference": [piece.out_start_ms for piece in self._reference_pieces],
                "target": [piece.out_start_ms for piece in self._pieces],
                "junctions": [time for time, _index in self.axis.junctions],
                "large_deltas": large,
                "review": list(self._review_ranges),
                "elsewhere": list(self._elsewhere_ranges),
            }
        return self._density

    # ── Géométrie ──────────────────────────────────────────────────────────────────────────────────────────────
    def _total_height(self) -> int:
        lanes = TARGET_LANE_PX + TICKS_BAND_PX + DENSITY_BAR_PX
        lanes += REFERENCE_LANE_PX + LINKS_LANE_PX if self._reference_visible else 0
        return _scale(lanes + (AUDIO_LANE_PX if self._audio_visible else 0))

    def lane_rects(self) -> dict[str, QRect]:
        """Rectangles des couloirs, de haut en bas ; la hauteur restante va aux couloirs de répliques."""
        width, height = self.width(), self.height()
        spare = max(0, height - self._total_height())
        layout = [("audio", AUDIO_LANE_PX, 0.0)] if self._audio_visible else []
        if self._reference_visible:
            layout += [("reference", REFERENCE_LANE_PX, 0.4), ("links", LINKS_LANE_PX, 0.2),
                       ("target", TARGET_LANE_PX, 0.4)]
        else:
            layout += [("target", TARGET_LANE_PX, 1.0)]
        layout += [("ticks", TICKS_BAND_PX, 0.0), ("density", DENSITY_BAR_PX, 0.0)]
        rects: dict[str, QRect] = {}
        y = 0
        for name, base, share in layout:
            lane_height = _scale(base) + int(spare * share)
            rects[name] = QRect(0, y, width, lane_height)
            y += lane_height
        return rects

    def _frise_height(self) -> int:
        return self.lane_rects()["density"].top()

    def lane_at(self, pos: QPointF | QPoint) -> str:
        """Couloir sous ``pos`` (``""`` hors couloir) : intervalles verticaux semi-ouverts en coordonnées réelles,
        convention unique de la pression, de :meth:`time_at` et de :meth:`hit` (aucun arrondi)."""
        y = float(pos.y())
        return next((name for name, rect in self.lane_rects().items()
                     if rect.top() <= y < rect.top() + rect.height()), "")

    def hit(self, pos: QPointF | QPoint) -> CompareHit:
        """Couloir, réplique, morceau et couple sous ``pos`` (réplique qui contient l'instant d'abord ; la tolérance
        de quelques pixels ne sert qu'hors de toute réplique)."""
        x, y = float(pos.x()), float(pos.y())
        rects = self.lane_rects()
        lane = self.lane_at(pos)
        tolerance = _scale(_HIT_PX) * self.axis.visible_duration_ms / max(1, self.width())
        moment = self.axis.time_at_x(x)
        if lane in ("reference", "target"):
            reference = lane == "reference"
            piece = _piece_at(self._reference_pieces if reference else self._pieces, moment, tolerance,
                              self.axis.visible_range())
            if piece is None:
                return CompareHit(lane)
            cue = (self._reference_by_id if reference else self._target_by_id).get(piece.cue_id)
            pair = (self._pair_of_reference if reference else self._pair_of_target).get(piece.cue_id)
            return CompareHit(lane, cue, pair, piece)
        if lane == "links":
            best: tuple[float, CuePair] | None = None
            for pair, style, line in self._link_lines(rects["links"]):
                distance = _segment_distance(line, x, y)
                reach = _scale(_HIT_PX) + _scale(_LINK_WIDTHS[style]) / 2
                if distance <= reach and (best is None or distance < best[0]):
                    best = (distance, pair)
            return CompareHit(lane, None, best[1] if best else None)
        return CompareHit(lane)

    def tooltip_text(self, pos: QPointF | QPoint) -> str:
        """Info-bulle : texte complet, horaires du morceau survolé (axe du studio) et écart du couple, ou état du
        couple (non joué sous la synchro, sans couple)."""
        if ((zone := self._zone_at(QPointF(pos))) is not None
                and self._edit_at(QPointF(pos), self.lane_at(pos), Qt.KeyboardModifier.NoModifier)[0] != "row"):
            return self.zones.tooltip(zone)
        found = self.hit(pos)
        if found.cue is None or found.piece is None or found.cue.cue_id is None:
            return ""
        reference = found.lane == "reference"
        title = self.reference_label if reference else self.target_label
        piece = found.piece
        if found.cue.image is None:
            text = found.cue.text
        elif found.cue.text:
            text = f"{found.cue.text} {translate_text('(OCR)')}"
        else:
            text = translate_text("Texte indisponible (OCR non installé)")
        lines = [f"{title}  {format_time_tick(piece.out_start_ms, True)} → "
                 f"{format_time_tick(piece.out_end_ms, True)}", text]
        state = self.cue_state(found.lane, found.cue.cue_id)
        if state == MATCHED and found.pair is not None:
            delta = self.pair_delta_ms(found.pair)
            lines.append(translate_text("Écart : {delta} ms", delta=f"{delta:+.0f}"))
        elif state == UNPLACED:
            lines.append(translate_text("Cible non jouée sous cette synchro") if reference
                         else translate_text("Référence non jouée sous cette synchro"))
        else:
            lines.append(translate_text("Non appariée"))
        if not reference and self.can_edit():
            lines += self._gesture_hints(QPointF(pos), piece)
        return "\n".join(lines)

    def _gesture_hints(self, pos: QPointF, piece: CuePiece) -> list[str]:
        """Ce que ferait un glisser commencé ici, et ce qui n'est pas possible."""
        row = self.edited_row(piece.cue_id)
        edited = [translate_text("Retouchée (clic droit : rétablir)")] if row is not None and row.edited else []
        kind, what = self._edit_at(pos, "target", Qt.KeyboardModifier.NoModifier)
        if kind == "row" and what[1] != _BODY:
            return [*edited, translate_text("Glisser : change le début de cette réplique, rien d'autre") if what[1] == _START
                    else translate_text("Glisser : change la fin de cette réplique, rien d'autre")]
        if kind == "row":
            return [*edited, translate_text("Glisser : déplace cette réplique seule")]
        if kind == "fixed":
            return [*edited, self._fixed_reason(what)]
        before_source = piece.out_start_ms < self._calibration.junctions()[0].silence_ms - 1e-3
        moves = (translate_text("Glisser : déplace toute la piste (réplique antérieure au départ de sa source)")
                 if before_source else translate_text("Glisser : déplace cette réplique et toute la suite"))
        return [*edited, moves, *([self.retouch_notice] if self.retouch_notice else [])]

    def _fixed_reason(self, row: EditedRow) -> str:
        if self.track is not None and not self.track.editable(row):
            return translate_text("Image incomplète dans le fichier : réplique non modifiable")
        return translate_text("Réplique coupée par la synchro : elle ne se déplace pas seule")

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
        """Arbitrage du geste avant toute action : barre de densité (saut), bord de section (saisi tout de suite),
        couloir Cible (glisser de la cible), ailleurs (défilement, commencé seulement au seuil de glisser)."""
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        pos = event.position()
        lane = self.lane_at(pos)
        if lane == "density":
            self._jump_to(self.time_at(pos))
            event.accept()
            return
        self._press_pos, self._gesture_pos, self._dragging = QPointF(pos), QPointF(pos), False
        if self.axis.section_edge_near(pos.x()) is not None and not self._create_kind:
            self._press_kind = "edge"
            self.axis.press(event.button(), pos)
        elif self._press_edit(pos, lane, event.modifiers()):
            self._press_time_ms = self.axis.time_at_x(pos.x())
        elif lane == "target":
            self._press_kind, self._press_time_ms = "target", self.axis.time_at_x(pos.x())
            self._drag_segment = self._calibration.segment_index_at(max(0.0, self._press_time_ms))
            self._drag_from_ms = (self._calibration.output_start_ms(self._drag_segment) if self._drag_segment
                                  else float("-inf"))
        else:
            self._press_kind = "pan"
        event.accept()

    # ── Édition : zones et répliques ───────────────────────────────────────────────────────────────────────────
    def _zone_at(self, pos: QPointF) -> SyncZone | None:
        """Zone sous le pointeur ; une réplique antérieure à la source, posée sur le blanc de début, passe avant lui."""
        zone = self.zones.zone_at(pos, self.lane_rects())
        if zone is not None and zone.kind == BLANK and zone.junction.before is None and self.hit(pos).piece is not None:
            return None
        return zone

    def _edit_at(self, pos: QPointF, lane: str, modifiers: Qt.KeyboardModifier) -> tuple[str, Any]:
        """Édition que commencerait un glisser à ``pos`` : ``create`` (nature), ``zone`` (zone, poignée), ``cue``
        (rang), ``row`` (réplique retouchée, partie saisie), ``fixed`` (réplique impossible à déplacer seule) ou vide."""
        if not self.can_edit() or lane not in ("target", "links"):
            return "", None
        control, shift = Qt.KeyboardModifier.ControlModifier, Qt.KeyboardModifier.ShiftModifier
        kind = self._create_kind or ((BLANK if modifiers & control else CUT) if modifiers & shift else "")
        if kind and lane == "target":
            return "create", kind
        if modifiers & control:
            return "", None
        lanes = self.lane_rects()
        edge = self._cue_edge_at(pos) if lane == "target" else None
        if (grabbed := self.zones.handle_at(pos, lanes)) is not None:
            # Blanc accolé à une réplique : de son côté le blanc, dans la réplique son bord ; blanc choisi d'abord.
            moment = self.axis.time_at_x(pos.x())
            inside = any(piece.out_start_ms <= moment <= piece.out_end_ms for piece in self._pieces)
            if edge is None or not inside or grabbed[0] == self.zones.selected:
                return "zone", grabbed
        zone = self._zone_at(pos)
        # Deux répliques qui se touchent sur le repère d'une coupe : son milieu reste à la coupe.
        marked = (zone is not None and zone.kind == CUT
                  and abs(self.axis.x_at_time(zone.start_ms) - pos.x()) <= _scale(_CUT_CORE_PX))
        if edge is not None and not marked:
            return "row", edge[:2]
        if zone is not None:
            return "zone", (zone, JunctionHandle.BODY)
        piece = self.hit(pos).piece if lane == "target" else None
        if piece is not None and self.move_alone and (row := self.edited_row(piece.cue_id)) is not None:
            fragments = cue_fragments(self._calibration, (row.cue.start_ms, row.cue.end_ms))
            whole = bool(fragments) and fragments[0].starts and fragments[-1].ends
            assert self.track is not None
            return ("row", (row, _BODY)) if whole and self.track.editable(row) else ("fixed", row)
        if piece is not None:
            return "cue", next(rank for rank, cue in enumerate(self._target) if cue.cue_id == piece.cue_id)
        return "", None

    def _cue_edge_at(self, pos: QPointF) -> tuple[EditedRow, str, float] | None:
        """Bord réel à portée du pointeur, de la réplique qu'il touche sinon de la plus proche, et son instant. Un bord
        créé par la synchro, ou celui d'une réplique trop étroite à l'écran, ne se saisit pas."""
        per_px = self.axis.visible_duration_ms / max(1, self.width())
        reach, moment = _scale(GRAB_PX) * per_px, self.axis.time_at_x(pos.x())
        piece = _piece_at(self._pieces, moment, reach, self.axis.visible_range())
        row = self.edited_row(piece.cue_id) if piece is not None else None
        if row is None or self.track is None or not self.track.editable(row):
            return None
        edges = [(abs(at - moment), side, at)
                 for fragment in cue_fragments(self._calibration, (row.cue.start_ms, row.cue.end_ms))
                 if fragment.end_ms - fragment.start_ms >= _scale(_EDGE_MIN_PX) * per_px
                 for real, side, at in ((fragment.starts, _START, fragment.start_ms), (fragment.ends, _END, fragment.end_ms))
                 if real]
        near = min(edges, default=None)
        return (row, near[1], near[2]) if near is not None and near[0] <= reach else None

    def _press_edit(self, pos: QPointF, lane: str, modifiers: Qt.KeyboardModifier) -> bool:
        kind, what = self._edit_at(pos, lane, modifiers)
        if not kind:
            return False
        self._press_kind = kind
        if kind == "zone":
            self._grabbed = what
            self.zones.selected = what[0]
            self.update()
        elif kind == "cue":
            self._grabbed_cue = what
        elif kind == "row":
            self._grabbed_row = what
        elif kind == "create":
            self._gesture_kind = what
        return True

    def set_create_kind(self, kind: str) -> None:
        """Le prochain glisser dans la cible dessine une coupe ou un blanc (vide : gestes habituels)."""
        if kind != self._create_kind:
            self._create_kind = kind
            self.create_kind_changed.emit(kind)

    def _snapped(self, delta_ms: float, targets: Sequence[float]) -> float:
        """Déplacement ramené au repère le plus proche à portée du pointeur (Alt, ou pointeur revenu à son point de
        départ : libre)."""
        if self._free_move or not delta_ms:
            return delta_ms
        reach = _scale(GRAB_PX) * self.axis.visible_duration_ms / max(1, self.width())
        near = min(targets, key=lambda target: abs(target - delta_ms), default=None)
        return near if near is not None and abs(near - delta_ms) <= reach else delta_ms

    def _pair_gap(self, cue_id: CueId | None) -> float | None:
        """Déplacement qui poserait le début de la réplique sur celui de sa référence, avant le geste."""
        pair = self._pair_of_target.get(cue_id) if cue_id is not None else None
        starts = [self._reference_starts[item] for item in pair.reference_ids if item in self._reference_starts
                  ] if pair is not None else []
        placed = next((a for cue in self._target if cue.cue_id == cue_id
                       for a, _b, _s in self._calibration.source_intervals(cue.start_ms, cue.end_ms)), None)
        return min(starts) - placed if starts and placed is not None else None

    def _drag_zone(self, delta_ms: float) -> GestureResult:
        assert self._grabbed is not None
        zone, handle = self._grabbed
        junction = zone.junction
        right_edge = handle in (JunctionHandle.BLANK_END, JunctionHandle.CUT_END)
        edge = zone.end_ms if right_edge else zone.start_ms
        targets = [self.axis.playhead_ms - edge] if self.axis.playhead_ms is not None else []
        if handle is not JunctionHandle.BODY:
            # La suite se déplace : première réplique appariée après la jonction posée sur sa référence.
            resume = junction.output_ms + junction.silence_ms - 0.5
            following = min(((piece.out_start_ms, piece.cue_id) for piece in self._base_pieces
                             if piece.out_start_ms >= resume and piece.cue_id in self._pair_of_target), default=None)
            gap = self._pair_gap(following[1]) if following is not None else None
            if gap is not None:
                targets.append(gap if handle is JunctionHandle.BLANK_END else -gap)
        wanted = self._snapped(delta_ms, targets)
        result = drag_junction(self._calibration, junction, handle, wanted)
        self._note_gesture(result, wanted, edge, translate_text("Butée : jonction voisine")
                           if result.applied_ms and handle is not JunctionHandle.BLANK_END else translate_text("Butée"))
        return result

    def _drag_cue(self, delta_ms: float) -> GestureResult:
        cue = self._target[self._grabbed_cue]
        start = next(a for a, _b, _s in self._calibration.source_intervals(cue.start_ms, cue.end_ms))
        gap = self._pair_gap(cue.cue_id)
        targets = [value for value in (gap, self.axis.playhead_ms - start if self.axis.playhead_ms is not None else None)
                   if value is not None]
        wanted = self._snapped(delta_ms, targets)
        result = slide_cue(self._calibration, [(item.start_ms, item.end_ms) for item in self._target],
                           self._grabbed_cue, wanted)
        self._note_gesture(result, wanted, start, translate_text("Butée : réplique précédente"))
        if result.split_cues:
            cut = _cue_label(self._target[result.split_cues[0]])
            self._gesture_text += " · " + (
                translate_text("coupe en deux « {cue} » (à éviter avec « Cette réplique »)", cue=cut)
                if self.track is not None else translate_text("coupe en deux « {cue} »", cue=cut))
        elif result.moves_start:
            self._gesture_text += " · " + translate_text("toute la piste")
        return result

    def _drag_row(self, delta_ms: float) -> CueSpan:
        """Bord, ou réplique seule, déplacés ; bords de la référence appariée et tête de lecture aimantés."""
        assert self._grabbed_row is not None
        row, side = self._grabbed_row
        span = (row.cue.start_ms, row.cue.end_ms)
        fragments = cue_fragments(self._calibration, span)
        edge = fragments[-1].end_ms if side == _END else fragments[0].start_ms
        targets = [self.axis.playhead_ms - edge] if self.axis.playhead_ms is not None else []
        pair = next((self._pair_of_target[cue_id] for cue_id, known in self._rows.items()
                     if known is row and cue_id in self._pair_of_target), None)
        spans = self.placed_spans("reference") if pair is not None else {}
        matched = [spans[cue_id] for cue_id in pair.reference_ids if cue_id in spans] if pair is not None else []
        if matched:
            targets.append((max(end for _start, end in matched) if side == _END
                            else min(start for start, _end in matched)) - edge)
        wanted = self._snapped(delta_ms, targets)
        others = {id(known): (known.cue.start_ms, known.cue.end_ms) for known in self._rows.values() if known is not row}
        move = {_START: drag_cue_start, _END: drag_cue_end, _BODY: drag_cue}[side]
        result = move(self._calibration, span, others.values(), wanted, minimum_ms=self.minimum_ms)
        shrinks = (wanted > 0) if side == _START else (wanted < 0)
        self._note_gesture(result, wanted, edge, translate_text("Butée : durée minimale")
                           if side != _BODY and shrinks else translate_text("Butée : réplique voisine ou jonction"))
        if side != _BODY:
            length = sum(piece.end_ms - piece.start_ms
                         for piece in cue_fragments(self._calibration, (result.start_ms, result.end_ms))) / 1000.0
            self._gesture_text += " · " + translate_text("durée {length} s", length=f"{length:.2f}")
        return result

    def _show_row(self, row: EditedRow, span: CueSpan) -> None:
        """Aperçu d'une réplique retouchée : elle seule change de place."""
        moved = _placed([replace(row.cue, start_ms=span.start_ms, end_ms=span.end_ms)], self._calibration)
        kept = [piece for piece in self._base_pieces if self._rows.get(piece.cue_id) is not row]
        self._pieces = tuple(sorted([*kept, *moved], key=lambda piece: (piece.out_start_ms, piece.out_end_ms)))
        self._target_starts = _first_starts(self._pieces)
        self._refresh_pairs()
        self.update()

    def _note_gesture(self, result: GestureResult | CueSpan, wanted: float, from_ms: float, limit: str) -> None:
        """Déplacement obtenu affiché pendant le geste ; butée atteinte : trait et raison."""
        self._gesture_text = f"{result.applied_ms:+.0f} ms"
        self._limit_ms = None
        if abs(result.applied_ms - wanted) > 0.5:
            self._limit_ms = from_ms + result.applied_ms
            self._gesture_text += f" · {limit}"

    def _preview_edit(self, pos: QPointF) -> None:
        """Aperçu du geste d'édition en cours jusqu'à ``pos``."""
        moment = self.axis.time_at_x(pos.x())
        if self._press_kind == "create":
            self.axis.set_section_kind("silence" if self._gesture_kind == BLANK else "cut")
            self.axis.set_section(max(0.0, self._press_time_ms), max(0.0, moment))
            return
        if self._preview is None and self._row_preview is None:
            self._base_pieces = self._pieces
        delta = moment - self._press_time_ms
        if self._press_kind == "row":
            assert self._grabbed_row is not None
            self._row_preview = self._drag_row(delta)
            self._show_row(self._grabbed_row[0], self._row_preview)
            return
        self._preview = self._drag_zone(delta) if self._press_kind == "zone" else self._drag_cue(delta)
        chosen = self.zones.selected
        self._show_target(self._preview.calibration)
        if self._press_kind == "zone" and chosen is not None and self._grabbed is not None:
            zone, handle = self._grabbed
            moved = handle in (JunctionHandle.BLANK_START, JunctionHandle.CUT_START, JunctionHandle.BODY)
            self.zones.select_near(zone.kind, zone.start_ms + (self._preview.applied_ms if moved else 0.0))

    def _clear_preview(self) -> None:
        self._preview, self._limit_ms, self._gesture_text = None, None, ""
        self._grabbed, self._grabbed_row, self._row_preview = None, None, None

    def _finish_edit(self, kind: str) -> None:
        """Geste d'édition terminé : une seule édition émise ; sans changement, la frise revient à son état."""
        preview, chosen = self._preview, self.zones.selected
        grabbed, span = self._grabbed_row, self._row_preview
        self._clear_preview()
        if kind == "row":
            self._show_target(self._calibration)
            if grabbed is not None and span is not None and span.applied_ms:
                self._retime(*grabbed, span)
            return
        if kind == "create":
            section = self.axis.section
            self.axis.set_section(None)
            self.set_create_kind("")
            if section is None:
                return
            try:
                edited = add_zone(self._calibration, *section, blank=self._gesture_kind == BLANK)
            except ValueError:
                return
            wanted: tuple[str, float] | None = (self._gesture_kind, section[0])
        else:
            if preview is None:
                return
            edited = preview.calibration
            wanted = (chosen.kind, chosen.start_ms) if chosen is not None else None
        self._show_target(self._calibration)
        if edited != self._calibration:
            self.calibration_edited.emit(edited)
            if wanted is not None:
                self.zones.select_near(*wanted)
                self.update()

    def _retime(self, row: EditedRow, side: str, span: CueSpan) -> None:
        assert self.track is not None
        try:
            edits = self.track.retimed(row, start_ms=None if side == _END else span.start_ms,
                                       end_ms=None if side == _START else span.end_ms)
        except CueEditError:
            self.edit_refused.emit(translate_text("Horaires impossibles pour cette réplique."))
            return
        self.edits_changed.emit(edits)

    def remove_zone(self, zone: SyncZone) -> None:
        """Blanc ou coupe retiré ; l'autre partie d'une jonction mixte reste. Le blanc de début est le départ de la
        piste : réglé par son bord."""
        if not self.can_edit() or zone not in self.zones.zones or zone.junction.before is None:
            return
        edited = (self._calibration.with_junction(zone.junction, silence_ms=0.0) if zone.kind == BLANK
                  else self._calibration.with_junction(zone.junction, removed_ms=0.0))
        self.zones.selected = None
        self.calibration_edited.emit(edited)

    @property
    def gesture_text(self) -> str:
        """Déplacement et avertissement affichés pendant un geste (vide sinon)."""
        return self._gesture_text

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace) and self.zones.selected is not None:
            self.remove_zone(self.zones.selected)
            event.accept()
            return
        super().keyPressEvent(event)

    def _follow_gesture(self, pos: QPointF) -> bool:
        """Geste en cours suivi jusqu'à ``pos`` (mouvement ou relâchement) : bord de section, seuil de glisser
        franchi depuis le point de pression, décalage de la cible ou défilement ; faux sans geste en cours."""
        if self._press_kind is None:
            return False
        # Position déjà suivie (relâchement au point du dernier mouvement) : rien de répété. Bord de section : seule
        # l'abscisse compte (un écart vertical ne le déplace pas).
        if pos == self._gesture_pos or (self._press_kind == "edge" and pos.x() == self._gesture_pos.x()):
            return True
        self._gesture_pos = QPointF(pos)
        if self._press_kind == "stale":
            return True
        if self._press_kind == "edge":
            self.axis.move(pos)
            return True
        if not self._dragging and (pos - self._press_pos).manhattanLength() >= QApplication.startDragDistance():
            self._dragging = True
            if self._press_kind == "pan" and self.axis.can_pan:
                self.axis.begin_pan(self._press_pos.x())
        if self._dragging and self._press_kind == "target":
            self._drag_shift_ms = self.axis.time_at_x(pos.x()) - self._press_time_ms
            self.update()
        elif self._dragging and self._press_kind in ("zone", "cue", "create", "row"):
            self._preview_edit(pos)
        elif self._dragging and self.axis.is_panning:
            self.axis.pan_to(pos.x())
        return True

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        self._free_move = bool(event.modifiers() & Qt.KeyboardModifier.AltModifier)
        if self._follow_gesture(pos):
            event.accept()
            return
        lane = self.lane_at(pos)
        kind, what = self._edit_at(pos, lane, event.modifiers())
        edge = self._cue_edge_at(pos) if kind == "row" and what[1] != _BODY else None
        self._hover_edge(edge[2] if edge is not None else None)
        if self.axis.section_edge_near(pos.x()) is None and (kind or lane == "target"):
            self.setCursor(Qt.CursorShape.CrossCursor if kind == "create"
                           else Qt.CursorShape.ForbiddenCursor if kind == "fixed"
                           else Qt.CursorShape.SizeAllCursor if kind == "cue" or (
                               kind in ("zone", "row") and what[1] in (JunctionHandle.BODY, _BODY))
                           else Qt.CursorShape.SizeHorCursor)
            return
        if not self.axis.move(pos):
            super().mouseMoveEvent(event)

    def _hover_edge(self, moment_ms: float | None) -> None:
        if moment_ms != self._hovered_edge_ms:
            self._hovered_edge_ms = moment_ms
            self.update()

    def leaveEvent(self, event: QEvent) -> None:
        self._hover_edge(None)
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        """Un geste, une action, d'après la position de relâchement : bord de section, défilement, décalage glissé
        (aucun si le pointeur est revenu à son point de départ), sinon clic (sélection)."""
        if event.button() != Qt.MouseButton.LeftButton or self._press_kind is None:
            super().mouseReleaseEvent(event)
            return
        self._free_move = bool(event.modifiers() & Qt.KeyboardModifier.AltModifier)
        self._follow_gesture(event.position())
        kind, dragged = self._press_kind, self._dragging
        self._press_kind, self._dragging = None, False
        if kind in ("zone", "cue", "create", "row") and dragged:
            self._finish_edit(kind)
            event.accept()
            return
        self._clear_preview()
        if kind == "edge" or (kind == "pan" and self.axis.is_panning):
            self.axis.release(event.button())
        if kind == "target" and dragged:
            shift, self._drag_shift_ms = self._drag_shift_ms, 0.0
            self.update()
            if abs(shift) > 1e-9:
                self.shift_dragged.emit(round(shift, 3), self._drag_segment)
        elif kind == "create":
            self.set_create_kind("")
        elif kind not in ("edge", "stale", "zone") and not dragged:
            if self.zones.selected is not None:
                self.zones.selected = None
                self.update()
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
        if self._zone_at(event.position()) is not None:
            event.accept()
            return
        pair = self.hit(event.position()).pair
        if pair is not None and self._geometry.get(pair) is not None:
            self._selected = pair
            self.update()
            self.pair_activated.emit(pair)
        event.accept()

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        self.context_zone = self._zone_at(QPointF(event.pos()))
        found = self.hit(event.pos())
        self.context_row = (self.edited_row(found.piece.cue_id) if found.lane == "target" and found.piece is not None
                            else None)
        self.context_requested.emit(self.time_at(event.pos()), event.globalPos(), found.pair)
        event.accept()

    def time_at(self, pos: QPointF | QPoint) -> float:
        """Instant (ms) visé à ``pos`` : barre de densité = toute la fenêtre, ailleurs = plage visible."""
        if self.lane_at(pos) == "density":
            return self.axis.start_time_ms + pos.x() / max(1, self.width()) * self.axis.window_duration_ms
        return self.axis.time_at_x(pos.x())

    def _jump_to(self, moment_ms: float) -> None:
        """Instant centré dans la vue (clic dans la barre de densité)."""
        self.center_on(moment_ms)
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
        if "reference" in rects:
            self._paint_cues(painter, rects["reference"], "reference")
        self._paint_cues(painter, rects["target"], "target")
        self._paint_hovered_edge(painter, rects["target"])
        if "links" in rects:
            self._paint_links(painter, rects["links"])
        self.zones.paint(painter, rects, self._removed_cues())
        self.axis.paint_section(painter, width, frise)
        self.axis.paint_junctions(painter, frise)
        self._paint_lane_labels(painter, rects)
        self.axis.paint_playhead(painter, width, frise)
        self._paint_density(painter, rects["density"])
        self._paint_gesture(painter, rects["target"])
        if self._message:
            self._paint_message(painter, frise - _scale(TICKS_BAND_PX))

    def _paint_hovered_edge(self, painter: QPainter, lane: QRect) -> None:
        """Bord de réplique que saisirait un clic."""
        if self._hovered_edge_ms is None or self._press_kind is not None:
            return
        x, pad = self.axis.x_at_time(self._hovered_edge_ms), _scale(4)
        painter.setPen(QPen(QColor(_C.TEXT_PRI), _scale(3.0)))
        painter.drawLine(QLineF(x, lane.top() + pad, x, lane.top() + lane.height() - pad))

    def _removed_cues(self) -> list[tuple[float, float, str]]:
        """Répliques (cible) qui touchent la partie retirée par la coupe choisie."""
        zone = self.zones.selected
        if zone is None or zone.kind != CUT:
            return []
        first, last = zone.junction.donor_ms, zone.junction.donor_ms + zone.junction.removed_ms
        return [(cue.start_ms, cue.end_ms, _cue_label(cue)) for cue in self._target
                if cue.end_ms > first and cue.start_ms < last]

    def _paint_gesture(self, painter: QPainter, lane: QRect) -> None:
        """Geste en cours : déplacement près du pointeur ; butée : trait."""
        if not self._gesture_text:
            return
        if self._limit_ms is not None:
            x = int(self.axis.x_at_time(self._limit_ms))
            painter.setPen(QPen(QColor(_C.WARN), _scale(2.5)))
            painter.drawLine(x, 0, x, lane.bottom())
        font = QFont()
        font.setPixelSize(_font_px(10))
        font.setBold(True)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        width = min(self.width(), metrics.horizontalAdvance(self._gesture_text) + _scale(12))
        left = max(0, min(self.width() - width, int(self._gesture_pos.x()) + _scale(10)))
        box = QRect(left, lane.top() - metrics.height() - _scale(4), width, metrics.height() + _scale(4))
        box.moveTop(max(0, box.top()))
        painter.fillRect(box, QColor(_C.BG_PANEL))
        painter.setPen(QColor(_C.WARN if self._limit_ms is not None else _C.TEXT_PRI))
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter,
                         metrics.elidedText(self._gesture_text, Qt.TextElideMode.ElideRight, width - _scale(8)))

    def _paint_message(self, painter: QPainter, height: int) -> None:
        font = QFont()
        font.setPixelSize(_font_px(11))
        painter.setFont(font)
        area = QRect(0, 0, self.width(), max(1, height))
        text = painter.fontMetrics().boundingRect(area, int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap),
                                                  self._message).adjusted(-_scale(10), -_scale(5), _scale(10), _scale(5))
        background = QColor(_C.BG_PANEL)
        background.setAlpha(225)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(background)
        painter.drawRoundedRect(text, _scale(5), _scale(5))
        painter.setPen(QColor(_C.TEXT_SEC))
        painter.drawText(area, int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap), self._message)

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

    def _box_style(self, painter: QPainter, color: str, state: str, selected: bool) -> None:
        """Remplissage plein (couple placé), hachuré à bordure pointillée (sans couple) ou quadrillé à bordure
        tiretée (couple dont l'autre côté n'est pas joué) ; couple choisi souligné."""
        base = QColor(color)
        fill = QColor(base)
        fill.setAlpha(80 if state == MATCHED else 150)
        pattern = {MATCHED: Qt.BrushStyle.SolidPattern, UNPLACED: Qt.BrushStyle.DiagCrossPattern,
                   UNMATCHED: Qt.BrushStyle.BDiagPattern}[state]
        pen = QPen(QColor(_C.TEXT_PRI) if selected else base, _scale(2.0 if selected else 1.0))
        pen.setStyle({MATCHED: Qt.PenStyle.SolidLine, UNPLACED: Qt.PenStyle.DashLine,
                      UNMATCHED: Qt.PenStyle.DotLine}[state])
        painter.setPen(pen)
        painter.setBrush(QBrush(fill, pattern))

    def _box_rect(self, start_ms: float, end_ms: float, lane: QRect) -> QRect:
        x1, x2 = int(self.axis.x_at_time(start_ms)), int(self.axis.x_at_time(end_ms))
        pad = _scale(5)
        return QRect(x1, lane.top() + pad, max(_scale(3), x2 - x1), lane.height() - 2 * pad)

    def _draw_cue_content(self, painter: QPainter, rect: QRect, cue: SubtitleCue) -> None:
        """Texte élidé de la réplique (masqué sous :data:`TEXT_MIN_PX`) ; réplique image : vignette sur fond sombre
        neutre, réduite à la place disponible."""
        if rect.width() < _scale(TEXT_MIN_PX):
            return
        if cue.image is not None:
            self._draw_thumbnail(painter, rect, cue)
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

    def _draw_thumbnail(self, painter: QPainter, rect: QRect, cue: SubtitleCue) -> None:
        inner = rect.adjusted(_scale(2), _scale(2), -_scale(2), -_scale(2))
        painter.fillRect(inner, QColor(_C.SUBTITLE_IMAGE_BG))
        thumb = self.images.thumbnail(cue.image, inner.height()) if self.images is not None else None
        if thumb is None or thumb.isNull():
            painter.setPen(QColor(_C.TEXT_DIM))
            painter.drawText(inner, Qt.AlignmentFlag.AlignCenter, translate_text("Image"))
            return
        if thumb.width() > inner.width():
            thumb = thumb.scaledToWidth(inner.width(), Qt.TransformationMode.SmoothTransformation)
        top = inner.top() + (inner.height() - thumb.height()) // 2
        painter.drawImage(inner.left(), top, thumb)

    def _paint_cues(self, painter: QPainter, lane: QRect, side: str) -> None:
        """Morceaux visibles d'un couloir (cible : décalage du glisser en cours compris) ; texte dans la plus large
        partie visible des morceaux de chaque réplique."""
        reference = side == "reference"
        pieces = self._reference_pieces if reference else self._pieces
        cues = self._reference_by_id if reference else self._target_by_id
        pairs = self._pair_of_reference if reference else self._pair_of_target
        color = _C.WAVE_REF if reference else _C.ACCENT
        start, end = self.axis.visible_range()
        widest: dict[CueId, QRect] = {}
        for piece in pieces:
            shift = 0.0 if reference else self._drag_offset(piece.out_start_ms)
            if piece.out_end_ms + shift < start or piece.out_start_ms + shift > end:
                continue
            pair = pairs.get(piece.cue_id)
            self._box_style(painter, color, self.cue_state(side, piece.cue_id),
                            pair is not None and pair == self._selected)
            rect = self._box_rect(piece.out_start_ms + shift, piece.out_end_ms + shift, lane)
            painter.drawRoundedRect(rect, _scale(3), _scale(3))
            row = None if reference else self._rows.get(piece.cue_id)
            if row is not None and row.edited:  # réplique retouchée : liseré bas
                painter.fillRect(QRect(rect.left(), rect.bottom() - _scale(3), rect.width(), _scale(3)), QColor(_C.INFO))
            # Texte dans la partie visible du morceau (début sorti de la vue au zoom : texte toujours lisible).
            shown = rect.intersected(QRect(0, rect.top(), self.width(), rect.height()))
            if piece.cue_id not in widest or shown.width() > widest[piece.cue_id].width():
                widest[piece.cue_id] = shown
        for cue_id, rect in widest.items():
            self._draw_cue_content(painter, rect, cues[cue_id])

    def _paint_links(self, painter: QPainter, lane: QRect) -> None:
        colors = {"fine": _C.OK, "dashed": _C.WARN, "thick": _C.ERROR}
        for pair, style, line in self._link_lines(lane):
            pen = QPen(QColor(colors[style]), _scale(_LINK_WIDTHS[style] + (1.0 if pair == self._selected else 0.0)))
            pen.setStyle(Qt.PenStyle.DashLine if style == "dashed" else Qt.PenStyle.SolidLine)
            painter.setPen(pen)
            painter.drawLine(line)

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
        répliques placées autrement en sortie (liseré bas), plage visible encadrée."""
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
        rows = [("target", rect.top() + half, _C.ACCENT)]
        if self._reference_visible:
            rows.insert(0, ("reference", rect.top(), _C.WAVE_REF))
        for key, top, color in rows:
            pen = QColor(color)
            pen.setAlpha(140)
            painter.setPen(pen)
            # Une ligne par colonne de pixels : le coût ne croît pas avec le nombre de répliques.
            columns = sorted({x_of(moment) for moment in marks[key]})
            painter.drawLines([QLineF(x, top, x, top + half) for x in columns])
        painter.setPen(QPen(QColor(_C.ERROR), _scale(1.5)))
        painter.drawLines([QLineF(x, rect.top(), x, rect.bottom())
                           for x in sorted({x_of(moment) for moment in marks["large_deltas"]})])
        painter.setPen(QPen(QColor(_C.SYNC_CUT), _scale(2.0)))
        painter.drawLines([QLineF(x_of(moment), rect.top(), x_of(moment), rect.bottom()) for moment in
                           marks["junctions"]])
        band = _scale(2)
        for start, end in marks["elsewhere"]:
            painter.fillRect(QRect(x_of(start), rect.bottom() - band + 1, max(2, x_of(end) - x_of(start)), band),
                             QColor(_C.INFO))
        start, end = self.axis.visible_range()
        painter.setPen(QPen(QColor(_C.BORDER_LT), _scale(1.0)))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(QRect(x_of(start), rect.top(), max(2, x_of(end) - x_of(start)), rect.height() - 1))
