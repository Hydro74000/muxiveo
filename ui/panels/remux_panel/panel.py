"""Panneau principal RemuxPanel."""

from __future__ import annotations

import copy
import threading
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import QEvent, QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QDropEvent, QFont
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLayout,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.config import AppConfig
from core.bluray import discover_titles, find_disc_root
from core.file_types import is_accepted
from core.i18n import apply_translations, translate_text
from core.inspector import AttachmentInfo, ChapterEntry, FileInfo
from core.jobs.errors import JobError
from core.jobs.extract import (LAYER_LABELS, ExtractionPlan, ExtractTools, default_output_dir, needs_single_pass,
                               plan_attachment, plan_track, read_attachment, start_extraction)
from core.media_info_fetcher import MediaDetails
from core.profiles.decision import DecisionProfileManager, apply_decision_profile as apply_decision_profile_v1
from core.runner import TaskSignals
from core.output_commit import ExistingPolicy
from core.workflows.remux import RemuxWorkflow
from core.workflows.audio_sync import AudioSyncReviewRequired, AudioSyncTrack, format_sync_ranges
from core.workflows.common.ffmpeg_runtime import ffmpeg_progress_args
from core.workflows.common.sync_rewrite import (
    SYNC_REWRITE_MODE_OFFSET,
    normalized_sync_rewrite_mode,
    ui_sync_rewrite_can_toggle,
)
from core.workflows.remux_models import (
    RemuxConfig,
    SourceInput,
    TrackEntry,
    clone_track_entry,
    tracks_from_file_info,
)
from ui.confirm import confirm_output
from ui.shutdown import Shutdown, defer_close
from ui.panels.remux_panel.functions import chapters as chapter_functions
from ui.panels.remux_panel.functions import config_builder, inspection, output_name, signals, tmdb
from ui.panels.remux_panel.models import SourceFile, SyncLink
from core.workflows.sync_calibration import (
    NEGLIGIBLE_SYNC_MS,
    SyncCalibration,
    cadence_method_pitch,
    compose_calibrations,
    effective_calibration,
    projected_calibration,
    invert_calibration,
)
from core.workflows.cadence import manual_cadence_choices
from core.workflows.sync_links import (
    depends_on,
    follows_track,
    is_negligible,
    measure_track,
    propagate,
    same_applied_sync,
)
from ui.panels.remux_panel.theme import (
    _C,
    _card,
    _input_style,
    _reset_icon,
    _secondary_button,
    _section_label,
    _separator,
    _x_icon,
)
from ui.design_system import font_px as _font_px, scale as _scale
from ui.panels.remux_panel.widgets.attachments import _AttachmentPanel
from ui.panels.remux_panel.widgets.chapters import _ChapterPanel
from ui.panels.remux_panel.widgets.file_list import _FileListWidget
from ui.panels.remux_panel.widgets.output_bar import OutputBar, ScrollFade
from ui.panels.remux_panel.widgets.track_table import _TrackTable, track_sync_active
from ui.panels.remux_panel.profile_editor import DecisionProfileEditorDialog


# Calibration de chapitres « courante » (valeur par défaut des transitions).
_CURRENT = object()


_same_applied_sync = same_applied_sync


class _AudioSyncReferenceDialog(QDialog):
    def __init__(
        self,
        choices: list[tuple[str, TrackEntry]],
        *,
        title: str | None = None,
        prompt: str | None = None,
        selected: TrackEntry | None = None,
        parent: QWidget | None = None,
    ) -> None:
        """`selected` : choix présélectionné (dernière référence de la piste)."""
        super().__init__(parent)
        self.setWindowTitle(title or translate_text("Source de référence"))
        self.setModal(True)
        self._combo = QComboBox()
        for choice_label, entry in choices:
            self._combo.addItem(choice_label, entry)
            if entry is selected:
                self._combo.setCurrentIndex(self._combo.count() - 1)

        root = QVBoxLayout(self)
        root.setContentsMargins(_scale(18), _scale(16), _scale(18), _scale(16))
        root.setSpacing(_scale(12))
        self.setStyleSheet(f"""
            QDialog {{ background: {_C.BG_DEEP}; color: {_C.TEXT_PRI}; }}
            QLabel {{ color: {_C.TEXT_SEC}; background: transparent; }}
            QComboBox {{
                background: {_C.BG_CARD};
                color: {_C.TEXT_PRI};
                border: 1px solid {_C.BORDER};
                border-radius: 5px;
                padding: {_scale(6)}px {_scale(8)}px;
                min-width: {_scale(420)}px;
            }}
        """)

        prompt_label = QLabel(prompt or translate_text("Choisir la source audio qui servira de référence."))
        root.addWidget(prompt_label)
        root.addWidget(self._combo)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        root.addWidget(buttons)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

    def selected_entry(self) -> TrackEntry | None:
        data = self._combo.currentData()
        return data if isinstance(data, TrackEntry) else None


class RemuxPanel(QWidget):
    _workflow_loaded = Signal(object, object, object)
    _workflow_load_error = Signal(str)
    # Posés par functions/workflow.setup (chargement de session, autosave).
    _workflow_loading: bool
    _autosave_dirty: bool
    """
    Panneau de remuxage MKV/MP4 — support multi-sources.

    Signaux :
        log_message(level: str, message: str)
        tool_output(label: str, line: str)
        extract_started(TaskSignals, dict) — extraction de piste lancée depuis le menu contextuel
        audio_sync_started(dict) — synchronisation audio lancée depuis le tableau des pistes
        audio_sync_finished(bool, dict) — synchronisation audio terminée
        video_tracks_changed(list)  — pistes vidéo activées (FileInfo, TrackEntry, couleur)
        audio_tracks_changed(list)  — pistes audio activées (AudioTrack, couleur, Path source)
        ready_changed(bool)         — True quand au moins un fichier est inspecté
    """

    log_message = Signal(str, str)
    tool_output = Signal(str, str)
    extract_started = Signal(object, object)
    audio_sync_started = Signal(object)
    audio_sync_finished = Signal(bool, object)
    subtitle_sync_started = Signal(object)
    subtitle_sync_finished = Signal(bool, object)

    _inspection_done = Signal(str, object)
    _inspection_error = Signal(str, str)
    _el_types_detected = Signal(str, object)
    _paths_scanned = Signal(object)
    _audio_sync_done = Signal(str, str, int, float, object)
    _audio_sync_error = Signal(str, str)
    # (piste, référence, calibration proposée, zones sur l'axe de sortie, AudioSyncReviewRequired)
    _audio_sync_review = Signal(str, str, object, object, object)
    _cadence_method_resolved = Signal(str, str, object, object, object)
    _subtitle_sync_done = Signal(str, str, int, float, object)
    _subtitle_sync_error = Signal(str, str)
    # (piste, référence, calibration proposée, zones sur l'axe de sortie, SubtitleSyncReviewRequired)
    _subtitle_sync_review = Signal(str, str, object, object, object)
    _preview_compiled = Signal(int, str)

    video_tracks_changed = Signal(object)
    audio_tracks_changed = Signal(object)
    ready_changed = Signal(bool)
    operation_changed = Signal()
    mux_backend_changed = Signal(str)
    sources_reset = Signal()
    hdr_studio_requested = Signal(object, int)  # chemin source, index ffprobe de la piste vidéo

    def __init__(
        self,
        config: AppConfig,
        parent: QWidget | None = None,
        *,
        writing_application: str = "",
    ) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self._config = config
        self._writing_application = writing_application
        self._workflow: RemuxWorkflow = self._make_workflow()
        # Les inspections de sources et les calculs de synchro audio peuvent
        # chacun être coûteux. Des pools séparés maintiennent l'admission des
        # nouveaux fichiers même lorsqu'une synchro est en cours.
        self._inspection_executor = ThreadPoolExecutor(max_workers=2)
        self._inspection_futures: dict[str, Future] = {}
        # Type de couche Dolby Vision (FEL / MEL) lu après l'inspection : pool dédié, jamais en attente
        # derrière ni devant une inspection.
        self._dovi_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="remux-dovi-el")
        self._path_executor = ThreadPoolExecutor(max_workers=1)
        self._executor = ThreadPoolExecutor(max_workers=2)
        self._scan_cancel = threading.Event()
        # Sondes d'inspection (ffprobe/mediainfo) interrompues à la fermeture.
        self._probe_cancel = threading.Event()
        # Le préflight du backend natif peut lire les sources ; il ne doit pas
        # partager le pool d'inspection ni bloquer la boucle Qt.
        self._preview_executor = ThreadPoolExecutor(max_workers=1)

        self._source_files: list[SourceFile] = []
        self._source_names: dict[str, str] = {}
        self._source_colors: dict[str, str] = {}
        self._source_sync_offsets_ms: dict[str, int] = {}
        # Source synchronisée face à la piste d'une autre source : elle suit sa référence.
        self._sync_links: dict[str, SyncLink] = {}
        self._auto_sync_entry_ids: set[str] = set()
        # Pistes à synchro propre importée (audio, sous-titre en miroir) : elles ne suivent plus leur source.
        self._own_sync_entry_ids: set[str] = set()
        # Sous-titres image passés en décalage conteneur forcé par la politique d'une mesure sous-titre.
        self._policy_offset_ids: set[str] = set()
        # Sources dont la synchro conservée vient d'une mesure sous-titre dont le lien a disparu (référence retirée,
        # boucle, saisie) : la politique de la mesure s'applique toujours à leurs sous-titres image.
        self._subtitle_sync_sources: set[str] = set()
        # Miroir physique de chaque source (décalage du premier audio de sortie qui la suit) : suivi des cases.
        self._mirror_snapshot: dict[str, int | None] = {}
        self._following_mirror = False
        # Piste recalée dans le Synchro Studio face à une autre piste de son fichier (synchro propre) :
        # piste → lien ; elle suit la position de sa référence (`_follow_track_links`).
        self._track_sync_links: dict[str, SyncLink] = {}
        # Dernière référence choisie pour une piste (Synchro Studio, synchro des sous-titres) :
        # présélectionnée à la fenêtre de choix suivante.
        self._last_reference_ids: dict[str, str] = {}
        # Dernière référence d'une synchro de source (autre fichier) : reprise de ses analyses.
        self._source_reference_ids: dict[str, str] = {}
        # Synchro relative de chaque analyse de hauteur en cours (jeton → calibration), et analyses
        # sauvegardées à reprendre (restauration de session) : (piste, référence, calibration).
        self._cadence_relatives: dict[object, SyncCalibration] = {}
        # Analyse d'une source détachée de sa référence retirée : position de la référence au retrait.
        self._cadence_frozen_references: dict[object, SyncCalibration] = {}
        # Références retirées (variantes) : pistes équivalentes, pour les mesures encore en cours.
        self._removed_reference_equivalents: dict[str, list[str]] = {}
        # Références retirées que des liens suivent encore (position de leur source) : mesures en cours.
        self._removed_reference_tracks: dict[str, TrackEntry] = {}
        self._restored_cadence_analyses: list[
            tuple[str, str, SyncCalibration, str, SyncCalibration | None]] = []
        # Dernière synchro audio automatique : piste → (référence, validée par la vérification rapide).
        self._audio_sync_results: dict[str, tuple[str, bool]] = {}
        self._chapter_sync_cancelled_source_ids: set[str] = set()
        # Sources dont la conversion de cadence proposée a été décochée dans le Synchro Studio :
        # elle y reste proposée, sans être recochée d'office.
        self._cadence_declined_source_ids: set[str] = set()
        # Sonde et répliques de sous-titres lues une fois par fichier pour les studios de ce panneau.
        from core.workflows.preparation_cache import PreparationCache
        self._cue_cache = PreparationCache(max_entries=256)
        # Analyses en cours de la méthode « auto » de conversion de cadence :
        # jeton → (piste, référence, source de la piste). Le traitement attend leur résultat
        # (sinon atempo serait appliqué sans le dire) ; un jeton retiré invalide son résultat.
        self._cadence_pending: dict[object, tuple[str, str, str]] = {}
        self._color_index: int = 0
        self._file_list: _FileListWidget
        self._track_table: _TrackTable
        self._file_title_edit: QLineEdit
        self._attachment_panel: _AttachmentPanel
        self._chapter_panel: _ChapterPanel
        self._output_edit: QLineEdit
        self._mux_backend_combo: QComboBox
        self._cmd_preview: QPlainTextEdit
        self._workflow_options: dict[str, Any] = {}
        self._tmdb_details: MediaDetails | None = None
        self._profile_output: output_name.ProfileOutputName | None = None
        self._preview_generation = 0
        self._preview_dirty = False
        self._preview_copy_pending = False
        self._closing = False
        self._preview_future: Future[None] | None = None

        # Debounce du preview : les cases à cocher émettent itemChanged par
        # cellule et le drag-reorder plusieurs order_changed ; sans coalescence,
        # chaque événement relancerait une compilation de plan et des I/O.
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(180)
        self._preview_timer.timeout.connect(self._apply_rebuild_preview)
        self._preview_compiled.connect(
            self._apply_compiled_preview,
            Qt.ConnectionType.QueuedConnection,
        )

        self._workflow.log_message.connect(
            self.log_message, Qt.ConnectionType.QueuedConnection
        )
        self._inspection_done.connect(
            self._apply_inspection, Qt.ConnectionType.QueuedConnection
        )
        self._el_types_detected.connect(self._apply_el_types, Qt.ConnectionType.QueuedConnection)
        self._inspection_error.connect(
            self._on_inspection_error, Qt.ConnectionType.QueuedConnection
        )
        self._paths_scanned.connect(self._apply_scanned_paths, Qt.ConnectionType.QueuedConnection)
        self._audio_sync_done.connect(
            self._on_audio_sync_done, Qt.ConnectionType.QueuedConnection
        )
        self._audio_sync_review.connect(
            self._on_audio_sync_review, Qt.ConnectionType.QueuedConnection
        )
        self._cadence_method_resolved.connect(
            self._on_cadence_method_resolved, Qt.ConnectionType.QueuedConnection
        )
        self._audio_sync_error.connect(
            self._on_audio_sync_error, Qt.ConnectionType.QueuedConnection
        )
        self._subtitle_sync_done.connect(
            self._on_subtitle_sync_done, Qt.ConnectionType.QueuedConnection
        )
        self._subtitle_sync_review.connect(
            self._on_subtitle_sync_review, Qt.ConnectionType.QueuedConnection
        )
        self._subtitle_sync_error.connect(
            self._on_subtitle_sync_error, Qt.ConnectionType.QueuedConnection
        )

        self._build_ui()
        self._track_table.set_sync_rewrite_enabled(
            self._config.sync_rewrite_enabled,
            advanced_audio_enabled=self._config.sync_advanced_audio_rewrite_enabled,
        )
        apply_translations(self)

    def _make_workflow(self) -> RemuxWorkflow:
        from ui.confirm import ValidationOverridePrompt
        if not hasattr(self, "_validation_prompt"):
            self._validation_prompt = ValidationOverridePrompt(self)
        workflow = RemuxWorkflow(
            ffmpeg_bin=self._config.tool_ffmpeg,
            ffprobe_bin=self._config.tool_ffprobe,
            dovi_tool_bin=self._config.tool_dovi_tool,
            ffmpeg_threads=self._config.ffmpeg_threads,
            writing_application=self._writing_application,
            generate_nfo=self._config.generate_nfo,
            mediainfo_bin=self._config.tool_mediainfo,
            sync_rewrite_enabled=self._config.sync_rewrite_enabled,
            sync_advanced_audio_rewrite_enabled=self._config.sync_advanced_audio_rewrite_enabled,
            aac_bitrate_per_channel_kbps=self._config.aac_bitrate_per_channel_kbps,
            eac3_bitrate_per_channel_kbps=self._config.eac3_bitrate_per_channel_kbps,
            regenerate_statistics=getattr(self._config, "matroska_regenerate_statistics", True),
        )
        workflow.set_validation_override(self._validation_prompt.request)
        return workflow

    def set_operation_start_guard(self, guard) -> None:
        self._operation_start_guard = guard

    def _can_start_auxiliary_operation(self) -> bool:
        guard = getattr(self, "_operation_start_guard", None)
        return guard is None or bool(guard())

    def _recreate_workflow(self) -> None:
        try:
            self._workflow.log_message.disconnect(self.log_message)
        except Exception:
            pass
        self._workflow = self._make_workflow()
        self._workflow.log_message.connect(
            self.log_message, Qt.ConnectionType.QueuedConnection
        )

    def _build_ui(self) -> None:
        self.setStyleSheet(f"background: {_C.BG_DEEP};")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self._page_layout = root     # défilement puis barre « Fichier de sortie »

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet(f"""
            QScrollArea {{ background: {_C.BG_DEEP}; border: none; }}
            QScrollBar:vertical {{
                background: {_C.BG_DEEP};
                width: {_scale(6)}px;
                border: none;
            }}
            QScrollBar::handle:vertical {{
                background: {_C.BORDER_LT};
                border-radius: {_scale(3)}px;
                min-height: {_scale(24)}px;
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
        """)

        content = QWidget()
        content.setStyleSheet(f"background: {_C.BG_DEEP};")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(_scale(28), _scale(24), _scale(28), _scale(24))
        content_layout.setSpacing(_scale(20))
        content_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)

        title = QLabel("Manipulation Conteneur")
        title.setStyleSheet(f"""
            font-size: {_font_px(22)}px;
            font-weight: 700;
            color: {_C.TEXT_PRI};
            background: transparent;
            letter-spacing: -{_scale(1)}px;
        """)
        subtitle = QLabel("Remuxage, fusion et sélection de pistes (vidéo/audio/sous-titres externes) — sans réencodage")
        subtitle.setStyleSheet(f"color: {_C.TEXT_SEC}; font-size: {_font_px(12)}px; background: transparent;")
        content_layout.addWidget(title)
        content_layout.addWidget(subtitle)
        content_layout.addWidget(_separator())

        content_layout.addWidget(_section_label("FICHIERS SOURCES"))
        self._file_list = _FileListWidget()
        self._file_list.add_requested.connect(self._route_dropped_paths)
        self._file_list.remove_requested.connect(self._on_remove_file)
        content_layout.addWidget(self._file_list)

        content_layout.addWidget(_separator())

        track_header = QHBoxLayout()
        track_header.setSpacing(_scale(8))
        track_header.addWidget(_section_label("PISTES"))
        track_header.addStretch()

        from ui.panels.remux_panel.functions.workflow import setup
        workflow_btn = setup(self)
        save_profile_btn = _secondary_button("Éditer profil")
        save_profile_btn.clicked.connect(self._save_decision_profile)
        apply_profile_btn = _secondary_button("Appliquer profil")
        apply_profile_btn.clicked.connect(self._apply_decision_profile_dialog)
        reset_btn = _secondary_button("", fixed_width=28)
        reset_btn.setIcon(_reset_icon(_C.TEXT_SEC, 14))
        reset_btn.setIconSize(QSize(_scale(14), _scale(14)))
        reset_btn.setToolTip(translate_text(
            "Réinitialiser sur les sources : pistes, ordre, éditions, profils appliqués, "
            "synchronisation et chapitres reviennent à l'état des fichiers sources."
        ))
        reset_btn.clicked.connect(self._reset_to_sources)
        track_header.addWidget(workflow_btn)
        track_header.addWidget(save_profile_btn)
        track_header.addWidget(apply_profile_btn)
        track_header.addWidget(reset_btn)

        self._filter_btn = QPushButton("Sélectionnées seulement")
        self._filter_btn.setCheckable(True)
        self._filter_btn.setFixedHeight(_scale(28))
        self._filter_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._filter_btn.setStyleSheet(f"""
            QPushButton {{
                background: {_C.BG_CARD};
                color: {_C.TEXT_SEC};
                border: 1px solid {_C.BORDER};
                border-radius: {_scale(5)}px;
                font-size: {_font_px(11)}px;
                font-weight: 500;
                padding: 0 {_scale(8)}px;
                text-align: center;
            }}
            QPushButton:hover {{
                background: {_C.BG_HOVER};
                color: {_C.TEXT_PRI};
                border-color: {_C.BORDER_LT};
            }}
            QPushButton:checked {{
                background: {_C.ACCENT_DIM};
                color: {_C.ACCENT};
                border-color: {_C.ACCENT};
            }}
        """)
        self._filter_btn.toggled.connect(
            lambda checked: self._track_table.set_filter_selected(checked)
        )
        track_header.addWidget(self._filter_btn)
        content_layout.addLayout(track_header)

        hint_row = QHBoxLayout()
        hint_row.setSpacing(_scale(8))
        hint = QLabel("Glisser-déposer les lignes pour réordonner · Double-clic pour éditer Langue / Titre")
        hint.setStyleSheet(f"color: {_C.TEXT_DIM}; font-size: {_font_px(10)}px; background: transparent;")
        hint_row.addWidget(hint)
        hint_row.addStretch()
        self._global_sync_cancel_btn = _secondary_button(translate_text("Annuler toutes les synchros"))
        self._global_sync_cancel_btn.setIcon(_x_icon(_C.ERROR, 12))
        self._global_sync_cancel_btn.setIconSize(QSize(_scale(12), _scale(12)))
        self._global_sync_cancel_btn.clicked.connect(self._on_global_sync_cancel_requested)
        self._global_sync_cancel_btn.setVisible(False)
        hint_row.addWidget(self._global_sync_cancel_btn)
        content_layout.addLayout(hint_row)

        self._track_table = _TrackTable()
        self._track_table.itemChanged.connect(self._on_table_changed)
        self._track_table.order_changed.connect(self._on_track_order_changed)
        self._track_table.check_all_requested.connect(self._set_all_tracks)
        self._track_table.extract_requested.connect(self._on_extract_track)
        self._track_table.set_extract_layers_provider(self._extract_layers_for)
        self._track_table.audio_sync_requested.connect(self._on_audio_sync_requested)
        self._track_table.audio_deep_sync_requested.connect(self._on_audio_deep_sync_requested)
        self._track_table.subtitle_sync_requested.connect(self._on_subtitle_sync_requested)
        self._track_table.sync_studio_requested.connect(self._on_sync_studio_requested)
        self._track_table.hdr_inspect_requested.connect(self._on_hdr_inspect_requested)
        self._track_table.auto_sync_cancel_requested.connect(self._on_auto_sync_cancel_requested)
        self._track_table.sync_rewrite_toggle_requested.connect(self._on_sync_rewrite_toggle_requested)
        self._track_table.time_shift_edited.connect(self._on_track_time_shift_edited)
        content_layout.addWidget(self._track_table)

        content_layout.addWidget(_separator())

        title_card = _card()
        title_card_layout = QVBoxLayout(title_card)
        title_card_layout.setContentsMargins(_scale(16), _scale(10), _scale(16), _scale(10))
        title_card_layout.setSpacing(_scale(6))
        title_card_layout.addWidget(_section_label("TITRE DU FICHIER"))

        self._file_title_edit = QLineEdit()
        self._file_title_edit.setPlaceholderText("Titre du conteneur MKV (balise Title)")
        self._file_title_edit.setStyleSheet(_input_style())
        self._file_title_edit.textChanged.connect(self._rebuild_preview)
        self._file_title_edit.textChanged.connect(self._sync_tmdb_suggested_title)
        title_card_layout.addWidget(self._file_title_edit)

        content_layout.addWidget(title_card)

        self._attachment_panel = _AttachmentPanel(self._config)
        self._attachment_panel.set_embedded_attachment_loader(
            self._extract_embedded_attachment_bytes
        )
        self._attachment_panel.changed.connect(self._rebuild_preview)
        self._attachment_panel.extract_requested.connect(self._on_extract_attachment)
        self._attachment_panel.tmdb_details_selected.connect(self._on_tmdb_details_selected)
        content_layout.addWidget(self._attachment_panel)
        self._sync_tmdb_suggested_title()

        content_layout.addWidget(_separator())

        self._chapter_panel = _ChapterPanel()
        self._chapter_panel.changed.connect(self._on_chapters_changed)
        self._chapter_panel.sync_cancel_requested.connect(self._on_chapter_sync_cancel_requested)
        content_layout.addWidget(self._chapter_panel)

        content_layout.addWidget(_separator())

        # Fichier de sortie : barre fixe sous le défilement (partagée avec la page Encodage), pas une section.
        self._mux_backend_combo = QComboBox()
        for value, label in (
            ("auto", "Auto"), ("native", "Natif Matroska"), ("ffmpeg", "FFmpeg"),
        ):
            self._mux_backend_combo.addItem(translate_text(label), value)
        # Override du job, initialisé avec le réglage global [matroska].
        selected_backend = self._mux_backend_combo.findData(self._config.matroska_mux_backend)
        self._mux_backend_combo.setCurrentIndex(max(0, selected_backend))
        self._mux_backend_combo.setStyleSheet(_input_style())
        self._mux_backend_combo.currentIndexChanged.connect(self._rebuild_preview)
        self._mux_backend_combo.currentIndexChanged.connect(
            lambda _index: self.mux_backend_changed.emit(self.current_mux_backend())
        )
        self._output_edit = QLineEdit()
        self._output_edit.setPlaceholderText(translate_text("Définir le fichier de sortie…"))
        self._output_edit.setStyleSheet(_input_style())
        self._output_edit.textChanged.connect(self._rebuild_preview)
        browse_out = _secondary_button("Choisir…")
        browse_out.clicked.connect(self._browse_output)
        self._output_bar = OutputBar(self._output_edit, browse_out, self._mux_backend_combo)

        cmd_header = QHBoxLayout()
        cmd_header.addWidget(_section_label("APERÇU COMMANDE"))
        cmd_header.addStretch()
        copy_btn = _secondary_button("Copier")
        copy_btn.clicked.connect(self._copy_command)
        cmd_header.addWidget(copy_btn)
        content_layout.addLayout(cmd_header)

        self._cmd_preview = QPlainTextEdit()
        self._cmd_preview.setReadOnly(True)
        self._cmd_preview.setFixedHeight(_scale(120))
        mono = QFont("JetBrains Mono", _font_px(9))
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self._cmd_preview.setFont(mono)
        self._cmd_preview.setStyleSheet(f"""
            QPlainTextEdit {{
                background: {_C.BG_DEEP};
                color: {_C.TEXT_SEC};
                border: 1px solid {_C.BORDER};
                border-radius: {_scale(6)}px;
                padding: {_scale(8)}px {_scale(12)}px;
            }}
        """)
        self._cmd_preview.setPlaceholderText(
            "Ajoutez au moins un fichier source et définissez le chemin de sortie…"
        )
        content_layout.addWidget(self._cmd_preview)

        content_layout.addStretch()
        scroll.setWidget(content)
        root.addWidget(scroll, stretch=1)
        self._scroll = scroll
        ScrollFade(scroll)
        self.host_output_bar(self._output_bar)
        self._install_global_drop_targets(scroll, content)

    @property
    def output_bar(self) -> OutputBar:
        """Barre « Fichier de sortie », placée par MainWindow dans la page Conteneur ou Encodage affichée."""
        return self._output_bar

    def host_output_bar(self, bar: OutputBar) -> None:
        """Affiche ``bar`` sous le défilement de cette page."""
        self._page_layout.addWidget(bar)
        bar.show()      # reparentée : réaffichée tout de suite (le layout ne le fait qu'au tour de boucle suivant)
        bar.follow_scroll(self._scroll)

    def _on_add_files(self, paths: list[str]) -> None:
        inspection.on_add_files(self, paths)

    def add_sources(self, paths: Sequence[str | Path]) -> None:
        """Ajoute des fichiers source depuis l'extérieur du panneau."""
        normalized = [str(Path(path)) for path in paths if str(path).strip()]
        if not normalized:
            return
        self._on_add_files(normalized)

    def _install_global_drop_targets(self, scroll: QScrollArea, content: QWidget) -> None:
        for target in (self, scroll, scroll.viewport(), content):
            target.setAcceptDrops(True)
            target.installEventFilter(self)

    def _collect_folder_drop_paths(self, folder: Path) -> tuple[list[str], list[str]]:
        """
        Parcourt récursivement un dossier dropé.

        Seuls les types reconnus par file_types vont en sources.
        Seuls les .jpg sont retenus comme pièces jointes (cover).
        """
        source_paths: list[str] = []
        attachment_paths: list[str] = []

        if find_disc_root(folder) is not None:
            return source_paths, attachment_paths

        for child in sorted(folder.rglob("*")):
            if not child.is_file():
                continue
            child_str = str(child)
            if is_accepted(child_str):
                source_paths.append(child_str)
            elif child.suffix.lower() == ".jpg":
                attachment_paths.append(child_str)

        return source_paths, attachment_paths

    def _select_bluray_playlist(self, folder: Path, *, titles=None) -> str | None:
        if titles is None:
            titles = discover_titles(folder, min_duration_s=60.0)
        if not titles:
            return None
        items: list[str] = []
        by_label: dict[str, Path] = {}
        for title in titles[:50]:
            hours = int(title.duration_s // 3600)
            minutes = int((title.duration_s % 3600) // 60)
            seconds = int(title.duration_s % 60)
            label = (
                f"{title.label}  —  {hours:02d}:{minutes:02d}:{seconds:02d}"
                f"  —  {len(title.segments)} segment(s)"
            )
            items.append(label)
            by_label[label] = title.playlist_path
        if len(items) == 1:
            return str(by_label[items[0]])
        selected, ok = QInputDialog.getItem(
            self,
            translate_text("Sélectionner une playlist Blu-ray"),
            translate_text("Playlist :"),
            items,
            0,
            False,
        )
        if not ok:
            return None
        playlist = by_label.get(selected)
        return str(playlist) if playlist is not None else None

    def _route_dropped_paths(self, paths: list[str]) -> None:
        if self._closing or not paths:
            return
        self.log_message.emit("INFO", translate_text("Recherche des fichiers sources…"))
        self._path_executor.submit(self._scan_dropped_paths, list(paths))

    def _scan_dropped_paths(self, paths: list[str]) -> None:
        """Les stat, parcours récursifs et playlists peuvent attendre le réseau."""
        found: list[tuple[str, Any]] = []
        for path_str in dict.fromkeys(paths):
            if self._closing:
                return
            path = Path(path_str)
            try:
                if path.is_dir():
                    titles = discover_titles(path, min_duration_s=60.0)
                    if titles:
                        found.append(("bluray", (path, titles)))
                    elif find_disc_root(path) is None:
                        sources, attachments = self._collect_folder_drop_paths(path)
                        found.extend(("source", source) for source in sources)
                        found.extend(("attachment", attachment) for attachment in attachments)
                elif path.is_file():
                    found.append(("source" if is_accepted(str(path)) else "attachment", str(path)))
            except Exception as exc:
                found.append(("error", f"{path}: {exc}"))
        if not self._closing:
            self._paths_scanned.emit(found)

    def _apply_scanned_paths(self, found: list) -> None:
        if self._closing:
            return
        source_paths: list[str] = []
        attachment_paths: list[str] = []
        seen_sources: set[str] = set()
        seen_attachments: set[str] = set()

        for kind, value in found:
            if kind == "error":
                self.log_message.emit("ERROR", value)
                continue
            if kind == "bluray":
                folder, titles = value
                bluray_playlist = self._select_bluray_playlist(folder, titles=titles)
                if bluray_playlist:
                    if bluray_playlist not in seen_sources:
                        source_paths.append(bluray_playlist)
                        seen_sources.add(bluray_playlist)
                continue
            normalized_path = value
            if kind == "source":
                if normalized_path not in seen_sources:
                    source_paths.append(normalized_path)
                    seen_sources.add(normalized_path)
            elif normalized_path not in seen_attachments:
                attachment_paths.append(normalized_path)
                seen_attachments.add(normalized_path)

        if source_paths:
            self._on_add_files(source_paths)
        if attachment_paths:
            self._attachment_panel.add_manual_paths(attachment_paths)
            self.log_message.emit(
                "INFO",
                translate_text(
                    "{count} fichier(s) ajouté(s) comme pièce(s) jointe(s).",
                    count=len(attachment_paths),
                ),
            )

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        event_type = event.type()
        if event_type in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop):
            mime = getattr(event, "mimeData", lambda: None)()
            urls = mime.urls() if mime is not None and mime.hasUrls() else []
            local_paths = [
                str(Path(url.toLocalFile()))
                for url in urls
                if url.isLocalFile() and Path(url.toLocalFile()).exists()
            ]
            if not local_paths:
                return super().eventFilter(watched, event)

            if event_type == QEvent.Type.Drop:
                self._route_dropped_paths(local_paths)
            if isinstance(event, QDropEvent):
                event.acceptProposedAction()
            return True

        return super().eventFilter(watched, event)

    def _inspect_file(self, file_id: str, path: Path) -> None:
        inspection.inspect_file(self, file_id, path)

    def _extract_embedded_attachment_bytes(
        self,
        file_id: str,
        attachment: AttachmentInfo,
    ) -> bytes | None:
        source = self._find_source(file_id)
        if source is None:
            raise RuntimeError(
                translate_text("Source introuvable pour cet attachement embarqué.")
            )
        try:
            return read_attachment(source.path, attachment.local_index)
        except Exception as exc:
            raise RuntimeError(
                translate_text("Impossible d'extraire cet attachement embarqué depuis la source.")
            ) from exc

    def _apply_inspection(self, file_id: str, info: FileInfo) -> None:
        inspection.apply_inspection(self, file_id, info)

    def _apply_el_types(self, file_id: str, found: object) -> None:
        if isinstance(found, dict):
            inspection.apply_el_types(self, file_id, found)

    def _on_inspection_error(self, file_id: str, message: str) -> None:
        inspection.on_inspection_error(self, file_id, message)

    def _on_remove_file(self, file_id: str) -> None:
        inspection.on_remove_file(self, file_id)

    def _find_source(self, file_id: str) -> SourceFile | None:
        return inspection.find_source(self, file_id)

    def _has_ready_files(self) -> bool:
        return inspection.has_ready_files(self)

    def _default_tmdb_suggested_title(self) -> str:
        return tmdb.default_tmdb_suggested_title(self)

    def _default_tmdb_season_episode(self) -> tuple[int, int]:
        return tmdb.default_tmdb_season_episode(self)

    def _sync_tmdb_suggested_title(self, _text: str = "") -> None:
        tmdb.sync_tmdb_suggested_title(self, _text)

    def _on_tmdb_details_selected(self, details: object) -> None:
        tmdb.on_tmdb_details_selected(self, details)

    def _rebuild_preview(self) -> None:
        if self._closing:
            return
        self._follow_mirror_changes()
        # Nom du profil recalculé à chaque changement (pistes, fiche TMDB), avant toute lecture
        # de la configuration (barre d'exécution, lancement immédiat) ; jamais pendant une lecture.
        if output_name.refresh_profile_output(self):
            return      # champ de sortie réécrit : son textChanged a déjà relancé cette méthode
        if hasattr(self, "_output_bar"):
            self._output_bar.set_required(bool(self._source_files))
        self.operation_changed.emit()
        if hasattr(self, "_autosave_timer"):
            from ui.panels.remux_panel.functions.workflow import mark_dirty
            mark_dirty(self)
        # Coalesce les rafales d'événements (cases, reorder) en une seule
        # recompilation via le timer single-shot. Invalider immédiatement le
        # résultat en vol évite d'afficher une commande devenue obsolète.
        self._preview_generation += 1
        self._preview_dirty = True
        if self._preview_future is not None:
            self._preview_future.cancel()
        self._preview_timer.start()

    def _apply_rebuild_preview(self) -> None:
        if self._closing:
            return
        generation = self._preview_generation
        config = self._current_config()
        if config is None:
            self._apply_compiled_preview(generation, "")
            return

        # ``preview_command`` ne modifie pas le workflow : il ne fait que
        # compiler le plan et lire éventuellement les conteneurs sources.
        # Le déplacer du thread Qt garantit que les interactions du tableau
        # restent réactives, y compris avec un stockage réseau lent.
        # Les TrackEntry du tableau sont mutables ; le worker reçoit donc un
        # instantané indépendant de l'UI, pas les mêmes objets partagés.
        snapshot = copy.deepcopy(config)
        if self._preview_future is not None:
            self._preview_future.cancel()
        self._preview_future = self._preview_executor.submit(
            self._compile_preview,
            generation,
            snapshot,
        )

    def _compile_preview(self, generation: int, config: RemuxConfig) -> None:
        try:
            text = self._workflow.preview_command(config)
        except Exception:
            text = "(erreur de construction de la commande)"
        if not self._closing:
            self._preview_compiled.emit(generation, text)

    def _apply_compiled_preview(self, generation: int, text: str) -> None:
        if self._closing or generation != self._preview_generation:
            return
        self._preview_dirty = False
        self._cmd_preview.setPlainText(text)
        if self._preview_copy_pending:
            self._preview_copy_pending = False
            self._copy_command()

    def _on_table_changed(self, _item: QTableWidgetItem | None = None) -> None:
        self._prune_auto_sync_entry_ids()
        self._refresh_audio_sync_buttons()
        self._track_table.refresh_filter()
        self._rebuild_preview()
        if _item is None:
            # Compatibilité des appels programmatiques qui ne fournissent pas
            # la cellule modifiée : les deux projections restent sûres.
            self._emit_signals()
            return
        check_item = self._track_table.item(_item.row(), _TrackTable.COL_CHECK)
        entry = (
            check_item.data(Qt.ItemDataRole.UserRole)
            if check_item is not None
            else None
        )
        # EncodePanel maintient des listes vidéo et audio indépendantes. Ne
        # reconstruire que celle affectée évite une seconde vague de widgets à
        # chaque clic ; l'ordre global reste synchronisé dans le handler DnD.
        if isinstance(entry, TrackEntry) and entry.track_type == "video":
            self._emit_video_tracks()
        elif isinstance(entry, TrackEntry) and entry.track_type == "audio":
            self._emit_audio_tracks()

    def _on_track_order_changed(self) -> None:
        self._prune_auto_sync_entry_ids()
        self._refresh_audio_sync_buttons()
        self._rebuild_preview()
        changed_types = self._track_table.consume_order_changed_track_types()
        if changed_types is None:
            # Émission programmée (ou extension externe) : conserver le
            # comportement historique, sans information sur les projections
            # effectivement modifiées.
            self._emit_signals()
            return
        # L'EncodePanel ne connaît que les ordres internes vidéo et audio.
        # Déplacer une piste audio devant une vidéo change bien le remux, mais
        # ne justifie pas de reconstruire deux tableaux d'encodage identiques.
        if "video" in changed_types:
            self._emit_video_tracks()
        if "audio" in changed_types:
            self._emit_audio_tracks()

    def _emit_signals(self) -> None:
        signals.emit_signals(self)

    def _emit_video_tracks(self) -> None:
        signals.emit_video_tracks(self)

    def _emit_audio_tracks(self) -> None:
        signals.emit_audio_tracks(self)

    def _current_config(self) -> RemuxConfig | None:
        return config_builder.current_config(self)

    def collect_config(self) -> RemuxConfig | None:
        return self._current_config()

    def _decision_profile_manager(self) -> DecisionProfileManager:
        return DecisionProfileManager(self._config.profiles_dir / "decision")

    def _current_exact_job(self) -> dict | None:
        if self._current_config() is None:
            QMessageBox.warning(
                self,
                translate_text("Exporter JSON CLI"),
                translate_text("Aucune configuration complète à exporter."),
            )
            return None
        from ui.panels.remux_panel.functions.workflow import _session_job
        # Sélecteurs descriptifs (job réutilisable comme template CLI) ; session jointe : liens de
        # synchro entre sources, ordre et décalages restaurés par « Charger un workflow… ».
        return _session_job(self, identity_selectors=False)

    def _current_profile_config(self) -> RemuxConfig | None:
        if not self._has_ready_files():
            QMessageBox.warning(
                self,
                translate_text("Profils"),
                translate_text("Aucune source prête pour créer un profil."),
            )
            return None
        all_tracks = self._track_table.current_tracks()
        if not all_tracks:
            QMessageBox.warning(
                self,
                translate_text("Profils"),
                translate_text("Aucune piste disponible pour créer un profil."),
            )
            return None
        id_to_index = {sf.id: index for index, sf in enumerate(self._source_files)}
        sources: list[SourceInput] = []
        for index, source_file in enumerate(self._source_files):
            if source_file.info is None:
                continue
            source_tracks = [track for track in all_tracks if track.file_id == source_file.id]
            if not source_tracks:
                source_tracks = source_file.tracks
            sources.append(
                SourceInput(
                    path=source_file.path,
                    file_index=index,
                    tracks=source_tracks,
                    attachment_count=len(source_file.info.attachments),
                    has_chapters=bool(source_file.info.chapters and source_file.info.chapters.entries),
                )
            )
        if not sources:
            return None
        track_order: list[tuple[int, int] | tuple[int, int, str]] = [
            (id_to_index[track.file_id], track.mkv_tid, track.entry_id)
            for track in all_tracks
            if track.enabled and track.file_id in id_to_index
        ]
        self._reflect_own_sync_markers(all_tracks)
        return RemuxConfig(
            sources=sources,
            output=Path("profile-preview.mkv"),
            track_order=track_order,
            keep_chapters=True,
            work_dir=self._config.work_dir,
            mux_backend=str(self._mux_backend_combo.currentData() or self._config.matroska_mux_backend),
        )

    def _export_exact_json(self) -> None:
        job = self._current_exact_job()
        if job is None:
            return
        default = self._output_edit.text().strip()
        if default:
            default_path = Path(default).with_suffix(".exact-job.json")
        elif self._source_files:
            default_path = self._source_files[0].path.with_suffix(".exact-job.json")
        else:
            default_path = self._config.config_dir / "template.exact-job.json"
        path, _ = QFileDialog.getSaveFileName(
            self,
            translate_text("Exporter JSON CLI"),
            str(default_path),
            translate_text("JSON (*.json);;Tous les fichiers (*)"),
        )
        if not path:
            return
        try:
            from core.workflows.workflow_store import save_workflow
            save_workflow(Path(path), job)
        except OSError as exc:
            QMessageBox.warning(
                self,
                translate_text("Export impossible"),
                translate_text("Impossible d'écrire le fichier JSON : {err}", err=str(exc)),
            )
            return
        self.log_message.emit("OK", translate_text("Template CLI exporté : {path}", path=path))

    def _save_decision_profile(self) -> None:
        config = self._current_profile_config()
        current_tracks = self._track_table.current_tracks()
        source_index_by_file_id = {sf.id: index for index, sf in enumerate(self._source_files)}
        dialog = DecisionProfileEditorDialog(
            manager=self._decision_profile_manager(),
            current_config=config,
            current_tracks=current_tracks,
            source_index_by_file_id=source_index_by_file_id,
            output_context=lambda tracks, variables: output_name.output_context(self, tracks, variables),
            parent=self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.log_message.emit("OK", translate_text("Profil sauvegardé : {name}", name=dialog.profile().get("name", "")))

    def _apply_decision_profile_dialog(self) -> None:
        manager = self._decision_profile_manager()
        names = manager.names()
        # Profils illisibles : conservés sur disque, signalés sans bloquer les autres.
        for error in manager.load_errors:
            self.log_message.emit(
                "WARN",
                translate_text("Profil illisible ignoré : {path} ({reason})", path=str(error.path), reason=error.reason),
            )
        if not names:
            QMessageBox.information(
                self,
                translate_text("Profils"),
                translate_text("Aucun profil enregistré."),
            )
            return
        name, ok = QInputDialog.getItem(
            self,
            translate_text("Appliquer profil"),
            translate_text("Profil :"),
            names,
            0,
            False,
        )
        if not ok or not name:
            return
        profile = manager.load(name)
        if not profile:
            QMessageBox.warning(
                self,
                translate_text("Profil introuvable"),
                translate_text("Impossible de charger le profil sélectionné."),
            )
            return
        try:
            tracks, report = self._build_decision_profile_result(profile)
        except Exception as exc:
            QMessageBox.warning(
                self,
                translate_text("Profil incompatible"),
                str(exc),
            )
            return
        rendered_name = output_name.render_profile_output_name(self, profile, tracks)
        if not self._confirm_decision_profile_application(name, tracks, report, output_file_name=rendered_name):
            return
        self._commit_decision_profile_result(tracks, report)
        output_name.track_profile_output(self, profile)
        self.log_message.emit("OK", translate_text("Profil appliqué : {name}", name=name))

    def _apply_decision_profile(self, profile: dict) -> None:
        tracks, report = self._build_decision_profile_result(profile)
        self._commit_decision_profile_result(tracks, report)
        output_name.track_profile_output(self, profile)

    def _build_decision_profile_result(self, profile: dict) -> tuple[list[TrackEntry], dict]:
        all_tracks = copy.deepcopy(self._track_table.current_tracks())
        if not all_tracks:
            return [], {"valid": True, "applied_rules": 0}
        source_index_by_file_id = {sf.id: index for index, sf in enumerate(self._source_files)}
        # Le profil part de l'état du tableau (éditions, profil précédent), pas des fichiers bruts.
        result = apply_decision_profile_v1(
            profile,
            all_tracks,
            source_index_by_file_id=source_index_by_file_id,
            from_current_state=True,
        )
        return result.tracks, result.report

    def _commit_decision_profile_result(self, tracks: list[TrackEntry], report: dict | None = None) -> None:
        shifts_before = {track.entry_id: int(track.time_shift_ms or 0) for track in self._track_table.current_tracks()}
        written = (report or {}).get("written_fields", {})
        by_file_id: dict[str, list[TrackEntry]] = {}
        for track in tracks:
            by_file_id.setdefault(track.file_id, []).append(track)
        for source in self._source_files:
            if source.id in by_file_id:
                source.tracks = by_file_id[source.id]
        previous = {track.entry_id: track for track in self._track_table.current_tracks()}
        for track in tracks:
            if track.is_new and track.entry_id not in previous:
                # Variante créée par le profil : synchro de son modèle.
                self._adopt_variant_sync(track, previous.get(track.source_entry_id or ""))
        variant_offsets = (report or {}).get("variant_time_shifts", {})
        for track in tracks:
            if track.entry_id not in variant_offsets or not self._track_type_inherits_source_sync(track):
                continue
            # Décalage propre rejoué par le profil (variante créée ou reprise) : synchro propre, sans
            # lien ni calibration commune de la source (qui imposerait un autre décalage).
            offset = int(variant_offsets[track.entry_id])
            # Variante déjà à synchro propre : sa calibration (constante comprise) ; sinon celle de sa source.
            base = (effective_calibration(track.sync_calibration, track.track_type)
                    if track.entry_id in self._own_sync_entry_ids
                    else effective_calibration(self._source_calibration(track.file_id), track.track_type))
            self._own_sync_entry_ids.add(track.entry_id)
            track.sync_own = "user"
            self._forget_track_link(track.entry_id)
            track.time_shift_ms = offset
            track.sync_calibration = (base.with_start_offset(offset) if base is not None
                                      else SyncCalibration.linear(offset)).to_dict()
            if offset or base is not None:
                self._auto_sync_entry_ids.add(track.entry_id)
        self._replace_track_table_tracks(tracks)
        for track in tracks:
            if track.entry_id in variant_offsets:
                # Variante détachée à conversion « auto » non tranchée (source en cours d'analyse).
                self._schedule_own_cadence(track)
        # Décalages écrits par une règle du profil, même à valeur inchangée : comme une saisie à la main.
        self._take_entered_offsets([
            track for track in tracks
            if "time_shift_ms" in written.get(track.entry_id, ())
            or (track.entry_id in shifts_before and int(track.time_shift_ms or 0) != shifts_before[track.entry_id])
        ])
        self._refresh_audio_sync_buttons()
        self._track_table.refresh_filter()
        self._rebuild_preview()
        self._emit_signals()

    def _confirm_decision_profile_application(
        self,
        name: str,
        tracks: list[TrackEntry],
        report: dict,
        *,
        output_file_name: str = "",
    ) -> bool:
        before_tracks = self._track_table.current_tracks()
        before_by_id = {track.entry_id: track for track in before_tracks}
        before_order = [track.entry_id for track in before_tracks]
        after_order = [track.entry_id for track in tracks]
        changed_tracks = 0
        for track in tracks:
            before = before_by_id.get(track.entry_id)
            if before is None:
                changed_tracks += 1
                continue
            if (
                before.enabled != track.enabled
                or before.language != track.language
                or before.title != track.title
                or before.flag_default != track.flag_default
                or before.flag_forced != track.flag_forced
                or before.flag_enabled != track.flag_enabled
                or before.flag_original != track.flag_original
                or before.flag_commentary != track.flag_commentary
                or before.flag_hearing_impaired != track.flag_hearing_impaired
                or before.flag_visual_impaired != track.flag_visual_impaired
                or before.time_shift_ms != track.time_shift_ms
            ):
                changed_tracks += 1

        lines = [
            translate_text("Profil : {name}", name=name),
            translate_text("Pistes modifiées : {count}", count=changed_tracks),
            translate_text("Règles appliquées : {count}", count=int(report.get("applied_rules", 0) or 0)),
        ]
        if before_order != after_order:
            lines.append(translate_text("Ordre des pistes modifié."))
        if output_file_name:
            lines.append(translate_text("Nom de sortie : {name}", name=output_file_name))
        created_count = len(report.get("created_variants", []) if isinstance(report.get("created_variants"), list) else [])
        if created_count:
            lines.append(translate_text("Pistes audio créées : {count}", count=created_count))
        missing_count = len(report.get("missing_rules", []) if isinstance(report.get("missing_rules"), list) else [])
        if missing_count:
            lines.append(translate_text("Règles sans correspondance : {count}", count=missing_count))
        ambiguous_count = len(report.get("ambiguous_matches", report.get("ambiguous_rules", [])) if isinstance(report.get("ambiguous_matches", report.get("ambiguous_rules", [])), list) else [])
        if ambiguous_count:
            lines.append(translate_text("Règles ambiguës ignorées : {count}", count=ambiguous_count))
        conflict_count = len(report.get("conflicts", []) if isinstance(report.get("conflicts"), list) else [])
        if conflict_count:
            lines.append(translate_text("Conflits non résolus : {count}", count=conflict_count))
        resolved_count = len(report.get("resolved_writes", []) if isinstance(report.get("resolved_writes"), list) else [])
        if resolved_count:
            lines.append(translate_text("Écritures résolues par mode/priorité : {count}", count=resolved_count))
        skipped_count = len(report.get("skipped_writes", []) if isinstance(report.get("skipped_writes"), list) else [])
        if skipped_count:
            lines.append(translate_text("Écritures ignorées par priorité : {count}", count=skipped_count))
        if report.get("legacy_converted"):
            lines.append(translate_text("Ancien profil converti automatiquement. Resauvegardez-le pour stabiliser le format."))
        if changed_tracks == 0 and before_order == after_order and not created_count and not missing_count and not ambiguous_count and not conflict_count and not resolved_count and not skipped_count:
            lines.append(translate_text("Aucun changement détecté."))

        message = "\n".join(lines)
        if conflict_count:
            QMessageBox.warning(
                self,
                translate_text("Aperçu du profil"),
                message + "\n\n" + translate_text("Corrigez les priorités ou les règles avant application."),
            )
            return False
        message += "\n\n" + translate_text("Appliquer ce profil ?")
        reply = QMessageBox.question(
            self,
            translate_text("Aperçu du profil"),
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Yes,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _track_inherits_source_sync(self, entry: TrackEntry) -> bool:
        """L'audio suit la source ; les sous-titres la suivent seulement en miroir.

        Une synchro propre importée (`tracks[].sync_calibration`) détache la piste de sa source.
        """
        if entry.entry_id in self._own_sync_entry_ids:
            return False
        return self._track_type_inherits_source_sync(entry)

    def _reflect_own_sync_markers(self, tracks: list[TrackEntry]) -> None:
        """Marqueur ``sync_own`` des pistes tenu à jour d'après l'état du panneau : écrit dans le job exact et la
        session. Provenance posée à l'application (``user`` : mesure, studio, saisie, 0 ms compris ; ``protected``
        importée, gardée tant qu'aucune action ne la remplace) ; piste qui suit sa source : aucun marqueur."""
        for entry in tracks:
            if entry.track_type not in ("audio", "subtitle"):
                entry.sync_own = ""
            elif entry.entry_id in self._own_sync_entry_ids:
                entry.sync_own = entry.sync_own or "user"
            elif self._track_type_inherits_source_sync(entry):
                entry.sync_own = ""
            elif not entry.sync_own and entry.sync_calibration is not None:
                entry.sync_own = "user"  # règle historique : calibration propre d'un sous-titre hors miroir

    def _track_type_inherits_source_sync(self, entry: TrackEntry) -> bool:
        return entry.is_audio or (entry.is_subtitle and self._workflow_options.get("sync_subtitles", "mirror") == "mirror")

    def _adopt_own_sync_calibrations(self, tracks: list[TrackEntry]) -> None:
        """Import : une calibration de piste différente de celle de sa source est une synchro propre,
        prioritaire à l'exécution ; elle est conservée au lieu d'être remplacée par celle de la source."""
        calibrations = self._workflow_options.get("sync_calibrations", {})
        for entry in tracks:
            if entry.sync_own and self._track_type_inherits_source_sync(entry):
                # Synchro propre marquée (job exact, session) : propre même égale à celle de sa source.
                self._own_sync_entry_ids.add(entry.entry_id)
                continue
            if entry.sync_calibration is None or not self._track_type_inherits_source_sync(entry):
                continue
            source_idx = self._source_index_for_file_id(entry.file_id)
            if entry.sync_calibration != calibrations.get(str(source_idx)):
                self._own_sync_entry_ids.add(entry.entry_id)

    def _sync_entry_calibrations(self, tracks: list[TrackEntry] | None = None) -> None:
        if tracks is None:
            tracks = self._track_table.current_tracks()
        calibrations = self._workflow_options.get("sync_calibrations", {})
        for entry in tracks:
            if not self._track_inherits_source_sync(entry):
                # Sous-titre hors miroir : sa synchro propre (coupures, cadence) reste la sienne.
                continue
            source_idx = self._source_index_for_file_id(entry.file_id)
            if source_idx is not None and str(source_idx) in calibrations:
                entry.sync_calibration = calibrations[str(source_idx)]
            else:
                entry.sync_calibration = None

    def _reset_to_sources(self) -> None:
        """Pistes, synchronisation et chapitres remis dans l'état des sources, sans réinspection.

        Les pistes d'origine gardent leur identité : le panneau Encodage conserve leurs réglages.
        Pièces jointes, balises, titre et sortie ne changent pas.
        """
        if not self._has_ready_files() or not self._can_start_auxiliary_operation():
            return
        answer = QMessageBox.question(
            self,
            translate_text("Réinitialiser sur les sources"),
            translate_text(
                "Revenir à l'état des sources ? Les éditions de pistes, l'ordre, les variantes audio, "
                "les profils appliqués, la synchronisation et les chapitres modifiés seront perdus.\n"
                "Pièces jointes, balises, titre et fichier de sortie sont conservés."
            ),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        output_name.stop_profile_output(self)
        previous_ids = {
            (track.file_id, track.mkv_tid): track.entry_id
            for track in self._track_table.current_tracks()
            if not track.is_new
        }
        self._source_sync_offsets_ms.clear()
        self._sync_links.clear()
        self._subtitle_sync_sources.clear()
        self._auto_sync_entry_ids.clear()
        self._own_sync_entry_ids.clear()
        self._release_policy_offsets()
        self._track_sync_links.clear()
        self._last_reference_ids.clear()
        self._source_reference_ids.clear()
        self._removed_reference_equivalents.clear()
        self._removed_reference_tracks.clear()
        self._audio_sync_results.clear()
        self._chapter_sync_cancelled_source_ids.clear()
        self._cadence_declined_source_ids.clear()
        self._drop_cadence_analyses()
        self._cadence_frozen_references.clear()
        self._workflow_options.get("sync_calibrations", {}).clear()
        self._track_table.clear_all()
        for source in self._source_files:
            if source.info is None:
                continue
            source.tracks = tracks_from_file_info(source.info, file_id=source.id)
            for track in source.tracks:
                track.entry_id = previous_ids.get((source.id, track.mkv_tid), track.entry_id)
            self._track_table.append_tracks(self._source_colors.get(source.id, _C.BORDER), source.tracks)
        self._chapter_panel.clear_all()
        self._update_chapters_from_sources()
        self._sync_entry_calibrations()
        self._refresh_audio_sync_buttons()
        self._refresh_sync_action_buttons()
        self._track_table.refresh_filter()
        self._rebuild_preview()
        self._emit_signals()
        self.log_message.emit("INFO", translate_text("Pistes, synchronisation et chapitres réinitialisés sur les sources."))

    def _replace_track_table_tracks(self, tracks: list[TrackEntry]) -> None:
        self._prune_track_sync_links({track.entry_id for track in tracks})
        self._own_sync_entry_ids.intersection_update({track.entry_id for track in tracks})
        self._sync_entry_calibrations(tracks)
        self._auto_sync_entry_ids.intersection_update({track.entry_id for track in tracks})
        self._track_table.set_auto_sync_cancelable_entries(self._auto_sync_entry_ids)
        self._track_table.blockSignals(True)
        try:
            self._track_table.setRowCount(0)
            self._track_table._prev_lang.clear()
            for entry in tracks:
                row = self._track_table.rowCount()
                self._track_table.insertRow(row)
                source_color = self._source_colors.get(entry.file_id, _C.BORDER)
                self._track_table._fill_row(row, entry, source_color)
        finally:
            self._track_table.blockSignals(False)
            self._track_table._adjust_height()

    def refresh_runtime_settings(self) -> None:
        self._workflow.set_ffmpeg_bin(self._config.tool_ffmpeg)
        self._workflow.set_ffprobe_bin(self._config.tool_ffprobe)
        self._workflow.set_ffmpeg_threads(self._config.ffmpeg_threads)
        self._workflow.set_generate_nfo(self._config.generate_nfo)
        self._workflow.set_regenerate_statistics(getattr(self._config, "matroska_regenerate_statistics", True))
        self._workflow.set_mediainfo_bin(self._config.tool_mediainfo)
        self._workflow.set_sync_rewrite_enabled(self._config.sync_rewrite_enabled)
        self._workflow.set_sync_advanced_audio_rewrite_enabled(
            self._config.sync_advanced_audio_rewrite_enabled
        )
        self._workflow.set_sync_rewrite_audio_bitrates(
            aac_bitrate_per_channel_kbps=self._config.aac_bitrate_per_channel_kbps,
            eac3_bitrate_per_channel_kbps=self._config.eac3_bitrate_per_channel_kbps,
        )
        self._track_table.set_sync_rewrite_enabled(
            self._config.sync_rewrite_enabled,
            advanced_audio_enabled=self._config.sync_advanced_audio_rewrite_enabled,
        )
        backend_index = self._mux_backend_combo.findData(
            self._config.matroska_mux_backend
        )
        if backend_index >= 0 and backend_index != self._mux_backend_combo.currentIndex():
            # Le réglage Matroska est global : sa sauvegarde doit affecter le
            # prochain job sans redémarrage ni recréation du panneau.
            self._mux_backend_combo.setCurrentIndex(backend_index)
        self._rebuild_preview()

    def update_audio_track_meta(
        self,
        stream_index: int,
        source_path,
        lang: str,
        title: str,
        entry_id,
    ) -> None:
        file_id = next(
            (sf.id for sf in self._source_files if sf.info and sf.info.path == source_path),
            None,
        )
        if file_id is None:
            return
        self._track_table.update_audio_meta(
            file_id,
            stream_index,
            lang,
            title,
            entry_id=str(entry_id or "").strip() or None,
        )
        self._rebuild_preview()

    @staticmethod
    def _audio_encode_codec_label(codec: str) -> str:
        normalized = (codec or "copy").strip().lower()
        return {
            "aac": "AAC",
            "ac3": "AC3",
            "eac3": "EAC3",
            "flac": "FLAC",
        }.get(normalized, normalized.upper() if normalized else "COPY")

    @staticmethod
    def _audio_encode_display_info(source_display_info: str, codec: str, bitrate_kbps: int) -> str:
        normalized = (codec or "copy").strip().lower()
        if normalized == "copy":
            return source_display_info
        parts: list[str] = []
        for raw_part in str(source_display_info or "").replace("·", "  ").split("  "):
            part = raw_part.strip()
            if not part or "kbps" in part.lower():
                continue
            parts.append(part)
        if bitrate_kbps > 0:
            parts.append(f"{int(bitrate_kbps)} kbps")
        return "  ".join(parts)

    def _source_track_for_variant(self, entry: TrackEntry) -> TrackEntry:
        source = self._find_source(entry.file_id)
        if source is None:
            return entry
        source_entry_id = entry.source_entry_id or entry.entry_id
        return next((track for track in source.tracks if track.entry_id == source_entry_id), entry)

    def _apply_audio_encoding_to_entry(
        self,
        entry: TrackEntry,
        codec: str,
        bitrate_kbps: int,
    ) -> None:
        source_entry = self._source_track_for_variant(entry)
        normalized = (codec or "copy").strip().lower()
        if normalized == "copy":
            entry.codec = source_entry.orig_codec or source_entry.codec
            entry.display_info = source_entry.orig_display_info or source_entry.display_info
            return
        entry.codec = self._audio_encode_codec_label(normalized)
        entry.display_info = self._audio_encode_display_info(
            source_entry.orig_display_info or source_entry.display_info,
            normalized,
            bitrate_kbps,
        )

    def add_audio_track_variant(
        self,
        template_entry: TrackEntry,
        entry_id: str = "",
        codec: str = "copy",
        bitrate_kbps: int = 0,
    ) -> None:
        if template_entry.track_type != "audio":
            return
        if self._track_table.has_entry_id(entry_id or template_entry.entry_id):
            return

        source = self._find_source(template_entry.file_id)
        if source is None or source.info is None:
            self.log_message.emit("WARN", translate_text("Source introuvable pour cette piste."))
            return

        new_entry = clone_track_entry(template_entry, entry_id=entry_id or None)
        self._apply_audio_encoding_to_entry(new_entry, codec, bitrate_kbps)
        self._adopt_variant_sync(new_entry, template_entry)
        source.tracks.append(new_entry)
        source_color = self._source_colors.get(template_entry.file_id, _C.BORDER)
        self._track_table.append_tracks(source_color, [new_entry])
        self._refresh_audio_sync_buttons()
        self._track_table.refresh_filter()
        self._rebuild_preview()
        self._emit_audio_tracks()

    def _adopt_variant_sync(self, variant: TrackEntry, template: TrackEntry | None) -> None:
        """Variante créée d'une piste : même synchro que son modèle, synchro propre et recalage dans
        le fichier compris (sinon elle suivrait sa source en direct, mais plus après une reprise)."""
        if template is None or template.entry_id not in self._own_sync_entry_ids:
            # Modèle qui suit sa source : la variante aussi (un décalage propre rejoué par un profil
            # est explicite, `variant_time_shifts`, traité après).
            if self._track_type_inherits_source_sync(variant):
                self._sync_entry_calibrations([variant])
            return
        self._own_sync_entry_ids.add(variant.entry_id)
        variant.sync_own = template.sync_own or "user"
        if template.entry_id in self._last_reference_ids:
            self._last_reference_ids[variant.entry_id] = self._last_reference_ids[template.entry_id]
        offset = int(variant.time_shift_ms or 0)
        if offset != int(template.time_shift_ms or 0):
            # Décalage propre à la variante (règle d'un profil) : synchro propre à ce décalage, sans
            # suivre la référence de son modèle (elle imposerait une autre valeur).
            own = effective_calibration(template.sync_calibration, variant.track_type)
            calibration = own.with_start_offset(offset) if own is not None else SyncCalibration.linear(offset)
            variant.sync_calibration = calibration.to_dict()
        else:
            link = self._track_sync_links.get(template.entry_id)
            if link is not None:
                self._track_sync_links[variant.entry_id] = link
            variant.sync_calibration = copy.deepcopy(template.sync_calibration)
        if offset or effective_calibration(variant.sync_calibration, variant.track_type) is not None:
            self._auto_sync_entry_ids.add(variant.entry_id)
        # Conversion « auto » non tranchée : analyse propre à la variante (celle de son modèle peut
        # être abandonnée avant son résultat).
        variant_link = self._track_sync_links.get(variant.entry_id)
        if variant_link is None:
            self._schedule_own_cadence(variant)
        else:
            reference = next((track for track in self._track_table.current_tracks()
                              if track.entry_id == variant_link.reference_entry_id), None)
            if reference is not None:
                self._schedule_cadence_method(variant, reference)

    def remove_audio_track_variant(self, entry_id) -> None:
        entry_id_str = str(entry_id or "").strip()
        if not entry_id_str:
            return
        for source in self._source_files:
            source.tracks = [track for track in source.tracks if track.entry_id != entry_id_str]
        if self._track_table.has_entry_id(entry_id_str):
            # Avant le retrait : la position de la piste retirée décide du sort des liens vers elle.
            self._prune_track_sync_links({
                track.entry_id for track in self._track_table.current_tracks() if track.entry_id != entry_id_str
            })
        if self._track_table.remove_track_by_entry_id(entry_id_str):
            self._refresh_audio_sync_buttons()
            self._track_table.refresh_filter()
            self._rebuild_preview()
            self._emit_audio_tracks()

    def update_audio_track_encoding(self, entry_id, codec: str, bitrate_kbps: int) -> None:
        entry_id_str = str(entry_id or "").strip()
        if not entry_id_str:
            return
        for source in self._source_files:
            for entry in source.tracks:
                if entry.entry_id != entry_id_str or entry.track_type != "audio":
                    continue
                previous = (entry.codec, entry.display_info)
                self._apply_audio_encoding_to_entry(entry, codec, bitrate_kbps)
                if (entry.codec, entry.display_info) == previous:
                    return
                if self._track_table.update_audio_encoding(
                    entry.entry_id,
                    entry.codec,
                    entry.display_info,
                ):
                    self._rebuild_preview()
                    # Encode vient de publier ce réglage. Lui renvoyer toutes
                    # les sources réémettrait tous ses plans (boucle imbriquée
                    # pour chaque piste modifiée). Le TrackEntry partagé est
                    # déjà à jour ; seul l'affichage remux devait changer.
                return

    def _audio_entries_by_source(self) -> dict[str, list[TrackEntry]]:
        by_source: dict[str, list[TrackEntry]] = {}
        for entry in self._track_table.current_tracks():
            if entry.track_type != "audio":
                continue
            by_source.setdefault(entry.file_id, []).append(entry)
        return by_source

    def _refresh_audio_sync_buttons(self) -> None:
        by_source = self._audio_entries_by_source()
        self._track_table.set_audio_sync_available(len(by_source) >= 2)
        self._refresh_sync_action_buttons()

    def _track_sync_counts(self) -> dict[str, int]:
        counts = {"video": 0, "audio": 0, "subtitle": 0}
        for entry in self._track_table.current_tracks():
            # Piste recalée dans son fichier : lien actif, même à 0 ms.
            if entry.track_type in counts and (track_sync_active(entry) or entry.entry_id in self._track_sync_links):
                counts[entry.track_type] += 1
        return counts

    def _source_has_chapters(self, source_index: int) -> bool:
        if source_index < 0 or source_index >= len(self._source_files):
            return False
        source = self._source_files[source_index]
        return bool(source.info and source.info.chapters and source.info.chapters.entries)

    def _chapter_sync_is_active_for_index(self, source_index: int | None) -> bool:
        return (
            source_index is not None
            and self._source_has_chapters(source_index)
            and (
                self._chapter_sync_offset_ms_for_index(source_index) != 0
                or self._chapter_sync_calibration_for_index(source_index) is not None
            )
        )

    def _any_chapter_sync_active(self) -> bool:
        return any(
            self._chapter_sync_is_active_for_index(index)
            for index in range(len(self._source_files))
        )

    def _global_sync_tooltip(self, counts: dict[str, int], chapter_active: bool) -> str:
        return (
            "<html><body style='white-space:nowrap;'>"
            "Synchro : "
            f"<span style='color:{_C.TRACK_VIDEO}; font-weight:700;'>V</span>={counts['video']} "
            f"<span style='color:{_C.TRACK_AUDIO}; font-weight:700;'>A</span>={counts['audio']} "
            f"<span style='color:{_C.TRACK_SUBTITLE}; font-weight:700;'>S</span>={counts['subtitle']} "
            f"<span style='color:{_C.TRACK_TAGS}; font-weight:700;'>C</span>={'Yes' if chapter_active else 'No'}"
            "</body></html>"
        )

    def _refresh_sync_action_buttons(self) -> None:
        if hasattr(self, "_track_table"):
            for entry_id in set(self._audio_sync_results) - self._auto_sync_entry_ids:
                self._audio_sync_results.pop(entry_id, None)
            self._track_table.set_auto_sync_cancelable_entries(
                self._auto_sync_entry_ids, set(self._track_sync_links),
            )
        selected_source_index = (
            self._chapter_panel.selected_source_index()
            if hasattr(self, "_chapter_panel")
            else None
        )
        chapter_active_for_selection = self._chapter_sync_is_active_for_index(selected_source_index)
        if hasattr(self, "_chapter_panel"):
            self._chapter_panel.set_sync_cancel_available(chapter_active_for_selection)

        counts = self._track_sync_counts() if hasattr(self, "_track_table") else {"video": 0, "audio": 0, "subtitle": 0}
        chapter_active = self._any_chapter_sync_active()
        # Liens actifs (entre sources, recalages) même à 0 ms : déplacer la référence déplacerait la cible.
        active = any(counts.values()) or chapter_active or bool(self._sync_links) or bool(self._track_sync_links)
        if hasattr(self, "_global_sync_cancel_btn"):
            self._global_sync_cancel_btn.setVisible(active)
            self._global_sync_cancel_btn.setToolTip(self._global_sync_tooltip(counts, chapter_active))

    def _on_sync_rewrite_toggle_requested(self, entry: TrackEntry) -> None:
        if not ui_sync_rewrite_can_toggle(
            entry,
            enabled=self._config.sync_rewrite_enabled,
            advanced_audio_enabled=self._config.sync_advanced_audio_rewrite_enabled,
        ):
            return
        current = normalized_sync_rewrite_mode(entry.sync_rewrite_mode)
        entry.sync_rewrite_mode = "" if current == SYNC_REWRITE_MODE_OFFSET else SYNC_REWRITE_MODE_OFFSET
        self._track_table.refresh_entry_info(entry.entry_id)
        self._rebuild_preview()
        self._emit_signals()

    def _prune_auto_sync_entry_ids(self) -> None:
        active = {
            entry.entry_id
            for entry in self._track_table.current_tracks()
            if entry.track_type in {"audio", "subtitle"} and track_sync_active(entry)
        }
        if self._auto_sync_entry_ids.issubset(active):
            return
        self._auto_sync_entry_ids.intersection_update(active)
        self._track_table.set_auto_sync_cancelable_entries(self._auto_sync_entry_ids)

    @staticmethod
    def _audio_sync_family(entry: TrackEntry) -> str | None:
        info = (entry.display_info or "").lower()
        if (
            "5.1" in info or "7.1" in info or
            "6 ch" in info or "8 ch" in info or
            "6 channel" in info or "8 channel" in info
        ):
            return "surround"
        if (
            "stereo" in info or "2.0" in info or
            "2 ch" in info or "2ch" in info or "2 channel" in info
        ):
            return "stereo"
        return None

    def _audio_sync_reference_choices(self, target: TrackEntry) -> list[tuple[str, TrackEntry]]:
        """Pistes audio des autres sources ; même disposition (stéréo / multicanal) d'abord.

        Dispositions différentes admises : l'analyse compare un mixage mono, puis les canaux
        sans dialogue (surrounds ou L−R) des deux pistes.
        """
        choices: list[tuple[str, TrackEntry]] = []
        target_family = self._audio_sync_family(target)
        if target_family is None:
            return choices
        seen_entries: set[str] = set()
        for sf in self._source_files:
            if sf.id == target.file_id:
                continue
            for ref in self._track_table.current_tracks():
                if (
                    ref.file_id != sf.id
                    or ref.track_type != "audio"
                    or ref.entry_id in seen_entries
                    or self._audio_sync_family(ref) is None
                ):
                    continue
                seen_entries.add(ref.entry_id)
                lang = f" [{ref.language}]" if ref.language else ""
                title = f" - {ref.title}" if ref.title else ""
                choices.append((
                    f"{sf.path.name} | #{ref.mkv_tid} {ref.codec} {ref.display_info}{lang}{title}",
                    ref,
                ))
        choices.sort(key=lambda choice: self._audio_sync_family(choice[1]) != target_family)
        return choices

    def _audio_sync_measure_entry(self, target: TrackEntry, reference: TrackEntry | None) -> TrackEntry:
        """Piste analysée pour synchroniser `target` : une piste de sa source dans la langue de la
        référence (hors commentaire), sinon `target`. Même chronologie : la synchro vaut pour la source."""
        return measure_track(target, reference, self._track_table.current_tracks(),
                             usable=lambda track: self._audio_sync_family(track) is not None
                             # Piste à synchro propre (recalée…) : hors de la chronologie de sa source.
                             and self._track_inherits_source_sync(track))

    def _subtitle_sync_reference_choices(self, target: TrackEntry) -> list[tuple[str, TrackEntry]]:
        """Pistes de sous-titres des autres sources : un sous-titre se compare à un sous-titre."""
        choices: list[tuple[str, TrackEntry]] = []
        seen_entries: set[str] = set()

        for sf in self._source_files:
            if sf.id == target.file_id:
                continue
            subs = [
                entry for entry in self._track_table.current_tracks()
                if entry.file_id == sf.id and entry.track_type == "subtitle"
            ]
            for ref in subs:
                if ref.entry_id in seen_entries:
                    continue
                seen_entries.add(ref.entry_id)
                lang = f" [{ref.language}]" if ref.language else ""
                title = f" - {ref.title}" if ref.title else ""
                choices.append((
                    f"{sf.path.name} | #{ref.mkv_tid} {ref.codec}{lang}{title} (Sous-titres)",
                    ref,
                ))

        return choices

    def _reference_choice_label(self, ref: TrackEntry, suffix: str = "") -> str:
        """Libellé d'une piste dans la fenêtre de choix de la référence."""
        source = self._find_source(ref.file_id)
        name = source.path.name if source is not None else ref.file_id
        lang = f" [{ref.language}]" if ref.language else ""
        title = f" - {ref.title}" if ref.title else ""
        disp = f" {ref.display_info}" if ref.display_info and ref.track_type == "audio" else ""
        return f"{name} | #{ref.mkv_tid} {ref.codec}{disp}{lang}{title}{f' ({suffix})' if suffix else ''}"

    def _same_source_reference_choices(self, target: TrackEntry) -> list[tuple[str, TrackEntry]]:
        """Références du Synchro Studio dans le fichier de la cible : ses autres pistes du même type
        (audio ↔ audio, sous-titres ↔ sous-titres). La piste seule est recalée."""
        same_file = translate_text("même fichier")
        return [
            (self._reference_choice_label(ref, same_file), ref) for ref in self._track_table.current_tracks()
            if ref.file_id == target.file_id and ref.track_type == target.track_type
            and ref.entry_id != target.entry_id
        ]

    def _remember_reference(self, entry: TrackEntry, reference: TrackEntry) -> None:
        """Référence choisie pour la piste : présélectionnée ensuite ; session à sauvegarder si elle change."""
        if self._track_inherits_source_sync(entry) and reference.file_id != entry.file_id:
            self._source_reference_ids[entry.file_id] = reference.entry_id
        if self._last_reference_ids.get(entry.entry_id) == reference.entry_id:
            return
        self._last_reference_ids[entry.entry_id] = reference.entry_id
        from ui.panels.remux_panel.functions.workflow import mark_dirty
        mark_dirty(self)

    def _preselected_reference(self, entry: TrackEntry, choices: list[tuple[str, TrackEntry]]) -> TrackEntry | None:
        """Référence présélectionnée parmi `choices` : dernier choix validé pour la piste, sinon sa
        référence liée (recalage, puis lien de sa source), sinon celle de sa dernière synchro audio."""
        track_link = self._track_sync_links.get(entry.entry_id)
        link = track_link or self._sync_links.get(entry.file_id)
        candidates = [self._last_reference_ids.get(entry.entry_id), link.reference_entry_id if link else None]
        for reference_id in candidates:
            chosen = next((choice for _label, choice in choices if reference_id and choice.entry_id == reference_id), None)
            if chosen is not None:
                return chosen
        last = self._last_audio_sync_reference(entry) if entry.track_type == "audio" else None
        return last if any(choice is last for _label, choice in choices) else None

    def _audio_sync_track(self, entry: TrackEntry) -> AudioSyncTrack | None:
        source = self._find_source(entry.file_id)
        if source is None:
            return None
        return AudioSyncTrack(source_path=source.path, stream_index=int(entry.mkv_tid))

    def _source_index_for_file_id(self, file_id: str) -> int | None:
        for index, source in enumerate(self._source_files):
            if source.id == file_id:
                return index
        return None

    def _source_sync_offset_ms_for_index(self, source_index: int | None) -> int:
        if source_index is None or source_index < 0 or source_index >= len(self._source_files):
            return 0
        return int(self._source_sync_offsets_ms.get(self._source_files[source_index].id, 0) or 0)

    def _chapter_sync_offset_ms_for_index(self, source_index: int | None) -> int:
        if source_index is None or source_index < 0 or source_index >= len(self._source_files):
            return 0
        source_id = self._source_files[source_index].id
        if source_id in self._chapter_sync_cancelled_source_ids:
            return 0
        return self._source_sync_offset_ms_for_index(source_index)

    def _chapter_sync_calibration_for_index(self, source_index: int | None) -> SyncCalibration | None:
        """Chronologie des chapitres, y compris le décalage porté par un plan physique importé."""
        if source_index is None or source_index < 0 or source_index >= len(self._source_files):
            return None
        if self._source_files[source_index].id in self._chapter_sync_cancelled_source_ids:
            return None
        calibration = projected_calibration(self._workflow_options.get("sync_calibrations", {}).get(str(source_index)),
                                            "chapter")
        if calibration is not None and (calibration.changes_timeline or calibration.segments[0].shift_ms):
            return calibration
        return None

    def _shift_chapter_entries(
        self,
        entries: list[ChapterEntry],
        offset_ms: int,
        calibration: SyncCalibration | None = None,
    ) -> list[ChapterEntry]:
        if calibration is not None:
            # Coupures, silences et cadence : chaque chapitre suit la sortie, pas le seul départ.
            return [
                ChapterEntry(timecode_s=calibration.output_time_ms(float(entry.timecode_s) * 1000.0) / 1000.0,
                             name=entry.name)
                for entry in entries
            ]
        delta_s = int(offset_ms or 0) / 1000.0
        if abs(delta_s) < 0.0005:
            return list(entries)
        return [
            ChapterEntry(
                timecode_s=max(0.0, float(entry.timecode_s) + delta_s),
                name=entry.name,
            )
            for entry in entries
        ]

    def _source_chapter_entries_with_offset(
        self,
        source_index: int,
        offset_ms: int,
        calibration: SyncCalibration | None = None,
    ) -> list[ChapterEntry]:
        if source_index < 0 or source_index >= len(self._source_files):
            return []
        source = self._source_files[source_index]
        if not source.info or not source.info.chapters or not source.info.chapters.entries:
            return []
        return self._shift_chapter_entries(
            list(source.info.chapters.entries),
            offset_ms,
            calibration,
        )

    def _chapter_entries_for_source(self, source_index: int) -> list[ChapterEntry]:
        return self._source_chapter_entries_with_offset(
            source_index,
            self._chapter_sync_offset_ms_for_index(source_index),
            self._chapter_sync_calibration_for_index(source_index),
        )

    @staticmethod
    def _chapter_entries_equal(
        left: list[ChapterEntry],
        right: list[ChapterEntry],
    ) -> bool:
        if len(left) != len(right):
            return False
        return all(
            abs(float(a.timecode_s) - float(b.timecode_s)) < 0.0005
            and str(a.name or "") == str(b.name or "")
            for a, b in zip(left, right, strict=True)
        )

    def _sync_selected_chapters_after_source_offset_change(
        self,
        source_index: int | None,
        selected_source_index: int | None,
        old_offset_ms: int,
        new_offset_ms: int,
        *,
        old_calibration: object = _CURRENT,
        new_calibration: object = _CURRENT,
    ) -> None:
        """Chapitres affichés recalculés quand le décalage ou la calibration de leur source change.

        ``old_calibration`` : calibration en vigueur avant le changement (défaut : l'actuelle).
        """
        current_calibration = self._chapter_sync_calibration_for_index(source_index)
        old_cal = current_calibration if old_calibration is _CURRENT else cast("SyncCalibration | None", old_calibration)
        new_cal = current_calibration if new_calibration is _CURRENT else cast("SyncCalibration | None", new_calibration)
        same_calibration = (old_cal.to_dict() if old_cal else None) == (new_cal.to_dict() if new_cal else None)
        if (
            source_index is None
            or selected_source_index != source_index
            or (old_offset_ms == new_offset_ms and same_calibration)
        ):
            return

        expected_old = self._source_chapter_entries_with_offset(source_index, old_offset_ms, old_cal)
        expected_new = self._source_chapter_entries_with_offset(source_index, new_offset_ms, new_cal)
        current = self._chapter_panel.get_chapters()
        if self._chapter_entries_equal(current, expected_old):
            self._chapter_panel.reset_chapters(expected_new)
            return
        self._chapter_panel.shift_timecodes((new_offset_ms - old_offset_ms) / 1000.0)

    def _apply_time_shift_to_source_tracks(self, file_id: str, offset_ms: int) -> bool:
        if not file_id:
            return False
        updated = False
        for entry in self._track_table.current_tracks():
            if entry.file_id != file_id or not self._track_inherits_source_sync(entry):
                continue
            if self._track_table.update_time_shift(entry.entry_id, int(offset_ms)):
                updated = True
        return updated

    def _sync_entry_ids_for_file(self, file_id: str) -> set[str]:
        if not file_id:
            return set()
        return {
            entry.entry_id
            for entry in self._track_table.current_tracks()
            if entry.file_id == file_id and self._track_inherits_source_sync(entry)
        }

    def _file_has_shifted_timeline_tracks(self, file_id: str) -> bool:
        if not file_id:
            return False
        return any(
            entry.file_id == file_id
            and entry.track_type in {"audio", "subtitle"}
            and int(entry.time_shift_ms or 0) != 0
            # Synchro propre (piste recalée, sous-titre hors miroir) : la source n'en dépend pas.
            and self._track_inherits_source_sync(entry)
            for entry in self._track_table.current_tracks()
        )

    def _source_label(self, file_id: str) -> str:
        return self._source_names.get(file_id, file_id)

    def _track_calibration(self, entry: TrackEntry) -> SyncCalibration:
        """Synchro appliquée à une piste : calibration de sa source, sinon son décalage."""
        return projected_calibration(entry.sync_calibration, entry.track_type) or SyncCalibration.linear(int(entry.time_shift_ms or 0))

    def _source_calibration(self, file_id: str) -> SyncCalibration:
        """Synchro appliquée à une source : calibration à coupures ou cadence, sinon son décalage."""
        source_index = self._source_index_for_file_id(file_id)
        stored = (
            projected_calibration(self._workflow_options.get("sync_calibrations", {}).get(str(source_index)))
            if source_index is not None else None
        )
        return stored or SyncCalibration.linear(int(self._source_sync_offsets_ms.get(file_id, 0) or 0))

    def _reference_calibration(self, link: SyncLink) -> SyncCalibration:
        """Position de la piste de référence dans la sortie (celle de sa source si elle n'est plus chargée)."""
        entry = next(
            (track for track in self._track_table.current_tracks() if track.entry_id == link.reference_entry_id),
            None,
        )
        return self._output_calibration(entry) if entry is not None else self._source_calibration(link.reference_file_id)

    def _settled_reference_calibration(self, link: SyncLink, moved: set[str]) -> SyncCalibration:
        """Position de la référence d'un lien pendant une propagation en cascade : pistes recalées dans leur fichier
        suivies d'abord (une source recalculée dans le même passage déplace ses pistes recalées), jamais une position
        provisoire (une dépendante recalculée deux fois déplacerait des chapitres édités). Pistes déplacées ajoutées à
        ``moved`` : les sources qui les suivent sont recalculées ensuite."""
        if self._track_sync_links:
            moved |= self._follow_track_links()
        return self._reference_calibration(link)

    def _sync_depends_on(self, file_id: str, other_file_id: str) -> bool:
        """La synchro de `file_id` découle-t-elle, même indirectement, de celle de `other_file_id` ?"""
        return depends_on(self._sync_links, file_id, other_file_id)

    def _track_depends_on(self, entry: TrackEntry, file_id: str = "", *, entry_id: str = "") -> bool:
        """La position de la piste découle-t-elle, même indirectement, de la synchro de la source
        `file_id`, ou de la position de la piste `entry_id` ?"""
        return self._dependency_hops(entry, file_id, entry_id=entry_id) is not None

    def _dependency_hops(self, entry: TrackEntry, file_id: str = "", *, entry_id: str = "") -> int | None:
        """Nombre de liens entre sources traversés pour que la position de la piste dépende de la
        source `file_id` ou de la piste `entry_id` ; `None` : aucune dépendance.

        Recalages dans son fichier suivis jusqu'à la piste qui fixe sa position : synchro propre
        indépendante → aucune dépendance ; sinon synchro de sa source, chaîne des liens suivie
        piste par piste (piste de référence retirée : position de sa source, parcours repris de là).
        """
        tracks = {track.entry_id: track for track in self._track_table.current_tracks()}
        seen: set[str] = set()
        current: TrackEntry | None = entry
        current_file = ""
        hops = 0
        while True:
            if current is not None:
                if current.entry_id in seen:
                    return None
                seen.add(current.entry_id)
                root = current
                inner: set[str] = set()
                while (link := self._track_sync_links.get(root.entry_id)) is not None and root.entry_id not in inner:
                    if entry_id and link.reference_entry_id == entry_id:
                        return hops
                    inner.add(root.entry_id)
                    reference = tracks.get(link.reference_entry_id)
                    if reference is None:
                        break
                    root = reference
                if not self._track_inherits_source_sync(root):
                    return None
                current_file = root.file_id
            elif f"file:{current_file}" in seen:
                return None
            else:
                seen.add(f"file:{current_file}")
            if file_id and current_file == file_id:
                return hops
            source_link = self._sync_links.get(current_file)
            if source_link is None:
                return None
            hops += 1
            if entry_id and source_link.reference_entry_id == entry_id:
                return hops
            current = tracks.get(source_link.reference_entry_id)
            if current is None:
                current_file = source_link.reference_file_id

    def _break_sync_loops(self, rejoined: str = "") -> None:
        """Liens de sources devenus circulaires (piste de référence revenue à la synchro de sa source,
        elle-même liée à la cible) : abandonnés, la source garde sa synchro. Les liens les plus proches
        de la piste `rejoined` (celle qui a fermé la boucle) sont examinés d'abord."""
        tracks = {track.entry_id: track for track in self._track_table.current_tracks()}

        def distance(link: SyncLink) -> float:
            """Liens entre sources séparant la référence du lien de la piste modifiée : le plus proche,
            celui qui ferme la boucle, est examiné d'abord."""
            if not rejoined:
                return 0
            if link.reference_entry_id == rejoined:
                return 0
            reference = tracks.get(link.reference_entry_id)
            hops = self._dependency_hops(reference, entry_id=rejoined) if reference is not None else None
            return float("inf") if hops is None else hops

        links = sorted(self._sync_links.items(), key=lambda item: distance(item[1]))
        for file_id, link in links:
            if file_id not in self._sync_links:
                continue
            reference = tracks.get(link.reference_entry_id)
            if reference is not None and self._track_depends_on(reference, file_id):
                self._drop_source_link(file_id)
                self._forget_source_analyses(file_id)
                self.log_message.emit("INFO", translate_text(
                    "Synchro de « {source} » : sa référence suit désormais cette source (boucle) ; "
                    "la synchro est conservée, elle ne suit plus sa référence.",
                    source=self._source_label(file_id),
                ))

    def _sync_follows_track(self, file_id: str, entry: TrackEntry) -> bool:
        """La synchro de `file_id` découle-t-elle, même indirectement, de la position de la piste `entry` ?

        Référence recalée dans son fichier à partir de `entry` (`_track_sync_links`) comprise.
        """
        if follows_track(self._sync_links, file_id, entry.entry_id):
            return True
        seen: set[str] = set()
        link = self._sync_links.get(file_id)
        while link is not None and link.reference_file_id not in seen:
            if self._track_follows_track(link.reference_entry_id, entry.entry_id):
                return True
            seen.add(link.reference_file_id)
            link = self._sync_links.get(link.reference_file_id)
        return False

    def _set_source_calibration(self, file_id: str, calibration: SyncCalibration, *,
                                negligible: bool = False) -> bool:
        """Synchro de toute la source : pistes audio / sous-titres et chapitres. `negligible` : non appliquée."""
        if not file_id:
            return False
        source_index = self._source_index_for_file_id(file_id)
        previous = self._chapter_sync_calibration_for_index(source_index)
        stored = None if negligible else effective_calibration(calibration)
        # Instants des sous-titres seuls : une correction de hauteur audio sans coupe ni cadence reste un décalage.
        subtitle_constant = stored is None or effective_calibration(stored, "subtitle") is None
        if subtitle_constant:
            self._release_policy_protections(file_id)  # sous-titres image protégés : de nouveau décalés
        # Positions des sous-titres image d'une source mesurée sur un sous-titre, lues avant tout changement.
        kept = {} if subtitle_constant else self._bitmap_positions(file_id)
        if source_index is not None:
            if stored is not None:
                self._workflow_options.setdefault("sync_calibrations", {})[str(source_index)] = stored.to_dict()
            else:
                self._workflow_options.get("sync_calibrations", {}).pop(str(source_index), None)
        offset = 0 if negligible else round(calibration.segments[0].shift_ms)
        updated = self._apply_source_sync_offset(file_id, offset, previous_calibration=previous)
        self._sync_entry_calibrations()
        self._apply_bitmap_policy(file_id, kept, constant=subtitle_constant)
        return updated

    def _measured_on_subtitle(self, file_id: str) -> bool:
        """Synchro de la source issue d'une mesure faite sur un sous-titre : lien de cette nature, ou synchro conservée
        après la disparition d'un tel lien."""
        link = self._sync_links.get(file_id)
        if link is not None:
            return link.measured_kind == "subtitle"
        return file_id in self._subtitle_sync_sources

    def _drop_source_link(self, file_id: str) -> SyncLink | None:
        """Lien de la source retiré, sa synchro conservée : la nature de la mesure reste connue."""
        link = self._sync_links.pop(file_id, None)
        if link is not None and link.measured_kind == "subtitle":
            self._subtitle_sync_sources.add(file_id)
        return link

    def _release_policy_protections(self, file_id: str) -> None:
        """Lien mesuré sur un sous-titre redevenu constant : les sous-titres image que la politique avait protégés
        (coupes ou cadence) suivent de nouveau leur source (décalage conteneur forcé ensuite)."""
        from core.workflows.sync_ownership import SYNC_OWN_PROTECTED, subtitle_sync_eligible

        if not self._measured_on_subtitle(file_id):
            return
        for track in self._track_table.current_tracks():
            if (track.file_id == file_id and track.is_subtitle and not subtitle_sync_eligible(track)
                    and track.sync_own == SYNC_OWN_PROTECTED and track.entry_id in self._own_sync_entry_ids
                    and self._track_type_inherits_source_sync(track)):
                self._release_track_sync(track, reapply_policy=False)

    def _release_source_policy(self, file_id: str) -> None:
        """Synchro de la source annulée : les sous-titres image que la politique d'une mesure sous-titre avait
        protégés la suivent de nouveau, et le décalage conteneur forcé de ceux qui la suivent est retiré."""
        from core.workflows.sync_ownership import SYNC_OWN_PROTECTED, subtitle_sync_eligible

        for track in self._track_table.current_tracks():
            if (track.file_id == file_id and track.is_subtitle and not subtitle_sync_eligible(track)
                    and track.sync_own == SYNC_OWN_PROTECTED and track.entry_id in self._own_sync_entry_ids
                    and self._track_type_inherits_source_sync(track)):
                self._release_track_sync(track, reapply_policy=False)
        for track in self._track_table.current_tracks():
            if (track.file_id == file_id and track.entry_id in self._policy_offset_ids
                    and self._track_inherits_source_sync(track)):
                self._policy_offset_ids.discard(track.entry_id)
                track.sync_rewrite_mode = ""

    def _release_policy_offsets(self) -> None:
        """Décalages conteneur forcés par la politique d'une mesure sous-titre retirés (annulation de toutes les
        synchros, réinitialisation) : mode de réécriture des pistes rendu à son défaut."""
        for track in self._track_table.current_tracks():
            if track.entry_id in self._policy_offset_ids:
                track.sync_rewrite_mode = ""
        self._policy_offset_ids.clear()

    def _subtitle_policy_bitmaps(self, file_id: str) -> list[TrackEntry]:
        """Sous-titres image qui suivent une source synchronisée par une mesure faite sur un sous-titre."""
        from core.workflows.sync_ownership import subtitle_sync_eligible

        if not self._measured_on_subtitle(file_id):
            return []
        return [track for track in self._track_table.current_tracks()
                if track.file_id == file_id and track.is_subtitle and not subtitle_sync_eligible(track)
                and self._track_inherits_source_sync(track)]

    def _bitmap_positions(self, file_id: str) -> dict[str, SyncCalibration]:
        """Positions de sortie des sous-titres image qui suivent leur source, avant le changement."""
        return {track.entry_id: self._output_calibration(track) for track in self._subtitle_policy_bitmaps(file_id)}

    def _mirror_offsets(self) -> dict[str, int | None]:
        """Décalage porté par le miroir physique de chaque source (premier audio de sortie qui la suit ; None : aucun
        audio de sortie) ; vide hors mode physique en miroir."""
        if (str(self._workflow_options.get("sync_mode", "") or "") != "physical"
                or str(self._workflow_options.get("sync_subtitles", "mirror") or "mirror") != "mirror"):
            return {}
        offsets: dict[str, int | None] = {source.id: None for source in self._source_files}
        for track in self._track_table.current_tracks():
            if (track.is_audio and track.enabled and offsets.get(track.file_id, 0) is None
                    and self._track_inherits_source_sync(track)):
                offsets[track.file_id] = int(track.time_shift_ms or 0)
        return offsets

    def _follow_mirror_changes(self) -> None:
        """Miroir physique d'une source modifié (audio de sortie coché ou décoché, un par un, en groupe ou par un
        profil) : position de sortie de ses sous-titres changée, les synchros liées à cette source suivent."""
        if getattr(self, "_following_mirror", True):
            return  # en cours (ou panneau en construction)
        current = self._mirror_offsets()
        previous, self._mirror_snapshot = self._mirror_snapshot, current
        changed = {file_id for file_id, offset in current.items() if file_id in previous and previous[file_id] != offset}
        if not changed:
            return
        self._following_mirror = True
        try:
            # Une source à la fois : `propagate` ne recalcule pas les sources qu'on lui donne, or une source dont le
            # miroir a changé peut être la cible liée d'une autre (référence et cible recochées ensemble).
            # Références avant leurs dépendantes : une source n'est recalculée qu'une fois, sur l'état final (un
            # recalcul intermédiaire déplacerait des chapitres édités).
            # Pistes recalées dans leur fichier d'abord (une référence de lien peut en être une) : leurs sources
            # sont propagées avec les autres, chaque dépendante calculée sur des références à jour.
            moved_tracks = self._follow_track_links() if self._track_sync_links else set()
            tracks = {track.entry_id: track for track in self._track_table.current_tracks()}
            changed |= {tracks[entry_id].file_id for entry_id in moved_tracks if entry_id in tracks}
            moved = bool(moved_tracks)
            for file_id in sorted(changed, key=lambda file_id: (self._link_depth(file_id), file_id)):
                moved = self._propagate_sync({file_id}) or moved
            if moved:
                self._track_table.refresh_all_entries_info()
        finally:
            self._following_mirror = False
            self._mirror_snapshot = self._mirror_offsets()

    def _link_depth(self, file_id: str) -> int:
        """Nombre de liens entre sources au-dessus de ``file_id`` (0 : source sans lien)."""
        depth, seen = 0, {file_id}
        link = self._sync_links.get(file_id)
        while link is not None and link.reference_file_id not in seen:
            seen.add(link.reference_file_id)
            depth += 1
            link = self._sync_links.get(link.reference_file_id)
        return depth

    def _output_calibration(self, entry: TrackEntry) -> SyncCalibration:
        """Position d'une piste dans la sortie, comme la route la place : sous-titre placé par le miroir de la
        préparation physique (héritier sans décalage, calibration héritée sans effet sur un sous-titre, hors mode
        « offset ») → décalage des audios de sortie (cochés) qui suivent sa source (``_mirror_offset``) ; sinon sa
        calibration ou son décalage (``track_sync_payload``)."""
        from core.workflows.common.sync_rewrite import sync_rewrite_forced_offset
        from core.workflows.sync_ownership import moves_subtitle

        if (str(self._workflow_options.get("sync_mode", "") or "") == "physical"
                and str(self._workflow_options.get("sync_subtitles", "mirror") or "mirror") == "mirror"
                and entry.is_subtitle and self._track_inherits_source_sync(entry) and not entry.time_shift_ms
                and not moves_subtitle(entry.sync_calibration) and not sync_rewrite_forced_offset(entry)):
            audio = next((track for track in self._track_table.current_tracks()
                          if track.file_id == entry.file_id and track.is_audio and track.enabled
                          and self._track_inherits_source_sync(track)), None)
            if audio is not None:
                return SyncCalibration.linear(int(audio.time_shift_ms or 0))
        return self._track_calibration(entry)

    def _bitmap_cannot_follow_source(self, entry: TrackEntry) -> bool:
        """Sous-titre image d'une source à coupes ou cadence (instants des sous-titres) : il ne peut pas la suivre."""
        from core.workflows.sync_ownership import subtitle_sync_eligible

        return (entry.is_subtitle and not subtitle_sync_eligible(entry) and self._track_type_inherits_source_sync(entry)
                and effective_calibration(self._source_calibration(entry.file_id), "subtitle") is not None)

    def _apply_bitmap_policy(self, file_id: str, kept: dict[str, SyncCalibration], *, constant: bool) -> None:
        """Politique d'une mesure sous-titre (réappliquée à chaque recomposition du lien) : synchro de source constante
        → sous-titres image en décalage conteneur forcé ; à coupes ou cadence → position conservée (synchro propre
        ``protected``) et avertissement. Lien d'une autre nature : décalage forcé posé par cette politique retiré."""
        from core.workflows.sync_ownership import (
            PROTECTED_WARNING, SYNC_OWN_PROTECTED, SYNC_REWRITE_MODE_OFFSET, own_track_payload,
        )

        bitmaps = self._subtitle_policy_bitmaps(file_id)
        if not bitmaps:
            if self._measured_on_subtitle(file_id):
                return  # sous-titres image déjà protégés : position et décalage conteneur forcé gardés
            for track in self._track_table.current_tracks():
                # Seuls les sous-titres image qui suivent de nouveau leur source le perdent : une synchro propre
                # (protégée ou saisie, qu'une mesure audio ne lève pas) garde son décalage conteneur forcé (jamais
                # préparé).
                if (track.file_id == file_id and track.entry_id in self._policy_offset_ids
                        and self._track_inherits_source_sync(track)):
                    self._policy_offset_ids.discard(track.entry_id)
                    track.sync_rewrite_mode = ""
            return
        for track in bitmaps:
            # Position constante dans les deux cas : décalage conteneur forcé (jamais de préparation physique d'un
            # sous-titre image, refusée).
            if track.sync_rewrite_mode != SYNC_REWRITE_MODE_OFFSET:
                track.sync_rewrite_mode = SYNC_REWRITE_MODE_OFFSET
                self._policy_offset_ids.add(track.entry_id)
            if constant:
                continue
            position = kept.get(track.entry_id) or SyncCalibration.linear(int(track.time_shift_ms or 0))
            own_track_payload(track, position, SYNC_OWN_PROTECTED)
            self._own_sync_entry_ids.add(track.entry_id)
            self.log_message.emit("WARN", translate_text(
                PROTECTED_WARNING, track=track.mkv_tid, source=self._source_label(file_id)))

    def _apply_track_only_sync(self, entry: TrackEntry, reference: TrackEntry | None,
                               measured: SyncCalibration, origin: str, *, manual: bool = False) -> bool:
        """Synchro propre (sous-titre hors miroir, synchro importée) : elle ne porte que sur la piste,
        jamais sur les autres pistes de sa source.

        Décalage constant : champ de la piste. Coupures ou cadence : calibration propre à la piste
        (`track_sync_payload`), piste réécrite. Pas de lien : la piste ne suit pas sa référence ;
        les sources synchronisées face à elle suivent sa nouvelle position.
        `manual` : réglage du Synchro Studio, appliqué même sous le seuil d'un décalage négligeable.
        Retourne vrai si une synchro a été appliquée.
        """
        if reference is None or reference.file_id != entry.file_id:
            # Référence d'un autre fichier : la piste ne suit plus une piste de son fichier.
            self._forget_track_link(entry.entry_id)
        released = ""
        if (reference is not None and reference.file_id != entry.file_id
                and self._track_depends_on(reference, entry_id=entry.entry_id)):
            # Référence synchronisée à partir de cette piste (boucle) : sa synchro est retirée, la mesure prime.
            released = reference.file_id
            self._sync_links.pop(released, None)
            self._subtitle_sync_sources.discard(released)
            self._forget_source_analyses(released)
            # Sous-titres image protégés par la politique de son lien : rendus à la source libérée.
            self._release_source_policy(released)
            self._set_source_calibration(released, SyncCalibration.linear(0))
            # Pistes recalées de la source libérée : à jour avant de lire la position de la référence.
            self._follow_track_links()
            self.log_message.emit("INFO", translate_text(
                "La source de référence « {reference} » était synchronisée à partir de « {target} » : "
                "sa synchro est retirée, la nouvelle mesure prime.",
                reference=self._source_label(released), target=self._source_label(entry.file_id),
            ))
        position = self._output_calibration(reference) if reference is not None else SyncCalibration.linear(0)
        calibration = compose_calibrations(measured, position).for_track(entry.track_type)
        stored = effective_calibration(calibration, entry.track_type)
        offset = round(calibration.segments[0].shift_ms)
        if not manual and self._negligible_sync_offset(offset, calibration, entry):
            offset = 0
        imported = entry.entry_id in self._own_sync_entry_ids
        if stored is None:
            # Synchro propre (marqueur `user` ci-dessous) : calibration écrite même constante, 0 ms comprise
            # (sinon une piste importée ou recalée dans son fichier suivrait sa source).
            stored = SyncCalibration.linear(offset)
        entry.sync_calibration = stored.to_dict() if stored is not None else None
        entry.sync_own = "user"  # position voulue par l'utilisateur (mesure, studio, saisie), 0 ms compris
        rewritten = effective_calibration(stored, entry.track_type) is not None
        if stored is not None and rewritten:
            self.log_message.emit("WARN", translate_text(
                "{origin} : coupures ou cadence propres à la piste #{idx} (synchro propre) : "
                "piste réécrite, les autres pistes de sa source ne sont pas concernées.",
                origin=origin, idx=entry.mkv_tid,
            ) if imported else translate_text(
                "{origin} : coupures ou cadence propres à la piste #{idx} (sous-titres sans recalage miroir) : "
                "sous-titre réécrit, l'audio de sa source n'est pas concerné.",
                origin=origin, idx=entry.mkv_tid,
            ))
            for line in stored.summary_lines():
                self.log_message.emit("INFO", f"  • {line}")
        self._track_table.update_time_shift(entry.entry_id, offset)
        applied = bool(offset) or rewritten
        if applied:
            self._auto_sync_entry_ids.add(entry.entry_id)
        else:
            self._auto_sync_entry_ids.discard(entry.entry_id)
        # Piste déplacée seule : sa source ne bouge pas, les sources liées à la piste suivent.
        self._propagate_sync({released} if released else set(), {entry.entry_id})
        self._track_table.refresh_all_entries_info()
        self._refresh_sync_action_buttons()
        self._rebuild_preview()
        self._emit_signals()
        if applied:
            self.log_message.emit("OK", translate_text(
                "{origin} : décalage {offset} ms appliqué à la piste #{idx} seule (synchro propre).",
                origin=origin, offset=f"{offset:+d}", idx=entry.mkv_tid,
            ) if imported else translate_text(
                "{origin} : décalage {offset} ms appliqué à la piste #{idx} seule (sous-titres sans recalage miroir).",
                origin=origin, offset=f"{offset:+d}", idx=entry.mkv_tid,
            ))
        return applied

    def _forget_track_link(self, entry_id: str) -> bool:
        """Lien de recalage retiré : son analyse de hauteur éventuelle n'est plus attendue par le
        traitement. Retourne vrai s'il existait."""
        removed = self._track_sync_links.pop(entry_id, None) is not None
        self._forget_track_analyses(entry_id)
        return removed

    def _source_audio_track(self, file_id: str) -> TrackEntry | None:
        """Première piste audio qui suit la synchro de la source (porte ses analyses de hauteur)."""
        return next((track for track in self._track_table.current_tracks()
                     if track.file_id == file_id and track.track_type == "audio"
                     and self._track_inherits_source_sync(track)), None)

    def _source_last_reference(self, file_id: str) -> TrackEntry | None:
        """Dernière référence de la synchro de la source (synchro sans lien), sinon celle choisie pour
        une piste qui la suit."""
        tracks = {track.entry_id: track for track in self._track_table.current_tracks()}
        remembered = tracks.get(self._source_reference_ids.get(file_id, ""))
        if remembered is not None and remembered.file_id != file_id and remembered.track_type == "audio":
            return remembered
        for track in tracks.values():
            if track.file_id == file_id and track.track_type == "audio" and self._track_inherits_source_sync(track):
                reference = tracks.get(self._last_reference_ids.get(track.entry_id, ""))
                if reference is not None and reference.file_id != file_id and reference.track_type == "audio":
                    return reference
        return None

    def _schedule_own_cadence(self, entry: TrackEntry) -> bool:
        """Synchro propre à conversion « auto » non tranchée : analyse face à la dernière référence de la
        piste, sinon face à celle de sa source (piste détachée qui en a gardé la conversion)."""
        if not self._track_calibration(entry).cadence_method_undecided:
            return False
        tracks = {track.entry_id: track for track in self._track_table.current_tracks()}
        link = self._sync_links.get(entry.file_id)
        candidates = (
            tracks.get(self._last_reference_ids.get(entry.entry_id, "")),
            tracks.get(link.reference_entry_id) if link is not None else None,
            self._source_last_reference(entry.file_id),
        )
        return any(reference is not None and reference.track_type == "audio"
                   and self._schedule_cadence_method(entry, reference) for reference in candidates)

    def _forget_source_analyses(self, file_id: str) -> None:
        """Synchro de la source refaite ou retirée : ses analyses de hauteur en cours abandonnées."""
        pending = len(self._cadence_pending)
        self._drop_cadence_analyses(file_id=file_id)
        if len(self._cadence_pending) != pending:
            self.ready_changed.emit(self._has_ready_files())

    def _forget_track_analyses(self, entry_id: str) -> None:
        """Analyses de hauteur de la synchro propre de la piste abandonnées (lien retiré ou remplacé)."""
        pending = len(self._cadence_pending)
        self._drop_cadence_analyses(file_id=f"track:{entry_id}")
        if len(self._cadence_pending) != pending:
            self.ready_changed.emit(self._has_ready_files())

    def _track_follows_track(self, entry_id: str, other_entry_id: str) -> bool:
        """Le recalage de la piste `entry_id` découle-t-il, même indirectement, de la position de `other_entry_id` ?"""
        seen: set[str] = set()
        link = self._track_sync_links.get(entry_id)
        while link is not None and link.reference_entry_id not in seen:
            if link.reference_entry_id == other_entry_id:
                return True
            seen.add(link.reference_entry_id)
            link = self._track_sync_links.get(link.reference_entry_id)
        return False

    def _link_track_sync(self, entry: TrackEntry, reference: TrackEntry, relative: SyncCalibration) -> None:
        """Recalage d'une piste face à une autre piste de son fichier (Synchro Studio) : synchro propre,
        mémorisée face à sa référence ; la piste suit ensuite sa position, synchro de la source comprise.

        Référence recalée à partir de cette piste (boucle) : son recalage est retiré, le nouveau prime.
        """
        if self._track_follows_track(reference.entry_id, entry.entry_id):
            self._release_track_sync(reference)
            self.log_message.emit("INFO", translate_text(
                "La piste de référence #{reference} était recalée à partir de la piste #{target} : "
                "son recalage est retiré, le nouveau prime.",
                reference=reference.mkv_tid, target=entry.mkv_tid,
            ))
            # Référence revenue à la synchro de sa source : les sources liées à elle suivent.
            self._propagate_sync(set(), {reference.entry_id})
        if self._track_type_inherits_source_sync(entry):
            # Piste qui suivait sa source (audio, sous-titre en miroir) : détachée.
            self._own_sync_entry_ids.add(entry.entry_id)
        entry.sync_own = "user"
        self._forget_track_analyses(entry.entry_id)
        self._track_sync_links[entry.entry_id] = SyncLink(entry.file_id, reference.entry_id, relative)
        # Source liée à cette piste dont dépend désormais la référence : boucle, son lien est abandonné.
        self._break_sync_loops(entry.entry_id)

    def _release_track_sync(self, entry: TrackEntry, *, reapply_policy: bool = True) -> None:
        """Synchro propre de la piste retirée : une piste qui suivait sa source la suit de nouveau.

        `reapply_policy` faux : l'appelant applique lui-même la politique d'une mesure sous-titre, sur la synchro de
        source qu'il s'apprête à poser (levée d'une protection, annulation de la source).
        """
        self._forget_track_link(entry.entry_id)
        entry.sync_calibration = None
        entry.sync_own = ""
        offset = 0
        if entry.entry_id in self._own_sync_entry_ids:
            self._own_sync_entry_ids.discard(entry.entry_id)
            self._sync_entry_calibrations([entry])
            offset = round(self._source_calibration(entry.file_id).segments[0].shift_ms)
        self._track_table.update_time_shift(entry.entry_id, offset)
        if self._track_inherits_source_sync(entry) and track_sync_active(entry):
            # Elle rejoint une source synchronisée : sa synchro reste annulable.
            self._auto_sync_entry_ids.add(entry.entry_id)
        else:
            self._auto_sync_entry_ids.discard(entry.entry_id)
        self._break_sync_loops(entry.entry_id)
        if reapply_policy and entry.is_subtitle and self._track_inherits_source_sync(entry):
            # Sous-titre image revenu à une source mesurée sur un sous-titre : politique de la mesure.
            self._reapply_subtitle_link_policy(entry.file_id)

    def _reapply_subtitle_link_policy(self, file_id: str) -> None:
        """Piste revenue à une source synchronisée par une mesure sous-titre : politique de la mesure appliquée aux
        sous-titres image qui la suivent (décalage conteneur forcé, protection si coupes ou cadence). Source qui ne
        l'est plus (synchro annulée pendant que la piste était propre) : décalage forcé d'une ancienne politique
        retiré."""
        constant = effective_calibration(self._source_calibration(file_id), "subtitle") is None
        self._apply_bitmap_policy(file_id, {}, constant=constant)

    def _prune_track_sync_links(self, present: set[str]) -> None:
        """Pistes retirées : leurs liens disparaissent ; une piste dont la référence a disparu garde sa synchro.

        Source liée à une piste retirée dont la position n'était pas celle de sa source (synchro
        propre, recalage, décalage saisi sur elle seule) : le lien est abandonné, la source garde sa
        synchro au lieu de sauter plus tard vers la position de la source de la référence. Appelé
        avant le retrait des pistes de la table et la mise à jour des synchros propres.
        """
        removed_own = {
            entry_id for entry_id in self._own_sync_entry_ids | set(self._track_sync_links)
            if entry_id not in present
        }
        removed_own.update(
            track.entry_id for track in self._track_table.current_tracks()
            if track.entry_id not in present and track.track_type in {"audio", "subtitle"}
            and not same_applied_sync(self._track_calibration(track),
                                      self._source_calibration(track.file_id).for_track(track.track_type))
        )
        current = self._track_table.current_tracks()
        removed = {track.entry_id: track for track in current if track.entry_id not in present}
        removed_ids = set(removed)

        def same_stream(gone: TrackEntry) -> list[TrackEntry]:
            """Pistes restantes du même flux que `gone` (piste d'origine d'abord)."""
            return sorted((track for track in current if track.entry_id in present and track.file_id == gone.file_id
                           and track.mkv_tid == gone.mkv_tid and track.track_type == gone.track_type),
                          key=lambda track: track.is_new)

        # Référence retirée (variante) : une piste du même flux à la même position la remplace pour la
        # synchro des sources, les analyses en cours et les dernières références (le même son au même
        # endroit). Une piste recalée sur elle dans son fichier reste figée, son analyse continue.
        equivalents = {
            entry_id: candidates for entry_id, gone in removed.items()
            if (candidates := [track for track in same_stream(gone)
                               if same_applied_sync(self._track_calibration(track), self._track_calibration(gone))])
        }
        replacements = {entry_id: candidates[0].entry_id for entry_id, candidates in equivalents.items()}
        for entry_id, candidates in equivalents.items():
            # Mesure encore en cours face à elle : reprise sur la remplaçante à son retour.
            self._removed_reference_equivalents[entry_id] = [track.entry_id for track in candidates]
        tracks_by_id = {track.entry_id: track for track in current}

        def substitute(reference_id: str, file_id: str) -> str | None:
            """Remplaçante pour la source `file_id` : première équivalente dont la position n'en découle pas
            (une piste qui suit sa source, la variante étant figée, fermerait une boucle) ; référence de son
            propre fichier : la piste d'origine ; None : aucune."""
            candidates = equivalents.get(reference_id, [])
            if candidates and candidates[0].file_id == file_id:
                return candidates[0].entry_id
            return next((track.entry_id for track in candidates if not self._track_depends_on(track, file_id)), None)

        def file_of(entry_id: str) -> str:
            track = tracks_by_id.get(entry_id)
            return track.file_id if track is not None else ""

        for entry_id, link in list(self._track_sync_links.items()):
            if entry_id in present and link.reference_entry_id in replacements:
                del self._track_sync_links[entry_id]
            elif entry_id not in present or link.reference_entry_id not in present:
                self._forget_track_link(entry_id)
        # Liens des sources d'abord : références et analyses reprennent ensuite la même remplaçante.
        for file_id, link in list(self._sync_links.items()):
            replacement = substitute(link.reference_entry_id, file_id)
            if replacement is not None:
                self._sync_links[file_id] = replace(link, reference_entry_id=replacement)
            elif link.reference_entry_id in equivalents or link.reference_entry_id in removed_own:
                # Aucune équivalente hors boucle : lien abandonné comme sans remplaçante (son analyse de
                # hauteur continue, référence figée à sa position au retrait).
                self._drop_source_link(file_id)
                self.log_message.emit("INFO", translate_text(
                    "Piste de référence de « {source} » retirée : sa synchro est conservée, "
                    "elle ne suit plus sa référence.",
                    source=self._source_label(file_id),
                ))
        for link in self._sync_links.values():
            if link.reference_entry_id in removed:
                # Référence retirée que le lien suit encore (position de sa source) : mesures en cours.
                self._removed_reference_tracks[link.reference_entry_id] = removed[link.reference_entry_id]
        for references, key_file in ((self._source_reference_ids, str), (self._last_reference_ids, file_of)):
            for key, reference_id in list(references.items()):
                if reference_id in equivalents:
                    # Présélection : la remplaçante du lien, sinon la piste d'origine (même son).
                    references[key] = substitute(reference_id, key_file(key)) or replacements[reference_id]
        for entry_id, (reference_id, quick_check) in list(self._audio_sync_results.items()):
            if reference_id in equivalents:
                # Analyse approfondie : reprend la remplaçante du lien, vérification rapide comprise ;
                # aucune hors boucle : référence à choisir.
                replacement = substitute(reference_id, file_of(entry_id)) or ""
                self._audio_sync_results[entry_id] = (replacement, quick_check)
        dropped = False
        for token, (analysed_id, reference_id, scope) in list(self._cadence_pending.items()):
            if reference_id in equivalents:
                # Analyse d'une source : la remplaçante de son lien.
                reference_id = (replacements[reference_id] if scope.startswith("track:")
                                else substitute(reference_id, scope) or reference_id)
            if (reference_id in removed_ids and not scope.startswith("track:")
                    and (stream := same_stream(removed[reference_id]))):
                if scope not in self._sync_links:
                    # Source détachée de sa référence retirée (lien abandonné) : sa méthode reste à
                    # trancher, appliquée face à la position de la référence au retrait. Lien conservé
                    # (il suit la position de sa source) : position figée seulement au détachement.
                    self._cadence_frozen_references[token] = self._output_calibration(removed[reference_id])
                # Le même flux porte l'analyse.
                reference_id = stream[0].entry_id
            # Analyse d'une source lancée depuis une piste retirée : elle vaut encore pour la source.
            if reference_id in removed_ids or (scope.startswith("track:") and analysed_id in removed_ids):
                del self._cadence_pending[token]
                dropped = True
                continue
            if analysed_id in removed_ids:
                # Piste mesurée retirée (variante) : rattachée à une piste du même flux, qui se mesure
                # à l'identique (la reprise de session ne passe pas à un autre doublage).
                stream = same_stream(removed[analysed_id])
                analysed_id = stream[0].entry_id if stream else analysed_id
            self._cadence_pending[token] = (analysed_id, reference_id, scope)
        if dropped:
            self.ready_changed.emit(self._has_ready_files())
        self._own_sync_entry_ids.intersection_update(present)

    def _follow_track_links(self, *, log: bool = True) -> set[str]:
        """Pistes recalées face à une piste de leur fichier : recalculées d'après la position de leur
        référence, en cascade (réglage manuel : aucun seuil de décalage négligeable).
        Retourne les pistes déplacées ; `log` faux : sans journal (restauration)."""
        tracks = {track.entry_id: track for track in self._track_table.current_tracks()}
        moved: set[str] = set()
        for _ in range(len(self._track_sync_links)):
            changed = False
            for entry_id, link in list(self._track_sync_links.items()):
                entry, reference = tracks.get(entry_id), tracks.get(link.reference_entry_id)
                if entry is None or reference is None:
                    continue
                calibration = compose_calibrations(
                    link.relative, self._output_calibration(reference),
                ).for_track(entry.track_type)
                offset = round(calibration.segments[0].shift_ms)
                # Comme `_apply_track_only_sync` : constante gardée (piste annulable, jamais
                # retombée sur la calibration de sa source, même restaurée sans calibration).
                stored = effective_calibration(calibration, entry.track_type) or SyncCalibration.linear(offset)
                if (entry.sync_calibration is not None
                        and same_applied_sync(stored, self._track_calibration(entry))):
                    continue
                entry.sync_calibration = stored.to_dict()
                self._track_table.update_time_shift(entry.entry_id, offset)
                if offset or effective_calibration(stored, entry.track_type) is not None:
                    self._auto_sync_entry_ids.add(entry.entry_id)
                else:
                    self._auto_sync_entry_ids.discard(entry.entry_id)
                if log:
                    self.log_message.emit("INFO", translate_text(
                        "Recalage de la piste #{idx} recalculé : elle suit la piste #{reference} ({offset} ms).",
                        idx=entry.mkv_tid, reference=reference.mkv_tid, offset=f"{offset:+d}",
                    ))
                changed = True
                moved.add(entry.entry_id)
            if not changed:
                break
        return moved

    def _follow_moved_tracks(self, entry_ids: set[str]) -> set[str]:
        """Sources liées à une piste déplacée seule (synchro propre, recalage : sa source ne bouge pas) :
        recalculées d'après sa position. Retourne les sources modifiées."""
        recomputed: set[str] = set()
        if not entry_ids:
            return recomputed
        for file_id, link in list(self._sync_links.items()):
            if link.reference_entry_id not in entry_ids:
                continue
            calibration = compose_calibrations(link.relative, self._reference_calibration(link))
            negligible = is_negligible(calibration)
            if same_applied_sync(SyncCalibration.linear(0) if negligible else calibration,
                                 self._source_calibration(file_id)):
                continue
            self._set_source_calibration(file_id, calibration, negligible=negligible)
            self.log_message.emit("INFO", translate_text(
                "Synchro de « {source} » recalculée : elle suit sa référence « {reference} » ({offset} ms).",
                source=self._source_label(file_id),
                reference=self._source_label(link.reference_file_id),
                offset=f"{0 if negligible else round(calibration.segments[0].shift_ms):+d}",
            ))
            recomputed.add(file_id)
        return recomputed

    def _link_measured_sync(self, target_file_id: str, reference: TrackEntry | None,
                            measured: SyncCalibration, measured_kind: str = "audio") -> tuple[SyncCalibration, str]:
        """Synchro de la cible sur la sortie, d'après une mesure faite face à l'audio d'origine de `reference`.

        Référence synchronisée par ailleurs (autre source, décalage saisi) : la cible suit sa
        position dans la sortie. Référence synchronisée à partir de la cible (boucle) : sa synchro
        est retirée, la nouvelle mesure prime ; sa source est retournée pour recalculer ses
        dépendantes. Le lien est mémorisé : la cible suivra les changements de sa référence.
        """
        self._forget_source_analyses(target_file_id)
        # Nouvelle mesure : sa nature remplace celle d'une synchro conservée sans lien.
        self._subtitle_sync_sources.discard(target_file_id)
        if reference is None or not reference.file_id or reference.file_id == target_file_id:
            self._sync_links.pop(target_file_id, None)
            if measured_kind == "subtitle":
                self._subtitle_sync_sources.add(target_file_id)
            return measured, ""
        released = ""
        if self._track_depends_on(reference, target_file_id):
            released = reference.file_id
            self._sync_links.pop(released, None)
            self._subtitle_sync_sources.discard(released)
            self._forget_source_analyses(released)
            # Sous-titres image protégés par la politique de son lien : rendus à la source libérée.
            self._release_source_policy(released)
            self._set_source_calibration(released, SyncCalibration.linear(0))
            # Pistes recalées de la source libérée : à jour avant de lire la position de la référence.
            self._follow_track_links()
            self.log_message.emit("INFO", translate_text(
                "La source de référence « {reference} » était synchronisée à partir de « {target} » : "
                "sa synchro est retirée, la nouvelle mesure prime.",
                reference=self._source_label(released), target=self._source_label(target_file_id),
            ))
        link = SyncLink(reference.file_id, reference.entry_id, measured, measured_kind)
        self._sync_links[target_file_id] = link
        self._source_reference_ids[target_file_id] = reference.entry_id
        position = self._reference_calibration(link)
        if effective_calibration(position) is not None or position.segments[0].shift_ms:
            self.log_message.emit("INFO", translate_text(
                "La référence « {reference} » est elle-même synchronisée : la cible suit sa position dans la sortie.",
                reference=self._source_label(reference.file_id),
            ))
        return replace(compose_calibrations(measured, position), quick_check=measured.quick_check), released

    def _propagate_sync(self, changed: set[str], moved_tracks: set[str] | None = None) -> bool:
        """Sources synchronisées face à une source modifiée (`changed`) ou à une piste déplacée seule
        (`moved_tracks` : synchro propre, recalage ; sa source n'est pas tenue pour modifiée, elle
        reste recalculable si sa propre référence bouge) : recalculées, elles suivent leur référence.

        Retourne vrai si une synchro a changé.
        """
        pending_files = {file_id for file_id in changed if file_id}
        pending_tracks = set(moved_tracks or ())
        any_change = False
        # Liens entre fichiers sans boucle (`_break_sync_loops`, refus à la création) : passes bornées.
        for _ in range(2 * (len(self._sync_links) + len(self._track_sync_links)) + 2):
            settled: set[str] = set()
            updates = propagate(
                self._sync_links, pending_files,
                reference_position=lambda link: self._settled_reference_calibration(link, settled),
                current=self._source_calibration,
                apply=lambda file_id, calibration, negligible: self._set_source_calibration(
                    file_id, calibration, negligible=negligible)) if pending_files else []
            for file_id, reference_file_id, offset in updates:
                self.log_message.emit("INFO", translate_text(
                    "Synchro de « {source} » recalculée : elle suit sa référence « {reference} » ({offset} ms).",
                    source=self._source_label(file_id),
                    reference=self._source_label(reference_file_id),
                    offset=f"{offset:+d}",
                ))
            # Sources liées aux pistes déplacées seules, puis pistes recalées qui suivent leur référence.
            pending_files = self._follow_moved_tracks(pending_tracks | settled)
            pending_tracks = self._follow_track_links() if self._track_sync_links else set()
            any_change = (any_change or bool(updates) or bool(settled) or bool(pending_files)
                          or bool(pending_tracks))
            if not pending_files and not pending_tracks:
                break
        if any_change:
            self._track_table.refresh_all_entries_info()
            self._refresh_sync_action_buttons()
        return any_change

    def _detach_linear_source_calibration(self, file_id: str, edited_ids: set[str]) -> bool:
        """Convertit le décalage importé en valeurs par piste avant une saisie individuelle."""
        source_index = self._source_index_for_file_id(file_id)
        calibrations = self._workflow_options.get("sync_calibrations", {})
        key = str(source_index)
        calibration = projected_calibration(calibrations.get(key))
        if calibration is None or effective_calibration(calibration) is not None:
            return False
        for track in self._track_table.current_tracks():
            if track.file_id != file_id or not self._track_inherits_source_sync(track):
                continue
            applied = projected_calibration(track.sync_calibration) or calibration
            if effective_calibration(applied) is not None:
                continue
            if track.entry_id not in edited_ids:
                track.time_shift_ms = round(applied.segments[0].shift_ms)
            track.sync_calibration = None
        # Les chapitres gardent leur position ; les pistes non éditées gardent leur décalage réel.
        self._source_sync_offsets_ms[file_id] = round(calibration.segments[0].shift_ms)
        calibrations.pop(key, None)
        self._track_table.refresh_all_entries_info()
        self._refresh_sync_action_buttons()
        return True

    def _take_entered_offsets(self, entries: list[TrackEntry]) -> bool:
        """Décalages saisis (dialogue d'édition, profil) : ils priment sur le lien de leur source et
        les dépendantes suivent. Retourne vrai si une autre synchro a changé.

        Sous-titre hors miroir : traité seul, ses coupures propres suivent la valeur saisie.
        Toutes les sources concernées sont détachées avant le recalcul : une valeur saisie n'est
        jamais remplacée par celle déduite d'une autre saisie. La synchro d'une source ne porte que
        sur ses pistes audio et sous-titres : la vidéo n'y touche pas.
        """
        grouped: dict[str, list[TrackEntry]] = {}
        moved = False
        links_removed = False
        undecided_after_entry: list[TrackEntry] = []
        # Pistes à synchro propre déplacées : les sources liées à ces pistes suivent.
        own_moved: set[str] = set()
        for entry in entries:
            if entry.track_type not in {"audio", "subtitle"}:
                continue
            if not self._track_inherits_source_sync(entry):
                own_moved.add(entry.entry_id)
                entry.sync_own = "user"  # décalage saisi : position voulue, 0 ms compris
                # Lien éventuel retiré ; une analyse de hauteur en cours est gardée (elle tranche la
                # synchro relative face à la référence ; résultat recomposé au décalage saisi), sinon
                # relancée ci-dessous si la conversion « auto » reste à trancher.
                undecided_after_entry.append(entry)
                if self._track_sync_links.pop(entry.entry_id, None) is not None:
                    links_removed = True
                    self.log_message.emit("INFO", translate_text(
                        "Décalage de la piste #{idx} saisi à la main : elle ne suit plus sa piste de référence.",
                        idx=entry.mkv_tid,
                    ))
                # Synchro propre : ni lien ni synchro de source ; ses coupures suivent la saisie.
                own = projected_calibration(entry.sync_calibration, entry.track_type)
                if own is not None:
                    # Calibration propre recalée au champ saisi (écrite même constante, avec le marqueur).
                    entry.sync_calibration = own.with_start_offset(int(entry.time_shift_ms or 0)).to_dict()
                    moved = True
                else:
                    # Synchro propre marquée : calibration écrite avec le marqueur, même constante.
                    entry.sync_calibration = SyncCalibration.linear(int(entry.time_shift_ms or 0)).to_dict()
                if int(entry.time_shift_ms or 0) and (own is None or own.cadence_mismatch is None):
                    self._warn_offset_without_cadence(entry)
                continue
            grouped.setdefault(entry.file_id, []).append(entry)
        # Piste retenue par source : la première piste audio (celle que mesure la synchro), sinon la première.
        changed = {
            file_id: next((entry for entry in group if entry.track_type == "audio"), group[0])
            for file_id, group in grouped.items()
        }
        released_references: dict[str, str] = {}
        for file_id, entry in changed.items():
            released_link = self._drop_source_link(file_id)
            if released_link is not None:
                # Analyse de hauteur en cours gardée (résultat recomposé au décalage saisi). Référence du
                # lien retirée (il suivait la position de sa source) : position figée au détachement,
                # aucune piste ne la redonnera ; sinon celle de la référence à la décision.
                if all(track.entry_id != released_link.reference_entry_id
                       for track in self._track_table.current_tracks()):
                    position = self._reference_calibration(released_link)
                    for token, (_analysed, _reference, scope) in self._cadence_pending.items():
                        if scope == file_id:
                            self._cadence_frozen_references[token] = position
                links_removed = True
                released_references[file_id] = released_link.reference_entry_id
                self.log_message.emit("INFO", translate_text(
                    "Décalage de la piste #{idx} saisi à la main : la source « {source} » ne suit plus sa référence.",
                    idx=entry.mkv_tid, source=self._source_label(file_id),
                ))
        detached = False
        for file_id, entry in changed.items():
            detached = self._detach_linear_source_calibration(
                file_id, {track.entry_id for track in grouped[file_id]},
            ) or detached
            # Coupures ou cadence communes à la source : la saisie déplace toute sa calibration.
            calibration = effective_calibration(entry.sync_calibration)
            offset = int(entry.time_shift_ms or 0)
            ignored = sorted({int(other.time_shift_ms or 0) for other in grouped[file_id]} - {offset})
            if calibration is not None and ignored:
                # Calibration commune à la source : une seule valeur peut s'appliquer à ses pistes.
                self.log_message.emit("WARN", translate_text(
                    "Synchro de « {source} » commune à toutes ses pistes (coupures ou cadence) : décalage "
                    "{offset} ms de la piste #{idx} retenu, {ignored} ms ignoré(s).",
                    source=self._source_label(file_id), offset=f"{offset:+d}", idx=entry.mkv_tid,
                    ignored=", ".join(f"{value:+d}" for value in ignored),
                ))
            if calibration is not None and round(calibration.segments[0].shift_ms) != offset:
                self._set_source_calibration(file_id, calibration.with_start_offset(offset))
                self.log_message.emit("INFO", translate_text(
                    "Synchro de « {source} » déplacée à {offset} ms : ses coupures et sa cadence sont conservées.",
                    source=self._source_label(file_id), offset=f"{offset:+d}",
                ))
            elif offset and (calibration is None or calibration.cadence_mismatch is None):
                self._warn_offset_without_cadence(entry)
        propagated = self._propagate_sync(set(changed), own_moved)
        tracks_by_id = {track.entry_id: track for track in self._track_table.current_tracks()}
        for file_id in changed:
            # Source à conversion « auto » non tranchée : analyse sur son nouveau décalage.
            if (self._source_calibration(file_id).cadence_method_undecided
                    and not any(scope == file_id for _e, _r, scope in self._cadence_pending.values())):
                reference = tracks_by_id.get(released_references.get(file_id, "")) or self._source_last_reference(file_id)
                target = self._source_audio_track(file_id)
                if reference is not None and target is not None:
                    self._schedule_cadence_method(target, reference)
        for entry in undecided_after_entry:
            # Conversion « auto » non tranchée sans analyse en cours : face à la dernière référence
            # (ou à celle de la source).
            if not any(scope == f"track:{entry.entry_id}" for _e, _r, scope in self._cadence_pending.values()):
                self._schedule_own_cadence(entry)
        if links_removed:
            # Lien retiré par la saisie : annulation par piste et annulation globale à jour.
            self._refresh_sync_action_buttons()
        return propagated or detached or moved or links_removed

    def _on_track_time_shift_edited(self, entry: TrackEntry) -> None:
        if self._take_entered_offsets([entry]):
            self._rebuild_preview()
            self._emit_signals()

    def _release_source_sync(self, file_id: str) -> None:
        """Synchro de la source retirée : plus de lien, ses analyses de hauteur abandonnées, ses
        dépendantes suivent sa position d'origine. Sous-titres image placés par la politique d'une mesure sous-titre
        rendus à la source (protection levée, décalage conteneur forcé retiré)."""
        self._sync_links.pop(file_id, None)
        self._subtitle_sync_sources.discard(file_id)
        self._release_source_policy(file_id)
        self._forget_source_analyses(file_id)
        self._propagate_sync({file_id})

    def _relative_sync_calibration(self, entry: TrackEntry, reference: TrackEntry | None) -> SyncCalibration:
        """Synchro de la piste exprimée face à l'audio d'origine de la référence (affichage du Synchro Studio) :
        positions de sortie (miroir physique compris), comme la validation."""
        current = self._output_calibration(entry)
        inherits = self._track_inherits_source_sync(entry)
        if reference is None:
            return current
        if reference.file_id == entry.file_id:
            track_link = self._track_sync_links.get(entry.entry_id)
            if track_link is not None and track_link.reference_entry_id == reference.entry_id:
                return track_link.relative
            if same_applied_sync(current, self._output_calibration(reference)):
                # Même fichier, même synchro appliquée (source, coupures, cadence) : aucun écart.
                return SyncCalibration.linear(0)
        link = self._sync_links.get(entry.file_id) if inherits else None
        if link is not None and link.reference_file_id == reference.file_id and (
            link.reference_entry_id == reference.entry_id
            # Autre piste de la référence, à la même position (non recalée dans son fichier).
            or same_applied_sync(self._reference_calibration(link), self._output_calibration(reference))
        ):
            return link.relative
        position = self._output_calibration(reference)
        if effective_calibration(position) is None and not position.segments[0].shift_ms:
            return current
        return compose_calibrations(current, invert_calibration(position))

    def _apply_source_sync_offset(
        self,
        file_id: str,
        offset_ms: int,
        *,
        previous_calibration: object = _CURRENT,
    ) -> bool:
        """Décalage de la source ; ``previous_calibration`` : calibration avant ce changement (chapitres)."""
        if not file_id:
            return False

        offset_ms = int(offset_ms)
        sync_entry_ids = self._sync_entry_ids_for_file(file_id)
        source_index = self._source_index_for_file_id(file_id)
        selected_source_index = self._chapter_panel.selected_source_index()
        old_chapter_offset_ms = self._chapter_sync_offset_ms_for_index(source_index)
        if offset_ms:
            self._source_sync_offsets_ms[file_id] = offset_ms
            self._chapter_sync_cancelled_source_ids.discard(file_id)
            self._auto_sync_entry_ids.update(sync_entry_ids)
        else:
            self._source_sync_offsets_ms.pop(file_id, None)
            self._chapter_sync_cancelled_source_ids.discard(file_id)
            self._auto_sync_entry_ids.difference_update(sync_entry_ids)

        updated = self._apply_time_shift_to_source_tracks(file_id, offset_ms)
        self._update_chapters_from_sources()
        new_chapter_offset_ms = self._chapter_sync_offset_ms_for_index(source_index)
        self._sync_selected_chapters_after_source_offset_change(
            source_index,
            selected_source_index,
            old_chapter_offset_ms,
            new_chapter_offset_ms,
            old_calibration=previous_calibration,
        )
        self._refresh_sync_action_buttons()
        return updated or source_index is not None

    def _on_auto_sync_cancel_requested(self, entry: TrackEntry) -> None:
        if entry.track_type not in {"audio", "subtitle"}:
            return
        if not self._track_inherits_source_sync(entry):
            # Synchro propre à la piste : la source n'est pas touchée ; la piste suit de nouveau sa source, sauf un
            # sous-titre image d'une source à coupes ou cadence (refusé au lancement) : position 0 ms propre.
            if self._bitmap_cannot_follow_source(entry):
                from core.workflows.sync_ownership import SYNC_OWN_USER, own_track_payload

                self._forget_track_link(entry.entry_id)
                own_track_payload(entry, SyncCalibration.linear(0), SYNC_OWN_USER)
                self._track_table.update_time_shift(entry.entry_id, 0)
                self._auto_sync_entry_ids.discard(entry.entry_id)
            else:
                self._release_track_sync(entry)
            self._propagate_sync(set(), {entry.entry_id})
            self._track_table.refresh_all_entries_info()
            self._refresh_sync_action_buttons()
            self.log_message.emit("INFO", translate_text(
                "Synchronisation annulée pour la piste #{idx}.", idx=entry.mkv_tid,
            ))
            self._rebuild_preview()
            self._emit_signals()
            return
        source_index = self._source_index_for_file_id(entry.file_id)
        source_calibration = (
            self._workflow_options.get("sync_calibrations", {}).get(str(source_index))
            if source_index is not None else None
        )
        calibration = (source_calibration or entry.sync_calibration
                       if self._track_inherits_source_sync(entry) else entry.sync_calibration)
        if effective_calibration(calibration) is not None:
            self._cancel_source_calibration(entry, source_index)
            return
        selected_source_index = self._chapter_panel.selected_source_index()
        old_chapter_offset_ms = self._chapter_sync_offset_ms_for_index(source_index)
        if not self._track_table.update_time_shift(entry.entry_id, 0):
            return

        inherited = self._track_inherits_source_sync(entry)
        if inherited and source_index is not None:
            self._detach_linear_source_calibration(entry.file_id, {entry.entry_id})
            self._workflow_options.get("sync_calibrations", {}).pop(str(source_index), None)
        entry.sync_calibration = None

        self._auto_sync_entry_ids.discard(entry.entry_id)
        remaining = self._workflow_options.get("sync_calibrations", {}).get(str(source_index))
        if not self._file_has_shifted_timeline_tracks(entry.file_id) and projected_calibration(remaining) is None:
            self._source_sync_offsets_ms.pop(entry.file_id, None)
            self._release_source_sync(entry.file_id)
            self._chapter_sync_cancelled_source_ids.discard(entry.file_id)
            self._update_chapters_from_sources()
            new_chapter_offset_ms = self._chapter_sync_offset_ms_for_index(source_index)
            self._sync_selected_chapters_after_source_offset_change(
                source_index,
                selected_source_index,
                old_chapter_offset_ms,
                new_chapter_offset_ms,
            )
        else:
            if (inherited and any(scope == entry.file_id for _e, _r, scope in self._cadence_pending.values())):
                # Conversion commune encore à trancher : la piste annulée en reste hors (synchro propre
                # nulle), sinon le résultat lui rendrait le décalage et la conversion de sa source.
                self._own_sync_entry_ids.add(entry.entry_id)
                entry.sync_own = "user"
                entry.sync_calibration = SyncCalibration.linear(0).to_dict()
            # Les autres pistes de la source restent synchronisées ; celles qui suivent cette piste suivent.
            self._propagate_sync(set(), {entry.entry_id})
        self._sync_entry_calibrations()
        self._track_table.refresh_all_entries_info()
        self._refresh_sync_action_buttons()
        self.log_message.emit(
            "INFO",
            translate_text(
                "Synchronisation annulée pour la piste #{idx}.",
                idx=entry.mkv_tid,
            ),
        )
        self._rebuild_preview()
        self._emit_signals()

    def _cancel_source_calibration(self, entry: TrackEntry, source_index: int | None) -> None:
        """Calibration à coupures ou cadence : commune aux pistes de la source, annulée pour toutes.

        Une seule piste ne peut pas la quitter : ses voisines garderaient leur décalage de
        départ sans leurs coupures, sans que rien ne le signale.
        """
        previous = self._chapter_sync_calibration_for_index(source_index)
        if source_index is not None and "sync_calibrations" in self._workflow_options:
            self._workflow_options["sync_calibrations"].pop(str(source_index), None)
        self._release_source_policy(entry.file_id)
        affected = [
            track for track in self._track_table.current_tracks()
            if track.file_id == entry.file_id and track.track_type in {"audio", "subtitle"}
            and self._track_inherits_source_sync(track)
            and (int(track.time_shift_ms or 0) != 0 or track.sync_calibration)
        ]
        for track in affected:
            track.sync_calibration = None
        # Conversion annulée : l'analyse de sa méthode « auto » n'est plus attendue.
        self._drop_cadence_analyses(file_id=entry.file_id)
        self.ready_changed.emit(self._has_ready_files())
        self._apply_source_sync_offset(entry.file_id, 0, previous_calibration=previous)
        self._release_source_sync(entry.file_id)
        self._sync_entry_calibrations()
        self._track_table.refresh_all_entries_info()
        self._refresh_sync_action_buttons()
        source = self._find_source(entry.file_id)
        self.log_message.emit(
            "INFO",
            translate_text(
                "Synchronisation annulée pour toute la source « {src} » (pistes {tracks}) : "
                "ses coupures ou sa conversion de cadence valent pour toutes ses pistes.",
                src=source.path.name if source is not None else entry.file_id,
                tracks=", ".join(f"#{track.mkv_tid}" for track in affected) or f"#{entry.mkv_tid}",
            ),
        )
        self._rebuild_preview()
        self._emit_signals()

    def _on_chapter_sync_cancel_requested(self) -> None:
        source_index = self._chapter_panel.selected_source_index()
        if not self._chapter_sync_is_active_for_index(source_index):
            return
        assert source_index is not None
        old_chapter_offset_ms = self._chapter_sync_offset_ms_for_index(source_index)
        old_calibration = self._chapter_sync_calibration_for_index(source_index)
        source_id = self._source_files[source_index].id
        self._chapter_sync_cancelled_source_ids.add(source_id)
        self._update_chapters_from_sources()
        self._sync_selected_chapters_after_source_offset_change(
            source_index,
            source_index,
            old_chapter_offset_ms,
            0,
            old_calibration=old_calibration,
            new_calibration=None,
        )
        self._refresh_sync_action_buttons()
        self.log_message.emit("INFO", translate_text("Synchronisation des chapitres annulée."))
        self._rebuild_preview()
        self._emit_signals()

    def _on_global_sync_cancel_requested(self) -> None:
        selected_source_index = self._chapter_panel.selected_source_index()
        old_chapter_offset_ms = self._chapter_sync_offset_ms_for_index(selected_source_index)
        old_calibration = self._chapter_sync_calibration_for_index(selected_source_index)
        for entry in self._track_table.current_tracks():
            # Synchros propres aux pistes (sous-titres hors miroir) comprises.
            entry.sync_calibration = None
            if int(entry.time_shift_ms or 0) != 0:
                self._track_table.update_time_shift(entry.entry_id, 0)
        self._source_sync_offsets_ms.clear()
        self._sync_links.clear()
        self._subtitle_sync_sources.clear()
        self._auto_sync_entry_ids.clear()
        self._own_sync_entry_ids.clear()
        self._release_policy_offsets()
        self._track_sync_links.clear()
        self._audio_sync_results.clear()
        self._chapter_sync_cancelled_source_ids.clear()
        self._cadence_declined_source_ids.clear()
        self._drop_cadence_analyses()
        self._cadence_frozen_references.clear()
        if "sync_calibrations" in self._workflow_options:
            self._workflow_options["sync_calibrations"].clear()
        self._sync_entry_calibrations()
        self._track_table.refresh_all_entries_info()
        self._update_chapters_from_sources()
        self._sync_selected_chapters_after_source_offset_change(
            selected_source_index,
            selected_source_index,
            old_chapter_offset_ms,
            0,
            old_calibration=old_calibration,
            new_calibration=None,
        )
        self._refresh_sync_action_buttons()
        self.log_message.emit("INFO", translate_text("Toutes les synchronisations ont été annulées."))
        self._rebuild_preview()
        self._emit_signals()

    def _last_audio_sync_reference(self, entry: TrackEntry) -> TrackEntry | None:
        """Référence de la dernière synchro automatique de la piste, si elle est toujours chargée."""
        reference_id = self._audio_sync_results.get(entry.entry_id, ("", False))[0]
        return next(
            (track for track in self._track_table.current_tracks() if reference_id and track.entry_id == reference_id),
            None,
        )

    def _on_audio_deep_sync_requested(self, entry: TrackEntry) -> None:
        """Analyse approfondie forcée ; reprend la référence de la synchro précédente."""
        self._on_audio_sync_requested(entry, deep=True, reference_entry=self._last_audio_sync_reference(entry))

    def _source_cadence(self, reference: TrackEntry, target: TrackEntry):
        """Écart de cadence vidéo PAL ↔ cinéma entre les sources des deux pistes."""
        from core.workflows.cadence import detect_cadence_from_metadata

        def frame_rate(entry: TrackEntry):
            source = self._find_source(entry.file_id)
            videos = source.info.video_tracks if source is not None and source.info is not None else []
            return next((video.frame_rate for video in videos if video.frame_rate), None)

        return detect_cadence_from_metadata(frame_rate(reference), frame_rate(target))

    def _audio_sync_cadence(self, reference: TrackEntry, target: TrackEntry):
        """Écart de cadence vidéo entre les deux sources (réglage « appliquer automatiquement »)."""
        if not bool(getattr(self._config, "sync_cadence_auto_apply", True)):
            return None
        return self._source_cadence(reference, target)

    def _warn_offset_without_cadence(self, entry: TrackEntry) -> None:
        """Décalage saisi sur une source dont la vidéo n'a pas la cadence de la vidéo de sortie :
        seul, il dérive au fil du film ; la conversion se règle dans le Synchro Studio."""
        output_video = next((track for track in self._track_table.current_tracks()
                             if track.track_type == "video" and track.enabled), None)
        if output_video is None or output_video.file_id == entry.file_id:
            return
        mismatch = self._source_cadence(output_video, entry)
        if mismatch is None:
            return
        self.log_message.emit("WARN", translate_text(
            "Piste #{idx} : cadence vidéo de sa source différente de la vidéo de sortie ({description}). "
            "Un décalage seul dérive au fil du film : régler la conversion de cadence dans le Synchro Studio.",
            idx=entry.mkv_tid, description=mismatch.description,
        ))

    def _negligible_sync_offset(self, offset_ms: int, calibration: SyncCalibration | None,
                                entry: TrackEntry | None) -> bool:
        """Décalage constant ≤ 5 ms : synchro non appliquée, consigné au journal."""
        if effective_calibration(calibration) is not None:
            # Coupures ou conversion de cadence : la piste doit être réécrite.
            return False
        if abs(int(offset_ms)) > NEGLIGIBLE_SYNC_MS:
            return False
        self.log_message.emit(
            "INFO",
            translate_text(
                "Décalage mesuré {offset} ms (≤ {limit} ms) : synchronisation non appliquée, piste #{idx} non modifiée. "
                "Ajuster manuellement dans le Synchro Studio si souhaité.",
                offset=f"{int(offset_ms):+d}",
                limit=NEGLIGIBLE_SYNC_MS,
                idx=entry.mkv_tid if entry is not None else "?",
            ),
        )
        return True

    def _on_audio_sync_requested(
        self,
        entry: TrackEntry,
        *,
        deep: bool = False,
        reference_entry: TrackEntry | None = None,
    ) -> None:
        """Vérification rapide (bascule seule vers l'analyse continue) ; `deep` impose l'analyse continue."""
        if not self._can_start_auxiliary_operation():
            return
        if entry.track_type != "audio":
            return
        target_family = self._audio_sync_family(entry)
        if target_family is None:
            self.log_message.emit("ERROR", "impossible d'utiliser la synchronisation améliorée")
            return

        reference_reused = reference_entry is not None
        if reference_entry is None:
            choices = self._audio_sync_reference_choices(entry)
            if not choices:
                self.log_message.emit("ERROR", "impossible d'utiliser la synchronisation améliorée")
                return

            dialog = _AudioSyncReferenceDialog(
                choices, selected=self._preselected_reference(entry, choices), parent=self,
            )
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            reference_entry = dialog.selected_entry()
            if reference_entry is None:
                return
        self._remember_reference(entry, reference_entry)
        if target_family == "stereo" and not reference_reused:
            QMessageBox.warning(
                self,
                translate_text("Synchronisation stéréo"),
                translate_text(
                    "La synchronisation stéréo n'est ni précise ni conseillée. "
                    "Elle cherche de gros marqueurs sonores sur le même côté, "
                    "mais le résultat doit être vérifié."
                ),
            )

        measured_entry = self._audio_sync_measure_entry(entry, reference_entry)
        reference = self._audio_sync_track(reference_entry)
        target = self._audio_sync_track(measured_entry)
        if reference is None or target is None:
            self.log_message.emit("ERROR", "impossible d'utiliser la synchronisation améliorée")
            return

        start_label = translate_text(
            "Synchronisation audio approfondie : piste #{target} vs référence #{reference}…"
            if deep
            else "Synchronisation audio améliorée : piste #{target} vs référence #{reference}…",
            target=entry.mkv_tid,
            reference=reference_entry.mkv_tid,
        )
        self.log_message.emit("INFO", start_label)
        self.audio_sync_started.emit({"label": start_label})
        if measured_entry is not entry:
            self.log_message.emit("INFO", translate_text(
                "Analyse sur la piste #{measured} ({language}) de la même source, langue de la référence : "
                "la synchro vaut pour toutes les pistes de la source.",
                measured=measured_entry.mkv_tid, language=measured_entry.language,
            ))
        quick_check = not deep and bool(getattr(self._config, "sync_quick_audio_check", True))
        cadence_mismatch = self._audio_sync_cadence(reference_entry, entry)
        acoustic_cadence = bool(getattr(self._config, "sync_cadence_auto_apply", True))
        cadence_method = str(getattr(self._config, "sync_cadence_audio_method", "auto") or "auto")
        if cadence_mismatch is not None:
            self.log_message.emit("INFO", translate_text(
                "Différence de cadence détectée : {description} — méthode audio : {method}.",
                description=cadence_mismatch.description, method=cadence_method,
            ))

        target_entry_id = entry.entry_id
        reference_entry_id = reference_entry.entry_id

        def _task() -> None:
            try:
                from core.workflows.audio_sync_scan import AudioSyncScanner
                scanner = AudioSyncScanner(
                    ffmpeg=self._config.tool_ffmpeg,
                    ffprobe=self._config.tool_ffprobe,
                    cancel_event=self._scan_cancel,
                    quick_check=quick_check,
                )
                calibration = scanner.scan(
                    reference,
                    target,
                    detect_cuts=True,
                    cadence_mismatch=cadence_mismatch,
                    cadence_audio_method=cadence_method,
                    acoustic_cadence=acoustic_cadence,
                    log=lambda msg: self.log_message.emit("INFO", f"Analyse acoustique : {msg}"),
                    warn=lambda msg, **_fields: self.log_message.emit("WARN", f"Analyse acoustique : {msg}"),
                )
                self._audio_sync_done.emit(
                    target_entry_id,
                    reference_entry_id,
                    round(calibration.segments[0].shift_ms),
                    calibration.confidence,
                    calibration,
                )
            except AudioSyncReviewRequired as exc:
                self._audio_sync_review.emit(
                    target_entry_id, reference_entry_id, exc.calibration, exc.output_ranges_ms(), exc,
                )
            except Exception as exc:
                self._audio_sync_error.emit(target_entry_id, str(exc))

        self._executor.submit(_task)

    def _measured_reference_id(self, entry_id: str, reference_entry_id: str) -> str | None:
        """Référence d'une mesure terminée. Retirée pendant l'analyse (variante) : la piste de la chaîne des
        remplacements que suit le lien de la source mesurée (même retirée : position de sa source), sinon
        la première équivalente encore chargée dont la position ne découle ni de la source mesurée ni de
        la piste mesurée (une piste à synchro propre la rejoint) ; None : aucune, la mesure (relative à
        elle) n'a plus de position à laquelle se rapporter."""
        tracks = {track.entry_id: track for track in self._track_table.current_tracks()}
        if not reference_entry_id or reference_entry_id in tracks:
            return reference_entry_id
        target = tracks.get(entry_id)
        link = self._sync_links.get(target.file_id) if target is not None else None
        chain: list[str] = []
        queue = list(self._removed_reference_equivalents.get(reference_entry_id, []))
        seen = {reference_entry_id}
        while queue:
            candidate_id = queue.pop(0)
            if candidate_id in seen:
                continue
            seen.add(candidate_id)
            if candidate_id in tracks:
                chain.append(candidate_id)
            else:
                # Remplaçante retirée à son tour : ses propres équivalentes.
                queue.extend(self._removed_reference_equivalents.get(candidate_id, []))
        kept = self._removed_reference_tracks.get(link.reference_entry_id) if link is not None else None
        if (link is not None and target is not None and kept is not None and link.reference_entry_id in seen
                and not self._track_depends_on(kept, target.file_id, entry_id=target.entry_id)):
            # Le lien de la source mesurée suit encore une piste retirée de la chaîne (position de sa
            # source) : la mesure s'y rapporte, comme lui.
            return link.reference_entry_id
        if link is not None and link.reference_entry_id in chain:
            # Remplaçante que suit désormais le lien de la source mesurée : retenue d'abord.
            chain.remove(link.reference_entry_id)
            chain.insert(0, link.reference_entry_id)
        return next((
            candidate_id for candidate_id in chain
            if target is None or tracks[candidate_id].file_id == target.file_id
            or not self._track_depends_on(tracks[candidate_id], target.file_id, entry_id=target.entry_id)
        ), None)

    def _discard_orphan_measure(self, entry_id: str, reference_entry_id: str) -> str | None:
        """Référence de la mesure (`_measured_reference_id`) ; aucune : résultat écarté, journalisé."""
        reference_id = self._measured_reference_id(entry_id, reference_entry_id)
        if reference_id is None:
            self.log_message.emit("WARN", translate_text(
                "Piste de référence retirée pendant l'analyse : résultat écarté, synchro inchangée.",
            ))
        return reference_id

    def _apply_measured_sync(self, entry_id: str, reference_entry_id: str, offset_ms: int, calibration: object,
                             measured_kind: str = "audio"):
        """Préambule commun des synchros mesurées (audio, sous-titres).

        Retourne (pistes par identifiant, piste cible, synchro de la cible sur la sortie,
        source de référence libérée d'une boucle ou "").
        """
        tracks_by_id = {track.entry_id: track for track in self._track_table.current_tracks()}
        target_entry = tracks_by_id.get(entry_id)
        # Référence retirée que le lien suit encore (`_measured_reference_id`) : position de sa source.
        reference_entry = (tracks_by_id.get(reference_entry_id) or self._removed_reference_tracks.get(reference_entry_id)
                           if reference_entry_id else None)
        measured: SyncCalibration | None = None
        if isinstance(calibration, SyncCalibration):
            measured = calibration
        elif isinstance(calibration, dict):
            try:
                measured = SyncCalibration.from_dict(calibration)
            except ValueError:
                measured = None
        measured = measured or SyncCalibration.linear(offset_ms)
        if target_entry is None:
            return tracks_by_id, None, measured, ""
        result, released = self._link_measured_sync(target_entry.file_id, reference_entry, measured, measured_kind)
        return tracks_by_id, target_entry, result, released

    def _on_audio_sync_done(
        self,
        entry_id: str,
        reference_entry_id: str,
        offset_ms: int,
        confidence: float,
        calibration: object = None,
    ) -> None:
        resolved_reference = self._discard_orphan_measure(entry_id, reference_entry_id)
        if resolved_reference is None:
            self.audio_sync_finished.emit(False, {"entry_id": entry_id})
            return
        reference_entry_id = resolved_reference
        try:
            rejoined = entry_id in self._own_sync_entry_ids
            if rejoined:
                # Synchro propre : la mesure vaut pour toute la source, que la piste rejoint.
                self._own_sync_entry_ids.discard(entry_id)
                self._forget_track_link(entry_id)
                own = next((track for track in self._track_table.current_tracks() if track.entry_id == entry_id), None)
                self.log_message.emit("INFO", translate_text(
                    "Nouvelle synchro audio de la piste #{idx} : sa synchro propre est remplacée, "
                    "elle suit de nouveau sa source.",
                    idx=own.mkv_tid if own is not None else "?",
                ))
            tracks_by_id, target_entry, cal_obj, released = self._apply_measured_sync(
                entry_id, reference_entry_id, offset_ms, calibration,
            )
            target_file_id = target_entry.file_id if target_entry is not None else ""
            offset_ms = round(cal_obj.segments[0].shift_ms)

            # Le décalage vaut pour toute la source : un nouveau résultat remplace l'état précédent.
            for other_id in [
                other_id for other_id in self._audio_sync_results
                if (track := tracks_by_id.get(other_id)) is not None and track.file_id == target_file_id
            ]:
                self._audio_sync_results.pop(other_id, None)
            quick_check = cal_obj.quick_check
            link = self._sync_links.get(target_file_id)
            # Conversion de la cible elle-même : celle de sa référence, composée, n'y compte pas.
            measured = link.relative if link is not None else cal_obj
            if measured.cadence_mismatch is not None:
                # Nouvelle analyse avec conversion : un refus antérieur dans le studio ne vaut plus.
                self._cadence_declined_source_ids.discard(target_file_id)
            negligible = self._negligible_sync_offset(offset_ms, cal_obj, target_entry)
            if negligible:
                offset_ms = 0
            else:
                self._audio_sync_results[entry_id] = (reference_entry_id, quick_check)

            if self._set_source_calibration(target_file_id, cal_obj, negligible=negligible) or rejoined:
                self._track_table.refresh_all_entries_info()
                offset_label = f"{int(offset_ms):+d}"
                confidence_label = f"{float(confidence):.2f}"
                if negligible:
                    pass
                elif cal_obj is not None and len(cal_obj.segments) > 1:
                    cuts_count = len(cal_obj.segments) - 1
                    self.log_message.emit(
                        "OK",
                        translate_text(
                            "Synchronisation audio multi-segments appliquée : {count} coupure(s) détectée(s), départ {offset} ms (confiance {confidence}).",
                            count=cuts_count,
                            offset=offset_label,
                            confidence=confidence_label,
                        ),
                    )
                    for line in cal_obj.summary_lines():
                        self.log_message.emit("INFO", f"  • {line}")
                elif quick_check:
                    self.log_message.emit(
                        "OK",
                        translate_text(
                            "Synchronisation audio appliquée (vérification rapide) : {offset} ms (confiance {confidence}).",
                            offset=offset_label,
                            confidence=confidence_label,
                        ),
                    )
                    self.log_message.emit(
                        "INFO",
                        translate_text(
                            "Analyse continue des pistes possible : Synchro Studio → « Synchro approfondie »."
                        ),
                    )
                else:
                    self.log_message.emit(
                        "OK",
                        translate_text(
                            "Synchronisation audio améliorée appliquée : {offset} ms (confiance {confidence}).",
                            offset=offset_label,
                            confidence=confidence_label,
                        ),
                    )
                mismatch = getattr(cal_obj, "cadence_mismatch", None)
                if not negligible and mismatch is not None and effective_calibration(cal_obj) is not None:
                    self.log_message.emit("INFO", translate_text(
                        "Conversion de cadence appliquée : {description} (méthode {method}).",
                        description=mismatch.description,
                        method=getattr(cal_obj, "cadence_audio_method", "") or "auto",
                    ))
                self._propagate_sync({target_file_id, released})
                self._rebuild_preview()
                self._emit_signals()
            if target_entry is not None and not negligible:
                # Relecture validée en « Auto » avant la fin de l'analyse du studio : méthode à trancher.
                self._schedule_cadence_method(target_entry, tracks_by_id.get(reference_entry_id))
        finally:
            self.audio_sync_finished.emit(True, {"entry_id": entry_id})


    def _proposed_sync(self, target: TrackEntry, reference: TrackEntry, measured: SyncCalibration) -> SyncCalibration:
        """Synchro qui sera appliquée pour une mesure face à `reference` (sans rien modifier) :
        position de la référence composée, sauf boucle (sa synchro sera retirée)."""
        if reference.file_id == target.file_id:
            return measured
        # Boucle jugée comme à l'application : sous-titre à synchro propre → dépendance envers la piste elle-même
        # (`_apply_track_only_sync`) ; sinon (héritière, audio propre qui rejoint sa source) → envers sa source
        # (`_link_measured_sync`).
        inherits = self._track_inherits_source_sync(target)
        if target.is_subtitle and not inherits:
            loop = self._track_depends_on(reference, entry_id=target.entry_id)
        else:
            # Audio propre : il rejoint d'abord sa source, une référence calée sur lui dépend alors de cette source.
            loop = self._track_depends_on(reference, target.file_id) or (
                not inherits and self._track_depends_on(reference, entry_id=target.entry_id))
        if loop:
            position = self._released_track_position(reference)
            if effective_calibration(position) is None and not position.segments[0].shift_ms:
                return measured
            return compose_calibrations(measured, position)
        return compose_calibrations(measured, self._output_calibration(reference))

    def _released_track_position(self, entry: TrackEntry) -> SyncCalibration:
        """Position de la piste une fois la synchro de sa source retirée : nulle si elle suit sa
        source, composée le long de ses recalages dans son fichier, inchangée sinon (synchro propre)."""
        tracks = {track.entry_id: track for track in self._track_table.current_tracks()}
        relatives: list[SyncCalibration] = []
        seen: set[str] = set()
        current = entry
        while (link := self._track_sync_links.get(current.entry_id)) is not None and current.entry_id not in seen:
            seen.add(current.entry_id)
            reference = tracks.get(link.reference_entry_id)
            if reference is None:
                break
            relatives.append(link.relative)
            current = reference
        if current.entry_id in self._track_sync_links:
            position = self._track_calibration(current)
        elif self._track_inherits_source_sync(current):
            position = SyncCalibration.linear(0)
        else:
            position = self._track_calibration(current)
        for relative in reversed(relatives):
            position = compose_calibrations(relative, position)
        return position

    def _confirm_coherent_sync(self, target: TrackEntry, reference: TrackEntry,
                               calibration: SyncCalibration, ranges_ms, proposal=None) -> str:
        """Synchro proposée : « review » (Synchro Studio), « apply » ou « cancel ».

        `proposal` : `AudioSyncReviewRequired` d'origine (motif « gaps » ou « samples »)."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(translate_text("Synchro à valider"))
        calibration = self._proposed_sync(target, reference, calibration)
        offset = f"{round(calibration.segments[0].shift_ms):+d}"
        if calibration.cuts_count:
            box.setText(translate_text(
                "Synchro proposée : départ {offset} ms, {cuts} coupure(s) (piste #{target}, référence #{reference}).",
                offset=offset, cuts=calibration.cuts_count, target=target.mkv_tid, reference=reference.mkv_tid,
            ))
        else:
            box.setText(translate_text(
                "Synchro proposée : {offset} ms (piste #{target}, référence #{reference}).",
                offset=offset, target=target.mkv_tid, reference=reference.mkv_tid,
            ))
        if getattr(proposal, "kind", "gaps") == "junctions":
            box.setInformativeText(translate_text(
                "{count} jonction(s) sans position sûre (une réplique y serait coupée, retirée ou tombe dans un "
                "silence ajouté) : {zones}. Appliquer directement, ou relire ces zones dans le Synchro Studio avant "
                "de valider.",
                count=len(ranges_ms), zones=format_sync_ranges(ranges_ms),
            ))
        elif getattr(proposal, "kind", "gaps") == "samples":
            measured, total = proposal.windows
            box.setInformativeText(translate_text(
                "Analyse continue sans conclusion (autre langue ou mixages différents) : décalage tiré de "
                "{measured}/{total} mesures ponctuelles concordantes (écart {spread} ms). "
                "Appliquer directement, ou vérifier à l'écoute dans le Synchro Studio avant de valider.",
                measured=measured, total=total, spread=f"{proposal.spread_ms:.0f}",
            ))
        else:
            box.setInformativeText(translate_text(
                "{count} zone(s) sans correspondance acoustique, avec le même décalage de part et d'autre : {zones}. "
                "Appliquer directement, ou relire ces zones dans le Synchro Studio avant de valider.",
                count=len(ranges_ms), zones=format_sync_ranges(ranges_ms),
            ))
        review = box.addButton(translate_text("Relire dans le Synchro Studio"), QMessageBox.ButtonRole.AcceptRole)
        apply = box.addButton(translate_text("Appliquer"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(translate_text("Annuler"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(review)
        box.exec()
        clicked = box.clickedButton()
        return "review" if clicked is review else "apply" if clicked is apply else "cancel"

    def _on_audio_sync_review(self, entry_id: str, reference_entry_id: str,
                              calibration: SyncCalibration, ranges_ms, proposal=None) -> None:
        """Synchro cohérente en partie non vérifiée, ou tirée des seules mesures ponctuelles :
        proposée à l'utilisateur, jamais abandonnée d'office."""
        resolved_reference = self._discard_orphan_measure(entry_id, reference_entry_id)
        if resolved_reference is None:
            self.audio_sync_finished.emit(False, {"entry_id": entry_id})
            return
        reference_entry_id = resolved_reference
        ranges_ms = tuple(ranges_ms)
        zones = format_sync_ranges(ranges_ms)
        tracks_by_id = {track.entry_id: track for track in self._track_table.current_tracks()}
        target = tracks_by_id.get(entry_id)
        reference = tracks_by_id.get(reference_entry_id)
        if getattr(proposal, "kind", "gaps") == "samples":
            measured, total = proposal.windows
            self.log_message.emit("WARN", translate_text(
                "Synchro incertaine à valider : analyse continue sans conclusion, décalage tiré de "
                "{measured}/{total} mesures ponctuelles concordantes (écart {spread} ms).",
                measured=measured, total=total, spread=f"{proposal.spread_ms:.0f}",
            ))
        else:
            self.log_message.emit("WARN", translate_text(
                "Synchro cohérente à valider : {count} zone(s) sans correspondance acoustique, "
                "même décalage de part et d'autre ({zones}).",
                count=len(ranges_ms), zones=zones,
            ))
        if target is None or reference is None:
            self.audio_sync_finished.emit(False, {"entry_id": entry_id})
            return
        choice = self._confirm_coherent_sync(target, reference, calibration, ranges_ms, proposal)
        if choice == "apply":
            self.log_message.emit("INFO", translate_text(
                "Synchro validée par l'utilisateur, sans relecture des zones ({zones}).", zones=zones,
            ))
            self._on_audio_sync_done(
                entry_id, reference_entry_id, round(calibration.segments[0].shift_ms),
                calibration.confidence, calibration,
            )
            return
        if choice == "review":
            self._review_sync_proposal(target, reference, calibration, ranges_ms)
            return
        self._log_sync_proposal_dropped(target)
        self.audio_sync_finished.emit(False, {"entry_id": entry_id})

    @staticmethod
    def _subtitle_element_count(source, entry: TrackEntry) -> int | None:
        """Nombre d'éléments d'une piste de sous-titres d'après l'inspection de sa source (``None`` sinon)."""
        from core.subtitles.cues import subtitle_element_count

        info = getattr(source, "info", None)
        if info is None or entry.track_type != "subtitle":
            return None
        return subtitle_element_count(info, int(entry.mkv_tid))

    def _sync_studio_dialog(self, entry: TrackEntry, target_source, reference_entry: TrackEntry | None,
                            reference_source, calibration, *, quick_validated: bool = False,
                            review_ranges_ms: tuple[tuple[float, float], ...] = (), review_kind: str = "gaps",
                            review_details: str = ""):
        """Synchro Studio d'une piste face à sa référence (ouvert à la main ou relecture d'une proposition ;
        ``review_kind`` : « junctions » pour une mesure de sous-titres)."""
        from ui.panels.remux_panel.widgets.sync_studio_dialog import SyncStudioDialog

        # Piste recalée seule (référence du même fichier, synchro propre) : l'analyse porte sur elle.
        analysed = (
            self._audio_sync_measure_entry(entry, reference_entry)
            if entry.track_type == "audio" and reference_entry is not None and reference_entry.track_type == "audio"
            and reference_entry.file_id != entry.file_id and self._track_inherits_source_sync(entry)
            else entry
        )
        return SyncStudioDialog(
            target_entry=entry,
            target_source_path=target_source.path,
            target_stream_index=int(entry.mkv_tid),
            reference_entry=reference_entry,
            reference_source_path=reference_source.path if reference_source else None,
            reference_stream_index=int(reference_entry.mkv_tid) if reference_entry else None,
            calibration=calibration,
            ffmpeg_bin=self._config.tool_ffmpeg,
            ffprobe_bin=self._config.tool_ffprobe,
            parent=self,
            quick_validated=quick_validated,
            review_ranges_ms=review_ranges_ms,
            review_kind=review_kind,
            review_details=review_details,
            # Sans calibration à cadence : conversion d'après les vidéos, réglable dans le studio ;
            # cochée d'office sauf réglage désactivé ou refus antérieur pour cette source.
            cadence_hint=self._source_cadence(reference_entry, entry) if reference_entry is not None else None,
            cadence_audio_method=str(getattr(self._config, "sync_cadence_audio_method", "auto") or "auto"),
            apply_cadence_hint=(bool(getattr(self._config, "sync_cadence_auto_apply", True))
                                and entry.file_id not in self._cadence_declined_source_ids),
            cadence_declined=entry.file_id in self._cadence_declined_source_ids,
            analysis_stream_index=int(analysed.mkv_tid),
            # Référence du même fichier : les vidéos ne disent rien de la cadence des pistes (VF issue
            # d'un master PAL) ; conversion au choix, décochée.
            cadence_choices=(manual_cadence_choices()
                             if reference_entry is not None and reference_entry.file_id == entry.file_id
                             else ()),
            cue_cache=self._cue_cache,
            target_element_count=self._subtitle_element_count(target_source, entry),
            reference_element_count=(self._subtitle_element_count(reference_source, reference_entry)
                                     if reference_entry is not None else None),
        )

    def _note_cadence_choice(self, file_id: str, dialog, calibration: SyncCalibration) -> None:
        """Studio validé (ouverture manuelle ou relecture) : conversion proposée décochée mémorisée
        pour la source, plus recochée d'office ; validée avec conversion, le refus est oublié."""
        if getattr(dialog, "cadence_declined", False):
            self._cadence_declined_source_ids.add(file_id)
        elif calibration.cadence_mismatch is not None:
            self._cadence_declined_source_ids.discard(file_id)

    def _log_sync_reviewed(self, ranges_ms) -> None:
        self.log_message.emit("INFO", translate_text(
            "Synchro validée par l'utilisateur après relecture dans le Synchro Studio ({zones}).",
            zones=format_sync_ranges(ranges_ms),
        ))

    def _log_sync_proposal_dropped(self, target: TrackEntry) -> None:
        self.log_message.emit("INFO", translate_text(
            "Synchro proposée non appliquée : piste #{idx} inchangée.", idx=target.mkv_tid,
        ))

    def _review_sync_proposal(self, target: TrackEntry, reference: TrackEntry,
                              calibration: SyncCalibration, ranges_ms: tuple[tuple[float, float], ...], *,
                              subtitle: bool = False, review_details: str = "") -> None:
        """Relecture d'une synchro proposée dans le Synchro Studio, au sein de l'opération de synchro.

        Validée, elle est appliquée comme « Appliquer » (`_on_audio_sync_done`, ou `_on_subtitle_sync_done` pour
        une mesure de sous-titres : même lien à la référence, résultat enregistré) ; sinon la piste reste inchangée.
        """
        finished = self.subtitle_sync_finished if subtitle else self.audio_sync_finished
        apply = self._on_subtitle_sync_done if subtitle else self._on_audio_sync_done
        applied = False
        try:
            target_source = self._find_source(target.file_id)
            reference_source = self._find_source(reference.file_id)
            if target_source is None or reference_source is None:
                return
            dialog = self._sync_studio_dialog(
                target, target_source, reference, reference_source, calibration, review_ranges_ms=ranges_ms,
                review_kind="junctions" if subtitle else "gaps", review_details=review_details,
            )
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            new_calibration, new_offset = dialog.result_calibration()
            if reference.file_id != target.file_id and self._track_inherits_source_sync(target):
                # Refus de conversion propre à la synchro de la source, comme à l'ouverture manuelle.
                self._note_cadence_choice(target.file_id, dialog, new_calibration)
            self._log_sync_reviewed(ranges_ms)
            applied = True
            apply(
                target.entry_id, reference.entry_id, int(new_offset), float(new_calibration.confidence), new_calibration,
            )
        finally:
            if not applied:
                self._log_sync_proposal_dropped(target)
                finished.emit(False, {"entry_id": target.entry_id})

    def _on_audio_sync_error(self, _entry_id: str, detail: str) -> None:
        try:
            self.log_message.emit("ERROR", "impossible d'utiliser la synchronisation améliorée")
            if detail:
                self.log_message.emit("ERROR", detail)
        finally:
            self.audio_sync_finished.emit(False, {"entry_id": _entry_id})

    def _on_subtitle_sync_requested(self, entry: TrackEntry) -> None:
        if not self._can_start_auxiliary_operation():
            return
        if entry.track_type != "subtitle":
            return
        from core.workflows.sync_ownership import subtitle_sync_eligible

        # Mesure automatique : cible et référence éligibles seules (phase A : sous-titres texte), comme le Studio.
        if not subtitle_sync_eligible(entry):
            from core.subtitles.cues import IMAGE_CODECS

            codec = str(entry.orig_codec or entry.codec or "").lower()
            self.log_message.emit("WARN", translate_text(
                "Sous-titre bitmap non pris en charge par la synchro automatique.") if codec in IMAGE_CODECS
                else translate_text("Sous-titre « {codec} » non pris en charge par la synchro automatique.",
                                    codec=codec or "?"))
            return
        choices = [(label, ref) for label, ref in self._subtitle_sync_reference_choices(entry)
                   if subtitle_sync_eligible(ref)]
        if not choices:
            self.log_message.emit(
                "ERROR",
                translate_text("Aucune piste de référence compatible trouvée pour la synchronisation des sous-titres."),
            )
            return

        reference_entry: TrackEntry | None = None
        if len(choices) > 1:
            dialog = _AudioSyncReferenceDialog(
                choices,
                title=translate_text("Choisir la référence pour les sous-titres"),
                prompt=translate_text("Choisir la piste de sous-titres de référence."),
                selected=self._preselected_reference(entry, choices),
                parent=self,
            )
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            reference_entry = dialog.selected_entry()
        else:
            reference_entry = choices[0][1]

        if reference_entry is None:
            return
        self._remember_reference(entry, reference_entry)

        target_source = self._find_source(entry.file_id)
        reference_source = self._find_source(reference_entry.file_id)
        if target_source is None or reference_source is None:
            self.log_message.emit("ERROR", "impossible d'utiliser la synchronisation de sous-titres")
            return

        is_ref_sub = reference_entry.track_type == "subtitle"
        label_msg = translate_text(
            "Synchronisation des sous-titres : piste #{target} vs référence #{reference}…",
            target=entry.mkv_tid,
            reference=reference_entry.mkv_tid,
        )
        self.log_message.emit("INFO", label_msg)
        self.subtitle_sync_started.emit({"label": label_msg})

        target_entry_id = entry.entry_id
        reference_entry_id = reference_entry.entry_id
        target_tid = int(entry.mkv_tid)
        ref_tid = int(reference_entry.mkv_tid)
        tgt_path = target_source.path
        ref_path = reference_source.path
        from core.subtitles.match import CadenceOptions
        from core.workflows.subtitle_sync_scan import SubtitleTrackInfo

        # Conversion d'après les vidéos : candidate, imposée si la conversion automatique est active (sauf refus
        # mémorisé pour la source).
        video = self._source_cadence(reference_entry, entry) if is_ref_sub else None
        declined = entry.file_id in self._cadence_declined_source_ids
        auto = bool(getattr(self._config, "sync_cadence_auto_apply", True)) and not declined
        # Refus mémorisé : aucune conversion essayée, rapport des vidéos connu ou non (comme le Synchro Studio).
        cadence = (CadenceOptions(refused=True) if declined
                   else CadenceOptions(video=video, video_auto=auto and video is not None))
        cadence_method = str(getattr(self._config, "sync_cadence_audio_method", "auto") or "auto")
        reference_info = (SubtitleTrackInfo.of(reference_entry, element_count=self._subtitle_element_count(
            reference_source, reference_entry)) if is_ref_sub else None)
        target_info = SubtitleTrackInfo.of(entry, element_count=self._subtitle_element_count(target_source, entry))

        def _task() -> None:
            try:
                from core.workflows.subtitle_sync_scan import (
                    SubtitleSyncReviewRequired, SubtitleSyncScanner, with_cadence_method,
                )
                scanner = SubtitleSyncScanner(
                    ffmpeg=self._config.tool_ffmpeg,
                    ffprobe=self._config.tool_ffprobe,
                    cancel_event=self._scan_cancel,
                )
                try:
                    measurement = scanner.measure(
                        ref_path, ref_tid, tgt_path, target_tid,
                        reference=reference_info, target=target_info, is_ref_sub=is_ref_sub, detect_cuts=True,
                        cadence=cadence if is_ref_sub else None, accept_review=False, cache=self._cue_cache,
                        log=lambda msg: self.log_message.emit("INFO", f"Analyse sous-titres : {msg}"),
                    )
                except SubtitleSyncReviewRequired as exc:
                    # Jonction sans position sûre : proposée à l'utilisateur (« Synchro à valider ») ; autres
                    # avertissements de la mesure (conflit de cadence…) publiés d'abord, comme sans jonction.
                    for warning in exc.measurement.warnings:
                        self.log_message.emit("WARN", translate_text("Analyse sous-titres : {warning}",
                                                                     warning=translate_text(warning)))
                    self._subtitle_sync_review.emit(
                        target_entry_id, reference_entry_id, with_cadence_method(exc.calibration, cadence_method),
                        exc.output_ranges_ms(), exc,
                    )
                    return
                for warning in measurement.warnings:
                    self.log_message.emit("WARN", translate_text("Analyse sous-titres : {warning}",
                                                                 warning=translate_text(warning)))
                cal = with_cadence_method(measurement.calibration, cadence_method)
                self._subtitle_sync_done.emit(
                    target_entry_id,
                    reference_entry_id,
                    round(cal.segments[0].shift_ms),
                    float(measurement.confidence),
                    cal,
                )
            except Exception as exc:
                self._subtitle_sync_error.emit(target_entry_id, str(exc))

        self._executor.submit(_task)

    def _on_subtitle_sync_done(
        self,
        entry_id: str,
        reference_entry_id: str,
        offset_ms: int,
        confidence: float,
        calibration: object = None,
    ) -> None:
        resolved_reference = self._discard_orphan_measure(entry_id, reference_entry_id)
        if resolved_reference is None:
            self.subtitle_sync_finished.emit(False, {"entry_id": entry_id})
            return
        reference_entry_id = resolved_reference
        try:
            tracks_by_id = {track.entry_id: track for track in self._track_table.current_tracks()}
            target = tracks_by_id.get(entry_id)
            if target is not None and not self._track_inherits_source_sync(target):
                received = calibration if isinstance(calibration, (SyncCalibration, dict)) else None
                measured = projected_calibration(received, "subtitle") or SyncCalibration.linear(offset_ms)
                self._apply_track_only_sync(target, tracks_by_id.get(reference_entry_id), measured,
                                            translate_text("Synchronisation des sous-titres"))
                return
            _tracks_by_id, target_entry, cal_obj, released = self._apply_measured_sync(
                entry_id, reference_entry_id, offset_ms, calibration, measured_kind="subtitle",
            )
            target_file_id = target_entry.file_id if target_entry is not None else ""
            offset_ms = round(cal_obj.segments[0].shift_ms)
            negligible = self._negligible_sync_offset(offset_ms, cal_obj, target_entry)
            if negligible:
                offset_ms = 0
            if self._set_source_calibration(target_file_id, cal_obj, negligible=negligible):
                self._track_table.refresh_all_entries_info()
                offset_label = f"{int(offset_ms):+d}"
                confidence_label = f"{float(confidence):.2f}"
                if negligible:
                    pass
                elif cal_obj is not None and len(cal_obj.segments) > 1:
                    cuts_count = len(cal_obj.segments) - 1
                    self.log_message.emit(
                        "OK",
                        translate_text(
                            "Synchronisation des sous-titres multi-segments appliquée : {count} coupure(s) détectée(s), départ {offset} ms (confiance {confidence}).",
                            count=cuts_count,
                            offset=offset_label,
                            confidence=confidence_label,
                        ),
                    )
                    for line in cal_obj.summary_lines():
                        self.log_message.emit("INFO", f"  • {line}")
                else:
                    self.log_message.emit(
                        "OK",
                        translate_text(
                            "Synchronisation des sous-titres appliquée : {offset} ms (confiance {confidence}).",
                            offset=offset_label,
                            confidence=confidence_label,
                        ),
                    )
                self._propagate_sync({target_file_id, released})
                self._rebuild_preview()
                self._emit_signals()
        finally:
            self.subtitle_sync_finished.emit(True, {"entry_id": entry_id})

    def _on_subtitle_sync_review(self, entry_id: str, reference_entry_id: str,
                                 calibration: SyncCalibration, ranges_ms, proposal=None) -> None:
        """Mesure de sous-titres dont des jonctions n'ont pas de position sûre : proposée à l'utilisateur, appliquée
        par le parcours des sous-titres (piste propre : reste propre ; miroir : synchro de la source, sous-titres
        image selon la politique d'une mesure sous-titre)."""
        resolved_reference = self._discard_orphan_measure(entry_id, reference_entry_id)
        if resolved_reference is None:
            self.subtitle_sync_finished.emit(False, {"entry_id": entry_id})
            return
        reference_entry_id = resolved_reference
        measurement = getattr(proposal, "measurement", None)
        if measurement is not None:
            # Confiance mesurée (celle du repli historique vaut 1,0 dans sa calibration) : journal et Studio.
            calibration = replace(calibration, confidence=float(measurement.confidence))
        ranges_ms = tuple(ranges_ms)
        zones = format_sync_ranges(ranges_ms)
        tracks_by_id = {track.entry_id: track for track in self._track_table.current_tracks()}
        target = tracks_by_id.get(entry_id)
        reference = tracks_by_id.get(reference_entry_id)
        self.log_message.emit("WARN", translate_text(
            "Synchro de sous-titres à valider : {count} jonction(s) sans position sûre ({zones}).",
            count=len(ranges_ms), zones=zones,
        ))
        if target is None or reference is None:
            self.subtitle_sync_finished.emit(False, {"entry_id": entry_id})
            return
        choice = self._confirm_coherent_sync(target, reference, calibration, ranges_ms, proposal)
        if choice == "apply":
            self.log_message.emit("INFO", translate_text(
                "Synchro validée par l'utilisateur, sans relecture des zones ({zones}).", zones=zones,
            ))
            self._on_subtitle_sync_done(
                entry_id, reference_entry_id, round(calibration.segments[0].shift_ms),
                float(calibration.confidence), calibration,
            )
            return
        if choice == "review":
            # Résumé de la mesure et avertissements gardés avec les consignes de relecture du Studio.
            measurement = getattr(proposal, "measurement", None)
            details = "\n".join([
                translate_text("Synchronisation automatique terminée ({offset} ms, confiance {conf}).",
                               offset=f"{measurement.calibration.segments[0].shift_ms:+.1f}",
                               conf=f"{measurement.confidence:.0%}"),
                *(translate_text(str(warning)) for warning in measurement.warnings),
            ]) if measurement is not None else ""
            self._review_sync_proposal(target, reference, calibration, ranges_ms, subtitle=True,
                                       review_details=details)
            return
        self._log_sync_proposal_dropped(target)
        self.subtitle_sync_finished.emit(False, {"entry_id": entry_id})

    def _on_subtitle_sync_error(self, _entry_id: str, detail: str) -> None:
        try:
            self.log_message.emit("ERROR", translate_text("Échec de la synchronisation des sous-titres."))
            if detail:
                self.log_message.emit("ERROR", detail)
        finally:
            self.subtitle_sync_finished.emit(False, {"entry_id": _entry_id})

    def _on_hdr_inspect_requested(self, entry: TrackEntry) -> None:
        source = self._find_source(entry.file_id)
        if source is None:
            self.log_message.emit("WARN", translate_text("Source introuvable pour cette piste."))
            return
        self.hdr_studio_requested.emit(source.path, entry.mkv_tid)

    def _on_sync_studio_requested(self, entry: TrackEntry) -> None:
        if not self._can_start_auxiliary_operation():
            return
        target_source = self._find_source(entry.file_id)
        if target_source is None:
            return

        reference_entry = None
        reference_source = None
        if entry.track_type == "subtitle":
            choices = self._subtitle_sync_reference_choices(entry)
            dialog_title = translate_text("Choisir la référence pour les sous-titres")
            dialog_prompt = translate_text("Choisir la piste de sous-titres de référence.")
        else:
            # Aucune disposition reconnue (mono…) : toutes les pistes audio des autres sources,
            # le studio compare toute piste audio.
            choices = self._audio_sync_reference_choices(entry) or [
                (self._reference_choice_label(ref), ref) for ref in self._track_table.current_tracks()
                if ref.track_type == "audio" and ref.file_id != entry.file_id
            ]
            dialog_title = translate_text("Source de référence")
            dialog_prompt = translate_text("Choisir la piste audio qui servira de référence.")
        # Pistes du même fichier ensuite : la piste y est recalée seule.
        choices = choices + self._same_source_reference_choices(entry)

        last_reference = self._preselected_reference(entry, choices)
        if len(choices) > 1:
            # Toujours au choix (pistes du même fichier comprises), dernière référence présélectionnée.
            dialog_ref = _AudioSyncReferenceDialog(
                choices, title=dialog_title, prompt=dialog_prompt, selected=last_reference, parent=self,
            )
            if dialog_ref.exec() != QDialog.DialogCode.Accepted:
                return
            reference_entry = dialog_ref.selected_entry()
        elif len(choices) == 1:
            reference_entry = choices[0][1]

        if reference_entry is not None:
            reference_source = self._find_source(reference_entry.file_id)

        shown = self._relative_sync_calibration(entry, reference_entry)
        dialog = self._sync_studio_dialog(
            entry, target_source, reference_entry, reference_source, shown,
            quick_validated=self._audio_sync_results.get(entry.entry_id, ("", False))[1],
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            if reference_entry is not None:
                self._remember_reference(entry, reference_entry)
            measured, _relative_offset = dialog.result_calibration()
            if (reference_entry is not None and reference_entry.file_id != entry.file_id
                    and self._track_inherits_source_sync(entry)):
                # Refus d'une conversion d'après les vidéos : propre à la synchro de la source (jamais
                # un recalage dans le fichier ni une synchro propre de la piste seule).
                self._note_cadence_choice(entry.file_id, dialog, measured)
            # Validé sans modification : rien n'est appliqué (une référence à silences ajoutés
            # ne se retraverse pas exactement : instants de silence sans audio d'origine).
            # Conversion proposée puis décochée, décalages intacts : rien non plus.
            unchanged_without_cadence = (
                measured.segments == shown.segments
                and measured.cadence_mismatch is None and shown.cadence_mismatch is None
            )
            # Proposition à relire validée : appliquée même inchangée (nature de la mesure, politique des
            # sous-titres image).
            proposal = bool(getattr(dialog, "review_ranges_ms", ()))
            if (measured is shown or unchanged_without_cadence) and not proposal:
                self.log_message.emit("INFO", translate_text("Synchro Studio : aucune modification, synchro inchangée."))
                return
            if reference_entry is not None and reference_entry.file_id == entry.file_id:
                self._link_track_sync(entry, reference_entry, measured)
                self._apply_track_only_sync(entry, reference_entry, measured, "Synchro Studio", manual=True)
                self._schedule_cadence_method(entry, reference_entry)
                self._finish_studio_proposal(entry, proposal)
                return
            if not self._track_inherits_source_sync(entry):
                self._apply_track_only_sync(entry, reference_entry, measured, "Synchro Studio", manual=True)
                # Synchro relative validée : les vitesses d'une référence convertie s'y annuleraient.
                self._schedule_cadence_method(entry, reference_entry, measured)
                self._finish_studio_proposal(entry, proposal)
                return
            # Synchro réglée face à l'audio d'origine de la référence : même application que les mesures. Cible
            # sous-titre : lien de nature « subtitle » (politique des sous-titres image de la source, lot A3).
            new_calibration, released = self._link_measured_sync(
                entry.file_id, reference_entry, measured, "subtitle" if entry.is_subtitle else "audio")
            self._set_source_calibration(entry.file_id, new_calibration)
            self._propagate_sync({entry.file_id, released})
            mismatch = measured.active_cadence
            if mismatch is not None:
                self.log_message.emit("INFO", translate_text(
                    "Conversion de cadence appliquée : {description} (méthode {method}).",
                    description=mismatch.description, method=measured.cadence_audio_method or "auto",
                ))
                self._schedule_cadence_method(entry, reference_entry)
            new_offset = round(new_calibration.segments[0].shift_ms)
            affected_count = sum(
                1 for track in self._track_table.current_tracks()
                if track.file_id == entry.file_id and track.track_type in {"audio", "subtitle"}
            )
            if entry.track_type == "audio" and reference_entry is not None and entry.entry_id in self._auto_sync_entry_ids:
                self._audio_sync_results[entry.entry_id] = (
                    reference_entry.entry_id, bool(getattr(dialog, "quick_validated", False)),
                )
            self._track_table.refresh_all_entries_info()
            self._rebuild_preview()
            self._emit_signals()

            cuts_info = f" ({new_calibration.cuts_count} coupure(s))" if new_calibration.cuts_count else ""
            self.log_message.emit(
                "OK",
                translate_text(
                    "Synchro Studio : synchronisation appliquée à {count} piste(s) de la source « {src} » ({offset} ms{cuts}).",
                    count=affected_count,
                    src=target_source.path.name,
                    offset=f"{new_offset:+d}",
                    cuts=cuts_info,
                ),
            )
            reviewed = tuple(getattr(dialog, "review_ranges_ms", ()) or ())
            if reviewed:
                self._log_sync_reviewed(reviewed)
            self._finish_studio_proposal(entry, proposal)

    def _finish_studio_proposal(self, entry: TrackEntry, proposal: bool) -> None:
        """Proposition sous-titre validée dans le Synchro Studio : fin signalée comme une validation de proposition
        (``subtitle_sync_finished``, lot A4)."""
        if proposal and entry.is_subtitle:
            self.subtitle_sync_finished.emit(True, {"entry_id": entry.entry_id})


    def _schedule_cadence_method(self, entry: TrackEntry, reference_entry: TrackEntry | None,
                                 relative: SyncCalibration | None = None, *,
                                 measured: TrackEntry | None = None,
                                 frozen_reference: SyncCalibration | None = None) -> bool:
        """Méthode « auto » restée non tranchée (studio validé avant son analyse) : hauteur analysée
        en arrière-plan sur la synchro face à la référence ; résultat périmé → analyse relancée.
        `measured` : piste à analyser imposée (reprise de session : celle mesurée à la sauvegarde).
        `frozen_reference` : position de la référence retirée d'une source détachée (reprise de session).

        Retourne vrai si une analyse est lancée.
        """
        if reference_entry is None or reference_entry.track_type != "audio":
            return False
        # `relative` : synchro relative validée (Studio) ; sinon déduite des positions.
        if relative is None:
            relative = self._relative_sync_calibration(entry, reference_entry)
        if not relative.cadence_method_undecided:
            return False
        # Piste recalée seule (référence du même fichier, synchro propre) : analysée elle-même.
        alone = reference_entry.file_id == entry.file_id or not self._track_inherits_source_sync(entry)
        measured_entry = ((entry if alone else measured or self._audio_sync_measure_entry(entry, reference_entry))
                          if entry.track_type == "audio" else None)
        if measured_entry is None:
            measured_entry = next((
                track for track in self._track_table.current_tracks()
                if track.file_id == entry.file_id and track.track_type == "audio"
                and self._track_inherits_source_sync(track)
            ), None)
        reference = self._audio_sync_track(reference_entry)
        target = self._audio_sync_track(measured_entry) if measured_entry is not None else None
        if reference is None or target is None:
            return False
        entry_id, reference_entry_id = entry.entry_id, reference_entry.entry_id
        # Analyses antérieures de la même synchro (source, ou piste recalée seule) : remplacées.
        scope = f"track:{entry_id}" if alone else entry.file_id
        for previous, (_entry, _reference, file_id) in list(self._cadence_pending.items()):
            if file_id == scope:
                del self._cadence_pending[previous]
        if not alone and measured_entry is not None:
            # Synchro de la source : la piste effectivement mesurée (son décalage porte la décision,
            # la reprise de session repart d'elle).
            entry_id = measured_entry.entry_id
        token = object()
        self._cadence_pending[token] = (entry_id, reference_entry_id, scope)
        # Synchro relative analysée : sauvegardée en session (une synchro détachée ne la redonne pas).
        self._cadence_relatives[token] = relative
        if frozen_reference is not None:
            self._cadence_frozen_references[token] = frozen_reference
        self.ready_changed.emit(self._has_ready_files())

        def _task() -> None:
            try:
                from core.workflows.audio_sync_scan import AudioSyncScanner
                scanner = AudioSyncScanner(self._config.tool_ffmpeg, self._config.tool_ffprobe,
                                           cancel_event=self._scan_cancel)
                resolved = scanner.resolve_cadence_method(
                    reference, target, relative,
                    log=lambda msg: self.log_message.emit("INFO", f"Analyse acoustique : {msg}"),
                )
            except Exception as exc:
                if self._scan_cancel.is_set():
                    # Panneau fermé : méthode laissée « auto », reprise à la restauration de la session.
                    return
                self.log_message.emit("WARN", translate_text(
                    "Analyse de hauteur impossible ({error}) : méthode atempo, hauteur de la piste conservée.",
                    error=str(exc),
                ))
                resolved = replace(relative, cadence_audio_method="atempo", cadence_method_auto=True)
            self._cadence_method_resolved.emit(entry_id, reference_entry_id, relative, resolved, token)

        self._executor.submit(_task)
        return True

    def _resume_cadence_analyses(self) -> None:
        """Session restaurée : méthodes « auto » sauvegardées avant la fin de leur analyse, analysées
        à nouveau (appliquées telles quelles en atempo, elles garderaient une hauteur fausse)."""
        tracks = self._track_table.current_tracks()
        by_id = {track.entry_id: track for track in tracks}
        # Analyses en cours à la sauvegarde : reprises sur leur synchro relative (conversions annulées
        # entre elles comprises).
        restored, self._restored_cadence_analyses = self._restored_cadence_analyses, []
        for entry_id, reference_id, relative, scope, frozen_reference in restored:
            entry, reference = by_id.get(entry_id), by_id.get(reference_id)
            if entry is not None and not scope:
                # Portée absente (sauvegarde antérieure), déduite de la référence sauvegardée : une
                # référence du même fichier n'appartient qu'au recalage de la piste (la synchro d'une
                # source se fait face à un autre fichier), même si la piste s'est détachée depuis ;
                # une piste liée (référence de son fichier) face à un autre fichier : analyse de la
                # source ; détachée sans lien : analyse propre seulement si sa conversion reste à trancher.
                if reference is not None and reference.file_id == entry.file_id:
                    scope = "track"
                elif entry_id in self._track_sync_links:
                    scope = "source"
                elif not self._track_inherits_source_sync(entry):
                    scope = "track" if self._track_calibration(entry).cadence_method_undecided else "source"
                else:
                    scope = "source"
            measured = None
            if entry is not None and scope == "source":
                # Piste mesurée à la sauvegarde : mesurée de nouveau telle quelle, même détachée depuis
                # (une autre piste pourrait trancher autrement) ; le résultat est porté par une piste qui
                # suit la source (la mesurée si elle la suit encore).
                measured = entry
                if not self._track_inherits_source_sync(entry):
                    entry = self._source_audio_track(entry.file_id)
            if entry is not None and reference is not None:
                self._schedule_cadence_method(entry, reference, relative, measured=measured,
                                              frozen_reference=frozen_reference)
        for entry_id, track_link in list(self._track_sync_links.items()):
            # Recalage dans le fichier à méthode « auto » non tranchée : analysé à nouveau (sauf analyse
            # sauvegardée déjà reprise ci-dessus).
            entry, reference = by_id.get(entry_id), by_id.get(track_link.reference_entry_id)
            if (entry is not None and reference is not None and track_link.relative.cadence_method_undecided
                    and not any(scope == f"track:{entry_id}" for _e, _r, scope in self._cadence_pending.values())):
                self._schedule_cadence_method(entry, reference)
        for entry in tracks:
            # Synchro propre sans lien (calée face à une autre source) : face à sa dernière référence.
            if (entry.entry_id in self._track_sync_links or self._track_inherits_source_sync(entry)
                    or not self._track_calibration(entry).cadence_method_undecided
                    or any(scope == f"track:{entry.entry_id}" for _e, _r, scope in self._cadence_pending.values())):
                continue
            if not self._schedule_own_cadence(entry):
                self.log_message.emit("WARN", translate_text(
                    "Méthode de conversion de cadence de la piste #{idx} non tranchée (piste de référence "
                    "introuvable) : atempo, hauteur de la piste conservée.",
                    idx=entry.mkv_tid,
                ))
        for source in self._source_files:
            link = self._sync_links.get(source.id)
            calibration = link.relative if link is not None else self._source_calibration(source.id)
            if (not calibration.cadence_method_undecided
                    or any(scope == source.id for _e, _r, scope in self._cadence_pending.values())):
                continue
            # Piste qui suit la source (une piste recalée seule a sa propre chronologie).
            entry = next((t for t in tracks if t.file_id == source.id and t.track_type == "audio"
                          and self._track_inherits_source_sync(t)), None)
            if entry is None:
                # Sans piste audio qui suit la source, la hauteur n'a pas d'objet.
                continue
            reference = (by_id.get(link.reference_entry_id) if link is not None
                         else self._source_last_reference(source.id))
            if not self._schedule_cadence_method(entry, reference):
                self.log_message.emit("WARN", translate_text(
                    "Méthode de conversion de cadence de « {source} » non tranchée (piste de référence "
                    "introuvable) : atempo, hauteur de la piste conservée.",
                    source=self._source_label(source.id),
                ))

    def cadence_resolution_pending(self) -> bool:
        """Méthode de conversion de cadence en cours d'analyse : traitement à différer."""
        return bool(self._cadence_pending)

    def _drop_cadence_analyses(self, entry_ids: set[str] | None = None, *, file_id: str = "") -> None:
        """Analyses devenues inutiles (piste ou référence retirée, synchros annulées) : le traitement
        ne les attend plus ; leur résultat, à son arrivée, ne trouve rien à appliquer.
        Toutes si `entry_ids` est None et `file_id` vide ; `file_id` : celles de la synchro de cette source."""
        for token, (entry_id, reference_entry_id, analysed_file_id) in list(self._cadence_pending.items()):
            if file_id:
                if analysed_file_id == file_id:
                    del self._cadence_pending[token]
            elif entry_ids is None or entry_id in entry_ids or reference_entry_id in entry_ids:
                del self._cadence_pending[token]

    def _on_cadence_method_resolved(self, _entry_id: str, _reference_entry_id: str,
                                    before: SyncCalibration, resolved: SyncCalibration,
                                    token: object) -> None:
        # Jeton retiré (piste ou référence retirée, synchros annulées, analyse remplacée) : périmé.
        frozen_reference = self._cadence_frozen_references.pop(token, None)
        pending = self._cadence_pending.pop(token, None)
        if pending is None:
            return
        scope = pending[2]
        try:
            # Portée enregistrée au lancement : synchro propre de la piste, ou synchro de sa source.
            # Pistes en cours (rattachées au même flux si une variante a été retirée), pas celles du lancement.
            analysed_id, reference_id = pending[0], pending[1]
            if scope.startswith("track:"):
                self._apply_resolved_track_cadence(analysed_id, reference_id, before, resolved)
            else:
                self._apply_resolved_cadence_method(scope, reference_id, before, resolved, analysed_id,
                                                    frozen_reference=frozen_reference)
        finally:
            self.ready_changed.emit(self._has_ready_files())
            # Analyse retirée des analyses en cours : la session sauvegardée ne doit plus la reprendre,
            # même si son résultat ne change aucune synchro.
            from ui.panels.remux_panel.functions.workflow import mark_dirty
            mark_dirty(self)

    def _apply_resolved_cadence_method(self, file_id: str, reference_entry_id: str,
                                       before: SyncCalibration, resolved: SyncCalibration,
                                       analysed_entry_id: str = "", *,
                                       frozen_reference: SyncCalibration | None = None) -> None:
        """Méthode « auto » de la synchro de la source `file_id` tranchée (analyse faite sur la piste
        `analysed_entry_id` ; `frozen_reference` : position de sa référence retirée)."""
        tracks = {track.entry_id: track for track in self._track_table.current_tracks()}
        reference = tracks.get(reference_entry_id)
        if reference is None or self._find_source(file_id) is None:
            return
        link = self._sync_links.get(file_id)
        if (link is not None and link.reference_entry_id != reference_entry_id
                and (link.reference_entry_id in tracks or reference.file_id != link.reference_file_id)):
            # Synchro désormais faite face à une autre référence : cette analyse ne la concerne plus.
            # Référence du lien retirée (il suit la position de sa source) : l'analyse faite sur une piste
            # du même fichier (même flux, reprise de session) vaut pour lui.
            return
        if link is None:
            self._apply_detached_source_cadence(file_id, reference, before, resolved, analysed_entry_id,
                                                frozen_reference=frozen_reference)
            return
        current = link.relative
        if not current.cadence_method_undecided:
            return
        if current.to_dict() != before.to_dict():
            # Synchro modifiée pendant l'analyse : la fenêtre analysée ne correspond plus ; analyse
            # relancée sur une piste qui suit la source.
            target = next((track for track in tracks.values() if track.file_id == file_id
                           and track.track_type == "audio" and self._track_inherits_source_sync(track)), None)
            if target is not None:
                self._schedule_cadence_method(target, reference)
            return
        if resolved.cadence_audio_method == before.cadence_audio_method:
            return
        method, analysis = resolved.cadence_audio_method, resolved.cadence_pitch_analysis
        applied = self._source_calibration(file_id)
        if link is not None:
            link = replace(link, relative=replace(
                link.relative, cadence_audio_method=method, cadence_pitch_analysis=analysis,
                cadence_method_auto=True,
            ))
            self._sync_links[file_id] = link
            # Hauteur de la référence composée à part : la synchro appliquée est recalculée.
            calibration = compose_calibrations(link.relative, self._reference_calibration(link))
            negligible = (effective_calibration(calibration) is None
                          and abs(round(calibration.segments[0].shift_ms)) <= NEGLIGIBLE_SYNC_MS)
            self._set_source_calibration(file_id, calibration, negligible=negligible)
        elif applied.cadence_mismatch is not None:
            self._set_source_calibration(file_id, replace(
                applied, cadence_audio_method=method, cadence_pitch_analysis=analysis, cadence_method_auto=True,
            ))
        self._propagate_sync({file_id})
        self.log_message.emit("INFO", translate_text(
            "Méthode de conversion de cadence de « {source} » : {method}.",
            source=self._source_label(file_id), method=method,
        ))
        self._track_table.refresh_all_entries_info()
        self._rebuild_preview()
        self._emit_signals()

    @staticmethod
    def _cadence_method_chosen(calibration: SyncCalibration) -> bool:
        """Méthode de conversion choisie (hors « auto ») sur une synchro qui convertit l'audio ; réduite
        à un décalage (vitesses réciproques, hauteur ×1), sa méthode n'a pas d'objet."""
        return calibration.converts_audio and (calibration.cadence_audio_method or "auto") != "auto"

    def _warn_common_source_offset(self, file_id: str, kept: TrackEntry) -> None:
        """Synchro de la source redevenue commune à ses pistes : décalages saisis différents ignorés."""
        offset = int(kept.time_shift_ms or 0)
        ignored = sorted({
            int(track.time_shift_ms or 0) for track in self._track_table.current_tracks()
            if track.file_id == file_id and track.track_type in {"audio", "subtitle"}
            and self._track_inherits_source_sync(track)
        } - {offset})
        if ignored:
            self.log_message.emit("WARN", translate_text(
                "Synchro de « {source} » commune à toutes ses pistes (coupures ou cadence) : décalage "
                "{offset} ms de la piste #{idx} retenu, {ignored} ms ignoré(s).",
                source=self._source_label(file_id), offset=f"{offset:+d}", idx=kept.mkv_tid,
                ignored=", ".join(f"{value:+d}" for value in ignored),
            ))

    @staticmethod
    def _keep_frozen_segments(fresh: SyncCalibration, frozen: SyncCalibration,
                              before: SyncCalibration, resolved: SyncCalibration) -> SyncCalibration:
        """Décision de hauteur portée sur la calibration figée à la saisie (piste ou source détachée) :
        segments et vitesse figés conservés. Vitesse inchangée depuis : hauteur de la recomposition
        avec la référence (`fresh`) ; référence accélérée ou ralentie depuis : seule la hauteur de la
        conversion propre (`before`, tranchée par `resolved`) est ajoutée à la calibration figée."""
        same_speed = (
            (fresh.active_cadence is None and frozen.active_cadence is None)
            or (fresh.active_cadence is not None and frozen.active_cadence is not None
                and abs(fresh.active_cadence.time_stretch_ratio - frozen.active_cadence.time_stretch_ratio) < 1e-9)
        )
        if same_speed:
            return replace(fresh, segments=frozen.segments)
        method = resolved.cadence_audio_method
        pitch = frozen.audio_pitch_factor * cadence_method_pitch(before.active_cadence, method)
        return replace(
            frozen, cadence_audio_method=method, cadence_pitch_analysis=resolved.cadence_pitch_analysis,
            cadence_method_auto=True,
            cadence_pitch_factor=pitch / cadence_method_pitch(frozen.active_cadence, method),
        )

    def _decided_relative(self, resolved: SyncCalibration) -> SyncCalibration:
        """Synchro relative tranchée par l'analyse (face à l'audio d'origine de la référence) : sa hauteur
        est celle de la méthode retenue, sans reste d'une position recomposée."""
        return replace(resolved, cadence_method_auto=True, cadence_pitch_factor=1.0)

    def _apply_detached_source_cadence(self, file_id: str, reference: TrackEntry,
                                       before: SyncCalibration, resolved: SyncCalibration,
                                       analysed_entry_id: str = "", *,
                                       frozen_reference: SyncCalibration | None = None) -> None:
        """Méthode « auto » d'une source détachée de sa référence pendant l'analyse (décalage saisi,
        référence retirée) : synchro relative tranchée recomposée avec la position de la référence (celle
        au retrait, `frozen_reference`, pour une référence retirée), au décalage actuel de la source.
        Ignorée si une méthode a été choisie entre-temps."""
        applied = self._source_calibration(file_id)
        if self._cadence_method_chosen(applied) or not before.cadence_method_undecided:
            return
        if resolved.cadence_audio_method == before.cadence_audio_method:
            return
        kept: TrackEntry | None = None
        if effective_calibration(applied) is None:
            # Synchro réduite à un décalage (vitesses réciproques, hauteur ×1 en attendant), détachée
            # en décalages par piste à la saisie : décision portée au décalage de la piste analysée
            # (sinon d'une piste qui suit la source).
            analysed = next((track for track in self._track_table.current_tracks()
                             if track.entry_id == analysed_entry_id), None)
            kept = (analysed if analysed is not None and analysed.file_id == file_id
                    and self._track_inherits_source_sync(analysed) else self._source_audio_track(file_id))
            if kept is not None:
                applied = SyncCalibration.linear(int(kept.time_shift_ms or 0))
        position = frozen_reference if frozen_reference is not None else self._output_calibration(reference)
        calibration = self._keep_frozen_segments(
            compose_calibrations(self._decided_relative(resolved), position), applied, before, resolved,
        )
        if kept is not None and effective_calibration(calibration) is None:
            # Décision sans conversion : les décalages par piste restent tels quels.
            self.log_message.emit("INFO", translate_text(
                "Méthode de conversion de cadence de « {source} » : {method}.",
                source=self._source_label(file_id), method=resolved.cadence_audio_method,
            ))
            return
        if kept is not None:
            # Conversion commune à la source : un seul décalage pour toutes ses pistes.
            self._warn_common_source_offset(file_id, kept)
        negligible = (effective_calibration(calibration) is None
                      and abs(round(calibration.segments[0].shift_ms)) <= NEGLIGIBLE_SYNC_MS)
        self._set_source_calibration(file_id, calibration, negligible=negligible)
        self._propagate_sync({file_id})
        self.log_message.emit("INFO", translate_text(
            "Méthode de conversion de cadence de « {source} » : {method}.",
            source=self._source_label(file_id), method=resolved.cadence_audio_method,
        ))
        self._track_table.refresh_all_entries_info()
        self._rebuild_preview()
        self._emit_signals()

    def _apply_resolved_track_cadence(self, entry_id: str, reference_entry_id: str,
                                      before: SyncCalibration, resolved: SyncCalibration) -> None:
        """Méthode « auto » d'une synchro propre tranchée : portée par son lien de recalage (et ceux des
        variantes qui le partagent), sinon par la calibration propre de la piste face à sa référence ;
        la piste (et ce qui la suit) recalculée."""
        tracks = {track.entry_id: track for track in self._track_table.current_tracks()}
        entry, reference = tracks.get(entry_id), tracks.get(reference_entry_id)
        if entry is None or reference is None:
            return
        track_link = self._track_sync_links.get(entry.entry_id)
        if track_link is not None and track_link.reference_entry_id != reference.entry_id:
            return  # recalage refait face à une autre piste
        if track_link is None and self._track_inherits_source_sync(entry):
            return  # synchro propre retirée : la piste suit de nouveau sa source
        if track_link is not None:
            current = track_link.relative
            if not current.cadence_method_undecided:
                return
            if current.to_dict() != before.to_dict():
                self._schedule_cadence_method(entry, reference)
                return
        elif self._cadence_method_chosen(self._track_calibration(entry)) or not before.cadence_method_undecided:
            return  # synchro propre sans lien : méthode choisie entre-temps
        if resolved.cadence_audio_method == before.cadence_audio_method:
            return
        method = resolved.cadence_audio_method
        if track_link is not None:
            decided = replace(track_link.relative, cadence_audio_method=method,
                              cadence_pitch_analysis=resolved.cadence_pitch_analysis, cadence_method_auto=True)
        else:
            # Synchro relative tranchée (lien retiré par une saisie, ou calée face à une autre source) :
            # recomposée avec la référence, au décalage actuel de la piste.
            decided = self._decided_relative(resolved)
        moved = {entry.entry_id}

        def same_stream(track: TrackEntry | None) -> bool:
            """Variante de la piste analysée (même flux de la même source)."""
            return track is not None and track.file_id == entry.file_id and track.mkv_tid == entry.mkv_tid

        if track_link is not None:
            for linked_id, link in list(self._track_sync_links.items()):
                # Variantes créées pendant l'analyse : même flux, même lien, même résultat.
                if (same_stream(tracks.get(linked_id)) and link.reference_entry_id == reference.entry_id
                        and link.relative.to_dict() == before.to_dict()):
                    self._track_sync_links[linked_id] = replace(link, relative=decided)
                    moved.add(linked_id)
        else:
            calibration = self._keep_frozen_segments(
                compose_calibrations(decided, self._output_calibration(reference)).for_track(entry.track_type),
                self._track_calibration(entry), before, resolved,
            )
            stored = (effective_calibration(calibration, entry.track_type)
                      or SyncCalibration.linear(round(calibration.segments[0].shift_ms))).to_dict()
            offset = round(calibration.segments[0].shift_ms)
            previous = entry.sync_calibration
            for track in tracks.values():
                # Variantes à la même synchro propre (créées pendant l'analyse) : même résultat.
                if track is entry or (same_stream(track) and track.entry_id in self._own_sync_entry_ids
                                      and track.entry_id not in self._track_sync_links
                                      and track.sync_calibration == previous):
                    track.sync_calibration = copy.deepcopy(stored)
                    self._track_table.update_time_shift(track.entry_id, offset)
                    moved.add(track.entry_id)
        self._propagate_sync(set(), moved)
        self.log_message.emit("INFO", translate_text(
            "Méthode de conversion de cadence de la piste #{idx} : {method}.", idx=entry.mkv_tid, method=method,
        ))
        self._track_table.refresh_all_entries_info()
        self._rebuild_preview()
        self._emit_signals()

    def update_video_track_encoding(self, plans) -> None:
        plan_map: dict[str, str] = {}
        for plan in plans or []:
            entry_id = str(getattr(plan, "track_entry_id", "") or "").strip()
            if not entry_id:
                continue
            target_codec = str(getattr(plan, "target_codec", "") or "").strip().lower()
            if not target_codec:
                summary = str(getattr(plan, "codec_summary", "") or "").strip()
                if summary.lower() == "copy":
                    target_codec = "copy"
                else:
                    target_codec = summary.split(" - ", 1)[0].strip().lower()
            plan_map[entry_id] = target_codec

        table_changed = self._track_table.update_video_encoding_plans(plan_map, clear_missing=True)
        model_changed = False
        for source in self._source_files:
            for entry in source.tracks:
                if entry.track_type != "video":
                    continue
                target_codec = plan_map.get(entry.entry_id, "")
                modified = bool(target_codec and target_codec != "copy")
                if entry.encode_plan_codec == target_codec and entry.encode_plan_modified == modified:
                    continue
                entry.encode_plan_codec = target_codec
                entry.encode_plan_summary = ""
                entry.encode_plan_hdr_badges = ()
                entry.encode_plan_modified = modified
                model_changed = True

        if table_changed or model_changed:
            self._rebuild_preview()
            self._emit_video_tracks()

    def current_output_path(self) -> Path | None:
        text = self._output_edit.text().strip()
        return Path(text) if text else None

    def current_file_title(self) -> str:
        return self._file_title_edit.text().strip()

    def current_mux_backend(self) -> str:
        return str(
            self._mux_backend_combo.currentData()
            or self._config.matroska_mux_backend
        )

    def current_extra_attachments(self) -> list:
        return self._attachment_panel.get_extra_attachments()

    def current_tmdb_cover(self) -> tuple[str, str] | None:
        return self._attachment_panel.get_pending_tmdb_cover()

    def current_tag_overrides(self) -> dict[str, str] | None:
        return self._attachment_panel.get_global_tag_overrides()

    def current_chapter_overrides(self) -> list | None:
        keep_ch = self._chapter_panel.keep_chapters()
        selected_source_index = self._chapter_panel.selected_source_index()
        source_has_sync_offset = (
            self._chapter_sync_offset_ms_for_index(selected_source_index) != 0
            or self._chapter_sync_calibration_for_index(selected_source_index) is not None
        )
        if keep_ch and (self._chapter_panel.is_modified() or source_has_sync_offset):
            return self._chapter_panel.get_chapters()
        return None

    def _on_chapters_changed(self) -> None:
        chapter_functions.on_chapters_changed(self)

    def _update_chapters_from_sources(self) -> None:
        chapter_functions.update_chapters_from_sources(self)
        self._refresh_sync_action_buttons()

    def _reset_empty_state(self) -> None:
        chapter_functions.reset_empty_state(self)
        self.sources_reset.emit()

    def _resolve_base_chapters(self) -> list[ChapterEntry]:
        return chapter_functions.resolve_base_chapters(self)

    def is_ready(self) -> bool:
        return self._has_ready_files()

    def get_duration_s(self) -> float | None:
        """Durée de la première source (pour le calcul de progression dans MainWindow)."""
        for sf in self._source_files:
            if sf.info and sf.info.duration_s:
                return sf.info.duration_s
        return None

    def run_operation(self, config: RemuxConfig, *, existing: ExistingPolicy | None = None) -> TaskSignals:
        """Lance le remuxage ; ``existing`` : état de la sortie confirmé par l'utilisateur."""
        return self._workflow.run(config, **({"existing": existing} if existing is not None else {}))

    def validate_config(self, config: RemuxConfig) -> list[str]:
        return self._workflow.validate(config)

    def _set_all_tracks(self, enabled: bool) -> None:
        self._track_table.set_all_enabled(enabled)
        self._on_table_changed()

    def _browse_output(self) -> None:
        default = self._output_edit.text() or str(self._config.output_dir)
        path, _ = QFileDialog.getSaveFileName(
            self,
            translate_text("Fichier de sortie"),
            default,
            translate_text("Matroska (*.mkv);;Tous les fichiers (*)"),
        )
        if path:
            self._output_edit.setText(path)

    def _extract_layers_for(self, entry: TrackEntry) -> list[tuple[str, str]]:
        """Couches HDR extractibles d'une piste vidéo (sous-menu « Extraire »)."""
        source = self._find_source(entry.file_id)
        if source is None or source.info is None:
            return []
        track = next((t for t in source.info.video_tracks if t.index == entry.mkv_tid), None)
        el_type = str(getattr(track, "dovi_el_type", "") or "")
        layers: list[tuple[str, str]] = []
        for layer in ("el", "bl", "rpu", "hdr10plus"):
            try:
                plan_track(source.info, entry.mkv_tid, layer=layer)
            except JobError:
                continue
            label = translate_text(LAYER_LABELS[layer])
            layers.append((layer, f"{label} ({el_type})…" if layer == "el" and el_type else f"{label}…"))
        return layers

    def _on_extract_track(self, entry: TrackEntry, layer: str = "stream") -> None:
        if not self._can_start_auxiliary_operation():
            return
        source = self._find_source(entry.file_id)
        if source is None or source.info is None:
            self.log_message.emit("WARN", translate_text("Source introuvable pour cette piste."))
            return
        try:
            plan = plan_track(source.info, entry.mkv_tid, layer=layer)
        except JobError as exc:
            QMessageBox.warning(self, translate_text("Extraction impossible"), translate_text(exc.message))
            return
        container = None
        if layer == "stream" and plan.plan is not None and plan.plan.extension not in (".mkv", ".mka", ".mks"):
            try:  # alternative Matroska seulement si elle reçoit la piste telle quelle (PCM flottant gros-boutiste : non)
                container = plan_track(source.info, entry.mkv_tid, container=True)
            except JobError:
                container = None
        suffix = Path(plan.default_name).suffix
        filters = [plan.plan.file_filter if plan.plan is not None
                   else f"{translate_text(plan.label)} (*{suffix})"]
        if container is not None and container.plan is not None:
            filters.append(container.plan.file_filter)
        # Remplacement confirmé par notre question, état relevé avant elle (jamais par la boîte native).
        out_str, chosen_filter = QFileDialog.getSaveFileName(
            self,
            translate_text("Extraire la piste"),
            str(default_output_dir(source.path) / plan.default_name),
            ";;".join(filters),
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if not out_str:
            return
        out_path = Path(out_str)
        if container is not None and container.plan is not None and chosen_filter == filters[-1]:
            plan = container
            if out_path.suffix.lower() != container.plan.extension:
                out_path = out_path.with_suffix(container.plan.extension)
        existing = confirm_output(self, out_path)
        if existing is None:
            return
        label = translate_text("Extraction de la piste #{idx} ({format})", idx=entry.mkv_tid,
                               format=translate_text(plan.label))
        self._start_extraction(source, plan, out_path, label, existing)

    def _on_extract_attachment(self, file_id: str, attachment: AttachmentInfo) -> None:
        if not self._can_start_auxiliary_operation():
            return
        source = self._find_source(file_id)
        if source is None or source.info is None:
            self.log_message.emit("WARN", translate_text("Source introuvable pour cette pièce jointe."))
            return
        try:
            plan = plan_attachment(source.info, attachment.local_index)
        except JobError as exc:
            QMessageBox.warning(self, translate_text("Extraction impossible"), translate_text(exc.message))
            return
        out_str, _ = QFileDialog.getSaveFileName(
            self,
            translate_text("Extraire la pièce jointe"),
            str(default_output_dir(source.path) / plan.default_name),
            translate_text("Tous les fichiers (*)"),
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if not out_str:
            return
        existing = confirm_output(self, Path(out_str))
        if existing is not None:
            label = translate_text("Extraction de la pièce jointe {name}", name=plan.default_name)
            self._start_extraction(source, plan, Path(out_str), label, existing)

    def _start_extraction(self, source: SourceFile, plan: ExtractionPlan, out_path: Path, label: str,
                          existing: ExistingPolicy) -> None:
        """Extraction en arrière-plan (``core.jobs.extract``), suivie par la barre d'exécution.

        ``existing`` : état de la destination confirmé (:func:`ui.confirm.confirm_output`), exigé jusqu'à la
        publication : un fichier apparu ou remplacé depuis n'est jamais écrasé."""
        info = source.info
        if info is None:
            return
        if out_path.resolve() == source.path.resolve():
            QMessageBox.warning(self, translate_text("Extraction impossible"),
                                translate_text("La sortie ne peut pas être la source."))
            return
        tools = ExtractTools(ffmpeg=str(self._config.tool_ffmpeg), dovi_tool=str(self._config.tool_dovi_tool),
                             hdr10plus_tool=str(self._config.tool_hdr10plus), ffprobe=str(self._config.tool_ffprobe))
        self.log_message.emit("INFO", translate_text("{label} vers {name}…", label=label, name=out_path.name))
        signals = start_extraction(info, [(plan, out_path)], tools=tools, existing=existing,
                                   progress_args=ffmpeg_progress_args(),
                                   work_root=Path(self._config.work_dir) if needs_single_pass(plan) else None)
        self.extract_started.emit(
            signals,
            {
                "duration_s": info.duration_s,
                "label": label,
                "output_name": out_path.name,
            },
        )
        signals.connect_terminal(
            finished=lambda _=None, p=out_path: self.log_message.emit(
                "OK", translate_text("Extraction terminée : {path}", path=str(p)),
            ),
            failed=lambda msg, _exc: self.log_message.emit(
                "ERROR", translate_text("Extraction échouée : {msg}", msg=msg),
            ),
        )

    def _copy_command(self) -> None:
        from PySide6.QtWidgets import QApplication

        if self._preview_dirty:
            self._preview_copy_pending = True
            if self._preview_timer.isActive():
                self._preview_timer.stop()
                self._apply_rebuild_preview()
            return
        text = self._cmd_preview.toPlainText()
        if text:
            QApplication.clipboard().setText(text)

    def closeEvent(self, event) -> None:
        if not hasattr(self, "_shutdown"):
            from ui.panels.remux_panel.functions.workflow import autosave
            autosave(self, retry_if_locked=False)
            self._closing = True
            self.setEnabled(False)
            self._scan_cancel.set()
            self._probe_cancel.set()
            self._preview_timer.stop()
            self._shutdown = Shutdown(executors=(
                self._preview_executor, self._path_executor,
                self._inspection_executor, self._executor, self._dovi_executor,
            ))
        if defer_close(self, event, ready=self._shutdown.done.is_set()):
            return
        super().closeEvent(event)


__all__ = ["RemuxPanel"]
