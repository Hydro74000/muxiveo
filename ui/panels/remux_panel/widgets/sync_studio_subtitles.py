"""Mode sous-titres du Synchro Studio : frise des répliques, correspondances et comparaison de textes.

Les couples viennent d'un appariement sous la synchro affichée (ouverture, « Réapparier », mesure appliquée), jamais
d'un calcul qui la modifierait ; ils restent fixes pendant les réglages, seuls leurs écarts suivent. Un couple ignoré est
écarté tout de suite et ne revient ni au réappariement ni à la mesure, pour la session.
"""
from __future__ import annotations

from typing import Callable, Iterable, Mapping, MutableSet, Sequence

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QWidget

from core.i18n import translate_text
from core.subtitles.cue_edits import EditedTrack
from core.subtitles.cues import SubtitleCue
from core.subtitles.match import CueId, CuePair, SubtitleComparison, known_pairs
from core.workflows.cadence import parse_framerate_fraction
from core.workflows.sync_calibration import SyncCalibration, compose_calibrations
from core.workflows.sync_ownership import subtitle_kind
from ui.widgets.subtitle_compare_view import SubtitleCompareView
from ui.widgets.subtitle_images import SubtitleImages
from ui.widgets.subtitle_pairs_view import (
    PairRow, SubtitlePairsPanel, SubtitleTextPanel, build_rows, summarize,
)

#: Durée visible de la frise à l'ouverture et sur « Vue 30 s » (ms).
DEFAULT_VISIBLE_MS = 30_000.0
#: Marge laissée avant la première réplique à l'ouverture (ms).
_LEAD_MS = 2_000.0
#: Réglage continu du décalage : positions de sortie recalculées une fois posé (ms).
_POSITIONS_DELAY_MS = 150
#: Écart au-delà duquel une réplique est « placée autrement » en sortie (ms).
ELSEWHERE_TOLERANCE_MS = 1.0

#: Positions de sortie si la synchro du studio était validée (``None`` : inconnues) : cible ``C``, référence ``P_ref``
#: (``None`` : studio déjà sur l'axe de sortie).
OutputPositions = tuple[SyncCalibration, "SyncCalibration | None"]

#: Portée d'une coupe, d'un blanc ou d'un déplacement : la piste seule, d'autres pistes de sa source, son compris.
SCOPE_TRACK, SCOPE_SOURCE, SCOPE_AUDIO = "track", "source", "audio"


def scope_text(scope: str | None, *, alone: bool = False) -> str:
    """Portée des gestes, affichée avant le premier (vide : inconnue) ; ``alone`` : une réplique se déplace seule."""
    if alone:
        return {
            SCOPE_TRACK: translate_text("Coupes et blancs : cette piste seule."),
            SCOPE_SOURCE: translate_text("Coupes et blancs : aussi les autres sous-titres de cette source."),
            SCOPE_AUDIO: translate_text("Coupes et blancs : aussi le son de cette source."),
        }.get(scope or "", "")
    return {
        SCOPE_TRACK: translate_text("Coupes, blancs et déplacements : cette piste seule."),
        SCOPE_SOURCE: translate_text("Coupes, blancs et déplacements : aussi les autres sous-titres de cette source."),
        SCOPE_AUDIO: translate_text("Coupes, blancs et déplacements : aussi le son de cette source."),
    }.get(scope or "", "")


def _eligible_subtitle(entry: object) -> bool:
    return (getattr(entry, "track_type", "") == "subtitle"
            and subtitle_kind(getattr(entry, "orig_codec", "") or getattr(entry, "codec", "")) is not None)


def subtitle_mode(target: object, reference: object | None) -> bool:
    """Vue des répliques : cible sous-titre (texte, PGS, VobSub), référence sous-titre ou absente ; sinon forme
    d'onde."""
    return _eligible_subtitle(target) and (reference is None or _eligible_subtitle(reference))


def frame_duration_ms(frame_rate: object) -> float | None:
    """Durée d'une image (ms) d'une cadence vidéo (« 24000/1001 », 25, « 23.976 ») ; ``None`` : inconnue."""
    rate = parse_framerate_fraction(frame_rate)  # type: ignore[arg-type]
    return float(1000 / rate) if rate else None


def source_segment_index(calibration: SyncCalibration, source_ms: float) -> int:
    """Segment de la calibration qui contient un instant de la piste cible (le premier est ouvert vers le passé)."""
    return max(index for index, segment in enumerate(calibration.segments) if index == 0 or segment.start_ms <= source_ms)


def alignment_shift(calibration: SyncCalibration, reference_start_ms: float, target_start_ms: float) -> tuple[int, float]:
    """Segment et décalage qui posent ``target_start_ms`` (axe source de la cible, début jamais rogné par une jonction)
    sur ``reference_start_ms`` (axe du studio)."""
    cadence = calibration.cadence_mismatch
    ratio = cadence.time_stretch_ratio if cadence is not None else 1.0
    return source_segment_index(calibration, target_start_ms), reference_start_ms - target_start_ms * ratio


def placed_elsewhere(cues: Sequence[SubtitleCue], shown: SyncCalibration, output: SyncCalibration,
                     reference: SyncCalibration | None) -> dict[CueId, float | None]:
    """Répliques que la sortie place autrement que le studio et leur début en sortie (``None`` : non jouées).

    ``shown`` : synchro affichée ; ``output`` : position de la cible si elle était validée ; ``reference`` : position de la
    référence dans la sortie (``None`` : studio déjà sur l'axe de sortie)."""
    expected = shown if reference is None else compose_calibrations(shown, reference)
    moved: dict[CueId, float | None] = {}
    for cue in cues:
        if cue.cue_id is None:
            continue
        wanted = list(expected.intervals(cue.start_ms, cue.end_ms))
        real = list(output.intervals(cue.start_ms, cue.end_ms))
        same = len(wanted) == len(real) and all(
            abs(a - c) <= ELSEWHERE_TOLERANCE_MS and abs(b - d) <= ELSEWHERE_TOLERANCE_MS
            for (a, b), (c, d) in zip(wanted, real))
        if not same:
            moved[cue.cue_id] = real[0][0] if real else None
    return moved


class SubtitleStudio(QObject):
    """Frise, « Correspondances » et « Comparaison » d'une cible sous-titre ; le studio garde la calibration."""

    #: Décalage demandé (glisser, alignement sur une réplique) : segment, valeur (ms).
    shift_requested = Signal(int, float)
    #: Zone ou réplique déplacée sur la frise : calibration obtenue.
    calibration_edited = Signal(object)
    #: Bord d'une réplique, ou réplique seule, déplacés sur la frise : retouches obtenues ; refus : raison.
    edits_changed = Signal(object)
    edit_refused = Signal(str)
    #: Positions de sortie relues (portée des gestes à relire avec elles).
    positions_refreshed = Signal()
    #: Couples à chercher de nouveau sous la synchro affichée.
    rematch_requested = Signal()
    #: Textes d'un couple ou d'une réplique seule à comparer (faux : plus aucun choix).
    row_chosen = Signal(bool)

    def __init__(self, parent: QWidget, *, has_reference: bool, frame_ms: float | None = None,
                 ignored: MutableSet[tuple[CueId, CueId]] | None = None,
                 positions: Callable[[], OutputPositions | None] | None = None,
                 images: SubtitleImages | None = None) -> None:
        """``ignored`` : couples écartés, partagés par l'appelant pour la session ; ``frame_ms`` : durée d'une image de
        la vidéo de sortie ; ``positions`` : positions de sortie si la synchro affichée était validée ; ``images`` :
        images des pistes PGS / VobSub (vignettes, comparaison)."""
        super().__init__(parent)
        self.has_reference = has_reference
        self.ignored: MutableSet[tuple[CueId, CueId]] = ignored if ignored is not None else set()
        self._positions = positions
        self._calibration = SyncCalibration.linear(0)
        self._pairs: tuple[CuePair, ...] = ()
        self._method = ""
        self._elsewhere: dict[CueId, float | None] = {}
        self._row: PairRow | None = None
        self._moment: float | None = None  # instant demandé (None : première réplique)

        self.view = SubtitleCompareView(parent, reference_label=translate_text("Référence"),
                                        target_label=translate_text("Cible décalée"))
        self.view.set_reference_visible(has_reference)
        self.view.images = images
        if frame_ms is not None:
            self.view.set_frame_duration_ms(frame_ms)
        self.pairs_panel = SubtitlePairsPanel(parent)
        self.text_panel = SubtitleTextPanel(parent)
        self.text_panel.images = images
        if not has_reference:
            self.pairs_panel.hide()
            self.text_panel.hide()
        self.view.shift_dragged.connect(self._on_shift_dragged)
        self.view.calibration_edited.connect(self.calibration_edited)
        self.view.edits_changed.connect(self.edits_changed)
        self.view.edit_refused.connect(self.edit_refused)
        self.view.pair_selected.connect(self._on_view_pair_selected)
        self.view.pair_activated.connect(self.align)
        self.pairs_panel.row_selected.connect(self._on_row_selected)
        self.pairs_panel.pair_activated.connect(self.align)
        self.pairs_panel.rematch_requested.connect(self.rematch_requested)
        self._positions_timer = QTimer(self)
        self._positions_timer.setSingleShot(True)
        self._positions_timer.setInterval(_POSITIONS_DELAY_MS)
        self._positions_timer.timeout.connect(self.refresh_positions)

    # ── Données ────────────────────────────────────────────────────────────────────────────────────────────────
    @property
    def frame_ms(self) -> float:
        return self.view.frame_ms

    @property
    def pairs(self) -> tuple[CuePair, ...]:
        return self._pairs

    @property
    def elsewhere(self) -> Mapping[CueId, float | None]:
        """Répliques de la cible que la sortie placerait autrement que la frise."""
        return self._elsewhere

    def set_cues(self, reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue],
                 track: EditedTrack | None = None) -> None:
        """Répliques lues (chaque côté sur son axe source) ; ``track`` : celles de la cible, à retoucher ; l'instant
        demandé reste affiché."""
        duration = self.view.axis.visible_duration_ms if self.view.cues("target") else DEFAULT_VISIBLE_MS
        self.view.set_cues(reference, target, track)
        self.view.set_visible_duration(duration)
        self.show_moment(self._moment)
        self._refresh()
        self._positions_timer.start()

    def set_target_cues(self, target: Sequence[SubtitleCue], track: EditedTrack | None = None) -> None:
        """Répliques de la cible retouchées : vue inchangée, couples gardés sauf ceux d'une réplique remplacée."""
        self.view.set_target_cues(target, track)
        known = {cue.cue_id for cue in self.view.cues("target")}
        self._set_pairs([pair for pair in self._pairs if known.issuperset(pair.target_ids)])
        self._positions_timer.start()

    def set_calibration(self, calibration: SyncCalibration) -> None:
        """Synchro affichée : répliques replacées, couples inchangés, écarts recalculés."""
        self._calibration = calibration
        self.view.set_calibration(calibration)
        self._refresh()
        self._positions_timer.start()

    def set_pairing(self) -> None:
        """Appariement en cours : le studio reste utilisable."""
        self.pairs_panel.rematch_btn.setEnabled(False)
        self.pairs_panel.status.setText(translate_text("Appariement en cours…"))

    def set_comparison(self, comparison: SubtitleComparison) -> None:
        """Couples trouvés sous la synchro affichée (couples ignorés entre-temps écartés)."""
        self.pairs_panel.rematch_btn.setEnabled(True)
        self.pairs_panel.status.setText(
            translate_text("Langues différentes : couples d'après la durée, les nombres et la ponctuation.")
            if comparison.method == "layout" else "")
        self._method = comparison.method
        self._drop_ignored_pairs(comparison.pairs)

    def set_pairing_failure(self, message: str) -> None:
        self.pairs_panel.rematch_btn.setEnabled(True)
        self.pairs_panel.status.setText(translate_text("Appariement impossible : {error}", error=message))

    # ── Affichage ──────────────────────────────────────────────────────────────────────────────────────────────
    def show_moment(self, moment_ms: float | None) -> None:
        """Instant centré dans la frise ; ``None`` : première réplique, au début de la vue."""
        self._moment = moment_ms
        if moment_ms is None:
            starts = [pieces[0].out_start_ms for pieces in (self.view.reference_pieces(), self.view.target_pieces()) if pieces]
            first = max(0.0, min(starts) - _LEAD_MS) if starts else 0.0
            moment_ms = first + self.view.axis.visible_duration_ms / 2
        self.view.center_on(moment_ms)

    def reset_zoom(self) -> None:
        self.view.set_visible_duration(DEFAULT_VISIBLE_MS)

    def refresh_positions(self) -> None:
        """Répliques que la sortie placerait autrement que la frise (positions de l'appelant)."""
        self._positions_timer.stop()
        found = self._positions() if self._positions is not None else None
        moved: dict[CueId, float | None] = {}
        if found is not None:
            output, reference = found
            moved = placed_elsewhere(self.view.cues("target"), self._calibration, output, reference)
        spans = self.view.placed_spans("target")
        self.view.set_elsewhere_ranges([spans[cue_id] for cue_id in moved if cue_id in spans])
        if moved != self._elsewhere:
            self._elsewhere = moved
            self._refresh()
        self.positions_refreshed.emit()

    def stop(self) -> None:
        """Fermeture du studio : plus aucun calcul différé."""
        self._positions_timer.stop()
        self._positions = None

    def _refresh(self) -> None:
        if not self.has_reference:
            return
        calibration = self._calibration
        projection = self.view.reference_calibration
        rows = build_rows(
            self.view.cues("reference"), self.view.cues("target"), self._pairs,
            self.view.placed_spans("reference"), self.view.placed_spans("target"),
            reference_time=projection.output_time_ms if projection is not None else float,
            target_time=calibration.output_time_ms, elsewhere=self._elsewhere)
        self.pairs_panel.set_rows(rows, self.frame_ms)
        self.pairs_panel.set_summary(summarize(rows, self.frame_ms, elsewhere=len(self._elsewhere)),
                                     len(calibration.segments))
        key = self._row.key if self._row is not None else None
        self._show_row(next((row for row in rows if row.key == key), None) if key is not None else None)

    def _set_pairs(self, pairs: Sequence[CuePair]) -> None:
        self._pairs = tuple(pairs)
        self.view.set_pairs(self._pairs)
        self._refresh()

    def _show_row(self, row: PairRow | None) -> None:
        self._row = row
        if row is not None:
            self.text_panel.show_row(row, highlight=self._method != "layout")
        self.row_chosen.emit(row is not None)

    def _on_view_pair_selected(self, pair: CuePair | None) -> None:
        self.pairs_panel.select_pair(pair)
        self._show_row(next((row for row in self.pairs_panel.model.rows if row.pair is pair), None)
                       if pair is not None else None)

    def _on_row_selected(self, row: PairRow | None) -> None:
        self._show_row(row)
        self.view.set_selected_pair(row.pair if row is not None else None)
        if row is not None:
            self.show_moment(row.position_ms)

    # ── Actions ────────────────────────────────────────────────────────────────────────────────────────────────
    def _on_shift_dragged(self, delta_ms: float, segment: int) -> None:
        self.shift_requested.emit(segment, self._calibration.segments[segment].shift_ms + delta_ms)

    def align(self, pair: CuePair) -> None:
        """Segment de la première réplique cible du couple décalé pour qu'elle commence avec la référence."""
        reference = self.view.placed_spans("reference")
        starts = [reference[cue_id][0] for cue_id in pair.reference_ids if cue_id in reference]
        sources = [cue.start_ms for cue in self.view.cues("target") if cue.cue_id in pair.target_ids]
        if starts and sources:
            self.shift_requested.emit(*alignment_shift(self._calibration, min(starts), min(sources)))

    @staticmethod
    def _members(pair: CuePair) -> set[tuple[CueId, CueId]]:
        return {(reference, target) for reference in pair.reference_ids for target in pair.target_ids}

    def ignore(self, pair: CuePair) -> None:
        """Couple écarté du bilan et des couleurs tout de suite, puis des appariements et des mesures de la session."""
        self.ignored |= self._members(pair)
        self._drop_ignored_pairs(self._pairs)

    def _drop_ignored_pairs(self, pairs: Iterable[CuePair]) -> None:
        """Couples affichés, ignorés écartés d'après leurs répliques (un appariement terminé entre-temps en crée de
        nouveaux objets)."""
        self._set_pairs([pair for pair in pairs if not self.ignored & self._members(pair)])

    def own_ignored(self) -> set[tuple[CueId, CueId]]:
        """Couples ignorés entre les deux pistes affichées."""
        return known_pairs(self.ignored, self.view.cues("reference"), self.view.cues("target"))

    def restore_ignored(self) -> None:
        self.ignored -= self.own_ignored()
        self.rematch_requested.emit()
