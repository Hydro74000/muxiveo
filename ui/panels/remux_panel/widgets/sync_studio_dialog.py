"""Boîte de dialogue Synchro Studio : forme d'onde ou répliques (cible et référence texte), micro-ajustement et
écoute de la sortie prévue."""
from __future__ import annotations

from dataclasses import dataclass, replace
from fractions import Fraction
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, NamedTuple

import numpy as np
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QRadioButton,
    QScrollBar,
    QSlider,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.bluray import analysis_title, require_bluray_opens
from core.i18n import translate_text
from core.subtitles.cue_edits import CueEditError, CueEdits, CuePlan, EditedRow, EditedTrack
from core.subtitles.cues import SubtitleCueTrack
from core.workflows.audio_sync import AudioSyncReviewRequired, AudioSyncTrack
from core.workflows.audio_sync_scan import AudioSyncScanner
from core.workflows.cadence import CadenceMismatch, active_cadence
from core.workflows.cue_gestures import MIN_CUE_MS
from core.workflows.remux_models import TrackEntry
from core.workflows.sync_calibration import (
    NEGLIGIBLE_SYNC_MS, SyncCalibration, SyncSegment, effective_calibration, relative_cadence,
)
from core.workflows.sync_ownership import is_linear, subtitle_kind
from ui.design_system import colors as _C, font_px as _font_px, scale as _scale
from ui.panels.remux_panel.theme import (
    _card,
    _input_style,
    _primary_button,
    _secondary_button,
    _section_label,
    _table_style,
)
from ui.styles import _bolt_icon, _slider_style
from ui.shutdown import Shutdown, defer_close
from ui.panels.remux_panel.widgets.sync_listen import SyncListen
from ui.panels.remux_panel.widgets.sync_studio_subtitles import (
    SCOPE_TRACK, OutputPositions, SubtitleStudio, scope_text, subtitle_mode,
)
from ui.widgets.content_table import ContentTableWidget
from ui.widgets.surface import CollapsibleCard
from ui.widgets.sync_zones import BLANK, CUT
from ui.widgets.timeline_axis import TimelineAxis, parse_time_ms as _parse_timestamp_ms
from ui.widgets.waveform_view import WaveformView

if TYPE_CHECKING:
    from PySide6.QtWidgets import QPushButton

    from core.subtitles.match import CueId, CuePair, SubtitleComparison
    from core.workflows.listen_placement import ListenPlan
    from ui.panels.remux_panel.models import ListenMemory
    from core.workflows.preparation_cache import PreparationCache

# Demi-fenêtre affichée autour d'un instant saisi manuellement (20 s au total).
_GOTO_HALF_WINDOW_S = 10.0
# Longueur proposée quand une section n'a qu'un bord défini.
_DEFAULT_SECTION_MS = 1000.0
# Fenêtre affichée (s, axe de sortie) et marge des extraits cibles autour de leur plage (ms) :
# un réglage du décalage dans cette marge ne recharge rien.
_WINDOW_S = 20.0
_TARGET_MARGIN_MS = 2000.0
# Décalage saisissable (±24 h) : jamais d'écrêtage d'une synchro mesurée ou alignée.
_MAX_SHIFT_MS = 86_400_000.0
# Annuler / Rétablir : pas gardés ; réglages du même champ plus rapprochés que ce délai (s) = un seul pas.
_MAX_UNDO, _MERGE_EDITS_S = 200, 0.8
# Nature de la piste affichée dans l'en-tête (texte traduit).
_TRACK_TYPE_NAMES = {"audio": "Audio", "subtitle": "Sous-titre", "video": "Vidéo"}


def _same_ratio(first: str | None, second: str | None) -> bool:
    """Rapports de cadence égaux, comparés comme fractions (« 1001/960 » = « 25025/24000 »)."""
    if not first or not second:
        return False
    try:
        return Fraction(first) == Fraction(second)
    except (ValueError, ZeroDivisionError):
        return first == second


def _pitch_method(calibration: SyncCalibration) -> str | None:
    """Méthode retenue par l'analyse de hauteur de la calibration, s'il y en a une."""
    pitch = calibration.cadence_pitch_analysis
    selected = pitch.get("selected_method") if isinstance(pitch, dict) else getattr(pitch, "selected_method", "")
    return selected if selected in ("asetrate", "atempo") else None


class RoleCues(NamedTuple):
    """Lecture des répliques d'un rôle : diagnostic, répliques du fichier, piste image lue, événements de durée nulle
    (début, texte : comptés par les retouches)."""
    text: str
    cues: list
    bitmap: object | None = None
    instants: tuple[tuple[float, str], ...] = ()


@dataclass(frozen=True)
class _Draft:
    """Synchro et retouches affichées, et ce qui les accompagne : un pas d'annulation."""
    calibration: SyncCalibration
    action: str
    quick_validated: bool
    cadence_method_set: bool
    cadence_unchecked: bool
    review_ranges_ms: tuple[tuple[float, float], ...]
    review_kind: str
    host: object
    edits: CueEdits
    corrections: tuple[tuple[str, str], ...] | None


class _StatusLabel(QLabel):
    """Ligne d'état : sans place réservée quand elle est vide."""

    def __init__(self) -> None:
        super().__init__()
        self.setWordWrap(True)
        self.hide()

    def setText(self, text: str) -> None:
        super().setText(text)
        self.setVisible(bool(text))


class SyncStudioDialog(QDialog):
    """Éditeur d'inspection et d'ajustement acoustique partagé par Remux et Hybrid."""

    _waveform_loading = Signal(str)
    _cues_unavailable = Signal(str)
    #: Diagnostics de lecture par rôle ({"ref"|"tgt": texte}) : seuls les rôles lus à cette tentative sont remplacés.
    _cue_role_status = Signal(object)
    _segment_audio_ready = Signal(object, object, object, float, object)
    _auto_sub_sync_ready = Signal(object)
    _auto_sub_sync_failed = Signal(str)
    _auto_sub_sync_warnings = Signal(object)
    _auto_sync_review = Signal(object, object, str)
    _duration_ready = Signal(float)
    _cadence_resolved = Signal(object, object)
    #: Appariement terminé : jeton, couples (``SubtitleComparison`` ou ``None``), motif d'échec.
    _pairing_ready = Signal(int, object, str)
    calibration_changed = Signal(object)
    #: Même changement que ``calibration_changed``, avec son action (édition ou mesure) et sa portée
    #: (``core.workflows.sync_ownership.StudioResult``) : le Hybrid Studio en décide l'enregistrement.
    studio_result = Signal(object)

    def __init__(
        self,
        target_entry: TrackEntry,
        target_source_path: Path,
        target_stream_index: int,
        reference_entry: TrackEntry | None,
        reference_source_path: Path | None,
        reference_stream_index: int | None,
        calibration: SyncCalibration | dict | None = None,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
        parent: QWidget | None = None,
        embedded: bool = False,
        crossfade_ms: int = 80,
        quick_validated: bool = False,
        review_ranges_ms: tuple[tuple[float, float], ...] = (),
        review_kind: str = "gaps",
        review_details: str = "",
        cadence_hint: CadenceMismatch | None = None,
        cadence_audio_method: str = "auto",
        apply_cadence_hint: bool = True,
        cadence_declined: bool = False,
        analysis_stream_index: int | None = None,
        cadence_choices: tuple[CadenceMismatch, ...] = (),
        cue_cache: PreparationCache | None = None,
        target_element_count: int | None = None,
        reference_element_count: int | None = None,
        measurement_transform: Callable[[SyncCalibration], SyncCalibration] | None = None,
        position_notice: str = "",
        reference_projection: SyncCalibration | None = None,
        frame_duration_ms: float | None = None,
        ignored_pairs: set[tuple[CueId, CueId]] | None = None,
        output_positions: Callable[[SyncStudioDialog], OutputPositions | None] | None = None,
        rewrite_disabled: bool = False,
        edit_scope: Callable[[SyncStudioDialog], str | None] | None = None,
        host_state: tuple[Callable[[], object], Callable[[object], None]] | None = None,
        listen_plan: Callable[[SyncStudioDialog], ListenPlan | None] | None = None,
        listen_memory: ListenMemory | None = None,
        ocr_enabled: bool = True,
        cue_edits: bool = True,
    ) -> None:
        """`quick_validated` : synchro actuelle validée par la seule vérification rapide.

        `review_ranges_ms` : zones sans correspondance d'une synchro cohérente
        proposée (axe de sortie), à relire avant « Valider la synchro des pistes » ; `review_kind` : « gaps » /
        « samples » (correspondance acoustique) ou « junctions » (jonctions de sous-titres sans position sûre) ;
        `review_details` : résumé de la mesure et avertissements, affichés sous les consignes.

        `cadence_hint` : conversion de cadence d'après les vidéos des deux sources, proposée par
        la carte Cadence à une calibration qui n'en porte pas ; cochée d'office si
        `apply_cadence_hint` (méthode `cadence_audio_method`), sinon laissée décochée
        (conversion refusée auparavant, ou plan qui en décide).
        `analysis_stream_index` : piste de la source cible comparée à la référence par les
        analyses (synchro automatique, hauteur) ; défaut : la cible.
        `cadence_choices` : conversions proposées au choix (décochées) quand les vidéos ne disent
        rien de la cadence des pistes (référence du même fichier : piste issue d'un master PAL).
        `cue_cache` : cache de session du panneau (sonde et répliques lues une fois par fichier).
        `target_element_count` / `reference_element_count` : nombre d'éléments des pistes de sous-titres d'après
        l'inspection (statistiques : lecture par les Cues).
        `measurement_transform` : conversion appliquée **une fois** au résultat d'une synchro automatique (mesure
        relative à la référence brute) avant qu'il devienne la calibration du studio (Hybrid en position absolue).
        `position_notice` : avertissement affiché sous la référence (studio en position absolue).
        `reference_projection` : position de la référence dans la sortie quand le studio est en position absolue
        (axe de sortie) : répliques de référence affichées projetées et zones à relire d'une mesure (relatives à la
        référence brute) converties.

        Vue des répliques (cible et référence texte) : `frame_duration_ms` = durée d'une image de la vidéo de sortie ;
        `ignored_pairs` = couples ignorés, gardés par l'appelant pour la session ; `output_positions` = positions de
        sortie (cible ; référence, `None` si le studio est déjà sur l'axe de sortie) si la synchro du studio était
        validée (répliques placées autrement signalées) ; `edit_scope` = pistes que déplacerait une édition
        (``SCOPE_*`` de ``sync_studio_subtitles``) ; `host_state` = (lecture, remise) de l'état d'un appelant qui
        enregistre chaque réglage aussitôt : rendu tel quel par Annuler / Rétablir ;
        `cue_edits` = retouches des répliques admises (durée, déplacement d'une seule) : rendues par ``edits``, à écrire
        sur la piste par l'appelant à la validation ;
        `rewrite_disabled` = coupes et cadence refusées au lancement (mode conteneur, réécriture désactivée).

        Écoute : `listen_plan` = sortie si la synchro du studio était validée (``None`` : pas d'écoute proposée) ;
        `listen_memory` = piste et durée choisies, gardées par l'appelant pour la session.
        """
        super().__init__(parent)
        self._measurement_transform = measurement_transform
        self._reference_projection = reference_projection
        self._position_notice = position_notice
        self.quick_validated = bool(quick_validated)
        #: Provenance de la calibration affichée : ``measurement`` (proposition à relire, synchro automatique) ou
        #: ``manual`` (retouchée, ou synchro actuelle) ; lue par le Conteneur à la validation.
        self._initial_action = "measurement" if review_ranges_ms else "manual"
        self.result_action = self._initial_action
        #: Proposition et validation rapide d'ouverture, rétablies par « Réinitialiser » (zones, nature, résumé).
        self._initial_review = (tuple(review_ranges_ms), review_kind, review_details)
        self._initial_quick = self.quick_validated
        self.review_ranges_ms: tuple[tuple[float, float], ...] = ()
        self._review_message = ""  # consignes des zones à relire (et résultat de la mesure), réaffichées à chaque saut
        self._apply_btn: QPushButton | None = None
        self._embedded = embedded
        self.crossfade_ms = crossfade_ms
        if embedded:
            self.setWindowFlags(Qt.WindowType.Widget)
        self.target_entry = target_entry
        self.target_source_path = Path(target_source_path)
        self.target_stream_index = target_stream_index
        self.reference_entry = reference_entry
        self.reference_source_path = Path(reference_source_path) if reference_source_path else None
        self.reference_stream_index = reference_stream_index
        self.ffmpeg_bin = str(ffmpeg_bin)
        self.ffprobe_bin = str(ffprobe_bin)
        #: Vue des répliques (``None`` : forme d'onde).
        self.cues: SubtitleStudio | None = None
        self.waveform: WaveformView | None = None
        self._cue_mode = subtitle_mode(target_entry, reference_entry)
        self._frame_duration_ms = frame_duration_ms
        self._ignored_pairs = ignored_pairs if ignored_pairs is not None else set()
        self._output_positions = output_positions
        self._edit_scope = edit_scope
        self._host_state = host_state
        self._review_kind = review_kind
        # Annuler / Rétablir (vue des répliques) : états précédents, état affiché, états annulés.
        self._undo: list[_Draft] = []
        self._redo: list[_Draft] = []
        self._draft: _Draft | None = None
        self._last_edit: tuple[object, float] = (None, 0.0)
        self._rewrite_disabled = rewrite_disabled
        self._scope: str | None = None  # pistes que déplacerait une édition, selon la dernière lecture
        self._listen_plan = listen_plan
        self._listen_memory = listen_memory
        self._pairing_token = 0
        self._paired = False  # premier appariement lancé dès que les deux pistes sont lues
        if cue_cache is None and self._cue_mode:
            from core.workflows.preparation_cache import PreparationCache

            cue_cache = PreparationCache()  # répliques lues une fois pour l'affichage, l'appariement et la mesure
        self._cue_cache = cue_cache
        self._cue_counts = {"ref": reference_element_count, "tgt": target_element_count}
        self._cue_role_messages: dict[str, str] = {}
        self._cue_edits_allowed = cue_edits
        #: Retouches des répliques de la cible (brouillon : reportées sur la piste à la validation, par l'appelant).
        self.edits: CueEdits = (target_entry.subtitle_edits if target_entry.is_subtitle else None) or CueEdits()
        #: Textes relus de sa conversion en SRT, de même (``None`` : piste non convertie).
        self.corrections: tuple[tuple[str, str], ...] | None = (
            CuePlan.of(target_entry).corrections if target_entry.is_subtitle and target_entry.subtitle_convert else None)

        # Résolution de la calibration initiale
        if isinstance(calibration, SyncCalibration):
            self._initial_calibration = calibration
        elif isinstance(calibration, dict):
            try:
                self._initial_calibration = SyncCalibration.from_dict(calibration)
            except Exception:
                self._initial_calibration = SyncCalibration.linear(target_entry.time_shift_ms or 0)
        else:
            self._initial_calibration = SyncCalibration.linear(target_entry.time_shift_ms or 0)

        hint = active_cadence(cadence_hint)
        # Proposition à relire : gardée telle que mesurée (conversion proposée décochée).
        if (hint is not None and apply_cadence_hint and not review_ranges_ms
                and self._initial_calibration.active_cadence is None):
            self._initial_calibration = replace(
                self._initial_calibration, cadence_mismatch=hint,
                cadence_audio_method=cadence_audio_method or "auto", quick_check=False,
                cadence_method_auto=(cadence_audio_method or "auto") == "auto",
            )
        # Conversion déduite des vidéos (candidate de l'appariement des répliques).
        self._video_cadence = hint
        # Conversion proposée par la case de la carte Cadence (retirée, elle peut être rétablie).
        self._cadence_available = (
            self._initial_calibration.active_cadence or hint
        )
        # Choix manuel du rapport (aucune cadence connue des vidéos) : premier choix proposé, décoché ;
        # conversion déjà choisie parmi eux : liste conservée, positionnée sur elle.
        current_ratio = self._cadence_available.speed_ratio if self._cadence_available is not None else None
        self._cadence_choices = tuple(cadence_choices) if (
            current_ratio is None or any(_same_ratio(choice.speed_ratio, current_ratio) for choice in cadence_choices)
        ) else ()
        if self._cadence_choices and self._cadence_available is None:
            self._cadence_available = self._cadence_choices[0]
        self._cadence_method_default = cadence_audio_method or "auto"
        # Méthode portée par une conversion (sinon celle par défaut d'une calibration sans cadence).
        self._cadence_method_set = self._initial_calibration.active_cadence is not None
        # Une analyse de hauteur à la fois ; un résultat périmé (synchro modifiée) la relance.
        self._cadence_resolving = False
        # Case décochée par l'utilisateur (pas un résultat d'analyse sans conversion) ; refus mémorisé pour la
        # source (``cadence_declined``) : l'analyse n'essaie aucune conversion, comme le clic droit.
        self._initial_declined = bool(cadence_declined) and self._initial_calibration.active_cadence is None
        self._cadence_unchecked = self._initial_declined
        self.analysis_stream_index = target_stream_index if analysis_stream_index is None else analysis_stream_index
        self.current_calibration = self._initial_calibration
        # Section éditée à la main (axe de la forme d'onde, ms).
        self._section: tuple[float, float] | None = None
        self._initial_shift_ms = float(self._initial_calibration.segments[0].shift_ms)
        self._current_shift_ms = self._initial_shift_ms

        # Gestion des segments et navigation
        self._current_segment_index: int = 0
        self._current_start_s: float = 0.0
        self._current_cut_ms: float | None = None
        # Cache des extraits audio, indexé par position de début (ms).
        # Extraits par fenêtre : (début de fenêtre ms, plages cibles) → (référence, extraits cibles).
        self._audio_cache: dict[object, tuple[object, object]] = {}
        self._window_key: object = None
        self._loaded_target_ranges: tuple[tuple[float, float], ...] = ()
        self._duration_requested = False
        self._duration_ms = 0

        # Répliques lues dans les fichiers (pistes image : épinglées tant que le studio les affiche)
        self._ref_cues: list = []
        self._tgt_cues: list = []
        self._instants: dict[str, tuple[tuple[float, str], ...]] = {}
        #: Répliques prévues en sortie par rôle : lecture et plan dont elles viennent, piste obtenue.
        self._planned: dict[str, tuple[list, CuePlan, SubtitleCueTrack, EditedTrack]] = {}
        self._is_sub_sync_running: bool = False
        from ui.widgets.subtitle_images import SubtitleImages

        self._images = SubtitleImages()
        self._pinned_tracks: list = []
        from core.ocr.engine import OcrSession, installed_engine_factory

        # Texte des pistes image (extension OCR) : moteur chargé une fois, libéré à la fermeture.
        self._ocr = OcrSession(installed_engine_factory(), enabled=ocr_enabled)

        self._temp_dir = tempfile.TemporaryDirectory(prefix="mediarecode_sync_studio_")
        self._listen_message = ""  # état affiché par l'écoute (effacé avec elle, jamais celui d'une mesure)
        self._last_playhead: float | None = None
        self._closing = False
        self._cancel_event = threading.Event()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sync-studio")
        self._shutdown: Shutdown | None = None
        self._pending_result: int | None = None
        self._done_timer = QTimer(self)
        self._done_timer.setInterval(50)
        self._done_timer.timeout.connect(self._finish_done_when_ready)
        # Rechargement différé quand le décalage réglé sort des extraits cibles chargés.
        self._reload_timer = QTimer(self)
        self._reload_timer.setSingleShot(True)
        self._reload_timer.setInterval(300)
        self._reload_timer.timeout.connect(self._reload_current_window)

        self._waveform_loading.connect(self._on_waveform_loading)
        self._cues_unavailable.connect(self._on_cues_unavailable)
        self._cue_role_status.connect(self._on_cue_role_status)
        self._segment_audio_ready.connect(self._on_segment_audio_ready)
        self._auto_sub_sync_ready.connect(self._on_auto_sub_sync_ready)
        self._auto_sub_sync_failed.connect(self._on_auto_sub_sync_failed)
        self._auto_sub_sync_warnings.connect(self._on_auto_sub_sync_warnings)
        self._auto_sync_review.connect(self._on_auto_sync_review)
        self._duration_ready.connect(self._on_duration_ready)
        self._cadence_resolved.connect(self._on_cadence_resolved)
        self._pairing_ready.connect(self._on_pairing_ready)

        self._init_ui()
        self._draft = self._current_draft()
        self.listen.plan_changed()
        self._push_waveform_calibration()
        self._select_segment(0)
        self._resolve_cadence_method()
        if self.quick_validated:
            self.listen_status.setText(translate_text(
                "Synchro actuelle validée par la vérification rapide (mesures ponctuelles)."
            ))
        if review_ranges_ms:
            self._show_initial_review()
            self._draft = self._current_draft()
            QTimer.singleShot(0, lambda: self._goto_review_range(0))

    def _show_initial_review(self) -> None:
        """Zones à relire de la proposition d'ouverture (aucune : celles d'une mesure abandonnée sont retirées)."""
        ranges, kind, details = self._initial_review
        self._set_review_ranges(ranges, kind=kind)
        if details and self._review_message:
            self._review_message = "\n".join([self._review_message, details])
            self.listen_status.setText(self._review_message)

    def _build_cadence_frame(self, mismatch) -> QFrame:
        """Conversion de cadence : case d'application, hauteur analysée et méthode audio."""
        cadence_frame = QFrame()
        cadence_frame.setStyleSheet(f"""
            QFrame {{
                background: {_C.BG_DEEP};
                border: 1px solid {_C.BORDER};
                border-radius: {_scale(6)}px;
            }}
        """)
        cad_layout = QVBoxLayout(cadence_frame)
        cad_layout.setContentsMargins(_scale(8), _scale(6), _scale(8), _scale(6))
        cad_layout.setSpacing(_scale(4))

        top_row = QHBoxLayout()
        self.cadence_check = QCheckBox(translate_text("Conversion Cadence :"))
        self.cadence_check.setStyleSheet(f"color: {_C.TEXT_PRI}; font-size: {_font_px(11)}px; font-weight: 700;")
        self.cadence_check.setChecked(self.current_calibration.active_cadence is not None)
        self.cadence_check.setToolTip(translate_text(
            "Cadences vidéo différentes : la piste est ralentie ou accélérée pour suivre la vidéo de la référence."
        ))
        self.cadence_check.toggled.connect(self._on_cadence_toggled)
        top_row.addWidget(self.cadence_check)
        if self._cadence_choices:
            # Cadence des pistes inconnue des vidéos : rapport choisi à la main.
            self.cadence_combo = QComboBox()
            for choice in self._cadence_choices:
                self.cadence_combo.addItem(choice.description, choice)
                if _same_ratio(choice.speed_ratio, mismatch.speed_ratio):
                    self.cadence_combo.setCurrentIndex(self.cadence_combo.count() - 1)
            self.cadence_combo.setToolTip(translate_text(
                "Même vidéo pour les deux pistes : choisir la cadence d'origine de la piste (master PAL…)."
            ))
            self.cadence_combo.currentIndexChanged.connect(self._on_cadence_choice_changed)
            top_row.addWidget(self.cadence_combo)
        else:
            lbl_cad_title = QLabel(mismatch.description)
            lbl_cad_title.setStyleSheet(f"color: {_C.TEXT_PRI}; font-size: {_font_px(11)}px;")
            top_row.addWidget(lbl_cad_title)
        top_row.addStretch()
        self._cadence_metric_lbl = QLabel()
        self._cadence_metric_lbl.setStyleSheet(f"color: {_C.OK}; font-size: {_font_px(11)}px;")
        top_row.addWidget(self._cadence_metric_lbl)
        cad_layout.addLayout(top_row)

        # Sélecteur de méthode (Radio buttons)
        radio_row = QHBoxLayout()
        radio_row.setSpacing(_scale(12))
        lbl_choose = QLabel(translate_text("Méthode audio :"))
        lbl_choose.setStyleSheet(f"color: {_C.TEXT_SEC}; font-size: {_font_px(11)}px;")
        radio_row.addWidget(lbl_choose)

        self.bg_cadence = QButtonGroup(self)
        self.rb_auto = QRadioButton()
        self.rb_asetrate = QRadioButton(translate_text("asetrate (puriste PAL / pitch naturel)"))
        self.rb_atempo = QRadioButton(translate_text("atempo (tonalité préservée)"))
        for rb in (self.rb_auto, self.rb_asetrate, self.rb_atempo):
            rb.setStyleSheet(f"color: {_C.TEXT_PRI}; font-size: {_font_px(11)}px;")
            self.bg_cadence.addButton(rb)
            radio_row.addWidget(rb)

        self._method_radio().setChecked(True)

        self.bg_cadence.buttonClicked.connect(self._on_cadence_method_changed)
        radio_row.addStretch()
        cad_layout.addLayout(radio_row)
        self._refresh_cadence_info()
        return cadence_frame

    def _method_radio(self) -> QRadioButton:
        """Choix affiché : le mode demandé par la calibration (« Auto » même une fois la méthode
        tranchée) ; conversion jamais activée : la méthode des réglages."""
        requested = (self.current_calibration.cadence_method_requested if self._cadence_method_set
                     else self._cadence_method_default)
        return {"asetrate": self.rb_asetrate, "atempo": self.rb_atempo}.get(requested, self.rb_auto)

    def _requested_cadence_method(self) -> str:
        """Méthode demandée aux analyses : « auto » (avec repli) si ce mode est choisi."""
        return self.current_calibration.cadence_method_requested

    @property
    def cadence_declined(self) -> bool:
        """Conversion de cadence proposée, décochée par l'utilisateur."""
        return self._cadence_unchecked and self.current_calibration.active_cadence is None

    def _sync_cadence_controls(self) -> None:
        """Case et méthode de la carte Cadence d'après la calibration courante (résultat, réinitialisation).

        Conversion apportée par une analyse alors que la carte était absente : la carte est créée,
        pour pouvoir la décocher ou en changer la méthode avant validation."""
        if not hasattr(self, "cadence_check"):
            active = self.current_calibration.active_cadence
            layout = getattr(self, "_header_layout", None)
            if active is None or layout is None:
                return
            self._cadence_available = self.current_calibration.cadence_mismatch
            layout.addWidget(self._build_cadence_frame(self._cadence_available))
        calibration = self.current_calibration
        if calibration.active_cadence is not None:
            self._cadence_available = calibration.cadence_mismatch
            self._cadence_method_set = True
        if hasattr(self, "cadence_combo") and self._cadence_available is not None:
            # Liste du rapport alignée sur la conversion retenue (réinitialisation, synchro automatique).
            index = next((i for i, choice in enumerate(self._cadence_choices)
                          if _same_ratio(choice.speed_ratio, self._cadence_available.speed_ratio)), -1)
            if index >= 0:
                self.cadence_combo.blockSignals(True)
                self.cadence_combo.setCurrentIndex(index)
                self.cadence_combo.blockSignals(False)
        self.cadence_check.blockSignals(True)
        self.cadence_check.setChecked(calibration.active_cadence is not None)
        self.cadence_check.blockSignals(False)
        self._method_radio().setChecked(True)
        self._refresh_cadence_info()
        self._resolve_cadence_method()

    def _refresh_cadence_info(self) -> None:
        """Hauteur analysée, méthode recommandée et état des choix de méthode."""
        if not hasattr(self, "rb_auto"):
            return
        pitch = self.current_calibration.cadence_pitch_analysis
        if isinstance(pitch, dict):
            from core.workflows.cadence_pitch import CadencePitchAnalysis
            pitch = CadencePitchAnalysis.from_dict(pitch)
        if pitch is not None:
            self.rb_auto.setText(translate_text("Auto (détecté : {m})", m=pitch.selected_method))
            self._cadence_metric_lbl.setText(translate_text(
                "Hauteur de la cible : {shift} demi-ton • Recommandé : <b>{method}</b>",
                shift=f"{pitch.pitch_shift_semitones:+.2f}", method=pitch.selected_method,
            ))
            self._cadence_metric_lbl.setToolTip(pitch.details)
        else:
            self.rb_auto.setText(translate_text("Auto (détection pitch)"))
            self._cadence_metric_lbl.setText("")
            self._cadence_metric_lbl.setToolTip("")
        enabled = self.current_calibration.active_cadence is not None
        for rb in (self.rb_auto, self.rb_asetrate, self.rb_atempo):
            rb.setEnabled(enabled)

    def _on_cadence_toggled(self, checked: bool) -> None:
        """Conversion de cadence appliquée ou retirée ; jonctions et décalages conservés."""
        self._clear_status()
        method = self.current_calibration.cadence_audio_method
        was_set = self._cadence_method_set
        if checked and not self._cadence_method_set:
            # Première activation d'une conversion proposée décochée : méthode des réglages.
            method = self._cadence_method_default
        self._cadence_method_set = self._cadence_method_set or checked
        self._cadence_unchecked = not checked
        method_auto = (method or "auto") == "auto" if checked and not was_set else self.current_calibration.cadence_method_auto
        self.current_calibration = replace(
            self.current_calibration,
            cadence_mismatch=self._cadence_available if checked else None,
            cadence_audio_method=method,
            cadence_method_auto=method_auto,
            quick_check=False,
        )
        self.quick_validated = False
        self._update_cuts_table()
        self._push_waveform_calibration()
        if not self._target_ranges_loaded(self._current_start_s):
            self._reload_timer.start()
        self._emit_calibration()
        self._sync_cadence_controls()

    def _cadence_settings(self) -> tuple[str, str, bool]:
        """Réglages de conversion qui conditionnent une analyse : rapport (vide sans conversion), méthode demandée
        et refus de la conversion proposée (une case décochée pendant l'analyse écarte son résultat)."""
        cadence = self.current_calibration.active_cadence
        ratio = str(Fraction(cadence.speed_ratio)) if cadence is not None and cadence.speed_ratio else ""
        method = self.current_calibration.cadence_method_requested if cadence is not None else ""
        return ratio, method, self.cadence_declined

    def _on_cadence_choice_changed(self, index: int) -> None:
        """Rapport de cadence choisi à la main : appliqué aussitôt si la conversion est cochée."""
        if not 0 <= index < len(self._cadence_choices):
            return
        self._cadence_available = self._cadence_choices[index]
        # La hauteur analysée valait pour l'ancien rapport : effacée (mode « Auto » : analyse à refaire).
        auto = self.current_calibration.cadence_method_requested == "auto"
        self.current_calibration = replace(
            self.current_calibration, cadence_pitch_analysis=None,
            cadence_audio_method="auto" if auto else self.current_calibration.cadence_audio_method,
        )
        if self.cadence_check.isChecked():
            self._on_cadence_toggled(True)
        else:
            self._refresh_cadence_info()

    def _resolve_cadence_method(self) -> None:
        """Méthode « auto » sans analyse : tranchée en arrière-plan par la hauteur des deux pistes."""
        calibration = self.current_calibration
        if (self._closing or not calibration.cadence_method_undecided
                or self.target_entry.is_subtitle or self.reference_source_path is None
                or self.reference_stream_index is None
                or (self.reference_entry is not None and self.reference_entry.is_subtitle)):
            return
        if self._cadence_resolving:
            return
        self._cadence_resolving = True
        reference = AudioSyncTrack(self.reference_source_path, self.reference_stream_index)
        target = AudioSyncTrack(self.target_source_path, self.analysis_stream_index)

        def _worker() -> None:
            try:
                scanner = AudioSyncScanner(self.ffmpeg_bin, self.ffprobe_bin, cancel_event=self._cancel_event)
                resolved = scanner.resolve_cadence_method(reference, target, calibration)
            except Exception:
                resolved = None
            if not self._closing:
                self._cadence_resolved.emit(calibration, resolved)

        self._executor.submit(_worker)

    def _on_cadence_resolved(self, before: SyncCalibration, resolved: SyncCalibration | None) -> None:
        self._cadence_resolving = False
        current = self.current_calibration
        if self._closing or not current.cadence_method_undecided:
            return
        if current.segments != before.segments or current.cadence_mismatch != before.cadence_mismatch:
            # Analysée sur d'anciens décalages ou coupures : la fenêtre ne correspond plus.
            self._resolve_cadence_method()
            return
        if resolved is None:
            return
        self.current_calibration = replace(
            current, cadence_audio_method=resolved.cadence_audio_method,
            cadence_pitch_analysis=resolved.cadence_pitch_analysis, cadence_method_auto=True,
        )
        self._refresh_cadence_info()
        # Méthode « auto » tranchée en arrière-plan : la provenance de la calibration ne change pas.
        self._emit_calibration(self.result_action)

    def _shift_label_text(self) -> str:
        if len(self.current_calibration.segments) <= 1:
            return translate_text("Décalage au départ :")
        return translate_text("Décalage du segment {idx} :", idx=self._current_segment_index + 1)

    def _init_ui(self) -> None:
        self.setWindowTitle(
            translate_text(
                "Synchro Studio — Piste #{idx} ({codec})",
                idx=self.target_entry.mkv_tid,
                codec=self.target_entry.codec,
            )
        )
        if not self._embedded:
            self.resize(_scale(980), _scale(740))
            if not self._cue_mode:  # répliques : minimum de la mise en page (cartes affichées à la demande)
                self.setMinimumWidth(_scale(850))
                self.setMinimumHeight(_scale(650))

        vbox = QVBoxLayout(self)
        vbox.setContentsMargins(_scale(14), _scale(14), _scale(14), _scale(14))
        vbox.setSpacing(_scale(10))

        # ── Carte 1 : En-tête métadonnées ──────────────────────────────────────
        header_card = _card(self)
        hc_layout = QVBoxLayout(header_card)
        hc_layout.setContentsMargins(_scale(12), _scale(10), _scale(12), _scale(10))
        hc_layout.setSpacing(_scale(6))

        title_row = QHBoxLayout()
        title_lbl = QLabel(
            translate_text(
                "Piste #{idx} ({type} {codec}) — {lang}",
                idx=self.target_entry.mkv_tid,
                type=translate_text(_TRACK_TYPE_NAMES.get(self.target_entry.track_type, self.target_entry.track_type)),
                codec=self.target_entry.codec,
                lang=self.target_entry.language or "und",
            )
        )
        title_lbl.setStyleSheet(f"font-weight: 700; font-size: {_font_px(13)}px; color: {_C.TEXT_PRI};")
        title_lbl.setWordWrap(True)
        title_row.addWidget(title_lbl, 1)

        if self.current_calibration.confidence:
            conf_badge = QLabel(translate_text("Confiance : {value}",
                                               value=f"{self.current_calibration.confidence:.0%}"))
            conf_badge.setStyleSheet(f"color: {_C.OK}; font-size: {_font_px(11)}px; font-weight: 600;")
            title_row.addWidget(conf_badge)
        hc_layout.addLayout(title_row)

        ref_info = (
            translate_text("{name} (piste #{index})", name=self.reference_source_path.name,
                           index=self.reference_stream_index)
            if self.reference_source_path is not None
            else translate_text("Source principale")
        )
        tgt_info = translate_text("{name} (piste #{index})", name=self.target_source_path.name,
                                  index=self.target_stream_index)

        info_lbl = QLabel(
            f"<b>{translate_text('Référence :')}</b> <span style='color: {_C.WAVE_REF};'>{ref_info}</span>"
            f"{' &nbsp;•&nbsp; ' if self._cue_mode else '<br>'}"
            f"<b>{translate_text('Cible :')}</b> <span style='color: {_C.ACCENT};'>{tgt_info}</span>"
        )
        info_lbl.setStyleSheet(f"color: {_C.TEXT_SEC}; font-size: {_font_px(11)}px;")
        info_lbl.setWordWrap(True)
        hc_layout.addWidget(info_lbl)
        if self._position_notice:
            notice_lbl = QLabel(self._position_notice)
            notice_lbl.setStyleSheet(f"color: {_C.WARN}; font-size: {_font_px(11)}px;")
            notice_lbl.setWordWrap(True)
            hc_layout.addWidget(notice_lbl)

        # Section Cadence & Hauteur tonale (Pitch) ; créée plus tard si une analyse découvre une conversion.
        self._header_layout = hc_layout
        if self._cadence_available is not None:
            hc_layout.addWidget(self._build_cadence_frame(self._cadence_available))

        vbox.addWidget(header_card)

        # ── Carte 2 : Forme d'onde avec Zoom & Navigation ─────────────────────
        wave_card = _card(self)
        wc_layout = QVBoxLayout(wave_card)
        wc_layout.setContentsMargins(_scale(12), _scale(10), _scale(12), _scale(10))
        wc_layout.setSpacing(_scale(6))

        wave_header = QHBoxLayout()
        wave_header.setSpacing(_scale(8))
        section_title = (
            translate_text("RÉPLIQUES") if self._cue_mode
            else translate_text("FORME D'ONDE & SOUS-TITRES")
            if (self.target_entry.is_subtitle or (self.reference_entry and self.reference_entry.is_subtitle))
            else translate_text("FORME D'ONDE ACOUSTIQUE")
        )
        wave_header.addWidget(_section_label(section_title))

        # Indicateur de segment actif
        self.seg_indicator = QLabel()
        self.seg_indicator.setStyleSheet(
            f"background: {_C.BG_CARD}; color: {_C.TEXT_PRI}; font-size: {_font_px(11)}px; "
            f"font-weight: 600; padding: {_scale(2)}px {_scale(8)}px; border-radius: {_scale(4)}px; border: 1px solid {_C.BORDER};"
        )
        wave_header.addWidget(self.seg_indicator)

        self.btn_prev_seg: QPushButton = _secondary_button("◀", fixed_width=30, padding_h=2)
        self.btn_prev_seg.setToolTip(translate_text("Segment précédent"))
        self.btn_prev_seg.clicked.connect(self._prev_segment)
        wave_header.addWidget(self.btn_prev_seg)

        self.btn_next_seg: QPushButton = _secondary_button("▶", fixed_width=30, padding_h=2)
        self.btn_next_seg.setToolTip(translate_text("Segment suivant"))
        self.btn_next_seg.clicked.connect(self._next_segment)
        wave_header.addWidget(self.btn_next_seg)
        self.btn_prev_seg.setVisible(self.current_calibration.cuts_count > 0)
        self.btn_next_seg.setVisible(self.current_calibration.cuts_count > 0)

        if not self._cue_mode:  # répliques : une seule barre d'outils
            wave_header.addStretch()
            wc_layout.addLayout(wave_header)
            wave_header = QHBoxLayout()
            wave_header.setSpacing(_scale(8))

        # Navigation libre vers un instant arbitraire (±10 s autour)
        self.goto_edit = QLineEdit(self)
        self.goto_edit.setStyleSheet(_input_style())
        self.goto_edit.setPlaceholderText(translate_text("hh:mm:ss"))
        self.goto_edit.setFixedWidth(_scale(100))
        self.goto_edit.setToolTip(translate_text("Aller à un instant précis") if self._cue_mode
                                  else translate_text("Aller à un instant précis (affiche ±10 s autour)"))
        self.goto_edit.returnPressed.connect(self._goto_timestamp)
        wave_header.addWidget(self.goto_edit)

        self.btn_goto = _secondary_button(translate_text("Aller"), padding_h=8)
        self.btn_goto.clicked.connect(self._goto_timestamp)
        wave_header.addWidget(self.btn_goto)

        wave_header.addStretch()

        # Barre d'outils de Zoom
        self.btn_zoom_out = _secondary_button("−", fixed_width=30, padding_h=2)
        self.btn_zoom_out.setToolTip(translate_text("Zoom arrière (Ctrl+Molette bas)"))
        self.btn_zoom_out.clicked.connect(lambda: self.axis.zoom_out())
        wave_header.addWidget(self.btn_zoom_out)

        self.lbl_zoom = QLabel("1.0x")
        self.lbl_zoom.setStyleSheet(
            f"color: {_C.TEXT_SEC}; font-size: {_font_px(11)}px; font-weight: 600; min-width: {_scale(40)}px; qproperty-alignment: AlignCenter;"
        )
        wave_header.addWidget(self.lbl_zoom)

        self.btn_zoom_in = _secondary_button("+", fixed_width=30, padding_h=2)
        self.btn_zoom_in.setToolTip(translate_text("Zoom avant (Ctrl+Molette haut)"))
        self.btn_zoom_in.clicked.connect(lambda: self.axis.zoom_in())
        wave_header.addWidget(self.btn_zoom_in)

        self.btn_zoom_reset = _secondary_button(
            translate_text("Vue 30 s") if self._cue_mode else translate_text("Vue 20s"), padding_h=8)
        self.btn_zoom_reset.setToolTip(translate_text("Réinitialiser le zoom"))
        self.btn_zoom_reset.clicked.connect(lambda: self.cues.reset_zoom() if self.cues is not None else self.axis.reset_zoom())
        wave_header.addWidget(self.btn_zoom_reset)

        # Bascule Vue Scindée / Superposée
        self.btn_mode_switch = _secondary_button(translate_text("Vue : Scindée"), padding_h=8)
        self.btn_mode_switch.setToolTip(translate_text("Passer en vue superposée (même axe)"))
        self.btn_mode_switch.clicked.connect(self._toggle_waveform_mode)
        wave_header.addWidget(self.btn_mode_switch)
        self.btn_mode_switch.setVisible(not self._cue_mode)

        wc_layout.addLayout(wave_header)

        # Zones d'une synchro cohérente proposée : sans correspondance, à relire.
        self._review_row = QWidget(self)
        self._review_layout = QHBoxLayout(self._review_row)
        self._review_layout.setContentsMargins(0, 0, 0, 0)
        self._review_layout.setSpacing(_scale(6))
        self._review_row.setVisible(False)
        wc_layout.addWidget(self._review_row)

        # Barre de navigation dans la piste ; répliques : la barre de densité de la frise en tient lieu.
        timeline_bar = QWidget(self)
        timeline_bar.setVisible(not self._cue_mode)
        timeline_row = QHBoxLayout(timeline_bar)
        timeline_row.setContentsMargins(0, 0, 0, 0)
        self.timeline = QSlider(Qt.Orientation.Horizontal)
        self.timeline.setStyleSheet(_slider_style())
        self.timeline.setRange(0, 0)
        self.timeline.setEnabled(False)
        self.timeline.setTracking(False)
        self.timeline.setSingleStep(1000)
        self.timeline.setPageStep(10000)
        self.timeline.valueChanged.connect(self._seek_timeline)
        self.timeline.setToolTip(translate_text("Naviguer dans toute la piste"))
        self.timeline_label = QLabel(translate_text("Chargement de la durée…"))
        timeline_row.addWidget(self.timeline, 1)
        timeline_row.addWidget(self.timeline_label)
        wc_layout.addWidget(timeline_bar)

        # Frise : répliques (cible et référence texte) ou forme d'onde
        if self._cue_mode:
            self.cues = SubtitleStudio(
                self, has_reference=self.reference_entry is not None, frame_ms=self._frame_duration_ms,
                ignored=self._ignored_pairs,
                positions=self._read_output_positions if self._output_positions is not None else None,
                images=self._images,
            )
            self.cues.view.set_reference_calibration(self._reference_projection)
            self.cues.view.set_message(translate_text("Lecture des répliques…"))
            self.cues.view.context_requested.connect(self._on_waveform_context)
            self.cues.shift_requested.connect(self._on_cue_shift_requested)
            self.cues.rematch_requested.connect(self._run_pairing)
            self.cues.calibration_edited.connect(self._on_calibration_edited)
            self.cues.edits_changed.connect(self.apply_edits)
            self.cues.edit_refused.connect(self._on_listen_status)
            if not self._cue_edits_allowed:
                self.cues.view.retouch_notice = translate_text(
                    "Une réplique seule (durée, déplacement) se retouche au Conteneur, avec le job exporté de l'épisode")
            self.cues.positions_refreshed.connect(self._refresh_edit_scope)
            self.axis: TimelineAxis = self.cues.view.axis
            wc_layout.addLayout(self._build_edit_row(self.cues))
            wc_layout.addWidget(self.cues.view, 1)
        else:
            self.waveform = WaveformView(
                self,
                reference_label=translate_text("Référence"),
                target_label=translate_text("Cible décalée"),
            )
            self.waveform.set_shift(self._current_shift_ms)
            self.waveform.set_loading(translate_text("Chargement des signaux audio..."))
            self.waveform.context_requested.connect(self._on_waveform_context)
            self.axis = self.waveform.axis
            wc_layout.addWidget(self.waveform)
        self.axis.section_changed.connect(lambda start, end: self._set_section(start, end))
        # Motif des répliques indisponibles (sous-titres image…) : reste visible après le chargement de la fenêtre.
        self.cue_status = QLabel("")
        self.cue_status.setWordWrap(True)
        self.cue_status.setStyleSheet(f"color: {_C.WARN}; font-size: {_font_px(10)}px; font-weight: 600;")
        self.cue_status.hide()
        wc_layout.addWidget(self.cue_status)

        # Barre de défilement horizontal synchronisée avec le zoom / pan
        self.zoom_scrollbar = QScrollBar(Qt.Orientation.Horizontal, self)
        self.zoom_scrollbar.setFixedHeight(_scale(12))
        self.zoom_scrollbar.setStyleSheet(f"""
            QScrollBar:horizontal {{
                background: {_C.BG_DEEP};
                height: {_scale(10)}px;
                border-radius: {_scale(4)}px;
                margin: 0px;
            }}
            QScrollBar::handle:horizontal {{
                background: {_C.BORDER_LT};
                min-width: {_scale(20)}px;
                border-radius: {_scale(4)}px;
            }}
            QScrollBar::handle:horizontal:hover {{
                background: {_C.ACCENT};
            }}
        """)
        self.zoom_scrollbar.setVisible(False)
        self.zoom_scrollbar.valueChanged.connect(self._on_scrollbar_value_changed)
        self.axis.pan_changed.connect(self._on_waveform_pan_changed)
        self.axis.zoom_changed.connect(self._on_waveform_zoom_changed)
        self._on_waveform_zoom_changed(self.axis.zoom_factor, self.axis.pan_offset_ms)
        wc_layout.addWidget(self.zoom_scrollbar)

        # Astuce d'interaction
        self.hint_lbl = QLabel(
            "💡 " + (translate_text(
                "Glisser une réplique : elle et la suite, ou elle seule • Ses bords : sa durée • Ctrl + glisser : tout le "
                "segment • Double-clic : aligner le couple • Maj + glisser : coupe (avec Ctrl : blanc) • Ctrl + Molette : "
                "zoomer"
            ) if self._cue_mode and self._cue_edits_allowed else translate_text(
                "Glisser une réplique : elle et la suite • Ctrl + glisser : tout le segment • Double-clic : aligner le "
                "couple • Maj + glisser : coupe (avec Ctrl : blanc) • Ctrl + Molette : zoomer"
            ) if self._cue_mode else translate_text(
                "Astuce : Ctrl + Molette pour zoomer • Glisser pour faire défiler • "
                "Clic droit pour créer une section à couper ou allonger, bords à glisser"
            ))
        )
        self.hint_lbl.setStyleSheet(f"color: {_C.TEXT_DIM}; font-size: {_font_px(10)}px;")
        wc_layout.addWidget(self.hint_lbl)

        vbox.addWidget(wave_card, 1 if self._cue_mode else 0)

        # ── Carte 3 : Micro-ajustement et écoute ───────────────────────────
        ctrl_card = _card(self)
        cc_layout = QVBoxLayout(ctrl_card)
        cc_layout.setContentsMargins(_scale(12), _scale(10), _scale(12), _scale(10))
        cc_layout.setSpacing(_scale(8))

        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(_scale(8))

        self.lbl_shift_title = QLabel(self._shift_label_text())
        self.lbl_shift_title.setStyleSheet(f"color: {_C.TEXT_PRI}; font-size: {_font_px(11)}px; font-weight: 600;")
        ctrl_row.addWidget(self.lbl_shift_title)

        self.spin_shift = QDoubleSpinBox(self)
        self.spin_shift.setStyleSheet(_input_style())
        self.spin_shift.setMinimumWidth(_scale(120))
        self.spin_shift.setRange(-_MAX_SHIFT_MS, _MAX_SHIFT_MS)
        self.spin_shift.setDecimals(1)
        self.spin_shift.setSingleStep(10.0)
        self.spin_shift.setSuffix(" ms")
        self.spin_shift.setValue(self._current_shift_ms)
        self.spin_shift.valueChanged.connect(self._on_shift_spin_changed)
        ctrl_row.addWidget(self.spin_shift)

        # Boutons pas rapide
        steps = [(step, f"{step:+.0f} ms") for step in (-10.0, -1.0, 1.0, 10.0)]
        if self.cues is not None:
            frame_ms = self.cues.frame_ms
            steps = [(-frame_ms, translate_text("−1 image")), *steps, (frame_ms, translate_text("+1 image"))]
        for step, label in steps:
            btn = _secondary_button(label, min_width=48 if self._cue_mode else 56, padding_h=4 if self._cue_mode else 6)
            btn.clicked.connect(lambda _=None, s=step: self._step_shift(s))
            ctrl_row.addWidget(btn)

        reset_btn = _secondary_button(translate_text("Réinitialiser"), min_width=75, padding_h=10)
        reset_btn.clicked.connect(self._reset_shifts)
        ctrl_row.addWidget(reset_btn)

        ctrl_row.addStretch()

        self.btn_edit_cues: QPushButton | None = None
        if self._cue_edits_allowed and subtitle_kind(self._codec(self.target_entry)) is not None:
            self.btn_edit_cues = _secondary_button(translate_text("Éditer les répliques…"), padding_h=10)
            self.btn_edit_cues.setToolTip(translate_text(
                "Texte, horaires, scission, fusion et suppression des répliques, telles qu'elles seront écrites."))
            self.btn_edit_cues.clicked.connect(self._edit_cues)
            ctrl_row.addWidget(self.btn_edit_cues)

        if self.target_entry.is_subtitle and self.reference_entry is not None:
            self.btn_auto_sub_sync = _secondary_button(translate_text("Synchro sous-titres"), padding_h=10)
            self.btn_auto_sub_sync.setIcon(_bolt_icon())
            self.btn_auto_sub_sync.setToolTip(translate_text("Lancer l'alignement automatique des sous-titres"))
            if not self._subtitle_sync_measurable():
                # Sous-titre image hors PGS / VobSub : jamais envoyé au lecteur de répliques, raison affichée.
                self.btn_auto_sub_sync.setEnabled(False)
                self.btn_auto_sub_sync.setToolTip(translate_text(
                    "Sous-titre image non pris en charge par la synchro automatique (PGS et VobSub seuls)."))
            self.btn_auto_sub_sync.clicked.connect(self._run_auto_subtitle_sync)
            ctrl_row.addWidget(self.btn_auto_sub_sync)
        elif self.reference_entry is not None and not self.reference_entry.is_subtitle:
            self.btn_quick_audio_sync = _secondary_button(translate_text("Synchro rapide"), padding_h=10)
            self.btn_quick_audio_sync.setIcon(_bolt_icon())
            self.btn_quick_audio_sync.setToolTip(translate_text(
                "Six mesures ponctuelles ; l'analyse continue se lance d'elle-même "
                "si elles divergent ou manquent de confiance."
            ))
            self.btn_quick_audio_sync.clicked.connect(lambda: self._run_auto_audio_sync(deep=False))
            ctrl_row.addWidget(self.btn_quick_audio_sync)
            self.btn_deep_audio_sync = _secondary_button(translate_text("Synchro approfondie"), padding_h=10)
            self.btn_deep_audio_sync.setToolTip(translate_text(
                "Analyse continue des pistes et validation des jonctions : "
                "repère aussi les écarts qui se compensent entre deux mesures."
            ))
            self.btn_deep_audio_sync.clicked.connect(lambda: self._run_auto_audio_sync(deep=True))
            ctrl_row.addWidget(self.btn_deep_audio_sync)

        cc_layout.addLayout(ctrl_row)

        # Écoute de la sortie prévue ; répliques affichées sous la frise pendant la lecture.
        self.listen = SyncListen(
            self, ffmpeg=self.ffmpeg_bin, ffprobe=self.ffprobe_bin, work_dir=Path(self._temp_dir.name),
            plan=self._read_listen_plan, start_ms=self._listen_start_ms, memory=self._listen_memory,
        )
        self.listen.setVisible(self._listen_plan is not None)
        self.listen.set_images(self._images)  # sous-titres image : incrustés sur l'extrait vidéo

        self.listen.set_image_tracks(any(
            entry is not None and entry.is_subtitle and subtitle_kind(entry.orig_codec or entry.codec) == "image"
            for entry in (self.target_entry, self.reference_entry)), reference=self.reference_entry is not None)
        self.listen.set_converted(reference=self._cue_plan("ref").converted, target=self._cue_plan("tgt").converted)
        self.listen.status_changed.connect(self._on_listen_status)
        self.listen.screen_shown.connect(lambda shown: self.hint_lbl.setVisible(not shown))  # même place : l'astuce cède
        self.listen.playhead_changed.connect(self._on_playhead)
        self.calibration_changed.connect(lambda _calibration: self.listen.plan_changed())
        cc_layout.addWidget(self.listen)
        wc_layout.insertWidget(wc_layout.indexOf(self.cue_status), self.listen.cue_screen)

        self.listen_status = _StatusLabel()
        self.listen_status.setStyleSheet(f"color: {_C.TEXT_SEC}; font-size: {_font_px(10)}px;")
        cc_layout.addWidget(self.listen_status)
        self.rewrite_notice = QLabel(translate_text(
            "Réécriture désactivée : une synchro à coupes ou cadence sera refusée au lancement (Paramètres › Synchronisation)."))
        self.rewrite_notice.setWordWrap(True)
        self.rewrite_notice.setStyleSheet(f"color: {_C.WARN}; font-size: {_font_px(10)}px;")
        self.rewrite_notice.hide()
        cc_layout.addWidget(self.rewrite_notice)
        vbox.addWidget(ctrl_card)

        # ── Répliques : correspondances, puis comparaison du couple choisi ─────
        self._text_card: QWidget | None = None
        if self.cues is not None and self.cues.has_reference:
            self.cues.pairs_panel.context_requested.connect(self._on_pair_context)
            for panel in (self.cues.pairs_panel, self.cues.text_panel):
                card = _card(self)
                card_layout = QVBoxLayout(card)
                card_layout.setContentsMargins(_scale(12), _scale(8), _scale(12), _scale(8))
                card_layout.addWidget(panel)
                vbox.addWidget(card)
                self._text_card = card
            card.hide()  # comparaison : dès qu'un couple est choisi
            self.cues.row_chosen.connect(card.setVisible)

        # ── Carte 3b : Coupe / allongement manuel ─────────────────────────────
        self._edit_card: CollapsibleCard | None = None
        if self._cue_mode:  # repliée sans section
            self._edit_card = CollapsibleCard(translate_text("COUPE / ALLONGEMENT MANUEL"), self)
            edit_card: QWidget = self._edit_card
            ec_layout = self._edit_card.body_layout
        else:
            edit_card = _card(self)
            ec_layout = QVBoxLayout(edit_card)
            ec_layout.setContentsMargins(_scale(12), _scale(8), _scale(12), _scale(8))
            ec_layout.setSpacing(_scale(6))
            ec_layout.addWidget(_section_label(translate_text("COUPE / ALLONGEMENT MANUEL")))
        edit_row = QHBoxLayout()
        edit_row.setSpacing(_scale(8))
        timeline_tip = translate_text(
            "Instant sur l'axe de la forme d'onde (sortie calée sur la référence), format hh:mm:ss.mmm."
        )
        self.section_start_edit = QLineEdit(self)
        self.section_end_edit = QLineEdit(self)
        for label, edit in ((translate_text("Début :"), self.section_start_edit),
                            (translate_text("Fin :"), self.section_end_edit)):
            lbl = QLabel(label)
            lbl.setStyleSheet(f"color: {_C.TEXT_SEC}; font-size: {_font_px(11)}px;")
            edit_row.addWidget(lbl)
            edit.setStyleSheet(_input_style())
            edit.setPlaceholderText("hh:mm:ss.mmm")
            edit.setFixedWidth(_scale(110))
            edit.setToolTip(timeline_tip)
            edit.editingFinished.connect(self._on_section_fields_edited)
            edit_row.addWidget(edit)
        self.section_length_lbl = QLabel("")
        self.section_length_lbl.setStyleSheet(f"color: {_C.TEXT_SEC}; font-size: {_font_px(11)}px;")
        edit_row.addWidget(self.section_length_lbl)
        self.bg_section_kind = QButtonGroup(self)
        self.rb_section_cut = QRadioButton(translate_text("Couper (supprimer)"))
        self.rb_section_cut.setToolTip(translate_text("Retire le contenu de la cible situé dans la section."))
        self.rb_section_silence = QRadioButton(translate_text("Allonger (ajout de silence)"))
        self.rb_section_silence.setToolTip(translate_text(
            "Insère un silence de la longueur de la section ; la suite de la cible est repoussée d'autant."
        ))
        for rb in (self.rb_section_cut, self.rb_section_silence):
            rb.setStyleSheet(f"color: {_C.TEXT_PRI}; font-size: {_font_px(11)}px;")
            self.bg_section_kind.addButton(rb)
            edit_row.addWidget(rb)
        self.rb_section_cut.setChecked(True)
        self.bg_section_kind.buttonClicked.connect(
            lambda _btn: self.axis.set_section_kind("silence" if self.rb_section_silence.isChecked() else "cut")
        )
        edit_row.addStretch()
        self.btn_apply_section = _secondary_button(translate_text("Ajouter à la calibration"), padding_h=10)
        self.btn_apply_section.clicked.connect(self._apply_section_edit)
        edit_row.addWidget(self.btn_apply_section)
        self.btn_clear_section = _secondary_button(translate_text("Effacer"), padding_h=8)
        self.btn_clear_section.clicked.connect(self._clear_section)
        edit_row.addWidget(self.btn_clear_section)
        ec_layout.addLayout(edit_row)
        vbox.addWidget(edit_card)
        self._sync_section_controls()

        # ── Carte 4 : Coupures / Multi-segments (si applicable) ────────────────
        cuts_card = _card(self)
        cuts_layout = QVBoxLayout(cuts_card)
        cuts_layout.setContentsMargins(_scale(12), _scale(8), _scale(12), _scale(8))
        cuts_layout.setSpacing(_scale(6))

        self.cuts_header = QLabel()
        self.cuts_header.setStyleSheet(f"font-weight: 700; font-size: {_font_px(11)}px; color: {_C.SYNC_CUT};")
        cuts_layout.addWidget(self.cuts_header)

        segments = self.current_calibration.segments
        table_class = ContentTableWidget if self._embedded else QTableWidget
        self.cuts_table: QTableWidget = table_class(len(segments), 4, self)
        self.cuts_table.setStyleSheet(_table_style())
        self.cuts_table.setHorizontalHeaderLabels([
            translate_text("Segment"),
            translate_text("Position"),
            translate_text("Décalage"),
            translate_text("Saut relatif"),
        ])
        self.cuts_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.cuts_table.verticalHeader().setVisible(False)
        self.cuts_table.setShowGrid(True)
        self.cuts_table.setAlternatingRowColors(True)
        self.cuts_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.cuts_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        if not self._embedded:
            self.cuts_table.setMaximumHeight(_scale(120))
        self.cuts_table.cellClicked.connect(self._on_cuts_cell_clicked)
        self.cuts_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.cuts_table.customContextMenuRequested.connect(self._on_cuts_table_menu)
        self._update_cuts_table()
        cuts_layout.addWidget(self.cuts_table)
        vbox.addWidget(cuts_card)
        self._cuts_card = cuts_card
        cuts_card.setVisible(self.current_calibration.cuts_count > 0)

        # ── Boutons de dialogue ────────────────────────────────────────────────
        if not self._embedded:
            btn_bar = QHBoxLayout()
            btn_bar.addStretch()
            cancel_btn = _secondary_button(translate_text("Annuler"))
            cancel_btn.clicked.connect(self.reject)
            btn_bar.addWidget(cancel_btn)
            apply_btn = _primary_button(translate_text("Appliquer la synchronisation"))
            apply_btn.clicked.connect(self.accept)
            btn_bar.addWidget(apply_btn)
            self._apply_btn = apply_btn
            vbox.addLayout(btn_bar)
            if self._cue_mode:
                # Tableau entier, place de la comparaison comprise (masquée jusqu'au premier couple choisi).
                hint, screen, text_card = self.sizeHint(), self.screen(), self._text_card
                wanted = hint.height()
                if text_card is not None:
                    wanted += text_card.sizeHint().height() + vbox.spacing()
                limit = round(screen.availableGeometry().height() * 0.9) if screen is not None else wanted
                self.resize(max(self.width(), hint.width()), max(self.height(), min(wanted, limit)))

    def _activate_segment(self, idx: int) -> None:
        """Rend le segment `idx` éditable (spin, navigation, tableau)."""
        total = len(self.current_calibration.segments)
        self._current_segment_index = idx
        seg = self.current_calibration.segments[idx]
        if self.btn_prev_seg is not None:
            self.btn_prev_seg.setEnabled(idx > 0)
        if self.btn_next_seg is not None:
            self.btn_next_seg.setEnabled(idx < total - 1)

        self.lbl_shift_title.setText(self._shift_label_text())
        self.spin_shift.blockSignals(True)
        self.spin_shift.setValue(seg.shift_ms)
        self.spin_shift.blockSignals(False)

        if self.cuts_table is not None:
            self.cuts_table.blockSignals(True)
            self.cuts_table.selectRow(idx)
            self.cuts_table.blockSignals(False)

    def _show_segment_indicator(self, idx: int) -> None:
        segments = self.current_calibration.segments
        ts = SyncCalibration.format_timestamp(segments[idx].start_ms)
        pos_label = translate_text("Départ ({ts})", ts=ts) if idx == 0 else translate_text("Coupure à {ts}", ts=ts)
        self.seg_indicator.setText(translate_text("Segment {current}/{total} — {pos}", current=idx + 1,
                                                  total=len(segments), pos=pos_label))

    def _select_segment(self, idx: int) -> None:
        total = len(self.current_calibration.segments)
        if idx < 0 or idx >= total:
            return
        self._stop_playback()
        self._activate_segment(idx)
        self._show_segment_indicator(idx)

        if idx == 0:
            start_s = 0.0
            cut_ms = None
        else:
            # Jonction sur l'axe de sortie : décalages des coupes et silences précédents compris.
            cut_ms = self.current_calibration.output_start_ms(idx)
            start_s = max(0.0, (cut_ms - 2000.0) / 1000.0)

        self._current_start_s = start_s
        self._current_cut_ms = cut_ms
        self._update_timeline(cut_ms if cut_ms is not None else 0.0)
        if self.cues is not None:
            self.cues.show_moment(cut_ms)

        self._load_segment_audio_async(idx, start_s, cut_ms)

    def _goto_timestamp(self) -> None:
        """Affiche 20 s centrées sur l'instant saisi, hors sections identifiées."""
        target_ms = _parse_timestamp_ms(self.goto_edit.text())
        if target_ms is None:
            self.listen_status.setText(translate_text("Instant invalide (format attendu : hh:mm:ss.mmm)."))
            return
        self._stop_playback()
        calibration = self.current_calibration
        segments = calibration.segments
        idx = calibration.segment_index_at(target_ms)
        self._activate_segment(idx)

        start_s = max(0.0, target_ms / 1000.0 - _GOTO_HALF_WINDOW_S)
        window_end_ms = start_s * 1000.0 + 2 * _GOTO_HALF_WINDOW_S * 1000.0
        junctions = [calibration.output_start_ms(i) for i in range(1, len(segments))]
        cuts = [t for t in junctions if start_s * 1000.0 <= t <= window_end_ms]
        cut_ms = min(cuts, key=lambda c: abs(c - target_ms)) if cuts else None

        self.seg_indicator.setText(
            translate_text(
                "Position {ts} — segment {current}/{total}",
                ts=SyncCalibration.format_timestamp(target_ms),
                current=idx + 1,
                total=len(segments),
            )
        )
        self.listen_status.setText("")
        self._current_start_s = start_s
        self._current_cut_ms = cut_ms
        self._update_timeline(target_ms)
        if self.cues is not None:
            self.cues.show_moment(target_ms)
        self._load_segment_audio_async(idx, start_s, cut_ms)

    def _on_duration_ready(self, duration_s: float) -> None:
        if self._closing:
            return
        self._duration_ms = round(duration_s * 1000)
        self.timeline.blockSignals(True)
        self.timeline.setRange(0, self._duration_ms)
        self.timeline.blockSignals(False)
        self.timeline.setEnabled(self._duration_ms > 0)
        if not self._duration_ms:
            self.timeline_label.setText(translate_text("Durée indisponible"))
            self._duration_requested = False  # retentée au prochain chargement (échec transitoire)
        self._update_timeline(self._current_start_s * 1000)

    def _update_timeline(self, position_ms: float) -> None:
        self.timeline.blockSignals(True)
        self.timeline.setValue(round(position_ms))
        self.timeline.blockSignals(False)
        if self._duration_ms:
            self.timeline_label.setText(
                f"{SyncCalibration.format_timestamp(position_ms)} / {SyncCalibration.format_timestamp(self._duration_ms)}"
            )

    def _set_review_ranges(self, ranges_ms, *, kind: str = "gaps") -> None:
        """Affiche les zones à relire (boutons de navigation) et le libellé de validation."""
        self.review_ranges_ms = tuple((float(start), float(stop)) for start, stop in ranges_ms)
        self._review_kind = kind
        if self.cues is not None:
            self.cues.view.set_review_ranges(self.review_ranges_ms)
        junctions = kind == "junctions"
        self._review_message = ""
        while self._review_layout.count():
            item = self._review_layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.deleteLater()
        if self.review_ranges_ms:
            label = QLabel(translate_text("Zones à relire :"))
            label.setStyleSheet(f"color: {_C.WARN}; font-size: {_font_px(10)}px; font-weight: 600;")
            self._review_layout.addWidget(label)
            for index, (start, stop) in enumerate(self.review_ranges_ms):
                button = _secondary_button(
                    f"{SyncCalibration.format_timestamp(start)[:8]} – {SyncCalibration.format_timestamp(stop)[:8]}",
                    padding_h=8,
                )
                button.setToolTip(translate_text(
                    "Afficher le début de cette jonction de sous-titres sans position sûre" if junctions
                    else "Afficher le début de cette zone sans correspondance acoustique"))
                button.clicked.connect(lambda _checked=False, i=index: self._goto_review_range(i))
                self._review_layout.addWidget(button)
            self._review_layout.addStretch()
            self.listen_status.setText(translate_text(
                "Synchro proposée : {count} jonction(s) de sous-titres sans position sûre, le décalage peut y "
                "changer. Relire ces zones puis « Valider la synchro des pistes ».",
                count=len(self.review_ranges_ms),
            ) if junctions else translate_text(
                "Synchro proposée : {count} zone(s) sans correspondance acoustique, même décalage de part et "
                "d'autre. Relire ces zones puis « Valider la synchro des pistes ».",
                count=len(self.review_ranges_ms),
            ))
            self._review_message = self.listen_status.text()
        self._review_row.setVisible(bool(self.review_ranges_ms))
        if self._apply_btn is not None:
            self._apply_btn.setText(
                translate_text("Valider la synchro des pistes") if self.review_ranges_ms
                else translate_text("Appliquer la synchronisation")
            )

    def _goto_review_range(self, index: int) -> None:
        """20 s affichées depuis le début de la zone (zone courte : centrée)."""
        if not 0 <= index < len(self.review_ranges_ms) or self._closing:
            return
        start, stop = self.review_ranges_ms[index]
        self._seek_timeline(round(min(start + _GOTO_HALF_WINDOW_S * 1000.0, (start + stop) / 2.0)))
        if self._review_message:
            # Consignes de relecture (et résultat de la mesure) réaffichées : le saut arrête la lecture et vide l'état.
            self.listen_status.setText(self._review_message)

    def _seek_timeline(self, position_ms: int) -> None:
        self.goto_edit.setText(SyncCalibration.format_timestamp(position_ms))
        self._goto_timestamp()

    def _prev_segment(self) -> None:
        if self._current_segment_index > 0:
            self._select_segment(self._current_segment_index - 1)

    def _next_segment(self) -> None:
        if self._current_segment_index < len(self.current_calibration.segments) - 1:
            self._select_segment(self._current_segment_index + 1)

    def _on_cuts_cell_clicked(self, row: int, _col: int) -> None:
        self._select_segment(row)

    def _on_scrollbar_value_changed(self, value: int) -> None:
        self.axis.set_pan_offset_ms(float(value))

    def _on_waveform_zoom_changed(self, zoom_factor: float, _pan_ms: float) -> None:
        if self.cues is not None:
            self.lbl_zoom.setText(f"{self.axis.visible_duration_ms / 1000.0:.0f} s")
            return
        self.lbl_zoom.setText(f"{zoom_factor:.1f}x")
        self.zoom_scrollbar.setVisible(zoom_factor > 1.05)

    def _on_waveform_pan_changed(self, pan_ms: float, visible_ms: float, window_ms: float) -> None:
        self.zoom_scrollbar.blockSignals(True)
        max_pan = max(0, int(window_ms - visible_ms))
        self.zoom_scrollbar.setRange(0, max_pan)
        self.zoom_scrollbar.setPageStep(int(visible_ms))
        self.zoom_scrollbar.setValue(int(pan_ms))
        self.zoom_scrollbar.blockSignals(False)

    # ── Vue des répliques : gestes, Annuler / Rétablir ───────────────────────
    def _build_edit_row(self, cues: SubtitleStudio) -> QHBoxLayout:
        """Coupe et blanc à dessiner, Annuler / Rétablir, portée des gestes."""
        row = QHBoxLayout()
        row.setSpacing(_scale(8))
        self._create_buttons: dict[str, QPushButton] = {}
        for kind, label, tip in (
            (CUT, translate_text("Coupe"), translate_text(
                "Dessiner une coupe : glisser sur la cible la partie à retirer (raccourci : Maj + glisser).")),
            (BLANK, translate_text("Blanc"), translate_text(
                "Dessiner un blanc : glisser sur la cible sa durée, la suite recule d'autant "
                "(raccourci : Ctrl + Maj + glisser).")),
        ):
            button = _secondary_button(label, padding_h=10)
            button.setCheckable(True)
            button.setToolTip(tip)
            button.clicked.connect(lambda checked, k=kind: cues.view.set_create_kind(k if checked else ""))
            self._create_buttons[kind] = button
            row.addWidget(button)
        cues.view.create_kind_changed.connect(self._on_create_kind_changed)
        self.btn_undo = _secondary_button("↶", fixed_width=30, padding_h=2)
        self.btn_undo.setToolTip(translate_text("Annuler le dernier réglage (Ctrl+Z)"))
        self.btn_redo = _secondary_button("↷", fixed_width=30, padding_h=2)
        self.btn_redo.setToolTip(translate_text("Rétablir le réglage annulé (Ctrl+Maj+Z)"))
        for button, keys, step in ((self.btn_undo, "Ctrl+Z", self._undo_edit),
                                   (self.btn_redo, "Ctrl+Shift+Z", self._redo_edit)):
            button.clicked.connect(step)
            button.setEnabled(False)
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(step)
            row.addWidget(button)
        self._move_buttons: list[QPushButton] = []
        if self._cue_edits_allowed:
            row.addSpacing(_scale(8))
            title = QLabel(translate_text("Déplacer :"))
            title.setStyleSheet(f"color: {_C.TEXT_SEC}; font-size: {_font_px(11)}px;")
            row.addWidget(title)
            choice = QButtonGroup(self)
            for alone, label, tip in (
                (False, translate_text("La suite"), translate_text(
                    "Une réplique glissée emmène toute la suite de la piste (synchro).")),
                (True, translate_text("Cette réplique"), translate_text(
                    "Une réplique glissée se déplace seule, entre ses voisines (retouche de cette piste).")),
            ):
                button = _secondary_button(label, padding_h=10)
                button.setCheckable(True)
                button.setChecked(not alone)
                button.setToolTip(tip)
                button.clicked.connect(lambda _checked, value=alone: self._set_move_alone(value))
                choice.addButton(button)
                self._move_buttons.append(button)
                row.addWidget(button)
        row.addStretch()
        self.scope_lbl = QLabel("")
        self.scope_lbl.setStyleSheet(f"color: {_C.TEXT_SEC}; font-size: {_font_px(10)}px;")
        row.addWidget(self.scope_lbl)
        cues.view.can_edit = lambda: not self._closing and self.spin_shift.isEnabled()
        return row

    def set_editing_enabled(self, enabled: bool) -> None:
        """Synchro gérée ailleurs : décalage, gestes et zones sans effet."""
        self.spin_shift.setEnabled(enabled)
        if self.cues is not None:
            for button in (*self._create_buttons.values(), *self._move_buttons):
                button.setEnabled(enabled)
            self._refresh_undo_buttons()

    def _on_create_kind_changed(self, kind: str) -> None:
        for name, button in self._create_buttons.items():
            button.setChecked(name == kind)

    def _refresh_edit_scope(self) -> None:
        if self._edit_scope is not None and not self._closing:
            alone = self.cues is not None and self.cues.view.move_alone
            self._scope = self._edit_scope(self)
            self.scope_lbl.setText(scope_text(self._scope, alone=alone))
            self._refresh_rewrite_notice()

    def _refresh_rewrite_notice(self) -> None:
        """Coupes ou cadence refusées au lancement : sauf pour une piste réécrite de toute façon (conversion, retouches),
        si elles ne valent que pour elle."""
        plan = self._cue_plan("tgt")
        own = bool(plan.converted or plan.edits) and self._scope == SCOPE_TRACK
        self.rewrite_notice.setVisible(
            self._cue_mode and self._rewrite_disabled and not own and not is_linear(self.current_calibration))

    def _set_move_alone(self, alone: bool) -> None:
        assert self.cues is not None
        self.cues.view.move_alone = alone
        self._refresh_edit_scope()

    def _on_calibration_edited(self, calibration: SyncCalibration) -> None:
        """Geste de la frise appliqué au brouillon ; la vue ne bouge pas."""
        if self._closing or not self.spin_shift.isEnabled() or calibration == self.current_calibration:
            return
        self._clear_status()
        self.quick_validated = False
        self._load_calibration(calibration)
        self._emit_calibration()

    def _load_calibration(self, calibration: SyncCalibration) -> None:
        """Synchro affichée remplacée, segment réglé gardé autant que possible."""
        self.current_calibration = calibration
        self._current_shift_ms = calibration.segments[0].shift_ms
        index = min(self._current_segment_index, len(calibration.segments) - 1)
        self._refresh_segment_controls()
        self._activate_segment(index)
        self._show_segment_indicator(index)

    def _current_draft(self) -> _Draft:
        return _Draft(self.current_calibration, self.result_action, self.quick_validated, self._cadence_method_set,
                      self._cadence_unchecked, self.review_ranges_ms, self._review_kind, self._read_host_state(),
                      self.edits, self.corrections)

    def _read_host_state(self) -> object:
        return self._host_state[0]() if self._host_state is not None else None

    def _record_edit(self, before: _Draft | None, merge_key: object) -> None:
        """Pas d'annulation : état d'avant gardé ; réglages rapprochés du même champ réunis en un pas."""
        if self.cues is None or before is None or before == self._draft:
            return
        now = time.monotonic()
        merged = merge_key is not None and merge_key == self._last_edit[0] and now - self._last_edit[1] < _MERGE_EDITS_S
        self._last_edit = (merge_key, now)
        if not merged:
            self._undo = [*self._undo, before][-_MAX_UNDO:]
        self._redo = []
        self._refresh_undo_buttons()

    def _refresh_undo_buttons(self) -> None:
        enabled = self.spin_shift.isEnabled()
        self.btn_undo.setEnabled(enabled and bool(self._undo))
        self.btn_redo.setEnabled(enabled and bool(self._redo))

    def _undo_edit(self) -> None:
        self._step_history(self._undo, self._redo)

    def _redo_edit(self) -> None:
        self._step_history(self._redo, self._undo)

    def _step_history(self, source: list[_Draft], other: list[_Draft]) -> None:
        if self._closing or not source or not self.spin_shift.isEnabled():
            return
        self._clear_status()
        other.append(self._current_draft())
        draft = source.pop()
        self.quick_validated = draft.quick_validated
        self._cadence_method_set, self._cadence_unchecked = draft.cadence_method_set, draft.cadence_unchecked
        self._load_edits(draft.edits, draft.corrections)
        self._load_calibration(draft.calibration)
        self._sync_cadence_controls()
        self._set_review_ranges(draft.review_ranges_ms, kind=draft.review_kind)
        self._last_edit = (None, 0.0)
        if self._host_state is not None:
            self._host_state[1](draft.host)
        self._emit_calibration(draft.action, restored=True)
        self._refresh_undo_buttons()

    # ── Retouches des répliques ────────────────────────────────────────────────────────────────────────────────
    def apply_edits(self, edits: CueEdits, corrections: tuple[tuple[str, str], ...] | None = None) -> None:
        """Répliques de la cible retouchées au brouillon (``corrections`` : textes relus, ``None`` : inchangés), un pas
        d'annulation : la synchro affichée ne change pas."""
        corrections = self.corrections if corrections is None else corrections
        if self._closing or (edits, corrections) == (self.edits, self.corrections):
            return
        before = self._current_draft()
        self._load_edits(edits, corrections)
        self._draft = self._current_draft()
        self._record_edit(before, None)

    def _restore_row(self, track: EditedTrack, row: EditedRow) -> None:
        try:
            self.apply_edits(track.restored([row]))
        except CueEditError as exc:
            self._on_listen_status(translate_text(str(exc)))

    def _load_edits(self, edits: CueEdits, corrections: tuple[tuple[str, str], ...] | None) -> None:
        if (edits, corrections) != (self.edits, self.corrections):
            self.edits, self.corrections = edits, corrections
            self._refresh_planned_cues()

    def _refresh_planned_cues(self) -> None:
        """Répliques prévues de la cible changées : frise, écoute, diagnostic et couples suivent, vue inchangée."""
        self._refresh_rewrite_notice()
        shown = self._planned_cues("tgt")
        self.listen.set_cues(self._planned_cues("ref"), shown)
        self.listen.plan_changed()  # piste désormais réécrite, ou plus
        self._refresh_cue_status()
        if self.cues is None:
            self._show_subtitle_cues()
        elif self._tgt_cues:
            self.cues.set_target_cues(shown, self._editable_track())
            if self._paired:
                self._run_pairing()

    def _edit_cues(self) -> None:
        """Éditeur des répliques de la cible, aux horaires de la sortie prévue ; validé : au brouillon, un pas."""
        from core.subtitles.editor_source import EditorSource
        from ui.dialogs.subtitle_editor_dialog import SubtitleEditorDialog

        self._stop_playback()
        positions = self._read_output_positions()
        entry = self.target_entry
        dialog = SubtitleEditorDialog(
            self, EditorSource(self.target_source_path, self.target_stream_index, self._codec(entry),
                               entry.language or "", self._cue_counts.get("tgt")),
            self._cue_plan("tgt"), title=self.target_source_path.name,
            calibration=positions[0] if positions is not None else self.current_calibration,
            minimum_ms=self._frame_duration_ms or MIN_CUE_MS, session=self._ocr if self._ocr.enabled else None,
            cache=self._cue_cache, ffmpeg=self.ffmpeg_bin, ffprobe=self.ffprobe_bin,
            preview=self._cue_listen_plan if self._listen_plan is not None else None)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        from shiboken6 import isValid

        if not isValid(dialog):  # détruit avec le studio pendant la boucle modale
            return
        plan = dialog.plan
        dialog.deleteLater()  # images et rendus lâchés (le studio en reste le parent sinon)
        if accepted:
            self.apply_edits(plan.edits, plan.corrections if plan.converted else None)

    def _cue_listen_plan(self, plan: CuePlan) -> ListenPlan | None:
        """Sortie prévue si la synchro du studio et ces répliques étaient validées."""
        current = self._read_listen_plan()
        return None if current is None or current.target is None else current.with_cues(plan)

    @staticmethod
    def _codec(entry: TrackEntry | None) -> str:
        return getattr(entry, "orig_codec", "") or getattr(entry, "codec", "")

    def _cue_plan(self, role: str) -> CuePlan:
        """Répliques prévues d'une piste : ses corrections et retouches, celles du brouillon pour la cible."""
        if role == "ref":
            return CuePlan.of(self.reference_entry)
        plan = CuePlan.of(self.target_entry)
        return replace(plan, edits=self.edits,
                       corrections=self.corrections if plan.converted and self.corrections is not None else ())

    def _planned_track(self, role: str) -> SubtitleCueTrack:
        return self._planned_role(role)[2]

    def _editable_track(self) -> EditedTrack | None:
        """Répliques de la cible à retoucher (``None`` : non admis ici)."""
        return self._planned_role("tgt")[3] if self._cue_edits_allowed else None

    def _planned_role(self, role: str) -> tuple[list, CuePlan, SubtitleCueTrack, EditedTrack]:
        entry, cues = ((self.reference_entry, self._ref_cues) if role == "ref" else (self.target_entry, self._tgt_cues))
        plan, known = self._cue_plan(role), self._planned.get(role)
        if known is None or known[0] is not cues or known[1] != plan:
            codec = self._codec(entry)
            read = SubtitleCueTrack("bitmap" if subtitle_kind(codec) == "image" else "text", codec, "", None, tuple(cues),
                                    instants=self._instants.get(role, ()))
            view = plan.view(read)
            known = self._planned[role] = (cues, plan, plan.applied(read, view), view)
        return known

    def _planned_cues(self, role: str) -> list:
        """Répliques d'un rôle telles que la sortie les écrira (axe source)."""
        return list(self._planned_track(role).cues)

    def _toggle_waveform_mode(self) -> None:
        if self.waveform is None:
            return
        new_mode = self.waveform.toggle_display_mode()
        if new_mode == "overlay":
            self.btn_mode_switch.setText(translate_text("Vue : Superposée"))
            self.btn_mode_switch.setToolTip(translate_text("Passer en vue scindée (haut/bas)"))
        else:
            self.btn_mode_switch.setText(translate_text("Vue : Scindée"))
            self.btn_mode_switch.setToolTip(translate_text("Passer en vue superposée (même axe)"))

    def _update_cuts_table(self) -> None:
        if self.cuts_table is None:
            return
        segments = self.current_calibration.segments
        self.cuts_header.setText(translate_text(
            "Coupures et variations de rythme ({count}) :", count=self.current_calibration.cuts_count,
        ))
        prev_shift = 0.0
        for i, s in enumerate(segments):
            ts = SyncCalibration.format_timestamp(s.start_ms)
            pos_label = (
                translate_text("Départ ({ts})", ts=ts)
                if i == 0
                else translate_text("Coupure à {ts}", ts=ts)
            )
            jump = s.shift_ms - prev_shift
            delta_label = "-" if i == 0 else (
                f"{jump:+.1f} ms ({translate_text('silence') if jump > 0 else translate_text('coupe')})"
            )

            item_seg = QTableWidgetItem(f"Segment {i + 1}")
            item_pos = QTableWidgetItem(pos_label)
            item_shift = QTableWidgetItem(f"{s.shift_ms:+.1f} ms")
            item_delta = QTableWidgetItem(delta_label)

            for item in (item_seg, item_pos, item_shift, item_delta):
                item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)

            self.cuts_table.setItem(i, 0, item_seg)
            self.cuts_table.setItem(i, 1, item_pos)
            self.cuts_table.setItem(i, 2, item_shift)
            self.cuts_table.setItem(i, 3, item_delta)
            prev_shift = s.shift_ms

        if 0 <= self._current_segment_index < len(segments):
            self.cuts_table.selectRow(self._current_segment_index)

    def _on_shift_spin_changed(self, value: float) -> None:
        index = self._current_segment_index
        self._set_segment_shift(index, value, merge_key=("shift", index))

    def _step_shift(self, delta_ms: float) -> None:
        """Pas rapide ; répliques : ajouté au décalage exact du segment (une image n'est pas un dixième de ms)."""
        if self.cues is None:
            self.spin_shift.setValue(self.spin_shift.value() + delta_ms)
            return
        index = self._current_segment_index
        self._on_cue_shift_requested(index, self.current_calibration.segments[index].shift_ms + delta_ms)

    def _on_cue_shift_requested(self, index: int, value: float) -> None:
        """Décalage demandé hors du champ (cible glissée, alignement sur une réplique, pas) : son segment devient le
        segment réglé ; champ désactivé (synchro gérée ailleurs) : sans effet."""
        if self._closing or not self.spin_shift.isEnabled() or not 0 <= index < len(self.current_calibration.segments):
            return
        self._set_segment_shift(index, max(-_MAX_SHIFT_MS, min(_MAX_SHIFT_MS, value)))
        self._activate_segment(index)

    def _set_segment_shift(self, index: int, value: float, merge_key: object = None) -> None:
        self._clear_status()
        if self.waveform is not None:
            self.waveform.set_shift(value)
        # Écart reporté sur les segments suivants : sauts relatifs conservés.
        self.current_calibration = self.current_calibration.with_segment_shift(index, value)
        self._current_shift_ms = self.current_calibration.segments[0].shift_ms
        self._update_cuts_table()
        self._push_waveform_calibration()
        if not self._target_ranges_loaded(self._current_start_s):
            self._reload_timer.start()
        self._emit_calibration(merge_key=merge_key)

    def _reset_shifts(self) -> None:
        self._stop_playback()
        self.current_calibration = self._initial_calibration
        self.quick_validated = self._initial_quick
        self._cadence_method_set = self._initial_calibration.active_cadence is not None
        self._cadence_unchecked = self._initial_declined
        self._sync_cadence_controls()
        self._current_shift_ms = self.current_calibration.segments[0].shift_ms
        self._current_segment_index = min(self._current_segment_index, len(self.current_calibration.segments) - 1)
        seg = self.current_calibration.segments[self._current_segment_index]
        self.spin_shift.blockSignals(True)
        self.spin_shift.setValue(seg.shift_ms)
        self.spin_shift.blockSignals(False)
        if self.waveform is not None:
            self.waveform.set_shift(seg.shift_ms)
        self._refresh_segment_controls()
        self._select_segment(self._current_segment_index)
        self._show_initial_review()
        self._emit_calibration(self._initial_action)
        self._clear_section()

    def _refresh_segment_controls(self) -> None:
        multi = self.current_calibration.cuts_count > 0
        self._cuts_card.setVisible(multi)
        self.btn_prev_seg.setVisible(multi)
        self.btn_next_seg.setVisible(multi)
        self.cuts_table.setRowCount(len(self.current_calibration.segments))
        self._update_cuts_table()
        self._push_waveform_calibration()

    def _push_waveform_calibration(self) -> None:
        """Cible dessinée telle qu'elle sortira : morceaux décalés, coupes et silences, jonctions."""
        calibration = self.current_calibration
        self._refresh_rewrite_notice()
        if self.cues is not None:
            self.cues.set_calibration(calibration)
            return
        if self.waveform is None:
            return
        ranges = calibration.output_ranges()
        pieces = [(start, stop, calibration.segments[index].shift_ms) for start, stop, index in ranges]
        junctions = [(start, index) for start, _stop, index in ranges if index > 0]
        ratio = calibration.cadence_mismatch.time_stretch_ratio if calibration.cadence_mismatch else 1.0
        self.waveform.set_calibration_view(pieces, junctions, ratio)

    # ── Édition manuelle : sections à couper ou allonger ─────────────────────
    def _set_section(self, start_ms: float | None, end_ms: float | None, *, update_fields: bool = True) -> None:
        had_section = self._section is not None
        if start_ms is None or end_ms is None:
            self._section = None
        else:
            start, end = sorted((round(max(0.0, float(start_ms)), 3), round(max(0.0, float(end_ms)), 3)))
            self._section = (start, max(end, start + 1.0))
        self.axis.set_section(*(self._section or (None, None)))
        if self._edit_card is not None and had_section != (self._section is not None):
            self._edit_card.set_expanded(self._section is not None)
        if update_fields:
            for edit, value in zip(
                (self.section_start_edit, self.section_end_edit), self._section or (None, None),
            ):
                edit.setText(SyncCalibration.format_timestamp(value) if value is not None else "")
        self._sync_section_controls()

    def _sync_section_controls(self) -> None:
        has_section = self._section is not None
        self.btn_apply_section.setEnabled(has_section)
        self.btn_clear_section.setEnabled(has_section)
        self.section_length_lbl.setText(
            translate_text("Durée : {length} s", length=f"{(self._section[1] - self._section[0]) / 1000.0:.3f}")
            if self._section is not None
            else ""
        )

    def _clear_section(self) -> None:
        self._set_section(None, None)

    def _on_section_fields_edited(self) -> None:
        start_text, end_text = self.section_start_edit.text().strip(), self.section_end_edit.text().strip()
        if not start_text and not end_text:
            self._set_section(None, None, update_fields=False)
            return
        start = _parse_timestamp_ms(start_text) if start_text else None
        end = _parse_timestamp_ms(end_text) if end_text else None
        if (start_text and start is None) or (end_text and end is None):
            self._set_section(None, None, update_fields=False)
            self.listen_status.setText(translate_text("Instant invalide (format attendu : hh:mm:ss.mmm)."))
            return
        if start is None and end is not None:
            start = max(0.0, end - _DEFAULT_SECTION_MS)
        if end is None and start is not None:
            end = start + _DEFAULT_SECTION_MS
        if start is not None and end is not None and end <= start:
            self._set_section(None, None, update_fields=False)
            self.listen_status.setText(translate_text("La fin de la section doit suivre son début."))
            return
        self._set_section(start, end)

    def _section_fields_match(self) -> bool:
        """Les champs affichent exactement la section qui serait appliquée."""
        if self._section is None:
            return False
        return (self.section_start_edit.text().strip(), self.section_end_edit.text().strip()) == tuple(
            SyncCalibration.format_timestamp(value) for value in self._section
        )

    @staticmethod
    def _exec_menu(menu: QMenu, global_pos):
        return menu.exec(global_pos)

    def _on_waveform_context(self, time_ms: float, global_pos, pair: CuePair | None = None) -> None:
        """Menu de la frise ; ``pair`` : couple sous le pointeur (vue des répliques)."""
        if self._closing:
            return
        time_ms = max(0.0, float(time_ms))
        menu = QMenu(self)
        cue_actions = self._add_cue_actions(menu, pair)
        action_start = menu.addAction(translate_text("Début de section ici"))
        action_end = menu.addAction(translate_text("Fin de section ici"))
        menu.addSeparator()
        action_cut = menu.addAction(translate_text("Couper la section (supprimer)"))
        action_silence = menu.addAction(translate_text("Allonger la section (ajout de silence)"))
        action_clear = menu.addAction(translate_text("Effacer la section"))
        for action in (action_cut, action_silence, action_clear):
            action.setEnabled(self._section is not None)
        junction = self.axis.junction_near(self.axis.x_at_time(time_ms))
        action_remove = None
        if junction is not None:
            menu.addSeparator()
            action_remove = menu.addAction(translate_text("Supprimer la coupure {idx}", idx=junction + 1))
        chosen = self._exec_menu(menu, global_pos)
        if chosen is not None and chosen in cue_actions:
            cue_actions[chosen]()
        elif chosen is action_start:
            end = self._section[1] if self._section and self._section[1] > time_ms else time_ms + _DEFAULT_SECTION_MS
            self._set_section(time_ms, end)
        elif chosen is action_end:
            start = self._section[0] if self._section and self._section[0] < time_ms else time_ms - _DEFAULT_SECTION_MS
            self._set_section(start, time_ms)
        elif chosen is action_cut or chosen is action_silence:
            (self.rb_section_silence if chosen is action_silence else self.rb_section_cut).setChecked(True)
            self.axis.set_section_kind("silence" if chosen is action_silence else "cut")
            self._apply_section_edit()
        elif chosen is action_clear:
            self._clear_section()
        elif action_remove is not None and chosen is action_remove and junction is not None:
            self._remove_junction(junction)

    def _add_cue_actions(self, menu: QMenu, pair: CuePair | None) -> dict[object, Callable[[], None]]:
        """Actions d'un couple de répliques en tête du menu (aucune sans vue des répliques ni référence)."""
        cues = self.cues
        actions: dict[object, Callable[[], None]] = {}
        if cues is None:
            return actions
        zone, cues.view.context_zone = cues.view.context_zone, None
        if zone is not None and self.spin_shift.isEnabled() and (zone.kind == CUT or zone.junction.before is not None):
            remove = menu.addAction(translate_text("Retirer cette coupe") if zone.kind == CUT
                                    else translate_text("Retirer ce blanc"))
            actions[remove] = lambda: cues.view.remove_zone(zone)
        row, cues.view.context_row = cues.view.context_row, None
        track = self._editable_track()
        if track is not None and self.edits and self.spin_shift.isEnabled():
            if row is not None and row.edited:
                actions[menu.addAction(translate_text("Rétablir cette réplique"))] = (
                    lambda: self._restore_row(track, row))
            actions[menu.addAction(translate_text("Rétablir toutes les répliques retouchées"))] = (
                lambda: self.apply_edits(CueEdits()))
        if not cues.has_reference:
            if actions:
                menu.addSeparator()
            return actions
        if pair is not None:
            align = menu.addAction(translate_text("Aligner le segment sur cette réplique"))
            align.setEnabled(self.spin_shift.isEnabled() and cues.view.pair_delta_ms(pair) is not None)
            actions[align] = lambda: cues.align(pair)
            actions[menu.addAction(translate_text("Ignorer ce couple"))] = lambda: cues.ignore(pair)
        ignored = len(cues.own_ignored())
        if ignored:
            actions[menu.addAction(translate_text("Rétablir les couples ignorés"))] = cues.restore_ignored
        if actions and menu is not None:
            menu.addSeparator()
        return actions

    def _on_pair_context(self, global_pos, row) -> None:
        """Menu d'une ligne des correspondances."""
        if self._closing:
            return
        menu = QMenu(self)
        if self.cues is not None and row.target:
            self.cues.view.context_row = self.cues.view.edited_row(row.target[0].cue_id)
        actions = self._add_cue_actions(menu, row.pair)
        if actions:
            chosen = self._exec_menu(menu, global_pos)
            if chosen is not None and chosen in actions:
                actions[chosen]()

    def _apply_section_edit(self) -> None:
        """Ajoute la section à la calibration : coupe (contenu cible retiré) ou silence inséré."""
        if not self._section_fields_match():
            # Champs modifiés sans validation : la plage appliquée est celle affichée, ou rien.
            self._on_section_fields_edited()
        if self._section is None:
            return
        silence = self.rb_section_silence.isChecked()
        start, end = self._section
        try:
            calibration = self.current_calibration.with_edit(start, end, silence=silence)
        except ValueError as exc:
            self.listen_status.setText(translate_text(str(exc)))
            return
        self.current_calibration = calibration
        self.quick_validated = False
        self._current_shift_ms = calibration.segments[0].shift_ms
        index = calibration.segment_index_at(start)
        self._clear_section()
        self._refresh_segment_controls()
        self._select_segment(index)
        length = f"{(end - start) / 1000.0:.3f}"
        position = SyncCalibration.format_timestamp(start)
        self.listen_status.setText(
            translate_text("Silence de {length} s ajouté à {ts}.", length=length, ts=position)
            if silence
            else translate_text("Coupe de {length} s ajoutée à {ts}.", length=length, ts=position)
        )
        self._emit_calibration()

    def _remove_junction(self, index: int) -> None:
        try:
            calibration = self.current_calibration.without_junction(index)
        except ValueError:
            return
        self.current_calibration = calibration
        self.quick_validated = False
        self._current_shift_ms = calibration.segments[0].shift_ms
        self._refresh_segment_controls()
        self._select_segment(max(0, index - 1))
        self.listen_status.setText(translate_text("Coupure {idx} supprimée.", idx=index + 1))
        self._emit_calibration()

    def _on_cuts_table_menu(self, pos) -> None:
        row = self.cuts_table.rowAt(pos.y())
        if row < 1:
            return
        menu = QMenu(self)
        action_remove = menu.addAction(translate_text("Supprimer la coupure {idx}", idx=row + 1))
        if self._exec_menu(menu, self.cuts_table.viewport().mapToGlobal(pos)) is action_remove:
            self._remove_junction(row)

    def _target_ranges(self, start_s: float, margin_ms: float = _TARGET_MARGIN_MS) -> tuple[tuple[float, float], ...]:
        """Plages de la piste cible (ms) jouées dans la fenêtre de sortie, fusionnées.

        Chaque morceau de sortie garde le décalage cumulé des coupes et silences précédents,
        et la cadence : plus loin dans le film, la cible est lue là où elle sera réellement.
        """
        calibration = self.current_calibration
        ratio = calibration.cadence_mismatch.time_stretch_ratio if calibration.cadence_mismatch else 1.0
        window_start, window_end = start_s * 1000.0, (start_s + _WINDOW_S) * 1000.0
        ranges: list[list[float]] = []
        for out_start, out_stop, index in calibration.output_ranges():
            lo, hi = max(out_start, window_start), min(out_stop, window_end)
            if hi <= lo:
                continue
            shift = calibration.segments[index].shift_ms
            ranges.append([max(0.0, (lo - shift) / ratio - margin_ms), (hi - shift) / ratio + margin_ms])
        merged: list[list[float]] = []
        for lo, hi in sorted(ranges):
            if merged and lo <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], hi)
            else:
                merged.append([lo, hi])
        return tuple((round(lo), round(hi)) for lo, hi in merged if hi > lo)

    def _target_ranges_loaded(self, start_s: float) -> bool:
        if self.target_entry.is_subtitle:
            return True
        needed = self._target_ranges(start_s, margin_ms=0.0)
        return all(
            any(lo >= loaded_lo - 1 and hi <= loaded_hi + 1 for loaded_lo, loaded_hi in self._loaded_target_ranges)
            for lo, hi in needed
        )

    def _reload_current_window(self) -> None:
        if not self._closing:
            self._load_segment_audio_async(self._current_segment_index, self._current_start_s, self._current_cut_ms)

    def _read_role_cues(self, scanner, path, stream, count, warnings: list[str],
                        language: str | None = None) -> RoleCues:
        """Répliques d'un rôle (fil de travail) : texte, sinon états d'écran d'une piste PGS / VobSub, lue épinglée
        (rendue à la fermeture du studio) ; diagnostic laissé à l'appelant."""
        from core.subtitles.cues import ImageTrackError
        from core.workflows.subtitle_sync_scan import BITMAP_SUBTITLE_CODECS

        try:
            instants: list[tuple[float, str]] = []
            cues = scanner.extract_cues(path, stream, cache=self._cue_cache, element_count=count, warnings=warnings,
                                        instants=instants)
            return RoleCues("", cues, None, tuple(instants))
        except ImageTrackError as exc:
            if exc.codec and exc.codec not in BITMAP_SUBTITLE_CODECS:
                raise
        track, bitmap = scanner.bitmap_cues(path, stream, self._cue_cache, pin=True)
        try:
            if scanner.ocr is not None:
                track = scanner.with_ocr(track, bitmap, language or bitmap.language)
        except BaseException:
            self._release_tracks((bitmap,))  # OCR annulé ou en échec : épingle rendue
            raise
        warnings.extend(track.warnings)
        return RoleCues("", list(track.cues), bitmap)

    def _read_missing_cues(self) -> None:
        """Lit les répliques des rôles qui n'en ont pas encore (fil de travail). Chaque rôle est (re)tenté, même si
        l'autre en a déjà : un échec transitoire n'immobilise pas la piste, et le statut suit la dernière tentative."""
        is_tgt_sub = self.target_entry.is_subtitle
        is_ref_sub = self.reference_entry is not None and self.reference_entry.is_subtitle
        if not (is_ref_sub and not self._ref_cues) and not (is_tgt_sub and not self._tgt_cues):
            return
        from core.workflows.subtitle_sync_scan import SubtitleSyncScanner
        sub_scanner = SubtitleSyncScanner(
            self.ffmpeg_bin, self.ffprobe_bin, cancel_event=self._cancel_event, ocr=self._ocr,
        )
        from core.workflows.subtitle_sync_scan import SubtitleSyncError
        role_messages: dict[str, RoleCues] = {}
        read_ref = (is_ref_sub and not self._ref_cues and self.reference_source_path is not None
                    and self.reference_stream_index is not None)
        if read_ref and is_tgt_sub and not self._tgt_cues:
            self._preload_image_pair(sub_scanner)
            if self._cancel_event.is_set():
                return  # studio fermé pendant le préchargement : rien à lire ni à publier
        if read_ref:
            ref_messages: list[str] = []
            ref_read = RoleCues("", [])
            try:
                ref_warnings: list[str] = []
                ref_read = self._read_role_cues(
                    sub_scanner, self.reference_source_path, self.reference_stream_index, self._cue_counts["ref"],
                    ref_warnings, getattr(self.reference_entry, "language", None))
                ref_messages.extend(translate_text("Répliques de la référence : {warning}",
                                                   warning=translate_text(item)) for item in ref_warnings)
            except SubtitleSyncError as exc:
                # Référence image : une référence audio ou une piste texte permet la synchro.
                ref_messages.append(translate_text(
                    "Répliques de la référence non disponibles : {error} Choisir une référence audio ou "
                    "une piste de sous-titres texte.", error=translate_text(str(exc))))
            except Exception:
                pass
            role_messages["ref"] = ref_read._replace(text="\n".join(ref_messages))
        if is_tgt_sub and not self._tgt_cues:
            tgt_messages: list[str] = []
            tgt_read = RoleCues("", [])
            try:
                tgt_warnings: list[str] = []
                tgt_read = self._read_role_cues(
                    sub_scanner, self.target_source_path, self.target_stream_index, self._cue_counts["tgt"],
                    tgt_warnings, getattr(self.target_entry, "language", None))
                tgt_messages.extend(translate_text("Répliques de la cible : {warning}",
                                                   warning=translate_text(item)) for item in tgt_warnings)
            except SubtitleSyncError as exc:
                # Cible image : la synchro par répliques ne peut pas la recaler, quelle que soit la référence.
                tgt_messages.append(translate_text(
                    "Répliques de la cible non disponibles : {error} La synchro par répliques ne peut pas "
                    "la recaler.", error=translate_text(str(exc))))
            except Exception:
                pass
            role_messages["tgt"] = tgt_read._replace(text="\n".join(tgt_messages))
        if not self._closing:
            # Répliques et diagnostic de chaque rôle lu à cette tentative, publiés ensemble (lectures
            # concurrentes : jamais les répliques de l'une avec le diagnostic de l'autre) ; l'autre
            # rôle garde les siens.
            self._cue_role_status.emit(role_messages)
        else:
            self._release_tracks(item.bitmap for item in role_messages.values())

    def _preload_image_pair(self, scanner) -> None:
        """Référence et cible image à lire : lues ensemble (une passe de disque, ≈ 40 s pour un Blu-ray entier, au lieu
        de deux), puis retrouvées dans le magasin par la lecture épinglée de chaque rôle."""
        assert self.reference_source_path is not None and self.reference_stream_index is not None
        sides = ((self.reference_source_path, self.reference_stream_index, self.reference_entry, "ref"),
                 (self.target_source_path, self.target_stream_index, self.target_entry, "tgt"))
        from core.workflows.subtitle_sync_scan import SubtitleSyncError

        try:
            images = all(scanner.is_bitmap(path, stream, self._subtitle_info(entry, role), self._cue_cache)
                         for path, stream, entry, role in sides)
        except SubtitleSyncError:
            return  # annulé : la lecture de chaque rôle le dira
        if images:
            scanner.preload_bitmap_pair(sides[0][:2], sides[1][:2], self._cue_cache)

    @staticmethod
    def _release_tracks(tracks) -> None:
        """Épingles des pistes image rendues au magasin."""
        from core.subtitles.store import shared_store

        for track in tracks:
            key = getattr(track, "key", None)
            if key is not None:
                shared_store().unpin(key)

    def _load_segment_audio_async(self, idx: int, start_s: float, cut_ms: float | None) -> None:
        if self._closing:
            return
        if self._cue_mode:
            self._load_cues_async()
            return
        target_ranges = () if self.target_entry.is_subtitle else self._target_ranges(start_s)
        key = (round(start_s * 1000.0), target_ranges)
        self._window_key = key
        reference_is_sub = self.reference_entry is not None and self.reference_entry.is_subtitle
        cues_missing = ((reference_is_sub and not self._ref_cues)
                        or (self.target_entry.is_subtitle and not self._tgt_cues))
        cues_only = False
        if key in self._audio_cache:
            ref_samples, tgt_chunks = self._audio_cache[key]
            self._apply_audio_to_waveform(idx, ref_samples, tgt_chunks, start_s, cut_ms)
            if not cues_missing:
                return
            cues_only = True  # fenêtre en cache : seules les répliques encore manquantes sont retentées

        is_sub = self.target_entry.is_subtitle
        loading_msg = (
            translate_text("Extraction des données du segment {idx}…", idx=idx + 1)
            if is_sub
            else translate_text("Extraction audio du segment {idx}…", idx=idx + 1)
        )
        if not cues_only:
            self._set_loading(loading_msg)
        read_duration = not cues_only and not self._duration_requested and self.target_source_path.is_file()
        if read_duration:
            self._duration_requested = True  # réarmé par `_on_duration_ready` si la durée reste inconnue

        def _worker() -> None:
            duration_sent = False
            try:
                # Playlist Blu-ray non analysable : motif affiché (« Aperçu non disponible : … »).
                for source in (self.target_source_path, self.reference_source_path):
                    if source is not None:
                        analysis_title(source)
                        require_bluray_opens(self.ffprobe_bin, source, cancel_event=self._cancel_event)
                is_tgt_sub = self.target_entry.is_subtitle
                is_ref_sub = self.reference_entry is not None and self.reference_entry.is_subtitle

                self._read_missing_cues()
                if cues_only:
                    return

                # Échantillons audio
                scanner = AudioSyncScanner(self.ffmpeg_bin, self.ffprobe_bin, cancel_event=self._cancel_event)
                if read_duration:
                    duration_sent = True
                    try:
                        duration = scanner.duration(AudioSyncTrack(self.target_source_path, self.target_stream_index))
                        if not self._closing:
                            self._duration_ready.emit(duration)
                    except (ValueError, KeyError, RuntimeError, TypeError):
                        if not self._closing:
                            self._duration_ready.emit(0.0)
                ref_samples = np.array([], dtype=np.float32)
                tgt_chunks: list[tuple[float, object]] = []

                # 1. Échantillons de référence (axe de sortie)
                if self.reference_source_path is not None and self.reference_stream_index is not None and not is_ref_sub:
                    ref_track = AudioSyncTrack(self.reference_source_path, self.reference_stream_index)
                    ref_samples = scanner.samples(ref_track, start_s, _WINDOW_S)

                # 2. Extraits de la cible, aux instants cibles joués dans la fenêtre
                if not is_tgt_sub:
                    tgt_track = AudioSyncTrack(self.target_source_path, self.target_stream_index)
                    for lo, hi in target_ranges:
                        tgt_chunks.append((float(lo), scanner.samples(tgt_track, lo / 1000.0, (hi - lo) / 1000.0)))

                if not self._closing:
                    self._segment_audio_ready.emit(key, ref_samples, tgt_chunks, start_s, cut_ms)
            except Exception as exc:
                if not self._closing:
                    if read_duration and not duration_sent:
                        self._duration_ready.emit(0.0)  # durée non lue (ouverture refusée…) : demande réarmée
                    self._waveform_loading.emit(translate_text("Aperçu non disponible : {error}", error=exc))

        self._executor.submit(_worker)

    def _load_cues_async(self) -> None:
        """Vue des répliques : pistes lues une fois (celles encore manquantes sont retentées), aucun audio."""
        if self._tgt_cues and (self._ref_cues or self.reference_entry is None):
            return

        def _worker() -> None:
            try:
                for source in (self.target_source_path, self.reference_source_path):
                    if source is not None:
                        analysis_title(source)
                        require_bluray_opens(self.ffprobe_bin, source, cancel_event=self._cancel_event)
                self._read_missing_cues()
            except Exception as exc:
                if not self._closing:
                    self._waveform_loading.emit(translate_text("Aperçu non disponible : {error}", error=exc))

        self._executor.submit(_worker)

    def _run_pairing(self) -> None:
        """Couples cherchés sous la synchro affichée, en arrière-plan, sans la modifier (ouverture, « Réapparier »,
        mesure appliquée) ; un appariement plus récent remplace celui en cours."""
        cues = self.cues
        if (self._closing or cues is None or not cues.has_reference or not self._ref_cues or not self._tgt_cues
                or self.reference_source_path is None):
            return
        self._paired = True
        self._pairing_token += 1
        token, calibration, excluded = self._pairing_token, self.current_calibration, frozenset(cues.ignored)
        reference_path, reference_stream = self.reference_source_path, self.reference_stream_index
        reference_info = self._subtitle_info(self.reference_entry, "ref")
        target_info = self._subtitle_info(self.target_entry, "tgt")
        cues.set_pairing()

        def _worker() -> None:
            try:
                from core.workflows.subtitle_sync_scan import SubtitleSyncScanner

                comparison = SubtitleSyncScanner(
                    self.ffmpeg_bin, self.ffprobe_bin, cancel_event=self._cancel_event, ocr=self._ocr,
                ).compare(
                    reference_path, reference_stream, self.target_source_path, self.target_stream_index, calibration,
                    reference_calibration=self._reference_projection, reference=reference_info, target=target_info,
                    cache=self._cue_cache, excluded=excluded,
                )
                if not self._closing:
                    self._pairing_ready.emit(token, comparison, "")
            except Exception as exc:
                if not self._closing:
                    self._pairing_ready.emit(token, None, str(exc))

        self._executor.submit(_worker)

    def _on_pairing_ready(self, token: int, comparison: SubtitleComparison | None, error: str) -> None:
        if self._closing or self.cues is None or token != self._pairing_token:
            return
        if comparison is None:
            self.cues.set_pairing_failure(translate_text(error))
        else:
            self.cues.set_comparison(comparison)

    def _read_output_positions(self) -> OutputPositions | None:
        """Positions de sortie (cible, référence) si la synchro affichée était validée, données par l'appelant."""
        if self._closing or self._output_positions is None:
            return None
        return self._output_positions(self)

    def _on_subtitles_ready(self, ref_cues, tgt_cues) -> None:
        if getattr(self, "_closing", False):
            return
        if ref_cues:
            self._ref_cues = ref_cues
        if tgt_cues:
            self._tgt_cues = tgt_cues
        self.listen.set_cues(self._planned_cues("ref"), self._planned_cues("tgt"))
        self._show_subtitle_cues()

    def _show_subtitle_cues(self) -> None:
        """Répliques affichées sur l'axe du studio : référence projetée par sa position en position absolue."""
        if self.cues is not None:
            self.cues.set_cues(self._planned_cues("ref"), self._planned_cues("tgt"), self._editable_track())
            if not self._paired:
                self._run_pairing()
        elif self.waveform is not None:
            self.waveform.set_subtitle_cues(self._projected_reference(self._planned_cues("ref")),
                                            self._planned_cues("tgt"))

    def _set_loading(self, text: str) -> None:
        """Message affiché au centre de la frise (vide : aucun)."""
        if self.cues is not None:
            self.cues.view.set_message(text)
        elif self.waveform is not None:
            self.waveform.set_loading(text)

    def _projected_reference(self, cues: list) -> list:
        projection = self._reference_projection
        if projection is None:
            return cues
        shown: list = []
        for cue in cues:
            text = str(getattr(cue, "text", "") or "")
            shown.extend((a, b, text) for a, b in projection.intervals(float(cue.start_ms), float(cue.end_ms)))
        return shown

    def _projected_ranges(self, ranges_ms) -> tuple[tuple[float, float], ...]:
        """Zones à relire d'une mesure (axe de la référence brute) sur l'axe du studio ; zone entièrement retirée
        de la sortie : écartée."""
        projection = self._reference_projection
        if projection is None:
            return tuple(ranges_ms)
        converted: list[tuple[float, float]] = []
        for start, stop in ranges_ms:
            # Un morceau par plage jouée : un silence ajouté par la référence n'est jamais à relire.
            converted.extend(projection.intervals(float(start), float(stop)))
        return tuple(converted)

    def _subtitle_sync_measurable(self) -> bool:
        """Sous-titres de la synchro automatique éligibles (texte, PGS, VobSub)."""
        from core.workflows.sync_ownership import subtitle_sync_eligible

        return all(subtitle_sync_eligible(entry) for entry in (self.target_entry, self.reference_entry)
                   if entry is not None and entry.is_subtitle)

    def _set_auto_sync_buttons_enabled(self, enabled: bool) -> None:
        for name in ("btn_auto_sub_sync", "btn_quick_audio_sync", "btn_deep_audio_sync"):
            button = getattr(self, name, None)
            if button is not None:
                button.setEnabled(enabled and (name != "btn_auto_sub_sync" or self._subtitle_sync_measurable()))

    def _measured_cadence(self):
        """Conversion du brouillon entre les deux pistes telles qu'elles sont lues par une mesure. Studio en position
        absolue : sans celle de la référence, que la position de sortie ajoute de nouveau au résultat."""
        draft = self.current_calibration
        if self._reference_projection is None or draft.active_cadence is None:
            return draft.cadence_mismatch
        return relative_cadence(draft, self._reference_projection)

    def _run_auto_audio_sync(self, deep: bool) -> None:
        """Synchro rapide (bascule seule vers l'analyse continue) ou approfondie, reprise dans le studio."""
        if self._closing or self._is_sub_sync_running:
            return
        if self.reference_source_path is None or self.reference_stream_index is None:
            return
        self._is_sub_sync_running = True
        self._set_auto_sync_buttons_enabled(False)
        # Conversion au lancement : un résultat obtenu avec d'autres réglages est écarté.
        self._auto_sync_launch = self._cadence_settings()
        text = (
            translate_text("Synchronisation approfondie en cours…")
            if deep
            else translate_text("Synchronisation rapide en cours…")
        )
        self._set_loading(text)
        self.listen_status.setText(text)
        reference = AudioSyncTrack(self.reference_source_path, self.reference_stream_index)
        target = AudioSyncTrack(self.target_source_path, self.analysis_stream_index)
        # Correction de cadence existante et méthode audio choisie dans le studio.
        cadence_mismatch = self._measured_cadence()
        cadence_method = self._requested_cadence_method()
        # Conversion proposée refusée (case décochée) : aucune déduite de la dérive non plus.
        acoustic_cadence = not self.cadence_declined

        def _worker() -> None:
            try:
                scanner = AudioSyncScanner(
                    self.ffmpeg_bin, self.ffprobe_bin, cancel_event=self._cancel_event, quick_check=not deep,
                )
                cal = scanner.scan(
                    reference, target, detect_cuts=True,
                    cadence_mismatch=cadence_mismatch, cadence_audio_method=cadence_method,
                    acoustic_cadence=acoustic_cadence,
                )
                if not self._closing:
                    self._auto_sub_sync_ready.emit(cal)
            except AudioSyncReviewRequired as exc:
                if not self._closing:
                    self._auto_sync_review.emit(exc.calibration, exc.output_ranges_ms(), str(exc.kind or "gaps"))
            except Exception as exc:
                if not self._closing:
                    self._auto_sub_sync_failed.emit(str(exc))

        self._executor.submit(_worker)

    def _run_auto_subtitle_sync(self) -> None:
        if (self._closing or self._is_sub_sync_running or self.reference_entry is None
                or not self._subtitle_sync_measurable()):
            return
        self._is_sub_sync_running = True
        self._set_auto_sync_buttons_enabled(False)
        if self.cues is None:  # répliques : la frise reste lisible pendant la mesure
            self._set_loading(translate_text("Synchronisation automatique des sous-titres en cours…"))
        self.listen_status.setText(translate_text("Synchronisation automatique des sous-titres en cours…"))
        # Conversion de cadence capturée au lancement : répliques comparées sur ses temps ; un rapport
        # changé pendant l'analyse écarte le résultat.
        cadence = active_cadence(self._measured_cadence())
        # Marqueur propre à cet alignement (le gestionnaire du résultat sert aussi la synchro audio) : répliques
        # mesurées, un résultat obtenu sur d'autres est écarté.
        self._sub_sync_launch = self._cue_plan("tgt")
        self._auto_sync_launch = self._cadence_settings()
        # Rapports évalués par l'appariement : conversion cochée = imposée, proposée décochée = refusée, sinon
        # conversions usuelles (rapport retenu s'il l'emporte nettement).
        from core.subtitles.match import CadenceOptions

        # Référence sous-titre, conversion cochée = celle des vidéos : prioritaire mais pas imposée (comme les jobs
        # avec la conversion automatique : les rapports concurrents sont évalués, un conflit net est signalé) ;
        # référence audio (mesure acoustique, rapport imposé seul) ou autre conversion cochée : imposée ; conversion
        # d'après les vidéos non appliquée (réglage désactivé) : simple candidate.
        video = self._video_cadence
        if cadence is not None and video is not None and self.reference_entry.is_subtitle \
                and abs(cadence.time_stretch_ratio - video.time_stretch_ratio) < 1e-9:
            options = CadenceOptions(video=video, video_auto=True)
        else:
            options = (CadenceOptions(explicit=cadence) if cadence is not None
                       else CadenceOptions(refused=True) if self.cadence_declined
                       else CadenceOptions(video=video))
        method_default = self._cadence_method_default
        excluded = frozenset(self.cues.ignored) if self.cues is not None else frozenset()
        reference_info = self._subtitle_info(self.reference_entry, "ref")
        target_info = self._subtitle_info(self.target_entry, "tgt")

        def _worker() -> None:
            try:
                from core.workflows.subtitle_sync_scan import SubtitleSyncScanner, with_cadence_method
                for source in (self.reference_source_path or self.target_source_path, self.target_source_path):
                    analysis_title(source)
                    require_bluray_opens(self.ffprobe_bin, source, cancel_event=self._cancel_event)
                scanner = SubtitleSyncScanner(self.ffmpeg_bin, self.ffprobe_bin, cancel_event=self._cancel_event,
                                              ocr=self._ocr)
                is_ref_sub = self.reference_entry is not None and self.reference_entry.is_subtitle
                ref_src = self.reference_source_path or self.target_source_path
                ref_idx = self.reference_stream_index if self.reference_stream_index is not None else 0
                measurement = scanner.measure(
                    ref_src, ref_idx, self.target_source_path, self.target_stream_index,
                    reference=reference_info if is_ref_sub else None, target=target_info,
                    is_ref_sub=is_ref_sub, detect_cuts=True, cadence=options,
                    cache=self._cue_cache, excluded=excluded,
                )
                # Confiance mesurée (celle du repli historique vaut 1,0 dans sa calibration).
                cal = replace(measurement.calibration, confidence=measurement.confidence)
                if cadence is None:
                    cal = with_cadence_method(cal, method_default)  # rapport retenu par l'appariement
                if not self._closing:
                    # Avant le résultat (ordre des signaux conservé) : affichés seulement s'il est appliqué.
                    self._auto_sub_sync_warnings.emit(list(measurement.warnings))
                    if measurement.review_junctions:
                        self._auto_sync_review.emit(cal, measurement.review_ranges_ms(), "junctions")
                    else:
                        self._auto_sub_sync_ready.emit(cal)
            except Exception as exc:
                if not self._closing:
                    self._auto_sub_sync_failed.emit(str(exc))

        self._executor.submit(_worker)

    def _subtitle_info(self, entry, role: str):
        """Codec, langue et nombre d'éléments d'une piste de sous-titres (``None`` hors sous-titres)."""
        from core.workflows.subtitle_sync_scan import SubtitleTrackInfo

        if entry is None or not entry.is_subtitle:
            return None
        return replace(SubtitleTrackInfo.of(entry, element_count=self._cue_counts.get(role)), plan=self._cue_plan(role))

    def _on_auto_sub_sync_warnings(self, warnings: list) -> None:
        """Avertissements de la mesure (conflit de cadence, répliques…) gardés pour le message de son résultat
        (jamais affichés s'il est écarté)."""
        self._sub_sync_warnings = [translate_text(str(item)) for item in warnings]

    def _on_auto_sub_sync_ready(self, cal: SyncCalibration,
                                review: tuple[Sequence[tuple[float, float]], str] | None = None) -> bool:
        """Résultat d'une synchro automatique appliqué ; faux s'il est écarté."""
        if getattr(self, "_closing", False):
            return False
        self._is_sub_sync_running = False
        self._set_auto_sync_buttons_enabled(True)
        launch = self.__dict__.pop("_sub_sync_launch", None)
        settings = self.__dict__.pop("_auto_sync_launch", None)
        warnings = self.__dict__.pop("_sub_sync_warnings", None) or []
        current_cadence = active_cadence(self._measured_cadence())
        if settings is not None and settings != self._cadence_settings():
            # Conversion cochée, décochée, rapport ou méthode changés pendant l'analyse : résultat écarté.
            self.listen_status.setText(translate_text(
                "Conversion de cadence changée pendant l'analyse : résultat écarté, relancer la synchro."
            ))
            return False
        if launch is not None and launch != self._cue_plan("tgt"):
            self.listen_status.setText(translate_text(
                "Répliques retouchées pendant l'analyse : résultat écarté, relancer la synchro."))
            return False
        # Nouveau résultat appliqué : les zones d'une proposition précédente ne valent plus (un résultat écarté
        # laisse la proposition chargée intacte).
        self._set_review_ranges(())
        if launch is not None and current_cadence is not None and cal.cadence_mismatch is not None \
                and abs(cal.cadence_mismatch.time_stretch_ratio - current_cadence.time_stretch_ratio) < 1e-9:
            # Même rapport que la conversion du brouillon (imposée, ou celle des vidéos retenue) : conversion et
            # réglages audio (méthode, hauteur), inconnus de la mesure, repris du brouillon (provenance comprise).
            # Position absolue : méthode seule, la hauteur et son analyse comptent aussi la position de la référence.
            current = self.current_calibration
            cal = replace(cal, cadence_mismatch=current_cadence, cadence_audio_method=current.cadence_audio_method,
                          cadence_method_auto=current.cadence_method_auto)
            if self._reference_projection is None:
                cal = replace(cal, cadence_pitch_factor=current.cadence_pitch_factor,
                              cadence_pitch_analysis=current.cadence_pitch_analysis)

        measured_ms = cal.segments[0].shift_ms
        # Décalage constant seul : une conversion de cadence reste à appliquer, quel que soit le départ.
        negligible = effective_calibration(cal) is None and abs(measured_ms) <= NEGLIGIBLE_SYNC_MS
        if negligible:
            cal = replace(cal, segments=(SyncSegment(0, 0.0),), quick_check=False)
        self.quick_validated = bool(getattr(cal, "quick_check", False))
        if self._measurement_transform is not None:
            # Mesure relative à la référence brute : convertie une seule fois (position absolue) ; confiance de la
            # mesure gardée (la composition prend le minimum avec celle de la position de la référence).
            cal = replace(self._measurement_transform(cal), confidence=cal.confidence)
        self.current_calibration = cal
        self._sync_cadence_controls()
        first_shift = cal.segments[0].shift_ms
        self._current_shift_ms = first_shift
        self.spin_shift.blockSignals(True)
        self.spin_shift.setValue(first_shift)
        self.spin_shift.blockSignals(False)
        if self.waveform is not None:
            self.waveform.set_shift(first_shift)

        self._refresh_segment_controls()

        conf_pct = f"{cal.confidence:.0%}" if cal.confidence is not None else "100%"
        offset_label = f"{first_shift:+.1f}"
        self._select_segment(0)
        if negligible:
            self.listen_status.setText(translate_text(
                "Décalage mesuré {offset} ms (≤ {limit} ms) : synchronisation non appliquée. "
                "Ajuster manuellement si souhaité.",
                offset=f"{measured_ms:+.1f}",
                limit=NEGLIGIBLE_SYNC_MS,
            ))
        else:
            self.listen_status.setText(
                translate_text(
                    "Synchronisation automatique terminée ({offset} ms, confiance {conf}).",
                    offset=offset_label,
                    conf=conf_pct,
                )
            )
        if warnings:
            self.listen_status.setText("\n".join([self.listen_status.text(), *warnings]))
        if review is not None:
            status = self.listen_status.text()  # résultat et avertissements : gardés sous le message des zones
            self._set_review_ranges(self._projected_ranges(review[0]), kind=review[1])
            if self._review_message:
                self._review_message = "\n".join([self._review_message, status])
                self.listen_status.setText(self._review_message)
        self._emit_calibration("measurement")
        self._run_pairing()
        return True

    def _on_auto_sync_review(self, cal: SyncCalibration, ranges_ms, kind: str = "gaps") -> None:
        """Synchro cohérente proposée : chargée comme un résultat, zones à relire affichées (une
        cadence découverte par l'analyse comprise)."""
        if getattr(self, "_closing", False):
            return
        if self._on_auto_sub_sync_ready(cal, review=(ranges_ms, kind)):
            self._goto_review_range(0)

    def _on_auto_sub_sync_failed(self, err: str) -> None:
        if getattr(self, "_closing", False):
            return
        self._is_sub_sync_running = False
        self._set_auto_sync_buttons_enabled(True)
        self.listen_status.setText(translate_text("Échec de l'auto-synchronisation : {error}", error=err))
        self._set_loading("")

    def _on_cue_role_status(self, messages: dict) -> None:
        """``{rôle: RoleCues}`` : répliques affichées puis diagnostic de la
        lecture dont les répliques sont affichées (lectures concurrentes : ni l'échec tardif, ni l'avertissement d'une
        autre lecture réussie) ; pistes image confiées aux images du studio."""
        messages = {role: RoleCues(*item) for role, item in messages.items()}
        bitmaps = [item.bitmap for item in messages.values() if item.bitmap is not None]
        if self._closing:
            self._release_tracks(bitmaps)
            return
        for bitmap in bitmaps:
            self._images.add_track(bitmap)
            self._pinned_tracks.append(bitmap)
        self._instants.update({role: item.instants for role, item in messages.items() if item.cues})
        read = {role: item.cues for role, item in messages.items()}
        if any(read.values()):
            self._on_subtitles_ready(read.get("ref", []), read.get("tgt", []))
        if self.cues is not None:
            self._set_loading("")
        current = {"ref": self._ref_cues, "tgt": self._tgt_cues}
        for role, item in messages.items():
            if item.cues is current.get(role) or (not item.cues and not current.get(role)):
                self._cue_role_messages[role] = item.text
        self._refresh_cue_status()

    def _refresh_cue_status(self) -> None:
        """Diagnostics de lecture des deux rôles et retouches que cette lecture ne permet pas d'appliquer."""
        templates = {"ref": "Répliques de la référence : {warning}", "tgt": "Répliques de la cible : {warning}"}
        lines = []
        for role, template in templates.items():
            lines.append(self._cue_role_messages.get(role, ""))
            if self._ref_cues if role == "ref" else self._tgt_cues:
                lines += [translate_text(template, warning=translate_text(item))
                          for item in self._planned_track(role).warnings]
        self._on_cues_unavailable("\n".join(line for line in lines if line))

    def _on_cues_unavailable(self, text: str) -> None:
        if getattr(self, "_closing", False):
            return
        self.cue_status.setText(text)
        self.cue_status.setVisible(bool(text))

    def _on_waveform_loading(self, text: str) -> None:
        if getattr(self, "_closing", False):
            return
        self._set_loading(text)

    def _on_segment_audio_ready(self, key, ref_samples, tgt_chunks, start_s: float, cut_ms: float | None) -> None:
        if getattr(self, "_closing", False):
            return
        self._audio_cache[key] = (ref_samples, tgt_chunks)
        # Ignorer un extrait obsolète si l'utilisateur a déjà navigué ailleurs.
        if key == self._window_key:
            self._apply_audio_to_waveform(
                self._current_segment_index, ref_samples, tgt_chunks, start_s, cut_ms
            )

    def _apply_audio_to_waveform(self, idx: int, ref_samples, tgt_chunks, start_s: float, cut_ms: float | None) -> None:
        if getattr(self, "_closing", False) or self.waveform is None:
            return
        seg = self.current_calibration.segments[idx]
        chunks = list(tgt_chunks or [])
        self._loaded_target_ranges = tuple(
            (origin, origin + len(samples) / 16.0) for origin, samples in chunks  # 16 échantillons par ms
        )
        self.waveform.set_audio_data(
            ref_samples=ref_samples,
            tgt_samples=None,
            sample_rate=16000,
            start_time_ms=start_s * 1000.0,
            cut_time_ms=cut_ms,
            target_chunks=chunks,
            window_duration_ms=_WINDOW_S * 1000.0,
        )
        self.waveform.set_shift(seg.shift_ms)
        if self._ref_cues or self._tgt_cues:
            self._show_subtitle_cues()

    # ── Écoute ─────────────────────────────────────────────────────────────────────────────────────────────────
    def _read_listen_plan(self) -> ListenPlan | None:
        return self._listen_plan(self) if self._listen_plan is not None and not self._closing else None

    def _listen_start_ms(self) -> float:
        """Début de la vue : répliques visibles, ou fenêtre de la forme d'onde."""
        return self.axis.visible_range()[0] if self.cues is not None else self._current_start_s * 1000.0

    def _on_listen_status(self, text: str) -> None:
        """État de l'écoute ; vide : le sien est effacé, jamais le message d'une mesure affiché depuis."""
        if text or self.listen_status.text() == self._listen_message:
            self.listen_status.setText(text)
        self._listen_message = text

    def _clear_status(self) -> None:
        """Message précédent effacé ; celui d'une écoute en cours reste."""
        if not self.listen.active:
            self._listen_message = ""
        self.listen_status.setText(self._listen_message)

    def _stop_playback(self) -> None:
        self.listen.stop()
        self._clear_status()

    def _on_playhead(self, moment_ms: float | None) -> None:
        """Tête de lecture ; la vue avance avec elle tant qu'elle y était visible (défilement de l'utilisateur gardé)."""
        self.axis.set_playhead(moment_ms)
        last, self._last_playhead = self._last_playhead, moment_ms
        if moment_ms is None or self._closing:
            return
        start, stop = self.axis.visible_range()
        if start <= moment_ms <= stop or (last is not None and not start <= last <= stop):
            return
        window_ms = self._current_start_s * 1000.0
        if self.waveform is not None and not window_ms <= moment_ms < window_ms + _WINDOW_S * 1000.0:
            self._show_window_from(moment_ms)
            return
        self.axis.set_pan_offset_ms(moment_ms - self.axis.start_time_ms - 0.05 * (stop - start))

    def _show_window_from(self, moment_ms: float) -> None:
        """Forme d'onde : fenêtre commençant une seconde avant l'instant, segment réglé inchangé."""
        calibration = self.current_calibration
        self._current_start_s = max(0.0, moment_ms / 1000.0 - 1.0)
        begin, end = self._current_start_s * 1000.0, (self._current_start_s + _WINDOW_S) * 1000.0
        self._current_cut_ms = next((cut for index in range(1, len(calibration.segments))
                                     if begin <= (cut := calibration.output_start_ms(index)) <= end), None)
        self._update_timeline(moment_ms)
        self._load_segment_audio_async(self._current_segment_index, self._current_start_s, self._current_cut_ms)

    def _on_cadence_method_changed(self) -> None:
        if self.rb_asetrate.isChecked():
            new_method = "asetrate"
        elif self.rb_atempo.isChecked():
            new_method = "atempo"
        else:
            # « Auto » : méthode retenue par l'analyse de hauteur (le filtre d'une méthode
            # « auto » non tranchée serait atempo) ; sans analyse, elle est lancée.
            new_method = _pitch_method(self.current_calibration) or "auto"

        self._clear_status()
        self.current_calibration = replace(
            self.current_calibration,
            cadence_audio_method=new_method,
            cadence_method_auto=self.rb_auto.isChecked(),
        )
        self._emit_calibration()
        self._resolve_cadence_method()

    def _emit_calibration(self, action: str = "manual", *, merge_key: object = None, restored: bool = False) -> None:
        """Calibration changée : ``calibration_changed`` (Conteneur) et ``studio_result`` (action et portée).
        ``merge_key`` : réglages successifs du même champ, un seul pas d'annulation ; ``restored`` : pas annulé ou
        rétabli, que l'appelant a déjà repris s'il enregistre lui-même (``host_state``)."""
        from core.workflows.sync_ownership import StudioResult

        self.result_action = action
        # État de l'appelant relu : il a pu changer depuis le dernier réglage (méthode de cadence tranchée).
        before = replace(self._draft, host=self._read_host_state()) if self._draft is not None else None
        self.calibration_changed.emit(self.current_calibration)
        if not (restored and self._host_state is not None):
            scope = "subtitle" if self.target_entry.is_subtitle else "audio"
            self.studio_result.emit(StudioResult(self.current_calibration, action, scope))
        self._draft = self._current_draft()
        if not restored:
            self._record_edit(before, merge_key)

    def result_calibration(self) -> tuple[SyncCalibration, int]:
        return self.current_calibration, round(self.current_calibration.segments[0].shift_ms)

    def keyPressEvent(self, event) -> None:
        if self._embedded and event.key() == Qt.Key.Key_Escape:
            self._stop_playback()
            event.accept()
            return
        super().keyPressEvent(event)

    def _begin_shutdown(self) -> Shutdown:
        if self._shutdown is None:
            self._closing = True
            self.setEnabled(False)
            self._cancel_event.set()
            self.listen.close_session()
            if self.cues is not None:
                self.cues.stop()
            self._release_tracks(self._pinned_tracks)
            self._pinned_tracks = []
            # Moteur OCR libéré hors du fil de l'interface, une fois les lectures et appariements arrêtés.
            self._shutdown = Shutdown(executors=(self._executor, self.listen.executor), after=(self._ocr.close,))
        return self._shutdown

    def _finish_done_when_ready(self) -> None:
        if self._shutdown is None or not self._shutdown.done.is_set():
            return
        self._done_timer.stop()
        self._temp_dir.cleanup()
        if self._pending_result is not None:
            super().done(self._pending_result)

    def done(self, r: int) -> None:
        self._pending_result = r
        self._begin_shutdown()
        self._finish_done_when_ready()
        if self._shutdown is not None and not self._shutdown.done.is_set():
            self._done_timer.start()

    def closeEvent(self, event) -> None:
        shutdown = self._begin_shutdown()
        if defer_close(self, event, ready=shutdown.done.is_set()):
            return
        self._temp_dir.cleanup()
        super().closeEvent(event)
