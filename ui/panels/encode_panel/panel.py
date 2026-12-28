"""
ui/panels/encode_panel/panel.py — Main EncodePanel widget.

Public:
    EncodePanel
"""

from __future__ import annotations

import copy
import dataclasses
import json
import re
import shutil
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING
from concurrent.futures import Future, ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QSignalBlocker, QSize, Qt, Signal, QTimer, QUrl
from PySide6.QtGui import QBrush, QColor, QFont, QIntValidator, QPixmap, QCursor, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog,
    QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel,
    QLayout,
    QLineEdit, QListWidget, QListWidgetItem, QMenu,
    QButtonGroup, QMessageBox,
    QPlainTextEdit, QProgressBar, QRadioButton, QScrollArea, QSizePolicy, QSlider, QSpinBox, QStackedWidget, QTabWidget,
    QVBoxLayout, QWidget,
)

from core.config import AppConfig
from core.inspector import FileInfo, HDRType, VideoTrack
from core.i18n import apply_translations, current_language, set_current_language, translate_text
from core.workflows.remux_models import TrackEntry
from core.output_commit import ExistingPolicy
from core.runner import TaskSignals
from core.workflows.encode import (
    HARDWARE_VIDEO_CODECS, SOFTWARE_VIDEO_CODECS,
    TONEMAP_ALGORITHMS, EncodeConfig,
    EncodePreviewRequest,
    EncodePreset, EncodeWorkflow, HardwareEncoderDetector,
    FrameInterpolationSettings, ProfileManager, QualityMode, RestoreSettings, SharpnessSettings, VideoCropSettings, VideoEncodeSettings, with_enhancement,
    VideoFilterSettings, VideoResizeSettings, VideoTrackEncodePlan, presets_for_codec,
)
from core.workflows.encode.engine_memory import TRT_SHORTAGE_TEXT
from core.workflows.encode.progress_tracking import progress_target
from core.workflows.encode.interpolation import (
    INTERPOLATION_DEFAULT_QUALITY,
    INTERPOLATION_FACTORS,
    INTERPOLATION_PRESETS,
    INTERPOLATION_TTA_LEVELS,
    compatible_preset,
    rife_capabilities,
    rife_support_errors,
    enhance_support_errors,
    rebuilds_faces,
    sharpen_support_errors,
)
from core.workflows.encode.catalog import (
    AMF_VIDEO_CODECS,
    VAAPI_VIDEO_CODECS,
    VIDEO_ENCODER_BADGES,
    VIDEO_HDR_BADGE_ORDER,
    RateControlSpec,
    default_preset_for_codec,
    encoder_badge,
    vaapi_preset_label,
    is_h264_video_codec,
    is_nvenc_hevc,
    rate_control_spec,
    rate_controls_for_codec,
    resolve_rate_control,
    supports_10bit,
    supports_hdr_output,
)
from core.workflows.encode.domain.codecs import (
    rate_control_values, transfer_kind, resolve_output_bit_depth,
)
from core.workflows.encode.runtime.nvencc import (
    detect_nvencc_10bit_codecs, is_nvencc_codec, nvencc_requires_ffmpeg_filter_pipe,
)
from core.workflows.encode.planning.track_settings import (
    HDR10PLUS_GENERATION_OPTION,
    HDR_COMMON_OPTIONS,
    MASTER_DISPLAY_PRIMARIES,
    PER_SOURCE_HDR_KEYS,
    EncoderEnvironment,
    SourceVideoContext,
    apply_codec_hdr_policy,
    apply_preset_to_state,
    copy_state,
    default_video_state,
    effective_dynamic_hdr_flags,
    effective_hdr10plus_generation,
    effective_static_hdr_fields,
    effective_static_hdr_injection,
    extract_hdr_meta_fields,
    hdr_option_carried,
    hdr_option_in_source,
    hdr_meta_from_ffprobe_frames,
    hdr_meta_from_ffprobe_raw,
    hdr_meta_from_mediainfo,
    hdr_meta_from_mediainfo_json,
    hdr10plus_generation_available,
    is_pure_copy,
    normalize_video_state,
    preset_problem,
    propagate_state,
    requires_dovi_profile_normalization,
    resolved_tonemap,
    restore_flags,
    routing_video_tracks,
    source_dovi_profile,
    source_has_dv,
    source_has_hdr10plus,
    source_has_static_hdr10,
    state_allows_copy_static_hdr_edit,
    state_target_codec,
    static_hdr_editable,
    static_hdr_field_manual,
    tonemap_choice_of,
    video_settings_from_state,
    video_source_bit_depth,
    video_source_pix_fmt,
)
from core.workflows.encode.hdr_policy import source_is_hdr
from core.workflows.encode.runtime.dovi_geometry import DOVI_UHD_CANVAS, NvencDoviGeometryResult
from core.dovi_profile_detector import DoviSubProfile
from core.workflows.encode.dovi_policy import (
    FEL_BAKE_NOTE,
    NORMALIZE_P81,
    resolve_dovi_plan,
    sub_profile_from_track,
)
from core.workflows.encode.backends import (
    backend_capabilities_for_codec,
    backend_for_codec,
)
from core.workflows.encode.runtime.static_hdr_estimator import (
    StaticHdrEstimate,
    StaticHdrEstimateService,
)
from ui.shutdown import Shutdown, defer_close
from ui.panels.encode_panel.theme import (
    _C, _bolt_icon, _card, _checkbox_style, _combo_style,
    _input_style, _primary_button, _secondary_button,
    _section_label, _separator,
)
from ui.desktop import open_external
from ui.confirm import ValidationOverridePrompt
from ui.design_system import font_px as _font_px, scale as _scale
from ui.dialogs.extra_params_dialog import edit_extra_params
from ui.panels.encode_panel.film_dialog import FilmEnhancementsDialog, radio_style, set_available, set_item_available
from ui.panels.encode_panel.widgets import _AudioSourceDialog, _AudioTable
from ui.panels.remux_panel.widgets.output_bar import OutputBar, ScrollFade

if TYPE_CHECKING:
    from core.hdr10plus_generation import EngineSupport


# Taille > 0 ; débit selon le mode (VBR NVENC / NVEncC : 0 = illimité).
# Pas de borne haute applicative (limite technique de QIntValidator).
_INT_INPUT_MAX = 2**31 - 1
_INTERPOLATION_TARGET_ROLE = int(Qt.ItemDataRole.UserRole) + 1

# Préréglages d'interpolation : libellé et infobulle (entrée de la liste et préréglage choisi).
_INTERPOLATION_PRESET_ITEMS: tuple[tuple[str, str, str], ...] = (
    ("Rapide", "fast",
     "Rapide : RIFE v4.6 seul. Le plus rapide ; les motifs fins répétitifs (barreaux, grilles en panoramique) "
     "peuvent onduler."),
    ("Équilibré", "balanced",
     "Équilibré : moteur hybride avec RIFE v4.6. Pour chaque zone de l'image, un sélecteur appris mélange RIFE, "
     "la compensation de mouvement par blocs (barreaux et motifs répétitifs gardés droits), RIFE à flux "
     "demi-résolution sur les grands mouvements et le flux optique NVIDIA s'il est disponible. Environ 2 fois le "
     "temps de Rapide."),
    ("Qualité", "quality",
     "Qualité : même moteur hybride avec RIFE v4.15 affiné par Muxiveo, plus précis (mouvements complexes, "
     "occultations, détails fins, textes incrustés). Environ 3 fois le temps de Rapide."),
    ("Ultra", "ultra",
     "Ultra : Qualité avec une seconde passe RIFE calculée dans le sens inverse, proposée au sélecteur comme "
     "candidat supplémentaire ; moins d'artefacts dans les scènes difficiles. Mode Normal, sans TTA. Environ "
     "1,5 fois le temps de Qualité."),
    ("Light", "light",
     "Light : RIFE v4.15 lite en mode Fast, le moins gourmand en mémoire GPU (petites cartes graphiques)."),
)


# Filtres de débruitage (libellé, valeur) : MVO-R2 par défaut, NLMeans au choix.
_DENOISE_FILTER_ITEMS: tuple[tuple[str, str], ...] = (
    ("MVO-R2", "mvo-r2"), ("NLMeans", "nlmeans"), ("NLMeans processeur (8 bits)", "nlmeans-cpu"))
_DENOISE_FILTER_TIPS = {
    "mvo-r2": "MVO-R2 : réseau appris sur plusieurs images recalées (GPU Vulkan ou NVIDIA TensorRT) ; retire le grain "
              "et le bruit en gardant le détail, dosé plan par plan. Sortie en 10 bits en profondeur Auto.",
    "nlmeans": "NLMeans : filtre FFmpeg image par image (CPU, ou GPU Vulkan en 10 bits).",
    "nlmeans-cpu": "NLMeans sur le processeur, sans GPU Vulkan : une source de plus de 8 bits est réduite à 8 bits avant "
                   "le débruitage (dégradés moins fins, surtout en HDR). Sans objet quand NVEncC débruite lui-même.",
}

# MVO-R2 : niveaux (libellé, valeur, infobulle), dosage adapté à chaque plan (D-a).
_RESTORE_LEVEL_ITEMS: tuple[tuple[str, str, str], ...] = (
    ("Force : Auto", "auto",
     "Auto : le grain retiré est dosé plan par plan d'après le grain mesuré ; un cran vers Forte pour un contenu "
     "animé."),
    ("Force : Légère", "leger", "Légère : retire moins de grain, texture d'origine davantage préservée."),
    ("Force : Moyenne", "moyen", "Moyenne : équilibre entre retrait du grain et texture, dosé plan par plan."),
    ("Force : Forte", "fort", "Forte : retire le plus de grain, pour les grains épais ou le bruit numérique marqué."),
)
_RESTORE_MODE_TIPS = {
    "auto": "Vitesse Auto : Rapide au-delà de 2560 px de large (UHD), Qualité en dessous.",
    "normal": "Vitesse Qualité : flux optique calculé à la moitié de la définition.",
    "fast": "Vitesse Rapide : flux optique calculé au quart de la définition ; plus rapide, perte de qualité très faible.",
}
_NLMEANS_STRENGTH_ITEMS = (("Force : Ultra légère", "ultralight"), ("Force : Légère", "light"),
                           ("Force : Moyenne", "medium"), ("Force : Forte", "strong"))
_NLMEANS_PROFILE_ITEMS = (("Profil : Standard", "standard"), ("Profil : Grain", "grain"), ("Profil : Animation", "animation"),
                          ("Profil : Mouvements rapides", "high motion"), ("Profil : Sprite", "sprite"))
# Netteté : niveaux (libellé, valeur, badge).
_SHARPNESS_LEVEL_ITEMS: tuple[tuple[str, str, str], ...] = (
    ("Force : Auto", "auto", "Netteté auto"),
    ("Force : Légère", "light", "Netteté légère"),
    ("Force : Moyenne", "medium", "Netteté moyenne"),
    ("Force : Forte", "strong", "Netteté forte"),
)
_SHARPNESS_TIP = (
    "Accentue les contours et les textures de toutes les images, après le débruitage et l'interpolation ; épargne les "
    "aplats et le grain isolé, sans halo ni dépassement des hautes lumières. Le grain encore présent peut ressortir : "
    "à associer au débruitage. Force Auto : légère sur les images du film, ajustée zone par zone sur les images "
    "interpolées pour retrouver leur détail. Sans choix de votre part : Auto avec l'interpolation, désactivée sinon. "
    "Choisie : sortie en 10 bits en profondeur Auto."
)
_FILM_TIP = (
    "Interpolation d'images, débruitage, netteté et amélioration de l'image par le moteur vidéo MVO. Décochée : tout est "
    "désactivé et les réglages sont gardés."
)
_ENHANCE_TIP = (
    "Image nette, contrastée et sans grain : retire tout le grain en gardant la trame des tissus et les traits fins, puis "
    "accentue les contours et le relief de toutes les images, sans halo. Remplace le débruitage et la netteté des réglages "
    "manuels, qui sont gardés. Sortie en 10 bits en profondeur Auto."
)
_ENHANCE_FACES_TIP = (
    "Les visages flous retrouvent leur détail, dosé selon leur flou ; les visages déjà nets restent tels quels. Le rendu "
    "peut manquer de naturel sur de très vieux films : à vérifier avec un aperçu."
)
_FILM_MANUAL_TIP = "Débruitage et netteté choisis et réglés séparément."
_FILM_NONE_TIP = (
    "Le grain et la netteté du film restent tels quels. Tant que vous n'avez rien choisi, l'interpolation active d'elle-même "
    "la netteté Auto ; choisir « Ne pas modifier » la retire."
)
_FILM_MASKED_TIP = "Sans effet avec « Améliorer l'image » ou « Ne pas modifier » : choisir « Réglages manuels »."
_RESTORE_LEVEL_BADGES = {"auto": "Auto", "leger": "Léger", "moyen": "Moyen", "fort": "Fort"}


def _format_fps(value: float) -> str:
    """Cadence lisible à la française (ex. 59,94)."""
    return f"{value:.3f}".rstrip("0").rstrip(".").replace(".", ",")


def _interpolation_target_label(value: str) -> str:
    """Une cadence invalide reste lisible jusqu'à sa validation au lancement."""
    try:
        return _format_fps(float(Fraction(value)))
    except (ValueError, ZeroDivisionError, OverflowError):
        return value


class EncodePanel(QWidget):
    """
    Panneau d'encodage vidéo/audio.

    Signaux :
        log_message(level: str, message: str)
        ready_changed(bool) — True quand une source vidéo est sélectionnée
    """

    log_message              = Signal(str, str)
    ready_changed            = Signal(bool)     # émis quand la source vidéo change
    operation_changed = Signal()
    preview_running_changed = Signal(bool)  # aperçu en cours ou terminé (outils en usage)
    audio_track_meta_changed = Signal(int, object, str, str, object)  # (stream_index, source_path, lang, title, entry_id)
    audio_track_encoding_changed = Signal(object, str, int)  # (entry_id, codec, bitrate_kbps)
    audio_track_add_requested = Signal(object, str, str, int)  # (template TrackEntry, entry_id, codec, bitrate_kbps)
    audio_track_remove_requested = Signal(object)  # (entry_id)
    video_tracks_encoding_changed = Signal(object)
    # Indication « accélération NVIDIA disponible » cliquée : dialogue d'installation (fenêtre principale).
    trt_install_requested    = Signal()
    extensions_page_requested = Signal()      # lien « Gérer les extensions » → page Extensions
    hdr_studio_requested = Signal(object, int)  # clic droit « Inspecter le HDR… » : chemin, index ffprobe
    fel_analysis_requested = Signal(object, int)  # « Analyser l'apport du FEL… » : chemin, index ffprobe
    failed_work_dir_retained = Signal(object)  # encodage en échec : dossier de travail gardé (RetainedProcessWorkDir)
    rife_install_requested   = Signal()       # lien « Installer » du moteur vidéo MVO (moteur absent)
    # Encodeurs HW/SW, binaire FFmpeg HW, modes de débit, capacités 10 bits NVEncC,
    # presets acceptés par le FFmpeg utilisé (NVENC / AMF / QSV / VAAPI), pilote VAAPI.
    _hw_detected             = Signal(object, object, object, object, object, object, object, object)
    _hdr_meta_frame_probe_ready = Signal(int, str, str)
    _track_hdr_ready = Signal(str, object, object, str, str)
    _command_preview_ready = Signal(int, str, str)
    _vulkan_probed = Signal()
    _VIDEO_ENCODER_BADGES = VIDEO_ENCODER_BADGES
    _VIDEO_HDR_BADGE_ORDER = VIDEO_HDR_BADGE_ORDER
    _MAX_VISIBLE_VIDEO_SOURCE_ROWS = 10
    _VIDEO_SOURCE_ROW_H = 34

    def __init__(
        self,
        config: AppConfig,
        parent: QWidget | None = None,
        *,
        writing_application: str = "",
    ) -> None:
        super().__init__(parent)
        self._config    = config
        set_current_language(getattr(config, "language", None))
        self._validation_prompt = ValidationOverridePrompt(self)
        self._workflow  = EncodeWorkflow(
            ffmpeg_bin=config.tool_ffmpeg,
            ffprobe_bin=getattr(config, "tool_ffprobe", None) or None,
            dovi_tool_bin=config.tool_dovi_tool,
            hdr10plus_bin=config.tool_hdr10plus,
            mediainfo_bin=config.tool_mediainfo,
            ram_buffer_threshold_pct=config.ram_buffer_threshold_pct,
            ffmpeg_threads=config.ffmpeg_threads,
            max_parallel_video_encodes=config.max_parallel_video_encodes,
            x265_frame_threads=getattr(config, "x265_frame_threads", 0),
            parent=self,
            writing_application=writing_application,
            generate_nfo=config.generate_nfo,
            nvencc_bin=getattr(config, "tool_nvencc", None) or None,
            rife_bin=getattr(config, "tool_muxiveo_rife", None) or None,
            sync_rewrite_enabled=config.sync_rewrite_enabled,
            aac_bitrate_per_channel_kbps=config.aac_bitrate_per_channel_kbps,
            eac3_bitrate_per_channel_kbps=config.eac3_bitrate_per_channel_kbps,
            regenerate_statistics=getattr(config, "matroska_regenerate_statistics", True),
            measurement_cache_dir=config.app_data_dir / "hdr_inspection",
        )
        self._profiles  = ProfileManager(config.app_data_dir / "encode_profiles")
        self._workflow.set_validation_override(self._validation_prompt.request)
        self._executor  = ThreadPoolExecutor(max_workers=1)
        # Le fallback HDR peut attendre un stockage lent. Il ne doit ni
        # retarder la détection matérielle, ni rendre la fermeture de la GUI
        # bloquante.
        self._hdr_meta_executor = ThreadPoolExecutor(max_workers=1)
        self._file_info: FileInfo | None = None
        self._video_tracks: list[tuple[FileInfo, TrackEntry, str]] = []
        self._displayed_bluray_base_only = False
        self._video_settings_by_entry_id: dict[str, dict[str, object]] = {}
        self._current_video_entry_id: str | None = None
        self._loading_video_settings = False
        # HDR statique décoché automatiquement par un codec sans HDR (H.264…) :
        # recoché au retour sur un codec compatible.
        self._hdr_disabled_by_codec = False
        # Idem pour DV / HDR10+ (copie DoVi, copie HDR10+).
        self._dynamic_hdr_disabled_by_codec: tuple[bool, bool] = (False, False)
        # Tone-mapping coché d'office pour un codec sans HDR (source HDR) ; décoché au retour.
        self._tonemap_enabled_by_codec = False
        #: Choix explicite (clic) du tone mapping de la piste affichée ; ``None`` : défaut du codec.
        self._tonemap_choice: bool | None = None
        #: « Appliquer à toutes » : choix commun du tone mapping (initialisé à l'activation, modifié au clic).
        self._tonemap_common_choice: bool | None = None
        # (codec, piste) pour lesquels ce défaut a été appliqué : les synchronisations
        # suivantes respectent le choix manuel.
        self._tonemap_policy_key: tuple[str, str | None] | None = None
        self._syncing_hdr_controls = False
        self._syncing_video_selectors = False
        self._video_selector_combos: list[QComboBox] = []
        self._video_apply_all = False
        #: Saisies HDR10 explicites de la piste affichée (``static_hdr_values_manual``) : case cochée par
        #: l'utilisateur, champ Master Display / MaxCLL modifié à la main.
        self._static_hdr_manual = False
        self._static_hdr_field_manual: dict[str, bool] = {"master_display": False, "max_cll": False}
        #: « Appliquer à toutes » : HDR10 / Dolby Vision / HDR10+ voulus pour les pistes dont la source en porte
        #: (option absente : aucune intention connue). Tenu hors de l'état des pistes : une piste affichée dont la
        #: source n'a pas l'option ne la modifie pas.
        self._hdr_common_intent: dict[str, bool] = {}
        #: HDR10+ généré depuis le Dolby Vision voulu pour la piste affichée (mémorisé même quand le codec, le tone
        #: mapping ou la source ne le permettent pas ; case cochée seulement s'il s'applique).
        self._generate_hdr10plus_intent = False
        #: Copie HDR10+ décochée par la génération (rétablie quand la génération est retirée).
        self._hdr10plus_copy_replaced = False
        #: Couches mesurables par l'extension mvo-fel installée, par (dossier, version) : repli L1 annoncé.
        self._generation_support_key: tuple[str, str] | None = None
        self._generation_support_cache: EngineSupport | None = None
        # Mode de débit affiché ; modes acceptés par le pilote, par codec sondé.
        self._current_rc_spec: RateControlSpec | None = None
        self._quality_scale_by_family: dict[str, tuple[tuple[int, int], str]] = {}
        self._hw_rate_controls: dict[str, frozenset[str]] = {}
        self._nvencc_10bit_codecs: frozenset[str] = frozenset()
        # Presets énumérés par le FFmpeg utilisé (codec absent = liste du catalogue).
        self._hw_presets: dict[str, frozenset[str]] = {}
        # Famille du pilote VAAPI par codec ("mesa", "intel", "other") : sens de -compression_level.
        self._vaapi_drivers: dict[str, str] = {}
        # NLMeans 10 bits sur le GPU (Vulkan détecté au lancement).
        self._vulkan_nlmeans = False
        self._vulkan_retry: Callable[[], None] | None = None   # lancement en attente de la sonde Vulkan
        # Extension d'accélération NVIDIA (TensorRT) : dossier transmis aux encodages et état (TrtState).
        self._trt_plugin_dir = ""
        self._trt_state: object | None = None
        self._rife_state: object | None = None
        # Paramètres avancés mémorisés par codec : une syntaxe propre à un
        # encodeur (x265-params, flags NVEncC…) ne suit pas un changement de codec.
        self._extra_params_by_codec: dict[str, str] = {}
        self._extra_params_codec: str | None = None
        self._audio_tracks_data: list[tuple] = []   # list[tuple[AudioTrack, str, Path, TrackEntry]]
        self._duration_s: float | None = None
        self._hw_encoders: set[str] = set()
        # Callable fourni par MainWindow pour récupérer le chemin de sortie depuis RemuxPanel.
        self._output_provider: Callable[[], Path | None] = lambda: None
        # Callable fourni par MainWindow pour récupérer le titre de fichier depuis RemuxPanel.
        self._file_title_provider: Callable[[], str] = lambda: ""
        # Callable fourni par MainWindow pour récupérer les pièces jointes manuelles depuis RemuxPanel.
        self._extra_attachments_provider: Callable[[], list] = lambda: []
        # Callable fourni par MainWindow pour récupérer la cover TMDB en attente depuis RemuxPanel.
        self._tmdb_cover_provider: "Callable[[], tuple[str, str] | None]" = lambda: None
        # Callable fourni par MainWindow pour récupérer les tag_overrides depuis RemuxPanel.
        self._tag_overrides_provider: Callable[[], "dict | None"] = lambda: None
        self._command_genre = ""  # genre de sortie de la dernière commande construite
        # Callable fourni par MainWindow pour récupérer les chapter_overrides depuis RemuxPanel.
        self._chapters_provider: Callable[[], "list | None"] = lambda: None
        # Callable fourni par MainWindow pour le backend de muxage final du job.
        self._mux_backend_provider: Callable[[], str] = lambda: str(
            self._config.matroska_mux_backend
        )
        self._preview_signals: TaskSignals | None = None
        self._preview_random_scene = False
        self._preview_video_path: Path | None = None
        self._preview_captures: list[dict] = []
        self._preview_current_index: int = 0
        self._preview_zoom_percent: int = 100
        self._preview_current_pixmap: QPixmap | None = None
        self._static_hdr_estimate_prompted: set[str] = set()
        self._hdr_meta_probe_generation = 0
        self._hdr_meta_probe_expected: tuple[int, str, str] | None = None
        self._closing = False
        self._track_hdr_requests: dict[str, FileInfo] = {}
        self._command_executor = ThreadPoolExecutor(max_workers=1)
        self._command_future: Future | None = None
        self._command_generation = 0
        self._command_dirty = False
        self._command_copy_pending = False
        self._command_timer = QTimer(self)
        self._command_timer.setSingleShot(True)
        self._command_timer.setInterval(180)
        self._command_timer.timeout.connect(self._start_command_preview)
        self._command_preview_ready.connect(self._apply_command_preview, Qt.ConnectionType.QueuedConnection)
        self._vulkan_probed.connect(self._on_vulkan_probed, Qt.ConnectionType.QueuedConnection)
        self._track_hdr_ready.connect(self._apply_track_hdr, Qt.ConnectionType.QueuedConnection)

        self._sw_encoders: set[str] = {codec_id for codec_id, _ in SOFTWARE_VIDEO_CODECS}
        self._workflow.log_message.connect(self.log_message, Qt.ConnectionType.QueuedConnection)
        self._workflow.failed_work_dir_retained.connect(
            self.failed_work_dir_retained, Qt.ConnectionType.QueuedConnection,
        )
        self._hw_detected.connect(self._on_hw_detected, Qt.ConnectionType.QueuedConnection)
        self._hdr_meta_frame_probe_ready.connect(
            self._on_hdr_meta_frame_probe_ready,
            Qt.ConnectionType.QueuedConnection,
        )
        self._workflow.static_hdr_estimate_ready.connect(
            self._on_static_hdr_estimate_ready,
            Qt.ConnectionType.QueuedConnection,
        )
        self._workflow.static_hdr_estimate_failed.connect(
            self._on_static_hdr_estimate_failed,
            Qt.ConnectionType.QueuedConnection,
        )

        self._build_ui()
        self._initial_video_state = self._current_video_state()
        apply_translations(self)
        self._detection_tools = (config.tool_ffmpeg, getattr(config, "tool_nvencc", None) or None)
        self._executor.submit(self._detect_hw_encoders)
        try:
            EncodeWorkflow.cleanup_preview_dir(self._config.work_dir)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Construction de l'interface
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.setStyleSheet(f"background:{_C.BG_DEEP};")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self._page_layout = root     # défilement puis barre « Fichier de sortie »

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet(f"QScrollArea{{background:{_C.BG_DEEP};border:none;}}"
                             f"QScrollBar:vertical{{background:{_C.BG_DEEP};width:6px;border:none;}}"
                             f"QScrollBar::handle:vertical{{background:{_C.BORDER_LT};"
                             f"border-radius:3px;min-height:24px;}}"
                             f"QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{{height:0;}}")

        content = QWidget()
        content.setStyleSheet(f"background:{_C.BG_DEEP};")
        cl = QVBoxLayout(content)
        cl.setContentsMargins(28, 24, 28, 24)
        cl.setSpacing(20)
        cl.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)

        # --- Titre ---
        title = QLabel("Encodage Vidéo / Audio")
        title.setStyleSheet(f"font-size:22px;font-weight:700;color:{_C.TEXT_PRI};"
                            f"background:transparent;letter-spacing:-0.3px;")
        subtitle = QLabel("x265 · x264 · SVT-AV1 · NVENC/AMF/QSV — HDR10 · Tone mapping · Audio multicanal")
        subtitle.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:12px;background:transparent;")
        cl.addWidget(title)
        cl.addWidget(subtitle)
        cl.addWidget(_separator())

        self._tabs = QTabWidget()
        self._tabs.setDocumentMode(True)
        self._tabs.setUsesScrollButtons(False)
        self._tabs.setStyleSheet(
            f"QTabWidget::pane{{border:0;background:{_C.BG_DEEP};margin-top:8px;}}"
            f"QTabBar::tab{{background:transparent;color:{_C.TEXT_SEC};padding:7px 11px;"
            f"margin-right:4px;border:0;border-bottom:2px solid transparent;}}"
            f"QTabBar::tab:selected{{color:{_C.TEXT_PRI};background:{_C.BG_CARD};"
            f"border-bottom:2px solid {_C.ACCENT};border-radius:4px;}}"
            f"QTabBar::tab:hover{{color:{_C.TEXT_PRI};background:{_C.BG_HOVER};"
            f"border-radius:4px;}}"
        )
        self._tabs.addTab(self._build_sources_audio_tab(), "Sources & Audio")
        self._tabs.addTab(self._build_video_tab(), "Video")
        self._tabs.addTab(self._build_geometry_filters_tab(), "Géométrie / Filtres")
        self._tabs.addTab(self._build_preview_tab(), "Preview / Commande")
        cl.addWidget(self._tabs)
        cl.addStretch()

        scroll.setWidget(content)
        root.addWidget(scroll, stretch=1)
        self._scroll = scroll
        ScrollFade(scroll)

    def host_output_bar(self, bar: OutputBar) -> None:
        """Affiche la barre « Fichier de sortie » du panneau Conteneur sous le défilement de cette page."""
        self._page_layout.addWidget(bar)
        bar.show()      # reparentée : réaffichée tout de suite (le layout ne le fait qu'au tour de boucle suivant)
        bar.follow_scroll(self._scroll)

    def _new_tab_page(self) -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        page.setStyleSheet(f"background:{_C.BG_DEEP};")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(14)
        return page, layout

    def _build_sources_audio_tab(self) -> QWidget:
        page, layout = self._new_tab_page()
        layout.addWidget(_section_label("PISTE VIDÉO SOURCE"))
        layout.addWidget(self._build_video_source_card())
        layout.addWidget(_separator())
        layout.addWidget(_section_label("PISTES AUDIO"))
        self._audio_table = _AudioTable(self._config)
        self._audio_table.set_changed_callback(self._rebuild_preview)
        self._audio_table.track_meta_changed.connect(self.audio_track_meta_changed)
        self._audio_table.track_encoding_changed.connect(self.audio_track_encoding_changed)
        self._audio_table.track_removed.connect(self.audio_track_remove_requested)
        layout.addWidget(self._audio_table)

        add_track_row = QHBoxLayout()
        add_track_row.setSpacing(0)
        self._add_audio_btn = _secondary_button("＋  Ajouter une piste…")
        self._add_audio_btn.setEnabled(False)
        self._add_audio_btn.clicked.connect(self._on_add_audio_track)
        add_track_row.addWidget(self._add_audio_btn)
        add_track_row.addStretch()
        layout.addLayout(add_track_row)
        layout.addStretch()
        return page

    def _build_video_tab(self) -> QWidget:
        page, layout = self._new_tab_page()
        layout.addWidget(self._build_video_selector_row())
        layout.addWidget(_section_label("ENCODAGE VIDÉO"))
        layout.addWidget(self._build_video_card())
        layout.addWidget(_separator())
        layout.addWidget(_section_label("HDR"))
        layout.addWidget(self._build_hdr_card())
        layout.addStretch()
        return page

    def _build_geometry_filters_tab(self) -> QWidget:
        page, layout = self._new_tab_page()
        layout.addWidget(self._build_video_selector_row())
        self._geometry_copy_msg = self._build_transform_message_label()
        self._filters_copy_msg = self._geometry_copy_msg
        layout.addWidget(self._geometry_copy_msg)
        layout.addWidget(self._build_geometry_card())
        layout.addWidget(self._build_filters_card())
        layout.addStretch()
        return page

    def _build_preview_tab(self) -> QWidget:
        page, layout = self._new_tab_page()
        layout.addWidget(self._build_video_selector_row())

        layout.addWidget(_section_label("PREVIEW RÉELLE"))
        preview_card = _card()
        preview_layout = QVBoxLayout(preview_card)
        preview_layout.setContentsMargins(14, 12, 14, 12)
        preview_layout.setSpacing(10)

        controls = QGridLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setHorizontalSpacing(10)
        controls.setVerticalSpacing(8)

        mode_label = QLabel("Mode")
        mode_label.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        self._preview_mode_combo = QComboBox()
        self._preview_mode_combo.setObjectName("PreviewModeCombo")
        self._preview_mode_combo.setStyleSheet(_combo_style())
        self._preview_mode_combo.addItem("Image", "image")
        self._preview_mode_combo.addItem("Vidéo", "video")
        self._preview_mode_combo.currentIndexChanged.connect(self._on_preview_mode_changed)
        controls.addWidget(mode_label, 0, 0)
        controls.addWidget(self._preview_mode_combo, 1, 0)

        time_label = QLabel("Scène")
        time_label.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        time_row = QHBoxLayout()
        time_row.setContentsMargins(0, 0, 0, 0)
        time_row.setSpacing(6)
        self._preview_time_edit = QLineEdit("00:00:00.000")
        self._preview_time_edit.setObjectName("PreviewTimeEdit")
        self._preview_time_edit.setStyleSheet(_input_style())
        self._preview_time_edit.setPlaceholderText("HH:MM:SS.mmm")
        self._preview_time_edit.textEdited.connect(self._on_preview_time_edited)
        time_row.addWidget(self._preview_time_edit, 1)
        self._preview_random_btn = _secondary_button("Hasard")
        self._preview_random_btn.setObjectName("PreviewRandomButton")
        self._preview_random_btn.clicked.connect(self._on_random_preview_scene)
        time_row.addWidget(self._preview_random_btn)
        time_widget = QWidget()
        time_widget.setStyleSheet("background:transparent;")
        time_widget.setLayout(time_row)
        controls.addWidget(time_label, 0, 1)
        controls.addWidget(time_widget, 1, 1)

        duration_label = QLabel("Durée vidéo")
        duration_label.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        self._preview_duration_spin = QSpinBox()
        self._preview_duration_spin.setObjectName("PreviewDurationSpin")
        self._preview_duration_spin.setRange(5, 30)
        self._preview_duration_spin.setValue(10)
        self._preview_duration_spin.setSuffix(" s")
        self._preview_duration_spin.setStyleSheet(_input_style())
        controls.addWidget(duration_label, 0, 2)
        controls.addWidget(self._preview_duration_spin, 1, 2)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(8)
        self._preview_generate_btn = _primary_button("Générer")
        self._preview_generate_btn.setObjectName("PreviewGenerateButton")
        self._preview_generate_btn.clicked.connect(self._on_generate_preview)
        self._preview_cancel_btn = _secondary_button("Annuler")
        self._preview_cancel_btn.setObjectName("PreviewCancelButton")
        self._preview_cancel_btn.clicked.connect(self._on_cancel_preview)
        self._preview_cancel_btn.setEnabled(False)
        action_row.addWidget(self._preview_generate_btn)
        action_row.addWidget(self._preview_cancel_btn)
        action_row.addStretch()
        action_widget = QWidget()
        action_widget.setStyleSheet("background:transparent;")
        action_widget.setLayout(action_row)
        controls.addWidget(action_widget, 1, 3)
        controls.setColumnStretch(1, 1)
        preview_layout.addLayout(controls)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(10)
        self._preview_status = QLabel("Prêt.")
        self._preview_status.setObjectName("PreviewStatusLabel")
        self._preview_status.setWordWrap(True)
        self._preview_status.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        self._preview_progress = QProgressBar()
        self._preview_progress.setObjectName("PreviewProgressBar")
        self._preview_progress.setRange(0, 100)
        self._preview_progress.setValue(0)
        self._preview_progress.setFixedWidth(180)
        self._preview_progress.setFixedHeight(14)
        self._preview_progress.setTextVisible(True)
        self._preview_progress.setFormat("%p %")
        self._preview_progress.setVisible(False)
        self._preview_progress.setStyleSheet(
            f"QProgressBar{{background:{_C.BG_CARD};border:1px solid {_C.BORDER};"
            f"border-radius:5px;color:{_C.TEXT_PRI};font-size:10px;text-align:center;}}"
            f"QProgressBar::chunk{{background:{_C.ACCENT};border-radius:4px;}}"
        )
        status_row.addWidget(self._preview_status, 1)
        status_row.addWidget(self._preview_progress)
        preview_layout.addLayout(status_row)

        self._preview_scene_status = QLabel("")
        self._preview_scene_status.setObjectName("PreviewSceneStatusLabel")
        self._preview_scene_status.setWordWrap(True)
        self._preview_scene_status.setStyleSheet(f"color:{_C.TEXT_DIM};font-size:11px;background:transparent;")
        preview_layout.addWidget(self._preview_scene_status)

        self._preview_image = QLabel("Aucune image générée")
        self._preview_image.setObjectName("PreviewImageLabel")
        self._preview_image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview_image.setMinimumSize(0, 0)
        self._preview_image.setStyleSheet(
            f"QLabel{{background:{_C.BG_DEEP};color:{_C.TEXT_DIM};padding:10px;}}"
        )
        self._preview_scroll = QScrollArea()
        self._preview_scroll.setObjectName("PreviewImageScroll")
        self._preview_scroll.setWidget(self._preview_image)
        self._preview_scroll.setWidgetResizable(True)
        self._preview_scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview_scroll.setMinimumHeight(299)
        self._preview_scroll.setStyleSheet(
            f"QScrollArea{{background:{_C.BG_DEEP};border:1px solid {_C.BORDER};border-radius:6px;}}"
            f"QScrollBar:vertical,QScrollBar:horizontal{{background:{_C.BG_DEEP};width:8px;height:8px;border:none;}}"
            f"QScrollBar::handle{{background:{_C.BORDER_LT};border-radius:4px;min-height:24px;min-width:24px;}}"
            f"QScrollBar::add-line,QScrollBar::sub-line{{height:0;width:0;}}"
        )
        preview_layout.addWidget(self._preview_scroll, 1)

        nav_row = QHBoxLayout()
        nav_row.setContentsMargins(0, 0, 0, 0)
        nav_row.setSpacing(8)
        self._preview_prev_btn = _secondary_button("◀")
        self._preview_prev_btn.setObjectName("PreviewPrevButton")
        self._preview_prev_btn.setFixedWidth(46)
        self._preview_prev_btn.clicked.connect(self._on_preview_prev)
        self._preview_prev_btn.setEnabled(False)
        self._preview_next_btn = _secondary_button("▶")
        self._preview_next_btn.setObjectName("PreviewNextButton")
        self._preview_next_btn.setFixedWidth(46)
        self._preview_next_btn.clicked.connect(self._on_preview_next)
        self._preview_next_btn.setEnabled(False)
        self._preview_index_label = QLabel("— / —")
        self._preview_index_label.setObjectName("PreviewIndexLabel")
        self._preview_index_label.setStyleSheet(
            f"color:{_C.TEXT_PRI};font-size:11px;font-family:'JetBrains Mono',monospace;"
            f"background:transparent;min-width:60px;"
        )
        self._preview_index_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview_index_label.setFixedWidth(72)
        zoom_lbl = QLabel("Zoom")
        zoom_lbl.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        self._preview_zoom_slider = QSlider(Qt.Orientation.Horizontal)
        self._preview_zoom_slider.setObjectName("PreviewZoomSlider")
        self._preview_zoom_slider.setRange(10, 400)
        self._preview_zoom_slider.setSingleStep(10)
        self._preview_zoom_slider.setPageStep(25)
        self._preview_zoom_slider.setValue(100)
        self._preview_zoom_slider.setMinimumWidth(180)
        self._preview_zoom_slider.valueChanged.connect(self._on_preview_zoom_changed)
        self._preview_zoom_value_lbl = QLabel("100 %")
        self._preview_zoom_value_lbl.setObjectName("PreviewZoomValueLabel")
        self._preview_zoom_value_lbl.setStyleSheet(
            f"color:{_C.TEXT_PRI};font-size:11px;font-family:'JetBrains Mono',monospace;"
            f"background:transparent;min-width:54px;"
        )
        self._preview_zoom_value_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview_zoom_fit_btn = _secondary_button("Ajuster")
        self._preview_zoom_fit_btn.setObjectName("PreviewZoomFitButton")
        self._preview_zoom_fit_btn.clicked.connect(self._on_preview_zoom_fit)
        nav_row.addWidget(self._preview_prev_btn)
        nav_row.addWidget(self._preview_index_label)
        nav_row.addWidget(self._preview_next_btn)
        nav_row.addStretch()
        nav_row.addWidget(zoom_lbl)
        nav_row.addWidget(self._preview_zoom_slider, 1)
        nav_row.addWidget(self._preview_zoom_value_lbl)
        nav_row.addWidget(self._preview_zoom_fit_btn)
        preview_layout.addLayout(nav_row)

        video_result_row = QHBoxLayout()
        video_result_row.setContentsMargins(0, 0, 0, 0)
        video_result_row.setSpacing(8)
        video_lbl = QLabel("Vidéo :")
        video_lbl.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        self._preview_video_path_label = QLabel("")
        self._preview_video_path_label.setObjectName("PreviewVideoPathLabel")
        self._preview_video_path_label.setWordWrap(True)
        self._preview_video_path_label.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        self._preview_open_video_btn = _secondary_button("Ouvrir")
        self._preview_open_video_btn.setObjectName("PreviewOpenVideoButton")
        self._preview_open_video_btn.clicked.connect(self._open_preview_video)
        self._preview_open_video_btn.setEnabled(False)
        video_result_row.addWidget(video_lbl)
        video_result_row.addWidget(self._preview_video_path_label, 1)
        video_result_row.addWidget(self._preview_open_video_btn)
        video_result = QWidget()
        video_result.setObjectName("PreviewVideoResultRow")
        video_result.setStyleSheet("background:transparent;")
        video_result.setLayout(video_result_row)
        preview_layout.addWidget(video_result)
        self._preview_video_result_row = video_result

        layout.addWidget(preview_card)
        layout.addWidget(_separator())

        cmd_row = QHBoxLayout()
        cmd_row.addWidget(_section_label("APERÇU COMMANDE"))
        cmd_row.addStretch()
        copy_btn = _secondary_button("Copier")
        copy_btn.clicked.connect(self._copy_command)
        cmd_row.addWidget(copy_btn)
        layout.addLayout(cmd_row)

        self._cmd_preview = QPlainTextEdit()
        self._cmd_preview.setReadOnly(True)
        self._cmd_preview.setFixedHeight(220)
        mono = QFont("JetBrains Mono", 9)
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self._cmd_preview.setFont(mono)
        self._cmd_preview.setStyleSheet(
            f"QPlainTextEdit{{background:{_C.BG_DEEP};color:{_C.TEXT_SEC};"
            f"border:1px solid {_C.BORDER};border-radius:6px;padding:8px 12px;}}"
        )
        self._cmd_preview.setPlaceholderText(
            "Sélectionnez un fichier source et configurez l'encodage…"
        )
        layout.addWidget(self._cmd_preview)
        self._on_preview_mode_changed()
        layout.addStretch()
        return page

    def _build_video_source_card(self) -> QWidget:
        """Sélecteur de piste vidéo alimenté par l'onglet Conteneur."""
        card = _card()
        cl = QVBoxLayout(card)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)

        self._video_list = QListWidget()
        self._video_list.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self._video_list.setUniformItemSizes(True)
        self._video_list.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self._video_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._video_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._video_list.setStyleSheet(
            f"QListWidget{{background:{_C.BG_CARD};border:none;border-radius:6px;"
            f"color:{_C.TEXT_PRI};font-size:11px;font-family:'JetBrains Mono',monospace;}}"
            f"QListWidget::item{{padding:8px 12px;border-bottom:1px solid {_C.BORDER};}}"
            f"QListWidget::item:selected{{background:{_C.ACCENT_DIM};color:{_C.TEXT_PRI};}}"
            f"QListWidget::item:hover{{background:{_C.BG_HOVER};}}"
            f"QScrollBar:vertical{{background:{_C.BG_CARD};width:6px;border:none;}}"
            f"QScrollBar::handle:vertical{{background:{_C.BORDER_LT};"
            f"border-radius:3px;min-height:24px;}}"
            f"QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{{height:0;}}"
        )
        self._video_list.currentRowChanged.connect(self._on_video_row_changed)
        self._video_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._video_list.customContextMenuRequested.connect(self._on_video_list_menu)
        cl.addWidget(self._video_list)

        self._video_placeholder = QLabel(
            "Aucune piste vidéo — sélectionnez des fichiers dans l'onglet Conteneur"
        )
        self._video_placeholder.setStyleSheet(
            f"color:{_C.TEXT_DIM};font-size:11px;padding:14px;"
            f"background:transparent;"
        )
        self._video_placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        cl.addWidget(self._video_placeholder)

        self._video_list.setVisible(False)
        self._video_placeholder.setVisible(True)
        return card

    def apply_static_light_levels(self, path: Path, stream_index: int, max_cll: int, max_fall: int) -> bool:
        """MaxCLL/MaxFALL choisis dans HDR Studio, posés sur la piste vidéo correspondante.

        False si la piste n'est pas chargée ou si le codec courant ne permet pas de les modifier.
        """
        for row, (info, track, _color) in enumerate(self._video_tracks):
            if Path(info.path) == Path(path) and track.mkv_tid == stream_index:
                self._video_list.setCurrentRow(row)
                if not self._inject_hdr_cb.isEnabled() or self._max_cll.isReadOnly():
                    return False
                # Choix de l'utilisateur dans HDR Studio : saisie explicite, comme un clic et une frappe.
                self._static_hdr_manual = True
                self._static_hdr_field_manual["max_cll"] = True
                self._inject_hdr_cb.setChecked(True)
                self._max_cll.setText(f"{int(max_cll)},{int(max_fall)}")
                self._on_hdr_option_clicked("inject_hdr_meta", True)
                self._save_current_video_state()
                self._sync_hdr_metadata_provenance()
                return True
        return False

    def _request_fel_analysis(self) -> None:
        row = self._video_list.currentRow()
        if 0 <= row < len(self._video_tracks):
            file_info, track, _color = self._video_tracks[row]
            self.fel_analysis_requested.emit(file_info.path, track.mkv_tid)

    def _on_video_list_menu(self, pos) -> None:
        item = self._video_list.itemAt(pos)
        data = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if not data:
            return
        file_info, track = data
        menu = QMenu(self)
        action = menu.addAction(translate_text("Inspecter le HDR…"))
        if menu.exec(self._video_list.viewport().mapToGlobal(pos)) is action:
            self.hdr_studio_requested.emit(file_info.path, track.mkv_tid)

    def _build_video_selector_row(self) -> QWidget:
        row = QWidget()
        row.setStyleSheet("background:transparent;")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        label = QLabel("Piste vidéo")
        label.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        layout.addWidget(label)
        combo = QComboBox()
        combo.setStyleSheet(_combo_style())
        combo.setMinimumWidth(360)
        combo.currentIndexChanged.connect(lambda idx, c=combo: self._on_video_selector_changed(c, idx))
        self._video_selector_combos.append(combo)
        layout.addWidget(combo, 1)
        layout.addStretch()
        return row

    def _on_video_selector_changed(self, combo: QComboBox, index: int) -> None:
        if self._syncing_video_selectors or index < 0:
            return
        data = combo.itemData(index)
        try:
            row = int(data)
        except (TypeError, ValueError):
            return
        if hasattr(self, "_video_list") and 0 <= row < self._video_list.count():
            self._video_list.setCurrentRow(row)

    def _sync_video_selector_items(self) -> None:
        if not self._video_selector_combos:
            return
        self._syncing_video_selectors = True
        try:
            current = self._video_list.currentRow() if hasattr(self, "_video_list") else -1
            for combo in self._video_selector_combos:
                combo.blockSignals(True)
                combo.clear()
                for row, (file_info, track, _color) in enumerate(self._video_tracks):
                    codec = (track.orig_codec or track.codec or "").upper()
                    combo.addItem(f"{file_info.path.name} · #{track.mkv_tid} · {codec}", row)
                combo.setEnabled(bool(self._video_tracks))
                if 0 <= current < combo.count():
                    combo.setCurrentIndex(current)
                combo.blockSignals(False)
        finally:
            self._syncing_video_selectors = False

    def _set_video_selector_row(self, row: int) -> None:
        if not self._video_selector_combos:
            return
        self._syncing_video_selectors = True
        try:
            for combo in self._video_selector_combos:
                if 0 <= row < combo.count():
                    combo.blockSignals(True)
                    combo.setCurrentIndex(row)
                    combo.blockSignals(False)
        finally:
            self._syncing_video_selectors = False

    # ------------------------------------------------------------------
    # API publique — appelée par MainWindow depuis RemuxPanel
    # ------------------------------------------------------------------

    def reset(self) -> None:
        """Réinitialise le panneau après suppression de toutes les sources."""
        if self._preview_signals is not None:
            self._preview_signals.cancel()
        self._set_preview_running(False)
        self._invalidate_hdr_meta_frame_probe()
        self.set_video_tracks([])
        self._duration_s = None
        self._video_settings_by_entry_id.clear()
        self._static_hdr_estimate_prompted.clear()
        self._apply_all_video_cb.setChecked(False)
        self._hdr_common_intent = {}
        self._tonemap_common_choice = None
        self._apply_video_state(self._initial_video_state)
        self._update_passthrough_controls()
        self._profile_combo.setCurrentIndex(-1)
        self._profile_name.clear()
        self.set_audio_tracks([])

        self._preview_captures.clear()
        self._preview_current_index = 0
        self._preview_current_pixmap = None
        self._show_preview_capture(0)
        self._preview_video_path = None
        self._preview_video_path_label.clear()
        self._preview_open_video_btn.setEnabled(False)
        self._preview_mode_combo.setCurrentIndex(0)
        self._preview_time_edit.setText("00:00:00.000")
        self._preview_random_scene = False
        self._preview_duration_spin.setValue(10)
        self._preview_zoom_slider.setValue(100)
        self._preview_status.setText("Prêt.")
        self._preview_scene_status.clear()
        self._command_copy_pending = False
        self._command_timer.stop()
        self._apply_command_preview(self._command_generation, "")

    def set_video_tracks(self, tracks: list[tuple]) -> None:
        """Met à jour la liste des pistes vidéo depuis l'onglet Conteneur."""
        for info, *_rest in tracks:
            self._workflow.remember_ffprobe_payload(
                info.path,
                getattr(info, "ffprobe_json", None),
                source_key=getattr(info, "ffprobe_source_key", None),
            )
        self._save_current_video_state()
        selected_entry_id = self._current_video_entry_id
        self._video_tracks = tracks  # intention HDR commune conservée : paramètre du mode global
        self._sync_codec_item_availability()
        self._video_list.blockSignals(True)
        self._video_list.clear()

        if not tracks:
            self._track_hdr_requests.clear()
            self._video_list.setVisible(False)
            self._video_placeholder.setVisible(True)
            self._adjust_video_list_height()
            self._sync_video_selector_items()
            self._file_info = None
            self.ready_changed.emit(False)
            self._video_list.blockSignals(False)
            self._current_video_entry_id = None
            self.video_tracks_encoding_changed.emit([])
            self._rebuild_preview()
            return

        self._video_placeholder.setVisible(False)
        self._video_list.setVisible(True)

        for file_info, track, color in tracks:
            state = self._video_settings_by_entry_id.get(self._video_entry_id(track))
            text = self._video_source_row_text(file_info, track, state=state)
            item = QListWidgetItem(text)
            item.setSizeHint(QSize(0, self._VIDEO_SOURCE_ROW_H))
            item.setData(Qt.ItemDataRole.UserRole, (file_info, track))
            item.setForeground(QBrush(QColor(color)))
            self._apply_video_source_item_style(item, state)
            self._video_list.addItem(item)

        active_ids = {self._video_entry_id(track) for _info, track, _color in tracks}
        self._video_settings_by_entry_id = {
            entry_id: settings
            for entry_id, settings in self._video_settings_by_entry_id.items()
            if entry_id in active_ids
        }
        target_row = 0
        if selected_entry_id is not None:
            for row, (_info, track, _color) in enumerate(tracks):
                if self._video_entry_id(track) == selected_entry_id:
                    target_row = row
                    break

        self._video_list.setCurrentRow(target_row)
        self._video_list.blockSignals(False)
        self._adjust_video_list_height()
        self._sync_video_selector_items()
        info, track, _ = tracks[target_row]
        if (
            selected_entry_id == self._video_entry_id(track)
            and self._file_info is info
            and self._displayed_bluray_base_only == bool(track.bluray_base_only)
        ):
            # Un réordonnancement ne change pas les réglages de la vidéo
            # courante. Réappliquer tous les contrôles déclencherait leurs
            # signaux et invaliderait inutilement les analyses HDR en vol.
            self._set_video_selector_row(target_row)
            self._rebuild_preview()
        else:
            self._on_video_row_changed(target_row)
        self._ensure_video_states_for_active_tracks()
        self._queue_track_hdr_metadata()

    def _adjust_video_list_height(self) -> None:
        """Ajuste la hauteur de la liste vidéo, avec scrollbar au-delà de 10 lignes."""
        n = self._video_list.count()
        if n == 0:
            self._video_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._video_list.setFixedHeight(0)
            return
        row_h = self._VIDEO_SOURCE_ROW_H
        visible = min(n, self._MAX_VISIBLE_VIDEO_SOURCE_ROWS)
        frame_h = self._video_list.frameWidth() * 2
        self._video_list.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
            if n > self._MAX_VISIBLE_VIDEO_SOURCE_ROWS
            else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._video_list.setFixedHeight(visible * row_h + frame_h + 2)

    def _on_video_row_changed(self, row: int) -> None:
        if row < 0 or row >= len(self._video_tracks):
            return
        self._save_current_video_state()
        file_info, track, _color = self._video_tracks[row]
        self._current_video_entry_id = self._video_entry_id(track)
        self._set_video_selector_row(row)
        self._apply_file_info(file_info, track)

    def _apply_file_info(self, info: FileInfo, track: TrackEntry | None = None) -> None:
        """Applique les infos d'un FileInfo sélectionné comme source d'encodage."""
        # Un éventuel fallback ffprobe de la piste précédemment sélectionnée
        # ne doit jamais mettre à jour les champs HDR de la nouvelle piste.
        self._invalidate_hdr_meta_frame_probe()
        self._file_info  = info
        self._displayed_bluray_base_only = bool(track is not None and track.bluray_base_only)
        self._duration_s = info.duration_s

        selected_video = (
            self._video_track_for_entry(info, track)
            if track is not None
            else info.primary_video
        )
        settings = (
            self._video_settings_by_entry_id.get(self._current_video_entry_id)
            if self._current_video_entry_id is not None
            else None
        )
        if settings is None and selected_video:
            # La première piste n'a pas encore d'état : les signaux HDR qui
            # suivent peuvent le sauvegarder. Auto suit la profondeur de la
            # source sans figer une valeur qui fuirait vers d'autres pistes
            # (« Appliquer à toutes ») ou dans un profil.
            # Piste sans état (nouvelle source) : rien des saisies de la piste affichée avant elle.
            self._static_hdr_manual = False
            self._static_hdr_field_manual = {"master_display": False, "max_cll": False}
            # Mode global : choix commun du tone mapping, comme les pistes qui le reçoivent par propagation.
            self._tonemap_choice = self._tonemap_common_choice if self._video_apply_all else None
            if track is not None and self._current_video_entry_id is not None:
                # Valeurs HDR10 de la source connues dès le premier état : le préremplissage ci-dessous
                # reste classé « source » (provenance par champ, mesure FEL), pas « saisie ».
                self._video_settings_by_entry_id[self._current_video_entry_id] = (
                    self._default_video_state_for_track(info=info, track=track))
            blocked = self._bit_depth_combo.blockSignals(True)
            self._set_combo_data(self._bit_depth_combo, "auto")
            self._bit_depth_combo.blockSignals(blocked)
            self._prefill_hdr_meta(
                selected_video.raw,
                info.path,
                info.mediainfo_json,
                probe_frames=False,
                streams=[video.raw for video in info.video_tracks],
            )

        pass  # Fichier de sortie géré par RemuxPanel

        self.ready_changed.emit(True)
        if settings is not None:
            self._apply_video_state(settings)
            self._update_passthrough_controls(auto_check=False)
        else:
            self._update_passthrough_controls(auto_check=True)
            # Piste sans état affichée dans le codec courant (Copy au départ) : édition HDR10 selon la règle du cœur,
            # comme après un changement de codec ou un état relu.
            self._sync_hdr_metadata_field_editability(str(self._codec_combo.currentData() or "copy"))
            self._save_current_video_state()
            if self._video_apply_all:
                self._propagate_current_video_state_to_all(force_current=False)
        hdr_lbl = (
            selected_video.hdr_label if selected_video is not None
            else (info.primary_video.hdr_label if info.primary_video else info.hdr_type.label())
        )
        self.log_message.emit(
            "OK",
            f"{info.path.name} — "
            f"{len(info.video_tracks)}V  {len(info.audio_tracks)}A  "
            f"{len(info.subtitle_tracks)}S  {hdr_lbl}",
        )
        self._rebuild_preview()

    def set_audio_tracks(self, tracks: list[tuple]) -> None:
        """Met à jour les pistes audio depuis les pistes activées dans l'onglet Conteneur.
        tracks : list[tuple[AudioTrack, str, Path, TrackEntry]]
        """
        self._audio_tracks_data = tracks
        self._add_audio_btn.setEnabled(any(self._is_original_audio_source(t) for t in tracks))

        default_codec   = "copy"
        default_bitrate = None
        profile_name = self._profile_combo.currentText()
        if profile_name:
            for p in self._profiles.load_all():
                if p.name == profile_name:
                    default_codec   = p.default_audio_codec
                    default_bitrate = p.default_audio_bitrate_kbps
                    break

        self._audio_table.load_tracks(tracks, default_codec, default_bitrate)
        self._audio_table.emit_encoding_plans()
        self._rebuild_preview()

    # ------------------------------------------------------------------
    # Carte encodage vidéo
    # ------------------------------------------------------------------

    def _build_video_card(self) -> QWidget:
        card = _card()
        cl = QVBoxLayout(card)
        cl.setContentsMargins(16, 14, 16, 14)
        cl.setSpacing(12)

        # Ligne codec (toujours visible)
        r1 = QHBoxLayout()
        r1.setSpacing(12)
        codec_lbl = QLabel("Codec")
        codec_lbl.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        r1.addWidget(codec_lbl)
        self._codec_combo = QComboBox()
        self._codec_combo.setStyleSheet(_combo_style())
        self._codec_combo.setMinimumWidth(220)
        self._codec_combo.setIconSize(QSize(14, 14))
        self._populate_codec_combo()
        self._codec_combo.currentIndexChanged.connect(self._on_codec_changed)
        r1.addWidget(self._codec_combo)
        self._apply_all_video_cb = QCheckBox("Appliquer à toutes les pistes")
        self._apply_all_video_cb.setChecked(False)
        self._apply_all_video_cb.setStyleSheet(_checkbox_style())
        self._apply_all_video_cb.toggled.connect(self._on_apply_all_video_toggled)
        r1.addWidget(self._apply_all_video_cb)
        r1.addStretch()
        cl.addLayout(r1)

        # Contrôles d'encodage (masqués quand codec = copy)
        self._video_encode_controls = QWidget()
        self._video_encode_controls.setStyleSheet("background:transparent;")
        enc_cl = QVBoxLayout(self._video_encode_controls)
        enc_cl.setContentsMargins(0, 0, 0, 0)
        enc_cl.setSpacing(12)

        rp = QHBoxLayout()
        rp.setSpacing(12)
        depth_lbl = QLabel("Profondeur")
        depth_lbl.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        rp.addWidget(depth_lbl)
        self._bit_depth_combo = QComboBox()
        self._bit_depth_combo.addItem("Auto", "auto")
        self._bit_depth_combo.addItem("8 bits", "8")
        self._bit_depth_combo.addItem("10 bits", "10")
        self._bit_depth_combo.setToolTip(
            "Auto : profondeur source 8/10 bits, 10 bits pour une sortie HDR.\n"
            "H.264 x264 10 bits utilise High10 : compatibilité limitée avec les lecteurs matériels."
        )
        self._bit_depth_combo.currentIndexChanged.connect(self._on_bit_depth_changed)
        rp.addWidget(self._bit_depth_combo)
        preset_lbl = QLabel("Preset")
        preset_lbl.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        rp.addWidget(preset_lbl)
        self._preset_combo = QComboBox()
        self._preset_combo.setStyleSheet(_combo_style())
        self._preset_combo.setMinimumWidth(120)
        self._preset_combo.currentIndexChanged.connect(lambda _: self._rebuild_preview())
        rp.addWidget(self._preset_combo)
        rp.addStretch()
        enc_cl.addLayout(rp)

        # Ligne mode qualité
        r2 = QHBoxLayout()
        r2.setSpacing(12)
        mode_lbl = QLabel("Mode")
        mode_lbl.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        self._mode_combo = QComboBox()
        self._mode_combo.setStyleSheet(_combo_style())
        # Modes de débit du codec (catalog.VIDEO_RATE_CONTROLS), peuplé par
        # _refresh_mode_combo() ; les modes refusés par le pilote sont écartés.
        self._mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        r2.addWidget(mode_lbl)
        r2.addWidget(self._mode_combo)
        r2.addSpacing(16)
        self._quality_value_label = QLabel("CRF")
        self._quality_value_label.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        r2.addWidget(self._quality_value_label)

        # Valeur de qualité (pile : CRF logiciel / qualité matérielle / aucune),
        # débit et taille cible affichés à côté selon le mode.
        self._quality_stack = QStackedWidget()

        # Page 0 : CRF
        crf_w = QWidget()
        crf_w.setStyleSheet("background:transparent;")
        crf_l = QHBoxLayout(crf_w)
        crf_l.setContentsMargins(0, 0, 0, 0)
        crf_l.setSpacing(8)
        self._crf_slider = QSlider(Qt.Orientation.Horizontal)
        self._crf_slider.setRange(0, 51)
        self._crf_slider.setValue(18)
        self._crf_slider.setFixedWidth(160)
        self._crf_slider.setStyleSheet(
            f"QSlider::groove:horizontal{{height:4px;background:{_C.BG_ACTIVE};"
            f"border-radius:2px;}}"
            f"QSlider::handle:horizontal{{width:14px;height:14px;margin:-5px 0;"
            f"background:{_C.ACCENT};border-radius:7px;}}"
            f"QSlider::sub-page:horizontal{{background:{_C.ACCENT};border-radius:2px;}}"
        )
        self._crf_spin = self._make_quality_spin(18)
        self._crf_slider.valueChanged.connect(self._crf_spin.setValue)
        self._crf_spin.valueChanged.connect(self._crf_slider.setValue)
        self._crf_slider.valueChanged.connect(lambda _: self._rebuild_preview())
        crf_l.addWidget(self._crf_slider)
        crf_l.addWidget(self._crf_spin)
        self._quality_stack.addWidget(crf_w)

        # Page 1 : CQ (HW only — qualité constante côté NVENC/AMF/QSV/VAAPI)
        cq_w = QWidget()
        cq_w.setStyleSheet("background:transparent;")
        cq_l = QHBoxLayout(cq_w)
        cq_l.setContentsMargins(0, 0, 0, 0)
        cq_l.setSpacing(8)
        self._cq_slider = QSlider(Qt.Orientation.Horizontal)
        self._cq_slider.setRange(0, 51)
        self._cq_slider.setValue(26)
        self._cq_slider.setFixedWidth(160)
        self._cq_slider.setStyleSheet(
            f"QSlider::groove:horizontal{{height:4px;background:{_C.BG_ACTIVE};"
            f"border-radius:2px;}}"
            f"QSlider::handle:horizontal{{width:14px;height:14px;margin:-5px 0;"
            f"background:{_C.ACCENT};border-radius:7px;}}"
            f"QSlider::sub-page:horizontal{{background:{_C.ACCENT};border-radius:2px;}}"
        )
        self._cq_spin = self._make_quality_spin(26)
        self._cq_slider.valueChanged.connect(self._cq_spin.setValue)
        self._cq_spin.valueChanged.connect(self._cq_slider.setValue)
        self._cq_slider.valueChanged.connect(lambda _: self._rebuild_preview())
        cq_l.addWidget(self._cq_slider)
        cq_l.addWidget(self._cq_spin)
        self._quality_stack.addWidget(cq_w)

        # Page 2 : aucune valeur de qualité (modes à débit)
        empty_w = QWidget()
        empty_w.setStyleSheet("background:transparent;")
        self._quality_stack.addWidget(empty_w)

        # Débit (kbps)
        br_w = QWidget()
        br_w.setStyleSheet("background:transparent;")
        br_l = QHBoxLayout(br_w)
        br_l.setContentsMargins(0, 0, 0, 0)
        br_l.setSpacing(6)
        self._bitrate_edit = QLineEdit("5000")
        self._bitrate_edit.setValidator(QIntValidator(1, _INT_INPUT_MAX, self._bitrate_edit))
        self._bitrate_edit.setStyleSheet(_input_style())
        self._bitrate_edit.setFixedWidth(100)
        self._bitrate_edit.textChanged.connect(lambda _: self._rebuild_preview())
        br_lbl = QLabel("kbps")
        br_lbl.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        br_l.addWidget(self._bitrate_edit)
        br_l.addWidget(br_lbl)
        self._bitrate_widget = br_w

        # Taille cible (Mo)
        sz_w = QWidget()
        sz_w.setStyleSheet("background:transparent;")
        sz_l = QHBoxLayout(sz_w)
        sz_l.setContentsMargins(0, 0, 0, 0)
        sz_l.setSpacing(6)
        self._size_edit = QLineEdit("4000")
        self._size_edit.setValidator(QIntValidator(1, _INT_INPUT_MAX, self._size_edit))
        self._size_edit.setStyleSheet(_input_style())
        self._size_edit.setFixedWidth(100)
        self._size_edit.setToolTip(translate_text(
            "Taille du fichier complet : audio, sous-titres, pièces jointes et vidéo copiée "
            "sont déduits, le reste est réparti entre les pistes vidéo encodées.\n"
            "Logiciel : 2 passes. Matériel : 1 passe VBR plafonnée (taille approchée)."
        ))
        self._size_edit.textChanged.connect(self._on_file_size_changed)
        sz_lbl = QLabel("Mio")
        sz_lbl.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        sz_l.addWidget(self._size_edit)
        sz_l.addWidget(sz_lbl)
        self._size_widget = sz_w

        r2.addWidget(self._quality_stack)
        r2.addWidget(br_w)
        r2.addWidget(sz_w)
        r2.addStretch()
        enc_cl.addLayout(r2)

        # Params avancés
        adv_lbl = QLabel("Params avancés  (x265-params / svtav1-params / flags HW)")
        adv_lbl.setStyleSheet(f"color:{_C.TEXT_DIM};font-size:10px;background:transparent;")
        enc_cl.addWidget(adv_lbl)
        adv_row = QHBoxLayout()
        adv_row.setContentsMargins(0, 0, 0, 0)
        adv_row.setSpacing(8)
        self._extra_params = QLineEdit()
        self._extra_params.setPlaceholderText("ex. no-open-gop=1:hdr10=1:hdr10-opt=1  ·  -spatial-aq 1 -rc-lookahead 32")
        self._extra_params.setStyleSheet(_input_style())
        self._extra_params.textChanged.connect(lambda _: self._rebuild_preview())
        adv_row.addWidget(self._extra_params, 1)
        self._edit_extra_btn = _secondary_button("Éditer…")
        self._edit_extra_btn.setToolTip("Ouvrir l'éditeur visuel de paramètres pour le codec sélectionné")
        self._edit_extra_btn.clicked.connect(self._open_extra_params_dialog)
        adv_row.addWidget(self._edit_extra_btn)
        enc_cl.addLayout(adv_row)

        # Profils — section repliée à l'intérieur des contrôles d'encodage
        profiles_lbl = QLabel("Profils d'encodage")
        profiles_lbl.setStyleSheet(f"color:{_C.TEXT_DIM};font-size:10px;background:transparent;")
        enc_cl.addWidget(profiles_lbl)
        enc_cl.addWidget(self._build_profiles_row())

        cl.addWidget(self._video_encode_controls)

        self._on_codec_changed()   # initialise preset combo + visibility
        return card

    def _build_hdr_card(self) -> QWidget:
        card = _card()
        cl = QVBoxLayout(card)
        cl.setContentsMargins(16, 14, 16, 14)
        cl.setSpacing(10)

        # 1. Injection métadonnées HDR10 statiques
        self._inject_hdr_cb = QCheckBox("Injecter les métadonnées HDR10 statiques (ST 2086 / MaxCLL)")
        self._inject_hdr_cb.setStyleSheet(_checkbox_style())
        self._inject_hdr_cb.stateChanged.connect(self._on_hdr_toggle)
        self._inject_hdr_cb.clicked.connect(self._on_hdr_clicked)
        cl.addWidget(self._inject_hdr_cb)

        self._hdr_meta_widget = QWidget()
        self._hdr_meta_widget.setStyleSheet("background:transparent;")
        hm_l = QVBoxLayout(self._hdr_meta_widget)
        hm_l.setContentsMargins(20, 4, 0, 4)
        hm_l.setSpacing(6)

        r_md = QHBoxLayout()
        r_md.setSpacing(8)
        md_lbl = QLabel("Master Display")
        md_lbl.setFixedWidth(110)
        md_lbl.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        self._master_display = QLineEdit()
        self._master_display.setPlaceholderText(
            "G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(40000000,50)"
        )
        self._master_display.setStyleSheet(_input_style())
        self._master_display.textChanged.connect(lambda _: self._rebuild_preview())
        r_md.addWidget(md_lbl)
        r_md.addWidget(self._master_display)
        hm_l.addLayout(r_md)

        r_cll = QHBoxLayout()
        r_cll.setSpacing(8)
        cll_lbl = QLabel("MaxCLL / MaxFALL")
        cll_lbl.setFixedWidth(110)
        cll_lbl.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        self._max_cll = QLineEdit()
        self._max_cll.setPlaceholderText("1000,400")
        self._max_cll.setFixedWidth(160)
        self._max_cll.setStyleSheet(_input_style())
        self._max_cll.textChanged.connect(lambda _: self._rebuild_preview())
        r_cll.addWidget(cll_lbl)
        r_cll.addWidget(self._max_cll)
        self._hdr_meta_source_btn = _secondary_button("Valeurs source")
        self._hdr_meta_source_btn.setToolTip("Restaure les métadonnées HDR10 lues dans la source.")
        self._hdr_meta_source_btn.clicked.connect(self._restore_source_hdr_metadata)
        r_cll.addWidget(self._hdr_meta_source_btn)
        r_cll.addStretch()
        hm_l.addLayout(r_cll)

        self._hdr_meta_provenance = QLabel()
        self._hdr_meta_provenance.setWordWrap(True)
        self._hdr_meta_provenance.setStyleSheet(
            f"color:{_C.TEXT_DIM};font-size:10px;background:transparent;"
        )
        hm_l.addWidget(self._hdr_meta_provenance)
        self._master_display.textChanged.connect(lambda _: self._sync_hdr_metadata_provenance())
        self._max_cll.textChanged.connect(lambda _: self._sync_hdr_metadata_provenance())
        # Saisie de l'utilisateur (textEdited : jamais un remplissage programmatique) : valeur explicite.
        self._master_display.textEdited.connect(lambda _: self._mark_static_hdr_field("master_display"))
        self._max_cll.textEdited.connect(lambda _: self._mark_static_hdr_field("max_cll"))

        self._hdr_meta_widget.setVisible(False)
        cl.addWidget(self._hdr_meta_widget)

        cl.addWidget(_separator())

        # 2. Passthrough Dolby Vision RPU
        self._copy_dv_cb = QCheckBox("Copier le RPU Dolby Vision depuis la source")
        self._copy_dv_cb.setStyleSheet(_checkbox_style())
        self._copy_dv_cb.setEnabled(False)
        self._copy_dv_cb.stateChanged.connect(self._on_dv_toggle)
        self._copy_dv_cb.clicked.connect(lambda checked: self._on_hdr_option_clicked("copy_dv", checked))
        cl.addWidget(self._copy_dv_cb)
        # Conversion P8.1 : choix de l'utilisateur, affichage figé quand le traitement l'impose.
        self._dovi_profile_choice = "0"
        self._dovi_p81_cb = QCheckBox(translate_text("Convertir en P8.1 (retire la couche d’amélioration MEL/FEL)"))
        self._dovi_p81_cb.setStyleSheet(_checkbox_style())
        self._dovi_p81_cb.clicked.connect(self._on_dovi_p81_clicked)
        self._dovi_profile_widget = QWidget()
        self._dovi_profile_widget.setStyleSheet("background:transparent;")
        dp_l = QHBoxLayout(self._dovi_profile_widget)
        dp_l.setContentsMargins(20, 0, 0, 0)
        dp_l.setSpacing(12)
        dp_l.addWidget(self._dovi_p81_cb)
        # Traitement Dolby Vision prévu (conversion P7/P5 → P8.1), à côté de la case.
        self._dovi_p81_note = QLabel()
        self._dovi_p81_note.setWordWrap(True)
        self._dovi_p81_note.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        self._dovi_p81_note.setVisible(False)
        dp_l.addWidget(self._dovi_p81_note, 1)
        self._dovi_profile_widget.setVisible(False)
        cl.addWidget(self._dovi_profile_widget)
        self._bake_fel_choice: bool | None = None
        self._bake_fel_cb = QCheckBox(translate_text("Intégrer la couche FEL à l’image avant encodage"))
        self._bake_fel_cb.setStyleSheet(_checkbox_style())
        self._bake_fel_cb.setToolTip(translate_text(
            "Reconstruit l’image Dolby Vision avec la couche FEL avant les filtres et l’encodage. "
            "Fonctionne aussi sans conserver le RPU. La présence d’un FEL est confirmée au lancement. "
            "Nécessite l’extension mvo-fel."
        ))
        self._bake_fel_cb.clicked.connect(self._on_fel_clicked)
        fel_row = QHBoxLayout()
        fel_row.setSpacing(8)
        fel_row.addWidget(self._bake_fel_cb)
        self._fel_analyse_btn = _secondary_button(translate_text("Analyser l'apport du FEL…"))
        self._fel_analyse_btn.setToolTip(translate_text(
            "Ouvre HDR Studio : apport de la couche FEL par catégorie (ton, hautes lumières, détail…) "
            "et survie à l'encodage."))
        self._fel_analyse_btn.clicked.connect(self._request_fel_analysis)
        self._fel_analyse_btn.setVisible(False)
        fel_row.addWidget(self._fel_analyse_btn)
        fel_row.addStretch()
        cl.addLayout(fel_row)
        from ui.panels.encode_panel.fel_device_combo import FelDeviceCombo
        from ui.panels.encode_panel.fel_precision_combo import FelPrecisionCombo
        self._fel_precision_choice = "exact"
        self._fel_precision_combo = FelPrecisionCombo(_C.WARN)
        self._fel_precision_combo.setStyleSheet(_combo_style())
        self._fel_precision_combo.activated.connect(self._on_fel_precision_changed)
        cl.addWidget(self._sub_setting_row(translate_text("Précision de la reconstruction FEL"), self._fel_precision_combo))
        self._fel_device_choice = "auto"
        self._fel_device_combo = FelDeviceCombo()
        self._fel_device_combo.setStyleSheet(_combo_style())
        self._fel_device_combo.setToolTip(translate_text(
            "Auto selon la précision : Lent, GPU dédié calculant en double précision, sinon CPU ; "
            "Standard, GPU dédié puis intégré calculant en double précision, sinon CPU ; Rapide, GPU dédié, "
            "puis intégré, puis CPU. Entre GPU dédiés, il tient compte des autres étapes et de la charge connue. "
            "Un GPU sans double précision passe sur CPU en Lent et en Standard."
        ))
        self._fel_device_combo.activated.connect(self._on_fel_device_changed)
        cl.addWidget(self._sub_setting_row(translate_text("Moteur de reconstruction FEL"), self._fel_device_combo))
        self._fel_extensions_link = QLabel(
            "<a href='manage'>" + translate_text("Gérer les extensions") + "</a>"
        )
        self._fel_extensions_link.setStyleSheet("background:transparent;")
        self._fel_extensions_link.linkActivated.connect(lambda _: self.extensions_page_requested.emit())
        self._fel_extensions_link.hide()
        cl.addWidget(self._fel_extensions_link)

        # Alerte visuelle pour Dolby Vision non supporté
        self._dovi_warning_widget = QWidget()
        self._dovi_warning_widget.setObjectName("DoviWarningWidget")
        self._dovi_warning_widget.setStyleSheet(
            f"QWidget#DoviWarningWidget {{"
            f"  background: {_C.BADGE_ERROR_BG};"
            f"  border: 1px solid {_C.WARN};"
            f"  border-radius: 6px;"
            f"}}"
        )
        dw_l = QHBoxLayout(self._dovi_warning_widget)
        dw_l.setContentsMargins(10, 6, 10, 6)
        dw_l.setSpacing(8)

        self._dovi_warning_icon = QLabel("⚠️")
        self._dovi_warning_icon.setStyleSheet("font-size: 14px; background: transparent; border: none;")
        self._dovi_warning_text = QLabel()
        self._dovi_warning_text.setWordWrap(True)
        self._dovi_warning_text.setStyleSheet(
            f"color: {_C.WARN}; font-size: 11px; background: transparent; border: none; font-weight: 500;"
        )
        dw_l.addWidget(self._dovi_warning_icon)
        dw_l.addWidget(self._dovi_warning_text, 1)
        self._dovi_warning_widget.setVisible(False)
        cl.addWidget(self._dovi_warning_widget)


        # Traitement Dolby Vision réellement prévu (matrice V30, dovi_policy).
        self._dovi_plan_label = QLabel()
        self._dovi_plan_label.setWordWrap(True)
        self._dovi_plan_label.setStyleSheet(
            f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;padding-left:20px;"
        )
        self._dovi_plan_label.setVisible(False)
        cl.addWidget(self._dovi_plan_label)

        # 3. Passthrough HDR10+ SEI
        self._copy_hdr10plus_cb = QCheckBox("Copier les métadonnées HDR10+ depuis la source")
        self._copy_hdr10plus_cb.setStyleSheet(_checkbox_style())
        self._copy_hdr10plus_cb.setEnabled(False)
        self._copy_hdr10plus_cb.stateChanged.connect(lambda _: self._on_hdr10plus_toggled())
        self._copy_hdr10plus_cb.clicked.connect(self._on_copy_hdr10plus_clicked)
        cl.addWidget(self._copy_hdr10plus_cb)
        # 3 bis. HDR10+ généré depuis le Dolby Vision (remplace celui de la source, Copy compris).
        self._generate_hdr10plus_cb = QCheckBox("Générer les métadonnées HDR10+ depuis le Dolby Vision")
        self._generate_hdr10plus_cb.setStyleSheet(_checkbox_style())
        self._generate_hdr10plus_cb.setEnabled(False)
        self._generate_hdr10plus_cb.clicked.connect(self._on_generate_hdr10plus_clicked)
        cl.addWidget(self._generate_hdr10plus_cb)
        self._generate_hdr10plus_note = QLabel()
        self._generate_hdr10plus_note.setWordWrap(True)
        self._generate_hdr10plus_note.setStyleSheet(
            f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;padding-left:20px;"
        )
        self._generate_hdr10plus_note.linkActivated.connect(lambda _: self.extensions_page_requested.emit())
        self._generate_hdr10plus_note.setVisible(False)
        cl.addWidget(self._generate_hdr10plus_note)
        # FEL intégré : HDR10+ mesuré sur l'image reconstruite, ou celui de la source (BL).
        self._fel_hdr10plus_choice = "recompute"
        self._fel_hdr10plus_combo = QComboBox()
        self._fel_hdr10plus_combo.setStyleSheet(_combo_style())
        self._fel_hdr10plus_combo.addItem(translate_text("Recalculé sur l’image reconstruite (recommandé)"), "recompute")
        self._fel_hdr10plus_combo.addItem(translate_text("Conservé depuis la source (décrit la BL)"), "source")
        self._fel_hdr10plus_combo.setToolTip(translate_text(
            "Recalculé : statistiques HDR10+ (profil A) et MaxCLL/MaxFALL mesurés sur l’image reconstruite "
            "par plan Dolby Vision, puis injectés après l’encodage (HEVC, extension mvo-fel 0.3.0 ou plus). "
            "Conservé : HDR10+ de la source, calculé sur la BL sans l’apport du FEL."
        ))
        self._fel_hdr10plus_combo.activated.connect(self._on_fel_hdr10plus_changed)
        self._fel_hdr10plus_widget = self._sub_setting_row(translate_text("HDR10+ avec FEL intégré"), self._fel_hdr10plus_combo)
        self._fel_hdr10plus_widget.setVisible(False)
        cl.addWidget(self._fel_hdr10plus_widget)

        cl.addWidget(_separator())

        # 4. Tone mapping HDR→SDR
        self._tonemap_cb = QCheckBox("Tone-mapping HDR → SDR  (zscale + tonemap)")
        self._tonemap_cb.setStyleSheet(_checkbox_style())
        self._tonemap_cb.stateChanged.connect(self._on_tonemap_toggle)
        self._tonemap_cb.clicked.connect(self._on_tonemap_clicked)
        cl.addWidget(self._tonemap_cb)

        self._tonemap_algo_widget = QWidget()
        self._tonemap_algo_widget.setStyleSheet("background:transparent;")
        ta_l = QHBoxLayout(self._tonemap_algo_widget)
        ta_l.setContentsMargins(20, 0, 0, 0)
        ta_l.setSpacing(8)
        algo_lbl = QLabel("Algorithme")
        algo_lbl.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        self._tonemap_algo = QComboBox()
        self._tonemap_algo.setStyleSheet(_combo_style())
        for algo in TONEMAP_ALGORITHMS:
            self._tonemap_algo.addItem(algo, algo)
        self._tonemap_algo.currentIndexChanged.connect(lambda _: self._rebuild_preview())
        ta_l.addWidget(algo_lbl)
        ta_l.addWidget(self._tonemap_algo)
        ta_l.addStretch()
        self._tonemap_algo_widget.setVisible(False)
        cl.addWidget(self._tonemap_algo_widget)

        return card

    @staticmethod
    def _copy_transform_message() -> str:
        return (
            "Options indisponibles en mode Copy. Choisissez un codec d'encodage "
            "dans l'onglet Video pour activer la géométrie et les filtres."
        )

    def _build_transform_message_label(self) -> QLabel:
        label = QLabel(self._copy_transform_message())
        label.setWordWrap(True)
        label.setStyleSheet(
            f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;"
            f"border:none;padding:0 0 2px 0;"
        )
        return label

    def _build_transform_surface(self, title: str) -> tuple[QWidget, QVBoxLayout]:
        surface = QWidget()
        surface.setObjectName("TransformSurface")
        surface.setStyleSheet(
            f"QWidget#TransformSurface{{background:{_C.BG_CARD};border:none;border-radius:6px;}}"
        )
        layout = QVBoxLayout(surface)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(14)

        title_label = QLabel(title)
        title_label.setStyleSheet(
            f"color:{_C.TEXT_PRI};font-size:12px;font-weight:700;"
            f"letter-spacing:0;background:transparent;"
        )
        layout.addWidget(title_label)
        return surface, layout

    def _build_geometry_card(self) -> QWidget:
        card, cl = self._build_transform_surface("GÉOMÉTRIE")

        self._geometry_controls = QWidget()
        self._geometry_controls.setStyleSheet("background:transparent;")
        gl = QVBoxLayout(self._geometry_controls)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.setSpacing(14)

        self._resize_enabled_cb = QCheckBox("Redimensionner")
        self._resize_enabled_cb.setStyleSheet(_checkbox_style())
        self._resize_enabled_cb.toggled.connect(lambda _: self._rebuild_preview())

        resize_head = QHBoxLayout()
        resize_head.setSpacing(10)
        resize_head.addWidget(self._resize_enabled_cb)
        resize_head.addStretch()
        resize_mode_lbl = QLabel("Mode")
        resize_mode_lbl.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        resize_head.addWidget(resize_mode_lbl)
        self._resize_mode_combo = QComboBox()
        self._resize_mode_combo.setStyleSheet(_combo_style())
        self._resize_mode_combo.setToolTip("Choisit le type de redimensionnement à afficher et appliquer.")
        self._resize_mode_combo.addItem("Preset", "preset")
        self._resize_mode_combo.addItem("%", "percent")
        self._resize_mode_combo.addItem("WxH", "size")
        self._resize_mode_combo.currentIndexChanged.connect(self._on_resize_mode_changed)
        self._resize_mode_combo.setFixedWidth(120)
        resize_head.addWidget(self._resize_mode_combo)
        resize_algo_lbl = QLabel("Algorithme")
        resize_algo_lbl.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        resize_head.addWidget(resize_algo_lbl)
        self._resize_algo_combo = QComboBox()
        self._resize_algo_combo.setStyleSheet(_combo_style())
        self._resize_algo_combo.setToolTip("Filtre de mise à l'échelle utilisé par FFmpeg ou NVEncC.")
        for algo in ("lanczos", "bicubic", "bilinear", "spline"):
            self._resize_algo_combo.addItem(algo, algo)
        self._resize_algo_combo.currentIndexChanged.connect(lambda _: self._rebuild_preview())
        self._resize_algo_combo.setFixedWidth(130)
        resize_head.addWidget(self._resize_algo_combo)
        gl.addLayout(resize_head)

        self._resize_value_stack = QStackedWidget()
        self._resize_value_stack.setStyleSheet("background:transparent;")
        resize_page_style = (
            f"background:transparent;"
            f"QLabel{{color:{_C.TEXT_SEC};font-size:11px;background:transparent;}}"
        )

        resize_preset_page = QWidget()
        resize_preset_page.setStyleSheet(resize_page_style)
        preset_l = QHBoxLayout(resize_preset_page)
        preset_l.setContentsMargins(0, 0, 0, 0)
        preset_l.setSpacing(8)
        preset_l.addWidget(QLabel("Preset"))
        self._resize_preset_combo = QComboBox()
        self._resize_preset_combo.setStyleSheet(_combo_style())
        self._resize_preset_combo.setToolTip("Applique une résolution courante et prépare les valeurs WxH correspondantes.")
        for label in ("720p", "1080p", "1440p", "2160p"):
            self._resize_preset_combo.addItem(label, label)
        self._resize_preset_combo.currentIndexChanged.connect(self._on_resize_preset_changed)
        preset_l.addWidget(self._resize_preset_combo)
        self._resize_preset_hint = QLabel("1280 x 720")
        self._resize_preset_hint.setStyleSheet(f"color:{_C.TEXT_DIM};font-size:11px;background:transparent;")
        preset_l.addWidget(self._resize_preset_hint)
        preset_l.addStretch()
        self._resize_value_stack.addWidget(resize_preset_page)

        resize_percent_page = QWidget()
        resize_percent_page.setStyleSheet(resize_page_style)
        percent_l = QHBoxLayout(resize_percent_page)
        percent_l.setContentsMargins(0, 0, 0, 0)
        percent_l.setSpacing(8)
        percent_l.addWidget(QLabel("Pourcentage"))
        self._resize_percent_spin = QSpinBox()
        self._resize_percent_spin.setRange(1, 400)
        self._resize_percent_spin.setValue(100)
        self._resize_percent_spin.setSuffix(" %")
        self._resize_percent_spin.setToolTip("100 % conserve la résolution source. L'upscale est plafonné si l'option est décochée.")
        self._resize_percent_spin.setStyleSheet(_input_style())
        self._resize_percent_spin.valueChanged.connect(lambda _: self._rebuild_preview())
        percent_l.addWidget(self._resize_percent_spin)
        percent_l.addStretch()
        self._resize_value_stack.addWidget(resize_percent_page)

        resize_size_page = QWidget()
        resize_size_page.setStyleSheet(resize_page_style)
        size_l = QHBoxLayout(resize_size_page)
        size_l.setContentsMargins(0, 0, 0, 0)
        size_l.setSpacing(8)
        size_l.addWidget(QLabel("Largeur"))
        self._resize_width_spin = QSpinBox()
        self._resize_width_spin.setRange(2, 16384)
        self._resize_width_spin.setValue(1280)
        self._resize_width_spin.setToolTip("Largeur cible en pixels.")
        self._resize_width_spin.setStyleSheet(_input_style())
        self._resize_width_spin.valueChanged.connect(lambda _: self._rebuild_preview())
        size_l.addWidget(self._resize_width_spin)
        size_l.addWidget(QLabel("Hauteur"))
        self._resize_height_spin = QSpinBox()
        self._resize_height_spin.setRange(2, 16384)
        self._resize_height_spin.setValue(720)
        self._resize_height_spin.setToolTip("Hauteur cible en pixels.")
        self._resize_height_spin.setStyleSheet(_input_style())
        self._resize_height_spin.valueChanged.connect(lambda _: self._rebuild_preview())
        size_l.addWidget(self._resize_height_spin)
        size_l.addStretch()
        self._resize_value_stack.addWidget(resize_size_page)

        resize_flags = QHBoxLayout()
        resize_flags.setSpacing(12)
        resize_flags.addWidget(self._resize_value_stack, 1)
        self._resize_keep_aspect_cb = QCheckBox("Conserver le ratio")
        self._resize_keep_aspect_cb.setChecked(True)
        self._resize_keep_aspect_cb.setStyleSheet(_checkbox_style())
        self._resize_keep_aspect_cb.setToolTip("Évite la déformation en conservant le ratio source dans la résolution cible.")
        self._resize_keep_aspect_cb.toggled.connect(lambda _: self._rebuild_preview())
        resize_flags.addWidget(self._resize_keep_aspect_cb)
        self._resize_allow_upscale_cb = QCheckBox("Autoriser upscale")
        self._resize_allow_upscale_cb.setStyleSheet(_checkbox_style())
        self._resize_allow_upscale_cb.setToolTip("Si décoché, la sortie ne dépasse pas la résolution de la source.")
        self._resize_allow_upscale_cb.toggled.connect(lambda _: self._rebuild_preview())
        resize_flags.addWidget(self._resize_allow_upscale_cb)
        gl.addLayout(resize_flags)

        gl.addWidget(_separator())
        self._crop_enabled_cb = QCheckBox("Recadrer")
        self._crop_enabled_cb.setStyleSheet(_checkbox_style())
        self._crop_enabled_cb.toggled.connect(lambda _: self._rebuild_preview())
        crop_head = QHBoxLayout()
        crop_head.setSpacing(10)
        crop_head.addWidget(self._crop_enabled_cb)
        crop_head.addStretch()
        self._crop_auto_cb = QCheckBox("Auto-crop  (suppression bandes noires)")
        self._crop_auto_cb.setStyleSheet(_checkbox_style())
        self._crop_auto_cb.setToolTip("L'autocrop sera détecté au lancement puis appliqué à la piste active.")
        self._crop_auto_cb.toggled.connect(lambda _: self._rebuild_preview())
        crop_head.addWidget(self._crop_auto_cb)

        self._auto_crop_btn = _secondary_button("🎯  Auto-crop")
        self._auto_crop_btn.setToolTip(
            "Détecte automatiquement les bandes noires et renseigne les dimensions de recadrage adaptées "
            "au codec sélectionné (multiple de 32 pour NVENC + DV, multiple de 2 sinon)."
        )
        self._auto_crop_btn.clicked.connect(self._on_auto_crop_clicked)
        crop_head.addWidget(self._auto_crop_btn)
        gl.addLayout(crop_head)

        self._crop_unit_combo = QComboBox()
        self._crop_unit_combo.setStyleSheet(_combo_style())
        self._crop_unit_combo.setToolTip("Unité du recadrage manuel : pixels ou pourcentage de la source.")
        self._crop_unit_combo.addItem("px", "px")
        self._crop_unit_combo.addItem("%", "percent")
        self._crop_unit_combo.currentIndexChanged.connect(lambda _: self._rebuild_preview())
        self._crop_unit_combo.setFixedWidth(84)
        self._crop_top_spin = self._make_crop_spin("Haut")
        self._crop_bottom_spin = self._make_crop_spin("Bas")
        self._crop_left_spin = self._make_crop_spin("Gauche")
        self._crop_right_spin = self._make_crop_spin("Droite")
        gl.addWidget(self._build_crop_cross_controls())

        cl.addWidget(self._geometry_controls)
        self._sync_transform_controls_enabled()
        return card

    def _build_crop_cross_controls(self) -> QWidget:
        wrap = QWidget()
        wrap.setStyleSheet("background:transparent;")
        layout = QHBoxLayout(wrap)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        layout.addWidget(self._crop_unit_combo, alignment=Qt.AlignmentFlag.AlignTop)

        cross = QWidget()
        cross.setStyleSheet("background:transparent;")
        grid = QGridLayout(cross)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        grid.addWidget(self._crop_top_spin, 0, 1, alignment=Qt.AlignmentFlag.AlignHCenter)
        grid.addWidget(self._crop_left_spin, 1, 0, alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._build_crop_preview_frame(), 1, 1, alignment=Qt.AlignmentFlag.AlignCenter)
        grid.addWidget(self._crop_right_spin, 1, 2, alignment=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._crop_bottom_spin, 2, 1, alignment=Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(cross)
        layout.addStretch()
        return wrap

    def _build_crop_preview_frame(self) -> QWidget:
        frame = QFrame()
        frame.setObjectName("CropPreviewFrame")
        frame.setFixedSize(174, 98)
        frame.setStyleSheet(
            f"QFrame#CropPreviewFrame{{background:{_C.BG_DEEP};"
            f"border:1px solid {_C.BORDER_LT};border-radius:5px;}}"
        )

        grid = QGridLayout(frame)
        grid.setContentsMargins(8, 7, 8, 7)
        grid.setSpacing(0)

        top = QFrame()
        bottom = QFrame()
        left = QFrame()
        right = QFrame()
        image = QFrame()
        for bar in (top, bottom, left, right):
            bar.setStyleSheet("background:rgba(0,0,0,105);border:none;")
        image.setStyleSheet(
            f"background:qlineargradient(x1:0,y1:0,x2:1,y2:1,"
            f"stop:0 {_C.BG_HOVER},stop:0.5 {_C.ACCENT_DIM},stop:1 {_C.BG_ACTIVE});"
            f"border:1px solid {_C.ACCENT};border-radius:3px;"
        )

        top.setFixedHeight(14)
        bottom.setFixedHeight(14)
        left.setFixedWidth(20)
        right.setFixedWidth(20)
        grid.addWidget(top, 0, 0, 1, 3)
        grid.addWidget(left, 1, 0)
        grid.addWidget(image, 1, 1)
        grid.addWidget(right, 1, 2)
        grid.addWidget(bottom, 2, 0, 1, 3)
        grid.setColumnStretch(1, 1)
        grid.setRowStretch(1, 1)
        return frame

    @staticmethod
    def _make_quality_spin(value: int) -> QSpinBox:
        """Valeur CRF/CQ couplée au slider.

        Sans boutons ▲▼ : sous Windows ils occupaient toute la largeur fixe
        et masquaient la valeur. Largeur dérivée de la police et de l'échelle UI.
        """
        spin = QSpinBox()
        spin.setRange(0, 51)
        spin.setValue(value)
        spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        spin.setStyleSheet(
            f"QSpinBox{{background:{_C.BG_CARD};color:{_C.TEXT_PRI};"
            f"border:1px solid {_C.BORDER};border-radius:4px;padding:3px 6px;}}"
            f"QSpinBox:focus{{border-color:{_C.ACCENT};}}"
        )
        spin.setFixedWidth(max(_scale(56), spin.fontMetrics().horizontalAdvance("00") + _scale(32)))
        return spin

    def _make_crop_spin(self, prefix: str) -> QSpinBox:
        spin = QSpinBox()
        spin.setRange(0, 4096)
        spin.setPrefix(prefix + " ")
        spin.setToolTip(translate_text("Recadrage {side} de la piste vidéo active.", side=translate_text(prefix).lower()))
        spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        spin.setStyleSheet(
            f"QSpinBox{{background:{_C.BG_CARD};color:{_C.TEXT_PRI};"
            f"border:1px solid {_C.BORDER};border-radius:5px;"
            f"padding:4px 8px;font-size:11px;}}"
            f"QSpinBox:focus{{border-color:{_C.ACCENT};}}"
        )
        spin.setFixedWidth(118)
        spin.valueChanged.connect(lambda _: self._rebuild_preview())
        return spin

    @staticmethod
    def _resize_preset_dimensions(preset: str) -> tuple[int, int]:
        return {
            "720p": (1280, 720),
            "1080p": (1920, 1080),
            "1440p": (2560, 1440),
            "2160p": (3840, 2160),
        }.get(str(preset or "720p"), (1280, 720))

    def _sync_resize_mode_ui(self) -> None:
        if not hasattr(self, "_resize_value_stack"):
            return
        mode = str(self._resize_mode_combo.currentData() or "preset")
        page = {"preset": 0, "percent": 1, "size": 2}.get(mode, 0)
        self._resize_value_stack.setCurrentIndex(page)
        width, height = self._resize_preset_dimensions(str(self._resize_preset_combo.currentData() or "720p"))
        self._resize_preset_hint.setText(f"{width} x {height}")

    def _on_resize_mode_changed(self, _index: int = 0) -> None:
        mode = str(self._resize_mode_combo.currentData() or "preset")
        if mode == "size":
            width, height = self._resize_preset_dimensions(str(self._resize_preset_combo.currentData() or "720p"))
            if self._resize_width_spin.value() == 1280 and self._resize_height_spin.value() == 720:
                self._resize_width_spin.setValue(width)
                self._resize_height_spin.setValue(height)
        self._sync_resize_mode_ui()
        self._rebuild_preview()

    def _on_resize_preset_changed(self, _index: int = 0) -> None:
        width, height = self._resize_preset_dimensions(str(self._resize_preset_combo.currentData() or "720p"))
        self._resize_width_spin.setValue(width)
        self._resize_height_spin.setValue(height)
        self._sync_resize_mode_ui()
        self._rebuild_preview()

    def _build_filters_card(self) -> QWidget:
        card, cl = self._build_transform_surface("FILTRES")

        self._filters_controls = QWidget()
        self._filters_controls.setStyleSheet("background:transparent;")
        fl = QVBoxLayout(self._filters_controls)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.setSpacing(12)

        self._film_cb = QCheckBox("Améliorations MVO-Film")
        self._film_cb.setStyleSheet(_checkbox_style())
        self._film_cb.setToolTip(_FILM_TIP)
        self._film_cb.clicked.connect(self._on_film_clicked)
        self._film_button = _secondary_button("Paramètres…")
        self._film_button.clicked.connect(self._open_film_dialog)
        self._film_summary = QLabel()
        self._film_summary.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:{_font_px(11)}px;background:transparent;")
        fl.addWidget(self._build_filter_row(self._film_cb, self._film_button, self._film_summary))
        # TensorRT écartée faute de mémoire : dit ici et dans la fenêtre « Améliorations MVO-Film ».
        self._trt_memory_notices = [self._warning_notice()]
        fl.addWidget(self._trt_memory_notices[0])

        self._yadif_cb = QCheckBox("Désentrelacement")
        self._yadif_cb.setStyleSheet(_checkbox_style())
        self._yadif_cb.setToolTip("Désentrelacement FFmpeg yadif, appliqué avant crop et resize.")
        self._yadif_cb.toggled.connect(lambda _: self._on_deinterlace_changed())
        self._yadif_filter_combo = QComboBox()
        self._yadif_filter_combo.setStyleSheet(_combo_style())
        self._yadif_filter_combo.setToolTip("Filtre de désentrelacement utilisé.")
        self._yadif_filter_combo.addItem("Yadif", "yadif")
        self._yadif_filter_combo.setEnabled(False)
        self._yadif_filter_combo.setVisible(False)
        self._yadif_mode_combo = QComboBox()
        self._yadif_mode_combo.setStyleSheet(_combo_style())
        self._yadif_mode_combo.setToolTip("Frame conserve la cadence, Bob double la cadence.")
        for label, value in (("Frame", "send_frame"), ("Bob", "send_field")):
            self._yadif_mode_combo.addItem(label, value)
        self._yadif_mode_combo.currentIndexChanged.connect(lambda _: self._on_deinterlace_changed())
        self._yadif_parity_combo = QComboBox()
        self._yadif_parity_combo.setStyleSheet(_combo_style())
        self._yadif_parity_combo.setToolTip("Parité du champ source ; auto convient à la plupart des fichiers.")
        for value in ("auto", "tff", "bff"):
            self._yadif_parity_combo.addItem(value, value)
        self._yadif_parity_combo.currentIndexChanged.connect(lambda _: self._rebuild_preview())
        fl.addWidget(self._build_filter_row(
            self._yadif_cb,
            self._filter_tech_label(self._yadif_filter_combo.currentText()),
            self._yadif_mode_combo,
            self._yadif_parity_combo,
        ))

        self._deblock_cb = QCheckBox("Deblock")
        self._deblock_cb.setStyleSheet(_checkbox_style())
        self._deblock_cb.setToolTip("Réduit les blocs de compression via le filtre FFmpeg deblock.")
        self._deblock_cb.toggled.connect(lambda _: self._rebuild_preview())
        self._deblock_filter_combo = QComboBox()
        self._deblock_filter_combo.setStyleSheet(_combo_style())
        self._deblock_filter_combo.setToolTip("Filtre de deblocking utilisé.")
        self._deblock_filter_combo.addItem("deblock", "deblock")
        self._deblock_filter_combo.setEnabled(False)
        self._deblock_filter_combo.setVisible(False)
        self._deblock_strength_combo = self._preset_combo_widget(("ultralight", "light", "medium", "strong", "stronger", "verystrong"))
        self._deblock_strength_combo.setToolTip("Force du deblocking. Commencer léger si le grain doit rester visible.")
        self._deblock_block_combo = self._preset_combo_widget(("4", "8", "16"))
        self._deblock_block_combo.setToolTip("Taille de bloc analysée par le filtre deblock.")
        fl.addWidget(self._build_filter_row(
            self._deblock_cb,
            self._filter_tech_label(self._deblock_filter_combo.currentText()),
            self._deblock_strength_combo,
            self._deblock_block_combo,
        ))

        self._chroma_cb = QCheckBox("Color Smooth")
        self._chroma_cb.setStyleSheet(_checkbox_style())
        self._chroma_cb.setToolTip("Lisse le bruit couleur via chromanr, sans dépendance externe.")
        self._chroma_cb.toggled.connect(lambda _: self._rebuild_preview())
        self._chroma_filter_combo = QComboBox()
        self._chroma_filter_combo.setStyleSheet(_combo_style())
        self._chroma_filter_combo.setToolTip("Filtre de lissage couleur utilisé.")
        self._chroma_filter_combo.addItem("chromanr", "chromanr")
        self._chroma_filter_combo.setEnabled(False)
        self._chroma_filter_combo.setVisible(False)
        self._chroma_strength_combo = self._preset_combo_widget(("ultralight", "light", "medium", "strong", "stronger", "verystrong"))
        self._chroma_strength_combo.setToolTip("Force du lissage chroma FFmpeg chromanr.")
        fl.addWidget(self._build_filter_row(
            self._chroma_cb,
            self._filter_tech_label(self._chroma_filter_combo.currentText()),
            self._chroma_strength_combo,
        ))

        self._build_film_dialog()

        cl.addWidget(self._filters_controls)
        self._sync_transform_controls_enabled()
        return card

    def _build_film_dialog(self) -> None:
        """Réglages de « Améliorations MVO-Film », placés dans leur fenêtre (toujours la même)."""
        self._film_open = False
        self._film_backup: dict[str, dict[str, object]] = {}   # réglages à l'ouverture, par piste (« Annuler »)
        self._film_backup_modes: tuple[object, object] = ("normal", 1)
        self._film_paused: dict[str, object] | None = None     # réglages gardés, case principale décochée
        self._film_shown_mode = "none"
        self._film_ticks: tuple[bool, SharpnessSettings] | None = None  # cases retirées par « Ne pas modifier »

        self._enhance_available = False
        self._enhance_fallback = False      # choix coché, retiré faute de moteur : rétabli avec lui
        self._enhance_rb = QRadioButton("Améliorer l'image (automatique)")
        self._film_manual_rb = QRadioButton("Réglages manuels")
        self._film_none_rb = QRadioButton("Ne pas modifier")
        self._film_modes = QButtonGroup(self)
        for mode, radio in (("auto", self._enhance_rb), ("manual", self._film_manual_rb), ("none", self._film_none_rb)):
            radio.setStyleSheet(radio_style())
            self._film_modes.addButton(radio)
            radio.clicked.connect(lambda _=False, mode=mode: self._on_film_mode_clicked(mode))
        self._film_none_rb.setChecked(True)
        self._film_manual_rb.setToolTip(_FILM_MANUAL_TIP)
        self._film_none_rb.setToolTip(_FILM_NONE_TIP)
        self._faces_available = False       # le moteur installé reconstruit les visages
        self._faces_wanted = False          # choix de l'utilisateur, gardé quand l'option est impossible
        self._faces_cb = QCheckBox("Améliorer les visages")
        self._faces_cb.setStyleSheet(_checkbox_style())
        self._faces_cb.clicked.connect(self._on_faces_clicked)

        # Débruitage : MVO-R2 (réseau de muxiveo-rife, par défaut) ou NLMeans (FFmpeg) ; options selon le filtre.
        self._r2_available = False
        self._restore_fast_available = False
        # NLMeans sélectionné faute de MVO-R2 (pas par l'utilisateur) : MVO-R2 rétabli dès qu'il est disponible.
        self._denoise_fallback = False
        self._r2_wanted = False             # MVO-R2 coché, retiré faute de moteur : rétabli avec lui
        self._denoise_cb = QCheckBox("Débruitage")
        self._denoise_cb.setStyleSheet(_checkbox_style())
        self._denoise_cb.toggled.connect(lambda _: self._on_denoise_changed())
        self._denoise_filter_combo = self._film_combo(_DENOISE_FILTER_ITEMS, self._on_denoise_changed)
        self._denoise_filter_combo.activated.connect(lambda _: self._on_denoise_filter_chosen())
        self._nlmeans_strength_combo = self._film_combo(_NLMEANS_STRENGTH_ITEMS, self._on_denoise_changed)
        self._nlmeans_strength_combo.setToolTip("Intensité du débruitage NLMeans.")
        self._nlmeans_profile_combo = self._film_combo(_NLMEANS_PROFILE_ITEMS, self._on_denoise_changed)
        self._nlmeans_profile_combo.setToolTip("Profil de contenu qui ajuste légèrement les paramètres NLMeans.")
        self._restore_level_combo = self._film_combo(((label, value) for label, value, _tip in _RESTORE_LEVEL_ITEMS),
                                                     self._on_denoise_changed)
        self._restore_mode_combo = self._film_combo(
            (("Vitesse : Auto", "auto"), ("Vitesse : Qualité", "normal"), ("Vitesse : Rapide", "fast")), self._on_denoise_changed)
        self._denoise_row = self._build_filter_row(
            self._denoise_cb, self._denoise_filter_combo, self._restore_level_combo, self._restore_mode_combo,
            self._nlmeans_strength_combo, self._nlmeans_profile_combo)

        # mode et TTA choisis hors préréglages qui les imposent (Light, Ultra), rétablis en les quittant
        self._interp_user_mode: object = "normal"
        self._interp_user_tta: object = 1
        self._interp_last_quality: object = None
        self._interp_cb = QCheckBox("Interpolation")
        self._interp_cb.setStyleSheet(_checkbox_style())
        self._interp_fallback = False       # choix coché, retiré faute de moteur : rétabli avec lui
        self._interp_cb.toggled.connect(lambda _: self._on_interpolation_changed())
        self._interp_factor_combo = QComboBox()
        self._interp_factor_combo.setStyleSheet(_combo_style())
        self._interp_factor_combo.setToolTip(
            "Multiplicateur de cadence (x2,5 : 23,976 -> 59,94 i/s ; 24 -> 60 i/s)."
        )
        for factor in INTERPOLATION_FACTORS:
            self._interp_factor_combo.addItem("x" + f"{factor:g}".replace(".", ","), f"{factor:g}")
        self._interp_factor_combo.currentIndexChanged.connect(lambda _: self._on_interpolation_changed())
        self._interp_quality_combo = QComboBox()
        self._interp_quality_combo.setStyleSheet(_combo_style())
        for label, value, _tip in _INTERPOLATION_PRESET_ITEMS:
            if value == "light":
                self._interp_quality_combo.insertSeparator(self._interp_quality_combo.count())
            self._interp_quality_combo.addItem(label, value)
        self._set_combo_data(self._interp_quality_combo, INTERPOLATION_DEFAULT_QUALITY)
        self._interp_quality_combo.currentIndexChanged.connect(lambda _: self._on_interpolation_changed())
        self._interp_mode_combo = QComboBox()
        self._interp_mode_combo.setStyleSheet(_combo_style())
        self._interp_mode_tip = (
            "Mode Fast : flux optique calculé à demi-résolution (RIFE UHD). En 4K : +16 à +36 % de vitesse et 44 % de mémoire GPU en moins, pour une perte de qualité légère ; en 1080p, perte plus marquée."
        )
        self._interp_mode_combo.setToolTip(self._interp_mode_tip)
        for label, value in (("Mode : Normal", "normal"), ("Mode : Fast", "fast")):
            self._interp_mode_combo.addItem(label, value)
        self._interp_mode_combo.currentIndexChanged.connect(lambda _: self._on_interpolation_changed())
        self._interp_tta_combo = QComboBox()
        self._interp_tta_combo.setStyleSheet(_combo_style())
        self._interp_tta_tip = (
            "TTA : chaque image intermédiaire est calculée plusieurs fois (sens inverse, miroirs) puis moyennée, "
            "ce qui lisse les petites erreurs. Temps de calcul RIFE multiplié par 2, 4 ou 8. "
            "Sans effet sur les motifs répétitifs (grilles, barreaux)."
        )
        self._interp_tta_combo.setToolTip(self._interp_tta_tip)
        for level in INTERPOLATION_TTA_LEVELS:
            self._interp_tta_combo.addItem("TTA : Désactivé" if level == 1 else f"TTA : ×{level}", level)
        self._interp_tta_combo.currentIndexChanged.connect(lambda _: self._on_interpolation_changed())
        self._interp_fps_label = self._filter_tech_label("")
        self._interp_fps_label.setMinimumWidth(0)   # largeur du texte : la fenêtre s'élargit avec lui
        # Indication discrète, affichée une seule fois, sur machine NVIDIA compatible sans l'extension.
        self._trt_hint = QLabel()
        self._trt_hint.setTextFormat(Qt.TextFormat.RichText)
        self._trt_hint.setText(
            "<a href='install' style='color:" + _C.ACCENT + ";'>"
            + translate_text("Accélération NVIDIA disponible (TensorRT) — Installer…") + "</a>"
            + " · <a href='manage' style='color:" + _C.TEXT_SEC + ";'>"
            + translate_text("Gérer les extensions") + "</a>"
        )
        self._trt_hint.setStyleSheet("background:transparent;")
        self._trt_hint.linkActivated.connect(
            lambda link: self._show_extensions_page() if link == "manage" else self.trt_install_requested.emit()
        )
        self._trt_hint.hide()
        self._trt_memory_notices.append(self._warning_notice())
        # Moteur absent : installation directe de l'extension, ou page Extensions.
        self._rife_hint = QLabel()
        self._rife_hint.setTextFormat(Qt.TextFormat.RichText)
        self._rife_hint.setText(
            "<a href='install' style='color:" + _C.ACCENT + ";'>"
            + translate_text("Moteur vidéo MVO non installé — Installer…") + "</a>"
            + " · <a href='manage' style='color:" + _C.TEXT_SEC + ";'>"
            + translate_text("Gérer les extensions") + "</a>"
        )
        self._rife_hint.setStyleSheet("background:transparent;")
        self._rife_hint.linkActivated.connect(
            lambda link: self._show_extensions_page() if link == "manage" else self.rife_install_requested.emit()
        )
        self._rife_hint.hide()
        self._sharpness_available = False
        self._sharpness_automatic = True    # aucun choix : Auto avec l'interpolation (SharpnessSettings.resolved)
        self._sharpness_syncing = False     # case et force posées par le code : pas un choix
        self._sharpness_fallback = False    # choix coché, retiré faute de moteur : rétabli avec lui
        self._sharpness_cb = QCheckBox("Netteté")
        self._sharpness_cb.setStyleSheet(_checkbox_style())
        self._sharpness_cb.toggled.connect(lambda _: self._on_sharpness_changed())
        self._sharpness_level_combo = self._film_combo(((label, value) for label, value, _badge in _SHARPNESS_LEVEL_ITEMS),
                                                       self._on_sharpness_changed)
        self._sharpness_level_combo.setToolTip("Force de la netteté.")
        self._set_combo_data(self._sharpness_level_combo, SharpnessSettings().level)
        self._sharpness_automatic = True    # force posée à la construction : pas un choix
        # Force déjà affichée d'office, choisie dans la liste : aucun changement d'index, mais un choix.
        self._sharpness_level_combo.activated.connect(lambda _: self._on_sharpness_changed())
        self._sharpness_hint = QLabel()
        self._sharpness_hint.setStyleSheet(f"color:{_C.TEXT_SEC};background:transparent;border:none;")
        self._sharpness_row = self._build_filter_row(self._sharpness_cb, self._sharpness_level_combo, self._sharpness_hint)

        interpolation = self._build_filter_row(
            self._interp_cb, self._filter_tech_label("MVO-RIFE"), self._interp_factor_combo, self._interp_quality_combo,
            self._interp_mode_combo, self._interp_tta_combo, self._interp_fps_label)
        self._film_dialog = FilmEnhancementsDialog(
            self, notice=self._rife_hint, automatic=(self._enhance_rb, self._faces_cb),
            manual=(self._film_manual_rb, self._denoise_row, self._sharpness_row), untouched=self._film_none_rb,
            motion=(interpolation, self._trt_hint, self._trt_memory_notices[1]))
        self._film_dialog.finished.connect(self._on_film_dialog_finished)
        self._sync_interpolation_availability()

    @staticmethod
    def _warning_notice() -> QLabel:
        """Avertissement encadré, sur plusieurs lignes, masqué tant qu'il est vide."""
        notice = QLabel()
        notice.setWordWrap(True)
        notice.setTextFormat(Qt.TextFormat.PlainText)
        notice.setStyleSheet(f"color:{_C.WARN};background:{_C.BG_DEEP};border:1px solid {_C.WARN};"
                             f"border-radius:{_scale(6)}px;padding:{_scale(8)}px;")
        notice.hide()
        return notice

    def _show_trt_shortage(self, text: str) -> None:
        shown = self._trt_memory_notices[0].text()
        for notice in self._trt_memory_notices:
            notice.setText(f"⚠ {text}" if text else "")
            notice.setVisible(bool(text))
        if bool(shown) != bool(text):
            self._refresh_video_source_rows()      # badge « TRT »

    def _uses_trt(self) -> bool:
        """Accélération TensorRT utilisable et gardée : badge « TRT » des pistes."""
        return (bool(self._trt_plugin_dir) and bool(getattr(self._trt_state, "ready", False))
                and not self._trt_memory_notices[0].text())

    def _film_combo(self, items: Iterable[tuple[str, str]], changed: Callable[[], None]) -> QComboBox:
        combo = QComboBox()
        combo.setStyleSheet(_combo_style())
        for label, value in items:
            combo.addItem(label, value)
        combo.currentIndexChanged.connect(lambda _: changed())
        return combo

    def _show_extensions_page(self) -> None:
        """Lien « Gérer les extensions » : réglages en cours gardés, fenêtre refermée."""
        if self._film_open:
            self._film_dialog.accept()
        self.extensions_page_requested.emit()

    # --- « Améliorations MVO-Film » : case principale, fenêtre, choix de l'image

    def _film_active(self) -> bool:
        return (self._film_mode() == "auto" or self._denoise_cb.isChecked() or self._sharpness_cb.isChecked()
                or self._current_interpolation_settings().is_active())

    def _on_film_clicked(self, checked: bool) -> None:
        """Décochée : tout est retiré, réglages gardés ; recochée : ils reviennent, sinon la fenêtre s'ouvre."""
        self._save_film_backup()    # avant le retour des réglages gardés : « Annuler » les remet de côté
        if not checked:
            paused = self._film_state()
            filters, sharpness = self._current_filter_settings(), self._chosen_sharpness()
            self._set_film_state({
                **paused, "filters": dataclasses.replace(filters, nlmeans_enabled=False),
                "interpolation": dataclasses.replace(self._chosen_interpolation(), enabled=False),
                "restoration": dataclasses.replace(self._chosen_restoration(), enabled=False),
                "sharpness": sharpness if sharpness.automatic else dataclasses.replace(sharpness, enabled=False),
                "enhance": False, "enhance_faces": False, "film_paused": paused})
        elif self._film_paused is not None:
            self._set_film_state(self._film_paused)
        if checked and not self._film_active():
            self._show_film_dialog()
            return
        self._sync_film_row()
        self._rebuild_preview()

    def _film_state(self) -> dict[str, object]:
        return {
            "filters": self._current_filter_settings(),
            "interpolation": self._chosen_interpolation(),
            "restoration": self._chosen_restoration(),
            "sharpness": self._chosen_sharpness(),
            "enhance": self._chosen_enhance(),
            "enhance_faces": self._faces_wanted,
        }

    def _set_film_state(self, state: Mapping[str, object]) -> None:
        """:meth:`_apply_film_state` sans écrire (ni propager) les états intermédiaires de la piste."""
        loading, self._loading_video_settings = self._loading_video_settings, True
        try:
            self._apply_film_state(state)
        finally:
            self._loading_video_settings = loading
        self._sync_film_row()

    def _apply_film_state(self, state: Mapping[str, object]) -> None:
        """Réglages de la fenêtre d'après l'état d'une piste (débruitage seul pour ``filters``)."""
        paused = state.get("film_paused")
        self._film_paused = dict(paused) if isinstance(paused, Mapping) else None
        self._film_ticks = None
        self._apply_interpolation_settings(FrameInterpolationSettings.from_value(state.get("interpolation")))
        self._apply_denoise_settings(VideoFilterSettings.from_value(state.get("filters")),
                                     RestoreSettings.from_value(state.get("restoration")))
        self._apply_sharpness_settings(SharpnessSettings.from_value(state.get("sharpness")))
        self._faces_wanted = state.get("enhance_faces") is True
        self._apply_enhance(state.get("enhance") is True)
        if self._film_mode() != "auto":
            self._show_film_mode(self._film_mode_of_choices())
        self._sync_film_row()

    def _open_film_dialog(self) -> None:
        self._save_film_backup()
        self._show_film_dialog()

    def _save_film_backup(self) -> None:
        self._film_backup = {entry: {key: state.get(key) for key in (*self._film_state(), "film_paused")}
                             for entry, state in self._video_settings_by_entry_id.items()}
        self._film_backup[""] = {**self._film_state(), "film_paused": self._film_paused}
        self._film_backup_modes = (self._interp_user_mode, self._interp_user_tta)

    def _show_film_dialog(self) -> None:
        self._film_ticks = None
        self._film_open = True
        self._sync_faces()
        self._sync_film_row()
        self._film_dialog.open()
        self._sync_trt_hint()

    def _on_film_dialog_finished(self, result: int) -> None:
        self._film_open = False
        if result != QDialog.DialogCode.Accepted:
            for entry, saved in self._film_backup.items():   # « Appliquer à toutes » a pu modifier les autres pistes
                if entry in self._video_settings_by_entry_id:
                    self._video_settings_by_entry_id[entry].update(saved)
            self._set_film_state(self._film_backup[""])
            self._interp_user_mode, self._interp_user_tta = self._film_backup_modes
        elif self._film_mode() == "manual":
            self._show_film_mode(self._film_mode_of_choices())
        self._sync_film_row()
        self._rebuild_preview()

    def _sync_film_row(self) -> None:
        """Case principale, bouton et résumé d'après les réglages."""
        if self._loading_video_settings:
            return
        active = self._film_active()
        if active:
            self._film_paused = None
        self._film_cb.setChecked(active or self._film_open)
        self._film_button.setEnabled(self._film_cb.isChecked())
        self._film_summary.setText(self._film_summary_text() if active else "")

    def _film_summary_text(self) -> str:
        """Réglages actifs en une ligne (« ×2,5 Qualité · Image améliorée + visages »)."""
        parts = []
        interpolation = self._current_interpolation_settings()
        if interpolation.is_active():
            parts.append(f"{self._interp_factor_combo.currentText().replace('x', '×')} "
                         f"{self._interp_quality_combo.currentText()}")
        level = (self._sharpness_level_combo if self._sharpness_cb.isChecked() else None)
        if self._film_mode() == "auto":
            parts.append(translate_text("Image améliorée") + (
                " + " + translate_text("visages") if self._faces_cb.isChecked() else ""))
            level = None
        elif self._denoise_cb.isChecked():
            r2 = self._denoise_filter() == "mvo-r2"
            parts.append(f"{translate_text('Débruitage')} {'MVO-R2' if r2 else 'NLMeans'}")
        if level is not None:
            badge = next(badge for _label, value, badge in _SHARPNESS_LEVEL_ITEMS if value == level.currentData())
            parts.append(translate_text(badge))
        return " · ".join(parts)

    def _film_mode(self) -> str:
        return ("auto" if self._enhance_rb.isChecked() else "manual" if self._film_manual_rb.isChecked() else "none")

    def _film_mode_of_choices(self) -> str:
        return "manual" if self._denoise_cb.isChecked() or self._sharpness_cb.isChecked() else "none"

    def _show_film_mode(self, mode: str) -> None:
        {"auto": self._enhance_rb, "manual": self._film_manual_rb}.get(mode, self._film_none_rb).setChecked(True)
        self._film_shown_mode = mode
        self._sync_film_controls()

    def _on_film_mode_clicked(self, mode: str) -> None:
        previous, self._film_shown_mode = self._film_shown_mode, mode
        if mode == "none":
            sharpness = self._chosen_sharpness()
            if previous == "manual" or (previous == "auto" and self._film_ticks is None):
                self._film_ticks = (self._denoise_cb.isChecked(), sharpness)
            self._denoise_cb.setChecked(False)
            self._apply_sharpness_settings(SharpnessSettings(False, sharpness.level))   # refus explicite
            self._show_film_mode(mode)      # entre les deux cases, le mode a pu suivre celle encore cochée
        elif mode == "manual" and self._film_ticks is not None:
            (denoise, sharpness), self._film_ticks = self._film_ticks, None
            self._denoise_cb.setChecked(denoise)
            self._apply_sharpness_settings(sharpness)
        self._enhance_fallback = False
        self._r2_wanted = self._r2_wanted and mode != "none"
        self._sync_film_controls()
        self._sync_film_row()
        self._rebuild_preview()

    def _follow_film_choices(self) -> None:
        """Débruitage ou netteté cochés par le code (preset, netteté automatique) : « Réglages manuels » affiché."""
        if self._film_mode() == "none" and self._film_mode_of_choices() == "manual":
            self._show_film_mode("manual")

    def _sync_film_controls(self) -> None:
        """Lignes grisées, réglages gardés, hors « Réglages manuels »."""
        manual = self._film_mode() == "manual"
        for row in (self._denoise_row, self._sharpness_row):
            row.setEnabled(manual)
        self._denoise_cb.setToolTip(translate_text(
            "Retire le grain et le bruit : MVO-R2 (réseau appris, GPU) par défaut, ou NLMeans (FFmpeg)."
            if manual else _FILM_MASKED_TIP))
        if self._sharpness_available:
            self._sharpness_cb.setToolTip(translate_text(_SHARPNESS_TIP if manual else _FILM_MASKED_TIP))
        self._sync_sharpness_hint()
        self._sync_faces()

    def _sync_sharpness_hint(self) -> None:
        """Netteté cochée d'elle-même par l'interpolation : dit pourquoi, et que l'utilisateur peut la retirer."""
        shown = (self._film_mode() == "manual" and self._sharpness_available
                 and self._current_interpolation_settings().is_active())
        self._sharpness_hint.setText(translate_text(
            "Activée par défaut avec l'interpolation, peut être décochée") if shown else "")

    def _sync_faces(self) -> None:
        """« Améliorer les visages » : proposée avec « Améliorer l'image » ; barrée si elle est impossible ici."""
        possible = self._usable_faces(True, True)
        reason = _ENHANCE_FACES_TIP
        if not self._interpolation_tool_available():
            reason = "Moteur vidéo MVO non installé : page Extensions."
        elif not (self._enhance_available and self._faces_available):
            reason = "« Améliorer les visages » absente du moteur vidéo MVO installé : le mettre à jour (page Extensions)."
        elif not possible:
            reason = "Film d'animation (d'après son genre) : les visages dessinés sont laissés tels quels."
        set_available(self._faces_cb, possible, translate_text(reason))
        self._faces_cb.setChecked(self._faces_wanted and possible)
        if possible and self._film_mode() != "auto":
            self._faces_cb.setEnabled(False)
            self._faces_cb.setToolTip(translate_text("À utiliser avec « Améliorer l'image ».") + " " + translate_text(reason))

    def _usable_faces(self, enhance: object, faces: object, info: FileInfo | None = None) -> bool:
        """Visages reconstruits : avec « Améliorer l'image », si le moteur le propose, jamais pour un film d'animation."""
        return (faces is True and self._usable_enhance(enhance) and self._faces_available
                and not self._film_is_animated(info))

    def _on_faces_clicked(self, checked: bool) -> None:
        self._faces_wanted = checked
        self._sync_film_row()
        self._rebuild_preview()

    def _film_is_animated(self, info: FileInfo | None = None) -> bool:
        """Genre « Animation » : balise de la sortie, sinon du fichier de la piste (``None`` : piste affichée)."""
        from core.media_info_fetcher import is_animation_genre

        genre = self._output_genre()
        info = info or next((source for source, track, _color in self._video_tracks
                             if self._video_entry_id(track) == self._current_video_entry_id), None)
        if not genre and info is not None:
            tags = info.global_tags or {}
            genre = next((str(v).strip() for k, v in tags.items() if str(k).strip().upper() == "GENRE" and str(v).strip()), "")
        return is_animation_genre(genre)

    def _interpolation_tool_available(self) -> bool:
        rife = getattr(self._config, "tool_muxiveo_rife", None) or ""
        return bool(rife) and (Path(rife).is_file() or shutil.which(rife) is not None)

    def _sync_interpolation_availability(self) -> None:
        if not hasattr(self, "_interp_cb"):
            return
        available = self._interpolation_tool_available()
        set_available(
            self._interp_cb, available,
            translate_text(
                "Génère des images intermédiaires (RIFE, GPU Vulkan) pour multiplier la cadence. "
                "Les images d'origine sont conservées ; les coupes de scène sont dupliquées. "
                "Dolby Vision et HDR10+ suivent la nouvelle cadence."
            )
            if available
            else translate_text("Moteur vidéo MVO non installé : page Extensions.")
        )
        self._rife_hint.setVisible(not available and not getattr(self._rife_state, "busy", ""))
        if not available and self._interp_cb.isChecked():
            self._interp_cb.setChecked(False)
            self._interp_fallback = True
        elif available and self._interp_fallback:
            self._interp_fallback = False
            self._interp_cb.setChecked(True)
        self._sync_interpolation_presets()
        self._sync_interpolation_controls()
        self._sync_denoise_availability()
        self._sync_film_row()

    def _sync_interpolation_presets(self) -> None:
        """Préréglages que le moteur installé ne prend pas en charge : barrés, avec la raison."""
        rife = str(getattr(self._config, "tool_muxiveo_rife", "") or "")
        rife = str(shutil.which(rife) or rife)
        capabilities = rife_capabilities(rife) if self._interpolation_tool_available() else None
        for _label, value, tip in _INTERPOLATION_PRESET_ITEMS:
            errors = [] if capabilities is None else rife_support_errors(
                capabilities, compatible_preset(value, rife), tta=1, rife_bin=rife)
            set_item_available(self._interp_quality_combo, self._interp_quality_combo.findData(value), not errors,
                               translate_text(errors[0] if errors else tip))

    def _restore_capabilities(self) -> tuple[bool, bool, str]:
        """(MVO-R2 disponible, mode rapide disponible, raison) d'après les capacités du moteur installé."""
        if not self._interpolation_tool_available():
            return False, False, "MVO-R2 : moteur vidéo MVO non installé (page Extensions)."
        rife = str(getattr(self._config, "tool_muxiveo_rife", "") or "")
        capabilities = rife_capabilities(rife)
        if capabilities is None or not capabilities.supports("restore") or "r2" not in capabilities.restore_models:
            return False, False, "MVO-R2 absent du moteur vidéo MVO installé : le mettre à jour (page Extensions)."
        return True, "r2q" in capabilities.restore_models, ""

    def _sync_denoise_availability(self) -> None:
        """Entrée MVO-R2 du filtre de débruitage selon le moteur installé ; absent → NLMeans sélectionné (case
        décochée si MVO-R2 était actif : jamais de substitution silencieuse d'un filtre par l'autre)."""
        if not hasattr(self, "_denoise_cb"):
            return
        available, fast, reason = self._restore_capabilities()
        self._r2_available = available
        self._restore_fast_available = fast
        combo = self._denoise_filter_combo
        set_item_available(combo, combo.findData("mvo-r2"), available,
                           translate_text(_DENOISE_FILTER_TIPS["mvo-r2"] if available else reason))
        set_item_available(self._restore_mode_combo, self._restore_mode_combo.findData("fast"), fast, translate_text(
            _RESTORE_MODE_TIPS["fast"] if fast
            else "Vitesse Rapide absente du moteur vidéo MVO installé : le mettre à jour (page Extensions)."))
        for value in ("auto", "normal"):
            self._restore_mode_combo.setItemData(self._restore_mode_combo.findData(value),
                                                 translate_text(_RESTORE_MODE_TIPS[value]), Qt.ItemDataRole.ToolTipRole)
        for value in ("nlmeans", "nlmeans-cpu"):
            combo.setItemData(combo.findData(value), translate_text(_DENOISE_FILTER_TIPS[value]),
                              Qt.ItemDataRole.ToolTipRole)
        if not available and combo.currentData() == "mvo-r2":
            wanted = self._denoise_cb.isChecked()
            self._denoise_cb.setChecked(False)
            self._denoise_fallback = True
            self._set_combo_data(combo, "nlmeans")
            self._r2_wanted = wanted
        elif available and self._denoise_fallback and not self._denoise_cb.isChecked():
            wanted, self._denoise_fallback, self._r2_wanted = self._r2_wanted, False, False
            self._set_combo_data(combo, "mvo-r2")
            self._denoise_cb.setChecked(wanted)
        self._sync_denoise_controls()
        self._sync_sharpness_availability()

    def _sync_sharpness_availability(self) -> None:
        """Netteté et « Améliorer l'image » selon les capacités du moteur installé."""
        installed = self._interpolation_tool_available()
        rife = str(getattr(self._config, "tool_muxiveo_rife", "") or "")
        capabilities = rife_capabilities(rife) if installed else None
        available = capabilities is not None and not sharpen_support_errors(capabilities)
        shown = self._chosen_sharpness()
        self._sharpness_available = available
        self._sharpness_fallback = not available and shown.enabled and not shown.automatic
        reason = ("Moteur vidéo MVO non installé : page Extensions." if not installed
                  else "Netteté absente du moteur vidéo MVO installé : le mettre à jour (page Extensions).")
        self._show_sharpness(shown)
        set_available(self._sharpness_cb, available, translate_text(_SHARPNESS_TIP if available else reason))
        chosen = self._chosen_enhance()
        self._enhance_available = capabilities is not None and not enhance_support_errors(capabilities)
        if installed:
            reason = "« Améliorer l'image » absente du moteur vidéo MVO installé : le mettre à jour (page Extensions)."
        self._faces_available = rebuilds_faces(capabilities)
        set_available(self._enhance_rb, self._enhance_available,
                      translate_text(_ENHANCE_TIP if self._enhance_available else reason))
        self._apply_enhance(chosen)
        self._follow_film_choices()

    def _chosen_enhance(self) -> bool:
        """Choix gardé par la piste et les presets, même si le moteur installé ne propose pas l'option."""
        return self._enhance_rb.isChecked() or self._enhance_fallback

    def _usable_enhance(self, value: object) -> bool:
        """Choix appliqué par le moteur installé : désactivé, sans refus, s'il ne propose pas l'option."""
        return value is True and self._enhance_available

    def _apply_enhance(self, enabled: bool) -> None:
        """Choix chargé ou rétabli avec le moteur ; retiré : « Réglages manuels » ou « Ne pas modifier »."""
        self._enhance_fallback = enabled and not self._enhance_available
        self._show_film_mode("auto" if enabled and self._enhance_available
                             else self._film_mode_of_choices() if self._film_mode() == "auto" else self._film_mode())

    def _chosen_sharpness(self) -> SharpnessSettings:
        """Réglage gardé par la piste et les presets, même si le moteur installé n'a pas la Netteté."""
        if not hasattr(self, "_sharpness_cb"):
            return SharpnessSettings()
        return SharpnessSettings(
            enabled=self._sharpness_cb.isChecked() or self._sharpness_fallback,
            level=str(self._sharpness_level_combo.currentData() or "medium"),
            automatic=self._sharpness_automatic,
        )

    def _usable_sharpness(self, value: object) -> SharpnessSettings:
        """Réglage appliqué par le moteur installé : désactivé, sans refus, s'il n'a pas la Netteté."""
        sharpness = SharpnessSettings.from_value(value)
        return sharpness if self._sharpness_available else dataclasses.replace(sharpness, enabled=False)

    def _current_sharpness_settings(self) -> SharpnessSettings:
        return self._usable_sharpness(self._chosen_sharpness())

    def _on_sharpness_changed(self) -> None:
        if self._sharpness_syncing:
            return
        self._sharpness_automatic = False
        self._sharpness_level_combo.setEnabled(self._sharpness_cb.isChecked())
        self._follow_film_choices()
        self._sync_film_row()
        self._rebuild_preview()

    def _show_sharpness(self, sharpness: SharpnessSettings) -> None:
        """Case et force du réglage effectif, sans en faire un choix de l'utilisateur."""
        shown = sharpness.resolved(interpolates=self._current_interpolation_settings().is_active(),
                                   supported=self._sharpness_available)
        self._sharpness_syncing = True
        try:
            self._set_combo_data(self._sharpness_level_combo, shown.level)
            self._sharpness_cb.setChecked(shown.enabled and self._sharpness_available)
            self._sharpness_level_combo.setEnabled(self._sharpness_cb.isChecked())
        finally:
            self._sharpness_syncing = False
        self._sync_sharpness_hint()

    def _apply_sharpness_settings(self, sharpness: SharpnessSettings) -> None:
        if not hasattr(self, "_sharpness_cb"):
            return
        self._sharpness_automatic = sharpness.automatic
        self._sharpness_fallback = sharpness.enabled and not sharpness.automatic and not self._sharpness_available
        self._show_sharpness(sharpness)

    def _denoise_filter(self) -> str:
        """Filtre de débruitage sélectionné (« mvo-r2 » seulement si disponible)."""
        value = str(self._denoise_filter_combo.currentData() or "nlmeans")
        return value if value != "mvo-r2" or self._r2_available else "nlmeans"

    def _sync_denoise_controls(self) -> None:
        """Options affichées selon le filtre : force / vitesse (MVO-R2), force / profil (NLMeans)."""
        r2 = self._denoise_filter() == "mvo-r2"
        for widget in (self._restore_level_combo, self._restore_mode_combo):
            widget.setVisible(r2)
        for widget in (self._nlmeans_strength_combo, self._nlmeans_profile_combo):
            widget.setVisible(not r2)
        for combo in (self._denoise_filter_combo, self._restore_level_combo, self._restore_mode_combo,
                      self._nlmeans_strength_combo, self._nlmeans_profile_combo):
            combo.setEnabled(self._denoise_cb.isChecked())
        self._denoise_filter_combo.setToolTip(translate_text(_DENOISE_FILTER_TIPS[self._denoise_filter()]))
        for _label, value, tip in _RESTORE_LEVEL_ITEMS:
            self._restore_level_combo.setItemData(self._restore_level_combo.findData(value), translate_text(tip),
                                                  Qt.ItemDataRole.ToolTipRole)
            if value == self._restore_level_combo.currentData():
                self._restore_level_combo.setToolTip(translate_text(tip))
        self._restore_mode_combo.setToolTip(translate_text(_RESTORE_MODE_TIPS[self._current_restore_mode()]))

    def _on_denoise_filter_chosen(self) -> None:
        """Filtre choisi dans la liste : plus de retour à MVO-R2 avec le moteur."""
        self._denoise_fallback = self._r2_wanted = False

    def _on_denoise_changed(self) -> None:
        if self._denoise_cb.isChecked():
            self._r2_wanted = False   # NLMeans coché à la place
        self._sync_denoise_controls()
        self._follow_film_choices()
        self._sync_film_row()
        self._rebuild_preview()

    def _current_restore_mode(self) -> str:
        """Mode choisi ; rapide sans ses graphes → Auto (qui retombe alors sur le mode normal)."""
        mode = str(self._restore_mode_combo.currentData() or "auto")
        return "auto" if mode == "fast" and not self._restore_fast_available else mode

    def _current_restore_settings(self) -> RestoreSettings:
        if not hasattr(self, "_denoise_cb"):
            return RestoreSettings()
        return RestoreSettings(
            enabled=self._denoise_cb.isChecked() and self._denoise_filter() == "mvo-r2",  # gardé en Copy (carte grisée)
            level=str(self._restore_level_combo.currentData() or "auto"),
            mode=self._current_restore_mode(),
        )   # animation d'après le genre et compensation de netteté : toujours actives

    def _apply_denoise_settings(self, filters: VideoFilterSettings, restoration: RestoreSettings) -> None:
        """Ligne Débruitage d'après les réglages effectifs : MVO-R2 actif (s'il est disponible), sinon NLMeans
        actif, sinon case décochée sur le filtre mémorisé."""
        if not hasattr(self, "_denoise_cb"):
            return
        self._set_combo_data(self._nlmeans_strength_combo, filters.nlmeans_strength)
        self._set_combo_data(self._nlmeans_profile_combo, filters.nlmeans_profile)
        self._set_combo_data(self._restore_level_combo, restoration.level)
        self._set_combo_data(self._restore_mode_combo, restoration.mode)
        if restoration.enabled and self._r2_available:
            choice, enabled = "mvo-r2", True
        elif filters.nlmeans_enabled:
            choice, enabled = "nlmeans-cpu" if filters.nlmeans_on_cpu() else "nlmeans", True
        else:
            choice, enabled = "mvo-r2" if restoration.enabled else filters.denoise_filter, False
        self._denoise_fallback = choice == "mvo-r2" and not self._r2_available
        self._set_combo_data(self._denoise_filter_combo, "nlmeans" if self._denoise_fallback else choice)
        self._denoise_cb.setChecked(enabled)
        self._r2_wanted = restoration.enabled and self._denoise_fallback
        self._sync_denoise_controls()

    def _interpolation_tool_flag(self) -> bool:
        """État propre de la case RIFE (outil disponible), indépendant des parents
        désactivés tant que le codec est « copy »."""
        parent = self._interp_cb.parentWidget()
        return self._interp_cb.isEnabledTo(parent) if parent is not None else self._interp_cb.isEnabled()

    def _sync_interpolation_controls(self) -> None:
        enabled = self._interp_cb.isChecked() and self._interpolation_tool_flag()
        self._interp_factor_combo.setEnabled(enabled)
        self._interp_quality_combo.setEnabled(enabled)
        # Light impose le mode Fast (v4.15 lite + flux à demi-résolution) ; Ultra impose le mode Normal sans TTA.
        # En quittant ces préréglages, le mode et le TTA choisis auparavant sont rétablis.
        quality = self._interp_quality_combo.currentData()
        light = quality == "light"
        ultra = quality == "ultra"
        previous = self._interp_last_quality
        self._interp_last_quality = quality
        if light:
            self._set_combo_data(self._interp_mode_combo, "fast")
        elif ultra:
            self._set_combo_data(self._interp_mode_combo, "normal")
            self._set_combo_data(self._interp_tta_combo, 1)
        elif previous in ("light", "ultra"):
            mode, tta = self._interp_user_mode, self._interp_user_tta   # lus avant les rappels imbriqués
            self._set_combo_data(self._interp_mode_combo, mode)
            self._set_combo_data(self._interp_tta_combo, tta)
        if not (light or ultra):
            self._interp_user_mode = self._interp_mode_combo.currentData()
        if not ultra:
            self._interp_user_tta = self._interp_tta_combo.currentData()
        self._interp_mode_combo.setEnabled(enabled and not (light or ultra))
        self._interp_tta_combo.setEnabled(enabled and not ultra)
        # infobulles : préréglage choisi, réglages imposés expliqués
        self._interp_quality_combo.setToolTip(str(self._interp_quality_combo.currentData(Qt.ItemDataRole.ToolTipRole) or ""))
        self._interp_mode_combo.setToolTip(translate_text(
            "Mode Fast imposé par le préréglage Light." if light
            else "Mode Normal imposé par le préréglage Ultra." if ultra
            else self._interp_mode_tip
        ))
        self._interp_tta_combo.setToolTip(translate_text(
            "TTA désactivé : le préréglage Ultra calcule déjà une passe inversée, choisie zone par zone par le "
            "sélecteur." if ultra else self._interp_tta_tip
        ))
        self._sync_trt_hint()
        self._interp_fps_label.setText(self._interpolation_fps_hint() if enabled else "")

    def _interpolation_fps_hint(self) -> str:
        """Cadence source -> cadence interpolée de la piste courante (ex. « 29,97 -> 59,94 i/s »)."""
        row = self._video_list.currentRow() if hasattr(self, "_video_list") else -1
        if not 0 <= row < len(self._video_tracks):
            return ""
        file_info, _track, _color = self._video_tracks[row]
        stream_index = self._current_video_settings().stream_index
        vt = next((v for v in file_info.video_tracks if v.index == stream_index), None)
        if vt is None and file_info.video_tracks:
            vt = file_info.video_tracks[0]
        try:
            rate = Fraction(str(vt.frame_rate)) if vt is not None and vt.frame_rate else Fraction(0)
        except (ValueError, ZeroDivisionError):
            rate = Fraction(0)
        if rate <= 0:
            return ""
        target = rate * self._current_video_settings().frame_ratio(str(rate))
        return f"{_format_fps(float(rate))} -> {_format_fps(float(target))} i/s"

    def _on_deinterlace_changed(self) -> None:
        # YADIF « une image par champ » double la cadence interpolée affichée.
        if hasattr(self, "_interp_cb"):
            self._sync_interpolation_controls()
        self._rebuild_preview()

    def _on_interpolation_changed(self) -> None:
        self._sync_interpolation_controls()
        if hasattr(self, "_film_dialog"):
            self._show_sharpness(self._current_sharpness_settings())
            if self._sharpness_automatic and self._film_mode() != "auto":   # netteté Auto : suit l'interpolation
                self._show_film_mode(self._film_mode_of_choices())
            self._sync_film_row()
        self._rebuild_preview()

    def _current_interpolation_settings(self) -> FrameInterpolationSettings:
        if not hasattr(self, "_interp_cb"):
            return FrameInterpolationSettings()
        choice = str(self._interp_factor_combo.currentData() or "2")
        is_target = bool(self._interp_factor_combo.currentData(_INTERPOLATION_TARGET_ROLE)) or "/" in choice
        return FrameInterpolationSettings(
            enabled=self._interp_cb.isChecked() and self._interpolation_tool_flag(),
            factor=2 if is_target else float(choice),
            target_fps=choice if is_target else "",
            quality=str(self._interp_quality_combo.currentData() or INTERPOLATION_DEFAULT_QUALITY),
            mode="fast" if self._interp_quality_combo.currentData() == "light"
            else str(self._interp_mode_combo.currentData() or "normal"),
            tta=int(self._interp_tta_combo.currentData() or 1),
        )

    def _chosen_interpolation(self) -> FrameInterpolationSettings:
        """Réglage gardé par la piste et les presets, même sans moteur installé."""
        settings = self._current_interpolation_settings()
        return dataclasses.replace(settings, enabled=settings.enabled or self._interp_fallback)

    def _usable_interpolation(self, value: object) -> FrameInterpolationSettings:
        settings = FrameInterpolationSettings.from_value(value)
        return settings if self._interpolation_tool_flag() else dataclasses.replace(settings, enabled=False)

    def _chosen_restoration(self) -> RestoreSettings:
        """MVO-R2 choisi, même si le moteur installé ne le propose pas."""
        settings = self._current_restore_settings()
        return dataclasses.replace(settings, enabled=settings.enabled or self._r2_wanted,
                                   mode=str(self._restore_mode_combo.currentData() or "auto"))

    def _usable_restoration(self, value: object) -> RestoreSettings:
        settings = RestoreSettings.from_value(value)
        slow = settings.mode == "fast" and not self._restore_fast_available
        return dataclasses.replace(settings, enabled=settings.enabled and self._r2_available,
                                   mode="auto" if slow else settings.mode)

    def _apply_interpolation_settings(self, settings: FrameInterpolationSettings) -> None:
        if not hasattr(self, "_interp_cb"):
            return
        self._interp_last_quality = None   # réglages chargés : aucun choix antérieur à rétablir
        self._interp_fallback = bool(settings.enabled) and not self._interpolation_tool_flag()
        self._interp_cb.setChecked(bool(settings.enabled) and not self._interp_fallback)
        # Conserver une cadence cible explicite des anciens projets sans la convertir en facteur.
        target_fps = str(settings.target_fps or "")
        if target_fps:
            index = next((i for i in range(self._interp_factor_combo.count())
                          if self._interp_factor_combo.itemData(i) == target_fps
                          and self._interp_factor_combo.itemData(i, _INTERPOLATION_TARGET_ROLE)), -1)
            if index < 0:
                self._interp_factor_combo.addItem(f"{_interpolation_target_label(target_fps)} i/s", target_fps)
                index = self._interp_factor_combo.count() - 1
                self._interp_factor_combo.setItemData(index, True, _INTERPOLATION_TARGET_ROLE)
            self._interp_factor_combo.setCurrentIndex(index)
        else:
            self._set_combo_data(self._interp_factor_combo, f"{settings.factor:g}")
        quality = settings.quality if settings.quality in INTERPOLATION_PRESETS else INTERPOLATION_DEFAULT_QUALITY
        self._set_combo_data(self._interp_quality_combo, quality)
        self._set_combo_data(self._interp_mode_combo, "fast" if settings.fast_mode() else settings.mode)
        self._set_combo_data(self._interp_tta_combo, int(settings.tta) if int(settings.tta) in INTERPOLATION_TTA_LEVELS else 1)
        self._sync_interpolation_controls()

    def _build_filter_row(self, toggle: QCheckBox, *widgets: QWidget) -> QWidget:
        row = QWidget()
        row.setStyleSheet("background:transparent;")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        toggle.setMinimumWidth(150)
        layout.addWidget(toggle)
        for widget in widgets:
            layout.addWidget(widget)
        layout.addStretch()
        return row

    def _filter_tech_label(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setMinimumWidth(72)
        label.setStyleSheet(
            f"color:{_C.TEXT_DIM};font-size:10px;font-weight:700;"
            f"background:transparent;border:none;"
        )
        return label

    def _preset_combo_widget(self, values: tuple[str, ...]) -> QComboBox:
        combo = QComboBox()
        combo.setStyleSheet(_combo_style())
        for value in values:
            combo.addItem(value, value)
        combo.currentIndexChanged.connect(lambda _: self._rebuild_preview())
        return combo

    def _build_profiles_row(self) -> QWidget:
        wrap = QWidget()
        wrap.setStyleSheet("background:transparent;")
        cl = QHBoxLayout(wrap)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(8)

        self._profile_combo = QComboBox()
        self._profile_combo.setStyleSheet(_combo_style())
        self._profile_combo.setMinimumWidth(180)
        self._refresh_profiles()
        cl.addWidget(self._profile_combo)

        load_btn = _secondary_button("Charger")
        load_btn.clicked.connect(self._load_profile)
        del_btn = _secondary_button("Supprimer")
        del_btn.clicked.connect(self._delete_profile)
        cl.addWidget(load_btn)
        cl.addWidget(del_btn)
        cl.addStretch()

        self._profile_name = QLineEdit()
        self._profile_name.setPlaceholderText("Nom du profil…")
        self._profile_name.setStyleSheet(_input_style())
        self._profile_name.setFixedWidth(160)
        self._profile_name.returnPressed.connect(self._save_profile)
        save_btn = _secondary_button("Enregistrer")
        save_btn.clicked.connect(self._save_profile)
        cl.addWidget(self._profile_name)
        cl.addWidget(save_btn)

        return wrap

    def _prefill_hdr_meta(
        self,
        raw: dict,
        source_path: Path | None = None,
        mediainfo_json: dict | None = None,
        *,
        probe_frames: bool = False,
        streams: Sequence[dict] = (),
    ) -> None:
        """Pré-remplit master_display et max_cll sans bloquer le thread Qt."""
        master_display, max_cll = self._extract_hdr_meta_fields(
            raw,
            source_path,
            mediainfo_json=mediainfo_json or {},
            include_frame_probe=False,
            streams=streams,
        )
        self._master_display.setText(master_display)
        self._max_cll.setText(max_cll)
        if (
            not probe_frames
            or source_path is None
            or (master_display and max_cll)
        ):
            return

        generation = self._hdr_meta_probe_generation
        self._hdr_meta_probe_expected = (generation, master_display, max_cll)
        self._hdr_meta_executor.submit(self._probe_hdr_meta_from_frames, generation, source_path, raw.get("index"))

    def _invalidate_hdr_meta_frame_probe(self) -> None:
        self._hdr_meta_probe_generation += 1
        self._hdr_meta_probe_expected = None

    def _queue_track_hdr_metadata(self) -> None:
        """Complète aussi les vidéos non sélectionnées, sans I/O dans Qt."""
        active = {self._video_entry_id(track): info for info, track, _ in self._video_tracks}
        self._track_hdr_requests = {
            key: info for key, info in self._track_hdr_requests.items()
            if active.get(key) is info
        }
        for info, track, _ in self._video_tracks:
            key = self._video_entry_id(track)
            video = self._video_track_for_entry(info, track)
            state = self._video_settings_by_entry_id.get(key)
            if (state is None or video is None or video.hdr_type == HDRType.NONE
                    or self._track_hdr_requests.get(key) is info
                    or (state.get("master_display") and state.get("max_cll"))):
                continue
            self._track_hdr_requests[key] = info
            expected = {name: state.get(name, "") for name in ("master_display", "max_cll")}
            self._hdr_meta_executor.submit(self._probe_track_hdr, key, info, video, expected)

    def _probe_track_hdr(self, key: str, info: FileInfo, video: VideoTrack, expected: dict) -> None:
        try:
            master_display, max_cll = self._extract_hdr_meta_fields(
                video.raw, info.path, mediainfo_json=info.mediainfo_json,
                include_frame_probe=False, streams=[track.raw for track in info.video_tracks],
            )
            if not (master_display and max_cll):
                md, cll = self._extract_hdr_meta_from_ffprobe_frames(info.path, video.index)
                master_display, max_cll = master_display or md, max_cll or cll
        except Exception:
            master_display, max_cll = "", ""
        if not self._closing:
            self._track_hdr_ready.emit(key, info, expected, master_display, max_cll)

    def _apply_track_hdr(self, key: str, info: FileInfo, expected: dict, md: str, cll: str) -> None:
        if self._closing or self._track_hdr_requests.get(key) is not info:
            return
        if not any(self._video_entry_id(t) == key and i is info for i, t, _ in self._video_tracks):
            return
        self._save_current_video_state()
        state = self._video_settings_by_entry_id.get(key)
        if state is None:
            return
        for name, value in (("master_display", md), ("max_cll", cll)):
            if not value:
                continue
            # Provenance lue avant toute mise à jour (marqueur, ou valeur différente de la source : ancien état) et
            # figée en marqueur : elle survit au complément de la référence. Saisie : jamais remplacée ; champ vide :
            # jamais manuel (un ancien marqueur ne l'empêche pas d'être complété).
            manual = static_hdr_field_manual(state, name)
            state[f"static_hdr_{name}_manual"] = manual
            if self._current_video_entry_id == key:
                self._static_hdr_field_manual[name] = manual
            if not state.get("default_" + name):
                state["default_" + name] = value
            if state.get(name, "") == expected[name] and not manual:
                state[name] = value
        if self._current_video_entry_id == key:
            # Les deux champs font partie d'une seule mise à jour : leurs
            # textChanged ne doivent pas sauvegarder un état intermédiaire.
            md_blocked = self._master_display.blockSignals(True)
            cll_blocked = self._max_cll.blockSignals(True)
            self._master_display.setText(str(state.get("master_display") or ""))
            self._max_cll.setText(str(state.get("max_cll") or ""))
            self._master_display.blockSignals(md_blocked)
            self._max_cll.blockSignals(cll_blocked)
            self._sync_hdr_metadata_provenance()  # libellé et « Valeurs source » d'après les valeurs complétées
        self._rebuild_preview()

    def _probe_hdr_meta_from_frames(self, generation: int, source_path: Path,
                                    stream_index: int | None = None) -> None:
        try:
            master_display, max_cll = self._extract_hdr_meta_from_ffprobe_frames(source_path, stream_index)
        except Exception:
            master_display, max_cll = "", ""
        self._hdr_meta_frame_probe_ready.emit(generation, master_display, max_cll)

    def _on_hdr_meta_frame_probe_ready(
        self,
        generation: int,
        master_display: str,
        max_cll: str,
    ) -> None:
        if self._closing:
            return
        expected = self._hdr_meta_probe_expected
        if expected is None or generation != expected[0]:
            return
        self._hdr_meta_probe_expected = None
        expected_master_display, expected_max_cll = expected[1:]
        state = (self._video_settings_by_entry_id.get(self._current_video_entry_id)
                 if self._current_video_entry_id is not None else None)
        for name, value, widget, expected_text in (
                ("master_display", master_display, self._master_display, expected_master_display),
                ("max_cll", max_cll, self._max_cll, expected_max_cll)):
            if not value:
                continue
            shown = {name: widget.text(), f"default_{name}": (state or {}).get(f"default_{name}", ""),
                     f"static_hdr_{name}_manual": self._static_hdr_field_manual[name]}
            manual = static_hdr_field_manual(shown, name)  # provenance avant mise à jour, figée (ancien état)
            self._static_hdr_field_manual[name] = manual
            if state is not None and not state.get("default_" + name):
                state["default_" + name] = value  # valeur de référence de la source (provenance « source »)
            # Ne pas écraser une valeur modifiée pendant la sonde, ni une saisie même identique ; les deux champs
            # ensemble (aucun état intermédiaire).
            if widget.text() == expected_text and not manual:
                blocked = widget.blockSignals(True)
                widget.setText(value)
                widget.blockSignals(blocked)
        self._save_current_video_state()
        self._sync_hdr_metadata_provenance()
        self._rebuild_preview()

    def _extract_hdr_meta_fields(
        self,
        raw: dict,
        source_path: Path | None = None,
        *,
        mediainfo_json: dict | None = None,
        include_frame_probe: bool = True,
        streams: Sequence[dict] = (),
    ) -> tuple[str, str]:
        """HDR10 statique de la source (``track_settings.extract_hdr_meta_fields``) ; sondes de ce panneau."""
        return extract_hdr_meta_fields(
            raw,
            mediainfo_json=mediainfo_json,
            from_mediainfo=(lambda: self._extract_hdr_meta_from_mediainfo(source_path, raw))
            if source_path is not None else None,
            from_frames=(lambda: self._extract_hdr_meta_from_ffprobe_frames(source_path, raw.get("index")))
            if include_frame_probe and source_path is not None else None,
            streams=streams,
        )

    def _extract_hdr_meta_from_ffprobe_frames(
        self, source_path: Path, stream_index: int | None = None,
    ) -> tuple[str, str]:
        """MDCV / CLL de la première image (``ffprobe -show_frames``) ; ("", "") si absents."""
        return hdr_meta_from_ffprobe_frames(self._config.tool_ffprobe, source_path, stream_index)

    def _extract_hdr_meta_from_mediainfo(
        self, source_path: Path, stream: dict | None = None,
    ) -> tuple[str, str]:
        """(master_display, max_cll) d'après MediaInfo ; ("", "") si absent ou sans HDR10 statique."""
        return hdr_meta_from_mediainfo(self._config.tool_mediainfo, source_path, stream)

    def _extract_hdr_meta_from_mediainfo_json(
        self,
        data: dict,
    ) -> tuple[str, str]:
        """Renvoie (master_display, max_cll) depuis un JSON MediaInfo déjà chargé."""
        return hdr_meta_from_mediainfo_json(data)

    _MASTER_DISPLAY_PRIMARIES = MASTER_DISPLAY_PRIMARIES

    @staticmethod
    def _extract_hdr_meta_from_ffprobe_raw(raw: dict) -> tuple[str, str]:
        return hdr_meta_from_ffprobe_raw(raw)

    # ------------------------------------------------------------------
    # Détection encodeurs matériels
    # ------------------------------------------------------------------

    def _detect_hw_encoders(self) -> None:
        detector = HardwareEncoderDetector()
        ffmpeg = self._config.tool_ffmpeg
        nvencc = getattr(self._config, "tool_nvencc", None) or None
        hw, hw_ffmpeg = detector.detect(ffmpeg, nvencc_bin=nvencc)
        sw = detector.detect_software(ffmpeg)
        # hw_ffmpeg peut être le ffmpeg système si le ffmpeg embarqué manque de HW codecs.
        # On l'envoie avec le signal pour que le workflow l'utilise lors de l'encodage HW.
        # Modes de débit acceptés par le pilote (VAAPI) : la liste Mode s'y limite.
        self._hw_detected.emit(
            hw, sw, hw_ffmpeg, dict(detector.rate_controls), detect_nvencc_10bit_codecs(nvencc),
            detector.detect_presets(hw_ffmpeg, set(hw)), dict(detector.vaapi_drivers), (ffmpeg, nvencc),
        )

    def _on_hw_detected(
        self,
        hw: set[str],
        sw: set[str],
        hw_ffmpeg: str,
        rate_controls: dict[str, frozenset[str]] | None = None,
        ten_bit_codecs: frozenset[str] | None = None,
        presets: dict[str, frozenset[str]] | None = None,
        vaapi_drivers: dict[str, str] | None = None,
        tools: tuple[str, str | None] | None = None,
    ) -> None:
        if tools is not None and tools != getattr(self, "_detection_tools", tools):
            return      # détection d'outils remplacés depuis (Paramètres) : la suivante fait foi
        if self._runtime_busy():
            # Traitement ou aperçu en cours : il garde son FFmpeg ; résultat appliqué à sa fin.
            self._pending_hw_result = (hw, sw, hw_ffmpeg, rate_controls, ten_bit_codecs, presets,
                                       vaapi_drivers, tools)
            return
        self._hw_encoders = hw
        self._hw_presets = dict(presets or {})
        self._vaapi_drivers = dict(vaapi_drivers or {})
        self._hw_rate_controls = dict(rate_controls or {})
        self._nvencc_10bit_codecs = frozenset(ten_bit_codecs or ())
        # Ne met à jour les codecs SW que si la détection a retourné au moins un résultat.
        # Un set vide signifie une erreur de détection (ffmpeg absent), pas "aucun codec".
        if sw:
            self._sw_encoders = sw
        # Si le ffmpeg HW est différent du ffmpeg embarqué (AppImage : système vs bundled),
        # mettre à jour le workflow pour que l'encodage HW utilise le bon binaire.
        if hw and hw_ffmpeg != self._config.tool_ffmpeg:
            self._workflow.set_ffmpeg(hw_ffmpeg)
        current = self._codec_combo.currentData()
        self._populate_codec_combo()
        # Restaure la sélection précédente si toujours disponible, sans relancer
        # _on_codec_changed (qui remettrait preset et extras par défaut).
        restored = next(
            (i for i in range(self._codec_combo.count()) if self._codec_combo.itemData(i) == current),
            None,
        )
        if restored is not None:
            self._codec_combo.blockSignals(True)
            self._codec_combo.setCurrentIndex(restored)
            self._codec_combo.blockSignals(False)
            self._refresh_mode_combo(str(current or "libx265"))
            self._refresh_preset_combo(str(current or "libx265"), self._preset_combo.currentData())
        else:
            self._on_codec_changed()
        self._update_bit_depth_control(str(self._codec_combo.currentData() or "copy"))
        self._rebuild_preview()
        all_detected = hw | sw
        if all_detected:
            self.log_message.emit(
                "OK",
                translate_text(
                    "Encodeurs détectés : {items}",
                    items=", ".join(sorted(all_detected)),
                ),
            )

    def _populate_codec_combo(self) -> None:
        self._codec_combo.blockSignals(True)
        self._codec_combo.clear()
        self._codec_combo.addItem("Copy — remux (sans conversion)", "copy")
        for codec_id, label in SOFTWARE_VIDEO_CODECS:
            if codec_id in self._sw_encoders:
                self._codec_combo.addItem(label, codec_id)
        hw_icon = _bolt_icon()
        for codec_id, label in HARDWARE_VIDEO_CODECS:
            if codec_id in self._hw_encoders:
                self._codec_combo.addItem(hw_icon, label, codec_id)
        self._codec_combo.blockSignals(False)
        self._sync_codec_item_availability()

    def _sync_codec_item_availability(self) -> None:
        """Grise les codecs mono-piste (NVEncC) dès que plusieurs pistes vidéo sont actives."""
        if not hasattr(self, "_codec_combo"):
            return
        model = self._codec_combo.model()
        multi = len(self._video_tracks) > 1
        tip = translate_text("Ce codec n'encode qu'une seule piste vidéo par job.")
        for row in range(self._codec_combo.count()):
            codec = str(self._codec_combo.itemData(row) or "")
            if codec == "copy" or self._backend_capabilities(codec).supports_multi_video:
                continue
            item = model.item(row) if isinstance(model, QStandardItemModel) else None
            if item is not None:
                item.setEnabled(not multi)
            self._codec_combo.setItemData(row, tip if multi else None, Qt.ItemDataRole.ToolTipRole)

    # ------------------------------------------------------------------
    # Changements UI → rebuild preview
    # ------------------------------------------------------------------

    def _on_codec_changed(self, _idx: int = 0) -> None:
        codec = self._codec_combo.currentData() or "libx265"
        self._swap_extra_params_for_codec(str(codec))
        if hasattr(self, "_video_encode_controls"):
            self._video_encode_controls.setVisible(codec != "copy")
        self._refresh_mode_combo(codec)
        self._refresh_preset_combo(str(codec))
        self._update_bit_depth_control(codec)
        self._sync_hdr_metadata_field_editability(str(codec))
        self._update_passthrough_controls()
        self._apply_hdr_intent_to_displayed()
        self._sync_transform_controls_enabled()
        self._rebuild_preview()

    def _defer_tool_refresh(self, kind: str, value: object = None) -> bool:
        """Traitement ou aperçu en cours : il garde ses outils, le changement est rejoué à sa fin (vrai si différé)."""
        if not self._runtime_busy():
            return False
        self.__dict__.setdefault("_pending_tool_refresh", {})[kind] = value
        return True

    def set_trt_plugin(self, plugin_dir: str) -> None:
        """Dossier de l'accélération NVIDIA (TensorRT) à passer à MVO-RIFE ("" : Vulkan seul)."""
        from core.plugins import trt_engine_cache_dir

        if self._defer_tool_refresh("trt", plugin_dir):
            return
        self._trt_plugin_dir = plugin_dir or ""
        self._workflow.set_rife_trt_plugin(self._trt_plugin_dir or None, trt_engine_cache_dir())
        self._refresh_video_source_rows()
        self._rebuild_preview()

    def set_rife_state(self, state: object) -> None:
        """État du moteur vidéo MVO (RifeState) : indication d'installation pendant le téléchargement."""
        self._rife_state = state
        self._sync_interpolation_availability()

    def refresh_nvencc_tool(self) -> None:
        """NVEncC installé ou supprimé (page Extensions) : workflow et nouvelle détection des encodeurs."""
        if self._defer_tool_refresh("nvencc"):
            return
        self._workflow.set_nvencc_bin(getattr(self._config, "tool_nvencc", None) or None)
        self._detection_tools = (self._config.tool_ffmpeg, getattr(self._config, "tool_nvencc", None) or None)
        self._executor.submit(self._detect_hw_encoders)

    def refresh_rife_tool(self) -> None:
        """Moteur muxiveo-rife changé (extension installée ou supprimée) : workflow, disponibilité, aperçu."""
        if self._defer_tool_refresh("rife"):
            return
        self._workflow.set_rife_bin(getattr(self._config, "tool_muxiveo_rife", None) or None)
        self._sync_interpolation_availability()
        self._refresh_video_source_rows()
        self._rebuild_preview()

    def set_trt_state(self, state: object) -> None:
        """État de l'extension TensorRT (TrtState) : badge « TRT » et indication d'installation."""
        self._trt_state = state
        self._sync_trt_hint()
        self._refresh_video_source_rows()

    def _sync_trt_hint(self) -> None:
        if not hasattr(self, "_trt_hint"):
            return
        state = self._trt_state
        offer = (
            state is not None and bool(getattr(state, "compatible", False))
            and getattr(state, "installed", None) is None and not getattr(state, "busy", "")
            and self._interp_cb.isChecked()
        )
        if not offer:
            self._trt_hint.hide()
        elif not getattr(self._config, "trt_hint_shown", False):
            self._trt_hint.show()
            if self._film_open:   # montrée une seule fois, quand la fenêtre a pu l'afficher
                self._config.trt_hint_shown = True
                self._config.save()

    def set_vulkan_capability(self, ffmpeg_bin: str, capability: object) -> None:
        """Capacité Vulkan détectée au lancement (tableau de bord) : workflow et badges NLMeans."""
        self._vulkan_nlmeans = bool(getattr(capability, "nlmeans", False)) and (
            getattr(capability, "kind", "discrete") == "discrete")  # GPU intégré : selon la source, au lancement
        self._workflow.set_vulkan_capability(str(ffmpeg_bin), capability)  # type: ignore[arg-type]
        self._refresh_video_source_rows()
        self._rebuild_preview()

    def defer_until_vulkan_known(self, config: "EncodeConfig", retry: Callable[[], None]) -> bool:
        """Sonde Vulkan encore attendue par cette configuration : faite hors du fil de l'interface, puis ``retry``."""
        waiting = self._vulkan_retry is not None
        if not waiting and not self._workflow.needs_vulkan_probe(config):
            return False
        self._vulkan_retry = retry
        if not waiting:
            self.log_message.emit("INFO", translate_text(
                "Détection du GPU pour le débruitage NLMeans : l'encodage démarre ensuite."))
            self._command_executor.submit(self._probe_vulkan)
        return True

    def _probe_vulkan(self) -> None:
        try:
            self._workflow.vulkan_capability()
        finally:
            if not self._closing:
                self._vulkan_probed.emit()

    def _on_vulkan_probed(self) -> None:
        retry, self._vulkan_retry = self._vulkan_retry, None
        if retry is not None and not self._closing:
            retry()

    def _default_preset(self, codec: str) -> str:
        """Preset par défaut du codec (catalogue ; VAAPI selon le pilote détecté)."""
        return default_preset_for_codec(codec, vaapi_driver=self._vaapi_drivers.get(codec))

    def _preset_label(self, codec: str, preset: str) -> str:
        if codec in VAAPI_VIDEO_CODECS:
            value, label = vaapi_preset_label(preset, self._vaapi_drivers.get(codec))
            label = translate_text(label) if label else ""
            return f"{value} — {label}" if value and label else value or label
        return preset if preset else translate_text("Aucun (défaut pilote)")

    def _refresh_preset_combo(self, codec: str, selected: object = None) -> None:
        """Liste des presets du codec ; ``selected`` conservé s'il reste proposé, sinon défaut."""
        presets = self._available_presets(codec)
        self._preset_combo.blockSignals(True)
        self._preset_combo.clear()
        for p in presets:
            self._preset_combo.addItem(self._preset_label(codec, p), p)
        # Preset par défaut du codec (catalogue : slow x264/x265, 6 SVT-AV1, p5 NVENC…)
        wanted = selected if selected in presets else self._default_preset(codec)
        idx = next((i for i in range(self._preset_combo.count())
                    if self._preset_combo.itemData(i) == wanted), 0)
        self._preset_combo.setCurrentIndex(idx)
        self._preset_combo.setEnabled(bool(presets))
        self._preset_combo.blockSignals(False)

    def _available_presets(self, codec: str) -> list[str]:
        """Presets du catalogue que le FFmpeg utilisé accepte pour ce codec (« Aucun » conservé)."""
        presets = presets_for_codec(codec)
        accepted = self._hw_presets.get(codec)
        if not accepted:
            return presets
        return [preset for preset in presets if not preset or preset in accepted]

    def _swap_extra_params_for_codec(self, codec: str) -> None:
        """Mémorise les paramètres avancés du codec quitté et restaure ceux du nouveau."""
        previous = self._extra_params_codec
        self._extra_params_codec = codec
        if previous is None or previous == codec or self._loading_video_settings:
            return
        if not hasattr(self, "_extra_params"):
            return
        self._extra_params_by_codec[previous] = self._extra_params.text()
        self._extra_params.blockSignals(True)
        self._extra_params.setText(self._extra_params_by_codec.get(codec, ""))
        self._extra_params.blockSignals(False)

    def _sync_transform_controls_enabled(self) -> None:
        codec = str(self._codec_combo.currentData() or "copy").strip().lower() if hasattr(self, "_codec_combo") else "copy"
        enabled = codec != "copy"
        for controls_name, msg_name in (
            ("_geometry_controls", "_geometry_copy_msg"),
            ("_filters_controls", "_filters_copy_msg"),
        ):
            controls = getattr(self, controls_name, None)
            if controls is not None:
                controls.setEnabled(enabled)
            msg = getattr(self, msg_name, None)
            if msg is not None:
                msg.setVisible(not enabled)

    def _on_bit_depth_changed(self, _index: int) -> None:
        if self._loading_video_settings:
            return
        self._save_current_video_state()
        self._rebuild_preview()

    def _sync_hdr_metadata_field_editability(self, codec: str) -> None:
        if not hasattr(self, "_master_display") or not hasattr(self, "_max_cll"):
            return
        if self._loading_video_settings:
            # État en cours de restauration (cases DV / P8.1 pas encore toutes relues) : décidé une fois à la fin de
            # ``_apply_video_state``, jamais sur un mélange avec la piste précédente (saisies remplacées sinon).
            return
        codec_id = str(codec or "").strip().lower()
        editable = static_hdr_editable(self._displayed_hdr_edit_state(), codec_id)  # règle du cœur
        if not editable:
            prev = (
                self._video_settings_by_entry_id.get(self._current_video_entry_id)
                if self._current_video_entry_id is not None
                else None
            ) or {}
            default_md = str(prev.get("default_master_display") or "")
            default_cll = str(prev.get("default_max_cll") or "")
            # Valeurs remplacées par celles de la source : plus des saisies ; Copy impose aussi la case.
            self._static_hdr_field_manual = {"master_display": False, "max_cll": False}
            if codec_id == "copy":
                self._static_hdr_manual = False
            self._master_display.blockSignals(True)
            self._max_cll.blockSignals(True)
            self._master_display.setText(default_md)
            self._max_cll.setText(default_cll)
            self._master_display.blockSignals(False)
            self._max_cll.blockSignals(False)
        self._master_display.setReadOnly(not editable)
        self._max_cll.setReadOnly(not editable)
        self._sync_hdr_metadata_provenance()
        tooltip = (
            self._static_hdr_metadata_tooltip()
            if editable
            else (
                "Ce codec conserve les métadonnées HDR statiques déjà présentes "
                "dans la source, mais ne permet pas leur édition manuelle."
            )
        )
        self._master_display.setToolTip(tooltip)
        self._max_cll.setToolTip(tooltip)

    def _displayed_hdr_edit_state(self) -> dict[str, object]:
        """Cases de la piste affichée dont dépend l'édition du HDR10 statique en Copy (DV normalisé P8.1)."""
        if not hasattr(self, "_copy_dv_cb") or not hasattr(self, "_dovi_p81_cb"):
            return {}
        return {"inject_hdr_meta": self._inject_hdr_cb.isChecked(), "copy_dv": self._copy_dv_cb.isChecked(),
                "dovi_profile": self._dovi_profile_choice}

    def _current_state_allows_copy_static_hdr_edit(self, codec_id: str) -> bool:
        return state_allows_copy_static_hdr_edit(self._displayed_hdr_edit_state(), codec_id)

    def _static_hdr_metadata_tooltip(self) -> str:
        state = (
            self._video_settings_by_entry_id.get(self._current_video_entry_id)
            if self._current_video_entry_id is not None
            else None
        ) or {}
        request_mode = str(state.get("static_hdr_metadata_analysis_request") or "")
        if request_mode:
            mode = self._static_hdr_estimate_mode_label(request_mode)
            return (
                f"Analyse HDR10 P5→P8.1 {mode} programmée ; "
                "elle démarrera avec le workflow."
            )
        if str(state.get("static_hdr_metadata_source") or "") == StaticHdrEstimateService.SOURCE_LABEL:
            confidence = str(state.get("static_hdr_metadata_confidence") or "?")
            mode = self._static_hdr_estimate_mode_label(
                str(state.get("static_hdr_metadata_analysis_mode") or "")
            )
            return f"HDR10 estimé depuis analyse P5→P8.1 {mode} (confiance {confidence})."
        return ""

    def _update_bit_depth_control(self, codec: str) -> None:
        """Actualise les capacités sans réappliquer la présélection de la source."""
        if not hasattr(self, "_bit_depth_combo"):
            return
        capable = self._codec_supports_10bit(codec)
        combo = self._bit_depth_combo
        blocked = combo.blockSignals(True)
        combo.setEnabled(codec != "copy")
        model = combo.model()
        if isinstance(model, QStandardItemModel):
            item = model.item(combo.findData("10"))
            if item is not None:
                item.setEnabled(codec == "copy" or capable)
        if codec != "copy" and not capable and combo.currentData() == "10":
            self._set_combo_data(combo, "auto")
        combo.blockSignals(blocked)

    def _codec_supports_10bit(self, codec: str) -> bool:
        if codec == "nvencc_h264":
            return codec in self._nvencc_10bit_codecs
        return supports_10bit(codec)

    def _available_rate_controls(self, codec: str) -> tuple[RateControlSpec, ...]:
        """Modes de débit du codec, sans ceux que le pilote a refusés à la détection."""
        controls = rate_controls_for_codec(codec)
        supported = self._hw_rate_controls.get(codec)
        if supported is None:
            return controls
        return tuple(spec for spec in controls if spec.rc_id in supported) or controls

    def _refresh_mode_combo(self, codec: str) -> None:
        """Reconstruit la liste Mode avec les modes de débit du codec.

        Le mode courant est conservé s'il existe pour le nouveau codec, sinon le
        mode de même famille (qualité constante, débit, taille cible).
        """
        previous = self._current_rc_spec
        controls = self._available_rate_controls(codec)
        ids = [spec.rc_id for spec in controls]
        target = None
        if previous is not None:
            if previous.rc_id in ids:
                target = previous.rc_id
            else:
                legacy = resolve_rate_control(codec, "", previous.family)
                target = legacy.rc_id if legacy is not None and legacy.rc_id in ids else None
        if target is None and controls:
            default = resolve_rate_control(codec, "", QualityMode.CRF.value)
            target = default.rc_id if default is not None and default.rc_id in ids else ids[0]

        self._mode_combo.blockSignals(True)
        self._mode_combo.clear()
        for spec in controls:
            self._mode_combo.addItem(translate_text(spec.label), spec.rc_id)
        if target is not None:
            self._mode_combo.setCurrentIndex(ids.index(target))
        self._mode_combo.blockSignals(False)
        self._on_mode_changed()

    def _current_rate_control(self) -> RateControlSpec | None:
        codec = str(self._codec_combo.currentData() or "libx265")
        return rate_control_spec(codec, self._mode_combo.currentData())

    def _on_apply_all_video_toggled(self, checked: bool) -> None:
        self._video_apply_all = bool(checked)
        if checked:
            self._initialize_hdr_intent()
        else:
            self._hdr_common_intent = {}
            self._tonemap_common_choice = None
        if checked:
            self._propagate_current_video_state_to_all()
        else:
            self._save_current_video_state()
        self._rebuild_preview()

    def _on_dv_toggle(self, _state: int) -> None:
        self._dovi_profile_widget.setVisible(self._copy_dv_cb.isChecked())
        self._sync_hdr_metadata_field_editability(self._codec_combo.currentData() or "copy")
        self._sync_dovi_profile_options()
        if not self._loading_video_settings:
            self._save_current_video_state()
            self._maybe_offer_static_hdr_estimate_for_current()
        self._rebuild_preview()

    def _on_dovi_p81_clicked(self, checked: bool) -> None:
        self._dovi_profile_choice = NORMALIZE_P81 if checked else "0"
        self._on_dovi_profile_changed()

    def _on_dovi_profile_changed(self) -> None:
        self._sync_hdr_metadata_field_editability(self._codec_combo.currentData() or "copy")
        self._sync_dovi_profile_options()
        if not self._loading_video_settings:
            self._save_current_video_state()
            self._maybe_offer_static_hdr_estimate_for_current()
        self._rebuild_preview()

    def _maybe_offer_static_hdr_estimate_for_current(self) -> None:
        candidate = self._static_hdr_estimate_candidate_current()
        if candidate is None:
            return
        entry_id, _info, _track, state = candidate
        prompt_key = f"{entry_id}:p5_to_p8"
        if prompt_key in self._static_hdr_estimate_prompted:
            return
        if str(state.get("static_hdr_analysis_disabled_by_codec") or "").strip():
            return  # analyse mémorisée (codec sans HDR) : reprise dès que l'état le permet, sans redemander
        self._static_hdr_estimate_prompted.add(prompt_key)
        mode = self._ask_static_hdr_estimate_mode()
        if mode:
            self._schedule_static_hdr_estimate(entry_id, state, mode=mode)

    def _ask_static_hdr_estimate_mode(self) -> str:
        box = QMessageBox(self)
        box.setWindowTitle("Analyse HDR10 estimée")
        box.setText(
            "La conversion P5→P8.1 va réencoder le base layer IPT en HDR10 "
            "BT.2020/PQ avec libplacebo, puis convertir et réinjecter le RPU "
            "Dolby Vision.\n\nChoisissez l'analyse HDR10 statique à appliquer "
            "sur le nouveau base layer."
        )
        precise_btn = box.addButton("Analyse précise", QMessageBox.ButtonRole.AcceptRole)
        fast_btn = box.addButton("Analyse rapide", QMessageBox.ButtonRole.ActionRole)
        ignore_btn = box.addButton("Ignorer", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(precise_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is precise_btn:
            return StaticHdrEstimateService.PRECISE_MODE
        if clicked is fast_btn:
            return StaticHdrEstimateService.FAST_MODE
        if clicked is ignore_btn:
            return ""
        return ""

    @staticmethod
    def _static_hdr_estimate_mode_label(mode: str) -> str:
        value = str(mode or "").strip().lower()
        if value == StaticHdrEstimateService.PRECISE_MODE:
            return "précise"
        if value == StaticHdrEstimateService.FAST_MODE:
            return "rapide"
        return "estimée"

    def _static_hdr_estimate_candidate_current(
        self,
    ) -> tuple[str, FileInfo, TrackEntry, dict[str, object]] | None:
        if self._loading_video_settings or self._current_video_entry_id is None:
            return None
        if len(self._video_tracks) != 1:
            return None
        row = self._video_list.currentRow() if hasattr(self, "_video_list") else -1
        if not (0 <= row < len(self._video_tracks)):
            return None
        info, track, _color = self._video_tracks[row]
        entry_id = self._video_entry_id(track)
        if entry_id != self._current_video_entry_id:
            return None
        state = self._video_settings_by_entry_id.get(entry_id)
        if state is None:
            state = self._current_video_state()
        if not self._state_needs_p5_static_hdr_estimate(info, track, state):
            return None
        return entry_id, info, track, state

    def _state_needs_p5_static_hdr_estimate(
        self,
        info: FileInfo,
        track: TrackEntry,
        state: dict[str, object],
    ) -> bool:
        source_video = self._video_track_for_entry(info, track)
        if source_video is None or int(source_video.dovi_profile or 0) != 5:
            return False
        if not bool(state.get("copy_dv")):
            return False
        if str(state.get("dovi_profile") or "0").strip() != "2":
            return False
        if str(state.get("codec") or "").strip().lower().startswith("nvencc_"):
            return False
        return self._state_allows_static_hdr_estimate(state)

    def _normalize_pending_static_hdr_analysis(
        self,
        entry_id: str,
        state: dict[str, object],
    ) -> tuple[dict[str, object], bool]:
        request_mode = str(state.get("static_hdr_metadata_analysis_request") or "").strip()
        remembered = str(state.get("static_hdr_analysis_disabled_by_codec") or "").strip()
        if not request_mode:
            if remembered and self._static_hdr_request_valid(entry_id, state):
                # Retour sur un codec HDR : l'analyse déprogrammée par le codec sans HDR est reprise.
                restored = self._copy_video_state(state)
                restored.update(static_hdr_metadata_analysis_request=remembered,
                                static_hdr_analysis_disabled_by_codec="")
                self.log_message.emit("INFO", translate_text(
                    "Analyse HDR10 estimée P5→P8.1 {mode} reprogrammée.",
                    mode=self._static_hdr_estimate_mode_label(remembered)))
                return restored, False
            if remembered and not self._static_hdr_request_possible(entry_id, state):
                # Choix de l'utilisateur entre-temps (valeurs saisies, profil, piste) : plus rien à reprendre.
                forgotten = self._copy_video_state(state)
                forgotten["static_hdr_analysis_disabled_by_codec"] = ""
                return forgotten, False
            return state, False
        if self._static_hdr_request_valid(entry_id, state):
            return state, False

        normalized = self._copy_video_state(state)
        normalized.update(
            {
                "static_hdr_metadata_analysis_request": "",
                "static_hdr_metadata_analysis_mode": "",
                "static_hdr_metadata_source": "",
                "static_hdr_metadata_confidence": "",
                # Codec sans HDR : demande mémorisée, reprise au retour sur un codec HDR (comme les cases).
                "static_hdr_analysis_disabled_by_codec": (
                    request_mode if not supports_hdr_output(str(state.get("codec") or "")) else ""),
            }
        )
        self._static_hdr_estimate_prompted.discard(f"{entry_id}:p5_to_p8")
        return normalized, True

    def _static_hdr_request_valid(self, entry_id: str, state: dict[str, object]) -> bool:
        """Analyse HDR10 estimée P5→P8.1 encore applicable à cet état (piste unique P5, DV P8.1, sans saisie)."""
        return (self._static_hdr_request_possible(entry_id, state) and bool(state.get("inject_hdr_meta"))
                and bool(state.get("copy_dv")))

    def _static_hdr_request_possible(self, entry_id: str, state: dict[str, object]) -> bool:
        """Conditions de l'analyse qui ne dépendent pas des cases HDR rétablies au retour sur un codec HDR."""
        matching_track = next(
            (
                (info, track)
                for info, track, _color in self._video_tracks
                if self._video_entry_id(track) == entry_id
            ),
            None,
        )
        source_video = (
            self._video_track_for_entry(*matching_track)
            if matching_track is not None
            else None
        )
        return bool(
            len(self._video_tracks) == 1
            and source_video is not None
            and int(source_video.dovi_profile or 0) == 5
            and str(state.get("dovi_profile") or "0").strip() == "2"
            and not str(state.get("codec") or "").strip().lower().startswith("nvencc_")
            and not str(state.get("master_display") or "").strip()
            and not str(state.get("max_cll") or "").strip()
        )

    @staticmethod
    def _state_allows_static_hdr_estimate(state: dict[str, object]) -> bool:
        if str(state.get("static_hdr_metadata_analysis_request") or "").strip():
            return False
        source = str(state.get("static_hdr_metadata_source") or "")
        if source == StaticHdrEstimateService.SOURCE_LABEL:
            return True
        fields = (
            "master_display",
            "max_cll",
            "default_master_display",
            "default_max_cll",
        )
        return not any(str(state.get(key) or "").strip() for key in fields)

    def _schedule_static_hdr_estimate(
        self,
        entry_id: str,
        state: dict[str, object],
        *,
        mode: str = StaticHdrEstimateService.PRECISE_MODE,
    ) -> None:
        mode = (
            StaticHdrEstimateService.FAST_MODE
            if str(mode).strip().lower() == StaticHdrEstimateService.FAST_MODE
            else StaticHdrEstimateService.PRECISE_MODE
        )
        scheduled = self._copy_video_state(state)
        scheduled.update(
            {
                "inject_hdr_meta": True,
                "static_hdr_metadata_analysis_request": mode,
                "static_hdr_metadata_analysis_mode": "",
                "static_hdr_metadata_source": "",
                "static_hdr_metadata_confidence": "",
            }
        )
        self._video_settings_by_entry_id[entry_id] = scheduled
        if entry_id == self._current_video_entry_id:
            self._apply_video_state(scheduled)
        self._emit_video_encoding_plans()
        mode_label = self._static_hdr_estimate_mode_label(mode)
        self.log_message.emit(
            "INFO",
            translate_text(
                "Analyse HDR10 estimée P5→P8.1 {mode} programmée. "
                "Elle sera exécutée et suivie dans le workflow d’encodage.",
                mode=mode_label,
            ),
        )

    def _on_static_hdr_estimate_ready(
        self,
        entry_id: str,
        estimate_obj: object,
    ) -> None:
        if not isinstance(estimate_obj, StaticHdrEstimate):
            return
        state = self._video_settings_by_entry_id.get(entry_id)
        if state is None:
            return
        if not str(state.get("static_hdr_metadata_analysis_request") or "").strip():
            return
        source = str(state.get("static_hdr_metadata_source") or "")
        if any(static_hdr_field_manual(state, name) for name in ("master_display", "max_cll")) or (
            source != StaticHdrEstimateService.SOURCE_LABEL and any(
                str(state.get(key) or "").strip()
                for key in ("master_display", "max_cll")
            )):
            self.log_message.emit(
                "WARN",
                "Résultat de l’analyse HDR10 ignoré : des valeurs manuelles sont désormais présentes.",
            )
            return
        state = self._copy_video_state(state)
        state.update(
            {
                "inject_hdr_meta": True,
                "master_display": estimate_obj.master_display,
                "max_cll": estimate_obj.max_cll,
                "default_master_display": estimate_obj.master_display,
                "default_max_cll": estimate_obj.max_cll,
                "static_hdr_metadata_source": estimate_obj.source,
                "static_hdr_metadata_confidence": estimate_obj.confidence,
                "static_hdr_metadata_analysis_mode": estimate_obj.mode,
                "static_hdr_metadata_analysis_request": "",
                "static_hdr_master_display_manual": False,
                "static_hdr_max_cll_manual": False,
            }
        )
        self._video_settings_by_entry_id[entry_id] = state
        if entry_id == self._current_video_entry_id:
            self._apply_video_state(state)
        self._emit_video_encoding_plans()
        warning_suffix = f" ({'; '.join(estimate_obj.warnings)})" if estimate_obj.warnings else ""
        mode_label = self._static_hdr_estimate_mode_label(estimate_obj.mode)
        detail_parts = [
            f"confiance {estimate_obj.confidence}",
            f"{estimate_obj.active_sample_count or estimate_obj.sample_count} actifs",
        ]
        if estimate_obj.ignored_sample_count:
            detail_parts.append(f"{estimate_obj.ignored_sample_count} ignorés")
        if estimate_obj.active_crop:
            detail_parts.append(f"crop {estimate_obj.active_crop}")
        self.log_message.emit(
            "WARN",
            translate_text(
                "HDR10 statique estimé depuis analyse P5→P8.1 {mode} ({details}): {max_cll}.{suffix}",
                mode=mode_label, details=", ".join(detail_parts),
                max_cll=estimate_obj.max_cll, suffix=warning_suffix,
            ),
        )
        self._rebuild_preview()

    def _on_static_hdr_estimate_failed(self, entry_id: str, message: str) -> None:
        if entry_id and entry_id not in self._video_settings_by_entry_id:
            return
        self.log_message.emit("ERROR", message)
        QMessageBox.critical(
            self,
            "Analyse HDR10 impossible",
            message,
        )

    def _update_passthrough_controls(self, *, auto_check: bool = False) -> None:
        """Active/désactive les contrôles DV/HDR10+ selon la source et le codec."""
        if not hasattr(self, "_copy_dv_cb"):
            return   # appelé pendant l'init avant que le card HDR soit construit
        if self._file_info is None:
            self._copy_dv_cb.setEnabled(False)
            self._copy_hdr10plus_cb.setEnabled(False)
            if hasattr(self, "_dovi_warning_widget"):
                self._dovi_warning_widget.setVisible(False)
            self._sync_hdr_controls_for_codec()
            self._sync_fel_hdr10plus_option()
            return

        codec = self._codec_combo.currentData() or "libx265"
        hdr = self._selected_video_hdr_type()

        has_dv       = hdr in (HDRType.DOLBY_VISION, HDRType.DOLBY_VISION_HDR10PLUS)
        has_hdr10plus = hdr in (HDRType.HDR10PLUS, HDRType.DOLBY_VISION_HDR10PLUS)

        dv_ok       = has_dv and self._is_dovi_codec(codec)
        hdr10plus_ok = has_hdr10plus and self._is_hdr10plus_codec(codec)
        # Tone-mapping : sortie SDR, DV / HDR10+ grisés mais conservés dans l'état.
        tonemap = self._tonemap_cb.isChecked()

        self._copy_dv_cb.setEnabled(dv_ok and not tonemap)
        self._copy_hdr10plus_cb.setEnabled(hdr10plus_ok and not tonemap)

        if not dv_ok and has_dv:
            if codec == "nvencc_av1":
                msg = (
                    "Dolby Vision non supporté sur le codec AV1 (Profile 10 incompatible décodeurs TV).\n"
                    "Sélectionnez 'NVEncC — HEVC' pour conserver le Dolby Vision Profile 8.1."
                )
            elif codec != "copy":
                msg = (
                    f"Le codec '{codec}' ne supporte pas le passthrough Dolby Vision.\n"
                    "Utilisez un encodeur HEVC (x265, NVEncC, NVENC, QSV, VAAPI, AMF) ou 'Copie (sans réencodage)'."
                )
            else:
                msg = ""
            self._copy_dv_cb.setToolTip(msg)
            if hasattr(self, "_dovi_warning_widget"):
                if msg:
                    self._dovi_warning_text.setText(msg)
                    self._dovi_warning_widget.setVisible(True)
                else:
                    self._dovi_warning_widget.setVisible(False)
        else:
            self._copy_dv_cb.setToolTip(
                "Conserve et synchronise les métadonnées dynamiques Dolby Vision (Profile 8.1)."
            )
            if hasattr(self, "_dovi_warning_widget"):
                self._dovi_warning_widget.setVisible(False)

        if auto_check:
            self._copy_dv_cb.setChecked(dv_ok)
            self._copy_hdr10plus_cb.setChecked(hdr10plus_ok)
            # Cocher la case HDR statique dès qu'on a du HDR sous n'importe
            # quelle forme (HDR10/HDR10+/DV) — pas seulement si master_display
            # est rempli. Sans MDCV/CLL dans le BL encodé, un fichier DoVi
            # P8.1 affiche fade et désynchronise le décodeur côté TV.
            self._inject_hdr_cb.setChecked(
                self._source_has_static_hdr10(hdr, self._selected_video_transfer())
                and supports_hdr_output(str(codec))
            )

        # DV / HDR10+ décochés parce que le codec ne les porte pas : rétablis au
        # retour sur un codec compatible, indépendamment de la case HDR10.
        restore_dv, restore_hdr10plus = self._dynamic_hdr_disabled_by_codec
        # « Appliquer à toutes » : les cases portent le choix commun à toutes les pistes ; seul le codec
        # (pas la source de la piste affichée) les retire, et elles reviennent avec un codec qui les porte.
        codec_dv_ok = self._is_dovi_codec(codec) if self._video_apply_all else dv_ok
        codec_hdr10plus_ok = self._is_hdr10plus_codec(codec) if self._video_apply_all else hdr10plus_ok
        if not self._loading_video_settings:
            # Copie HDR10+ masquée par la génération qui la remplace : toujours l'intention de la piste.
            copy_hdr10plus = self._copy_hdr10plus_cb.isChecked() or self._hdr10plus_copy_replaced
            if self._video_apply_all:
                restore_dv = restore_dv or (not codec_dv_ok and self._copy_dv_cb.isChecked())
                restore_hdr10plus = restore_hdr10plus or (not codec_hdr10plus_ok and copy_hdr10plus)
            else:
                restore_dv = restore_dv or (has_dv and not dv_ok and self._copy_dv_cb.isChecked())
                restore_hdr10plus = restore_hdr10plus or (has_hdr10plus and not hdr10plus_ok and copy_hdr10plus)
            if restore_hdr10plus:
                # Intention reprise par la mémoire du codec (rétablie avec un codec qui porte le HDR10+).
                self._hdr10plus_copy_replaced = False
        if codec_dv_ok and restore_dv and not auto_check:
            self._copy_dv_cb.setChecked(True)
            restore_dv = False
        if codec_hdr10plus_ok and restore_hdr10plus and not auto_check:
            self._copy_hdr10plus_cb.setChecked(True)
            restore_hdr10plus = False
        self._dynamic_hdr_disabled_by_codec = (restore_dv, restore_hdr10plus)
        if not dv_ok and not self._video_apply_all:
            self._copy_dv_cb.setChecked(False)
        if not hdr10plus_ok and not self._video_apply_all:
            self._copy_hdr10plus_cb.setChecked(False)
        self._sync_hdr_controls_for_codec()
        self._sync_dovi_profile_options()

    def _sync_hdr_controls_for_codec(self) -> None:
        """Grise les options HDR quand le codec cible ne peut pas porter de HDR (H.264…).

        Le tone-mapping HDR → SDR reste disponible : c'est la seule sortie
        cohérente d'une source HDR vers un codec SDR.
        """
        if not hasattr(self, "_inject_hdr_cb") or not hasattr(self, "_codec_combo"):
            return
        if self._syncing_hdr_controls:
            return
        self._syncing_hdr_controls = True
        try:
            self._apply_codec_hdr_policy_to_widgets(str(self._codec_combo.currentData() or "libx265"))
            self._sync_generate_hdr10plus()
        finally:
            self._syncing_hdr_controls = False

    def _apply_codec_hdr_policy_to_widgets(self, codec: str) -> None:
        if codec == "copy":
            # Copie : le HDR source est recopié tel quel (in-band) ; seules
            # les options de normalisation DoVi restent modifiables.
            self._hdr_disabled_by_codec = False
            self._dynamic_hdr_disabled_by_codec = (False, False)
            hdr = self._selected_video_hdr_type()
            locked_tip = translate_text(
                "En copie, le HDR de la source est recopié tel quel."
            )
            self._tonemap_cb.setChecked(False)
            self._tonemap_cb.setEnabled(False)
            self._tonemap_cb.setToolTip(locked_tip)
            self._tonemap_policy_key = (codec, self._current_video_entry_id)  # sortie de Copy : choix ou défaut
            for checkbox, checked in (
                (self._inject_hdr_cb, self._source_has_static_hdr10(hdr, self._selected_video_transfer())),
                (self._copy_dv_cb, self._source_has_dv(hdr)),
                (self._copy_hdr10plus_cb, self._source_has_hdr10plus(hdr)),
            ):
                checkbox.setChecked(checked)
                checkbox.setEnabled(False)
                checkbox.setToolTip(locked_tip)
            self._hdr_meta_widget.setVisible(self._inject_hdr_cb.isChecked())
            self._dovi_profile_widget.setVisible(self._copy_dv_cb.isChecked())
            return
        self._tonemap_cb.setEnabled(True)
        self._tonemap_cb.setToolTip(self._tonemap_tooltip())
        self._copy_hdr10plus_cb.setToolTip("")
        hdr_ok = self._backend_capabilities(codec).supports_hdr
        policy_key = (str(codec), self._current_video_entry_id)
        if not self._loading_video_settings and policy_key != self._tonemap_policy_key:
            # Au changement de codec ou de piste : choix explicite, sinon défaut du codec (source HDR vers un
            # codec sans HDR : coché d'office, retiré au retour sur un codec HDR) — règle du cœur.
            self._tonemap_policy_key = policy_key
            tonemap, self._tonemap_enabled_by_codec = resolved_tonemap(
                codec, source_hdr=self._selected_source_is_hdr(), choice=self._tonemap_choice)
            if self._tonemap_cb.isChecked() != tonemap:
                self._tonemap_cb.setChecked(tonemap)
        tonemap = self._tonemap_cb.isChecked()
        self._inject_hdr_cb.setEnabled(hdr_ok and not tonemap)
        if hdr_ok:
            self._inject_hdr_cb.setToolTip(
                translate_text("Indisponible avec le tone-mapping HDR → SDR (sortie SDR).") if tonemap else ""
            )
            if self._hdr_disabled_by_codec:
                self._hdr_disabled_by_codec = False
                self._inject_hdr_cb.setChecked(True)
            return
        if self._inject_hdr_cb.isChecked() and not self._loading_video_settings:
            self._hdr_disabled_by_codec = True
        self._inject_hdr_cb.setToolTip(
            translate_text(
                "Le codec sélectionné ne peut pas porter de métadonnées HDR. "
                "Choisissez un codec HEVC/AV1 ou activez le tone-mapping HDR → SDR."
            )
        )
        self._inject_hdr_cb.setChecked(False)
        for checkbox in (self._copy_dv_cb, self._copy_hdr10plus_cb):
            checkbox.setChecked(False)
            checkbox.setEnabled(False)
        self._hdr_meta_widget.setVisible(False)
        self._dovi_profile_widget.setVisible(False)

    def _on_mode_changed(self, _idx: int = 0) -> None:
        """Affiche la valeur de qualité et / ou le débit du mode, avec sa plage."""
        spec = self._current_rate_control()
        self._current_rc_spec = spec
        validator = self._bitrate_edit.validator()
        minimum = spec.bitrate_minimum if spec is not None else 1
        if isinstance(validator, QIntValidator):
            validator.setBottom(minimum)
        self._bitrate_edit.setToolTip(translate_text("0 = illimité (débit choisi par l'encodeur).") if minimum == 0 else "")
        uses_quality = spec is not None and spec.uses_quality
        self._quality_value_label.setVisible(uses_quality)
        self._bitrate_widget.setVisible(spec is not None and spec.bitrate)
        self._size_widget.setVisible(spec is not None and spec.family == QualityMode.SIZE.value)
        if spec is None or not uses_quality:
            self._quality_stack.setCurrentIndex(2)
            self._rebuild_preview()
            return
        software = spec.family == QualityMode.CRF.value
        slider, spin = (self._crf_slider, self._crf_spin) if software else (self._cq_slider, self._cq_spin)
        self._quality_stack.setCurrentIndex(0 if software else 1)
        self._quality_value_label.setText(translate_text(spec.quality_label))
        low, high = spec.quality_range
        slider.setRange(low, high)
        spin.setRange(low, high)
        # Autre échelle que la dernière affichée dans ce champ (QP AV1 0–255,
        # CQ 1–63…) : valeur par défaut du mode ; même échelle : valeur gardée.
        scale = (spec.quality_range, spec.quality_label)
        previous_scale = self._quality_scale_by_family.get(spec.family)
        self._quality_scale_by_family[spec.family] = scale
        if previous_scale != scale and not self._loading_video_settings:
            spin.setValue(spec.quality_default)
        self._rebuild_preview()

    def _on_hdr_toggle(self, _state: int) -> None:
        """Case HDR10 statique : n'agit que sur les métadonnées statiques.

        Ni tone-mapping automatique, ni écrasement des valeurs saisies, ni effet
        sur DV / HDR10+ (« Valeurs source » restaure les valeurs de la source).
        """
        self._hdr_meta_widget.setVisible(self._inject_hdr_cb.isChecked())
        self._sync_hdr_metadata_provenance()
        if self._loading_video_settings:
            return
        self._rebuild_preview()

    def _on_tonemap_toggle(self, _state: int) -> None:
        self._tonemap_algo_widget.setVisible(self._tonemap_cb.isChecked())
        if self._loading_video_settings:
            return
        # Sortie SDR : HDR10 / DV / HDR10+ grisés, leur état est conservé.
        self._update_passthrough_controls()
        self._rebuild_preview()

    def _on_tonemap_clicked(self, checked: bool) -> None:
        """Case cochée ou décochée par l'utilisateur : choix explicite, gardé aux changements de codec (Copy
        compris) ; en mode global, choix commun de toutes les pistes."""
        if self._loading_video_settings:
            return
        self._tonemap_choice = bool(checked)
        self._tonemap_enabled_by_codec = False
        if self._video_apply_all:
            self._tonemap_common_choice = bool(checked)
        self._save_current_video_state()

    def _apply_common_tonemap_choice(self) -> None:
        """Mode global : la piste affichée suit le choix commun du tone mapping (les autres le reçoivent par
        ``propagate_state``) ; case recalculée pour son codec (hors Copy, qui l'impose)."""
        common = self._tonemap_common_choice
        if not self._video_apply_all or common is None or self._loading_video_settings:
            return
        changed = self._tonemap_choice != common
        self._tonemap_choice = common
        codec = str(self._codec_combo.currentData() or "libx265")
        if codec != "copy":
            tonemap, self._tonemap_enabled_by_codec = resolved_tonemap(
                codec, source_hdr=self._selected_source_is_hdr(), choice=common)
            if self._tonemap_cb.isChecked() != tonemap:
                self._tonemap_cb.setChecked(tonemap)  # contrôles HDR grisés / rétablis par _on_tonemap_toggle
                changed = True
        if changed:
            self._save_current_video_state()

    def _tonemap_tooltip(self) -> str:
        source_hdr = self._selected_video_hdr_type()
        if self._file_info is not None and (
            transfer_kind(self._selected_video_transfer()) == "sdr" or source_hdr == HDRType.NONE
        ):
            return translate_text(
                "La source n'est pas détectée HDR : un tone-mapping HDR → SDR l'assombrirait probablement."
            )
        return ""

    def _restore_source_hdr_metadata(self) -> None:
        state = (
            self._video_settings_by_entry_id.get(self._current_video_entry_id)
            if self._current_video_entry_id is not None
            else None
        ) or {}
        self._static_hdr_field_manual = {"master_display": False, "max_cll": False}  # valeurs de la source
        self._master_display.setText(str(state.get("default_master_display") or ""))
        self._max_cll.setText(str(state.get("default_max_cll") or ""))
        self._save_current_video_state()

    def _on_hdr_clicked(self, checked: bool) -> None:
        """Case HDR10 cochée ou décochée par l'utilisateur : injection explicite (``static_hdr_manual``)."""
        self._static_hdr_manual = bool(checked)
        self._save_current_video_state()
        self._on_hdr_option_clicked("inject_hdr_meta", checked)

    def _mark_static_hdr_field(self, name: str) -> None:
        self._static_hdr_field_manual[name] = True
        self._sync_hdr_metadata_provenance()

    def _sync_hdr_metadata_provenance(self) -> None:
        """Libellé de provenance des valeurs HDR10 statiques affichées (V25)."""
        if not hasattr(self, "_hdr_meta_provenance"):
            return
        state = (
            self._video_settings_by_entry_id.get(self._current_video_entry_id)
            if self._current_video_entry_id is not None
            else None
        ) or {}
        md = self._master_display.text().strip()
        cll = self._max_cll.text().strip()
        default_md = str(state.get("default_master_display") or "").strip()
        default_cll = str(state.get("default_max_cll") or "").strip()
        editable = not self._master_display.isReadOnly()
        shown = {"master_display": md, "max_cll": cll, "default_master_display": default_md,
                 "default_max_cll": default_cll,
                 **{f"static_hdr_{name}_manual": flag for name, flag in self._static_hdr_field_manual.items()}}
        manual = editable and any(static_hdr_field_manual(shown, name) for name in ("master_display", "max_cll"))
        if str(state.get("static_hdr_metadata_analysis_request") or ""):
            text = translate_text("Analyse HDR10 P5→P8.1 programmée : valeurs calculées au lancement.")
        elif manual:
            text = (
                translate_text(
                    "Saisie manuelle ; {field} estimé au lancement depuis le RPU Dolby Vision (P5).",
                    field="MaxCLL/MaxFALL" if md else "Master Display",
                )
                if self._selected_source_is_p5() and not (md and cll)
                else translate_text("Saisie manuelle.")
            )
        elif str(state.get("static_hdr_metadata_source") or "") == StaticHdrEstimateService.SOURCE_LABEL:
            text = translate_text(
                "Valeurs estimées (analyse P5→P8.1, confiance {confidence}).",
                confidence=str(state.get("static_hdr_metadata_confidence") or "?"),
            )
        elif not editable:
            text = (
                translate_text("Valeurs de la source, non modifiables avec ce codec.")
                if md or cll
                else translate_text("Aucune valeur connue : métadonnées de la source conservées si présentes.")
            )
        elif not md and not cll:
            text = (
                translate_text("Vide : Master Display et MaxCLL estimés au lancement depuis le RPU Dolby Vision (P5).")
                if self._selected_source_is_p5()
                else translate_text(
                    "Vide : métadonnées de la source conservées au lancement "
                    "(reconstruites si absentes et HDR dynamique copié)."
                )
            )
        else:
            text = translate_text("Valeurs de la source.")
        self._hdr_meta_provenance.setText(text)
        if hasattr(self, "_hdr_meta_source_btn"):
            self._hdr_meta_source_btn.setEnabled(editable and bool(default_md or default_cll))

    # ------------------------------------------------------------------
    # Éditeur visuel des params avancés
    # ------------------------------------------------------------------

    def _open_extra_params_dialog(self) -> None:
        codec = self._codec_combo.currentData() or "libx265"
        workflow_values: dict[str, str] = {}
        if codec not in ("copy", "libx265", "libsvtav1"):
            # Valeurs posées par l'onglet Video, affichées dans les lignes non cochées.
            try:
                video = dataclasses.replace(self._current_video_settings(), extra_params="")
                workflow_values = backend_for_codec(codec).workflow_option_values(video)
            except Exception:
                workflow_values = {}
        new_value = edit_extra_params(
            codec, self._extra_params.text(), self, workflow_values=workflow_values,
        )
        if new_value is not None:
            self._extra_params.setText(new_value)

    # ------------------------------------------------------------------
    # Aperçu commande
    # ------------------------------------------------------------------

    def _rebuild_preview(self) -> None:
        if self._closing or not hasattr(self, "_cmd_preview"):
            return   # appelé pendant l'init avant que le widget existe
        if (not self._loading_video_settings
                and is_nvenc_hevc(self._codec_combo.currentData()) and self._copy_dv_cb.isChecked()):
            from core.workflows.encode.runtime.dovi_geometry import nvencc_dovi_resize_changes_scale

            _, dimensions = self._geometry_source()
            if nvencc_dovi_resize_changes_scale(self._current_video_settings(), dimensions):
                self._copy_dv_cb.setChecked(False)
                if not self._tonemap_cb.isChecked():
                    self._inject_hdr_cb.setChecked(True)
                self.log_message.emit(
                    "INFO", "Redimensionnement NVENC : copie Dolby Vision désactivée. "
                    "La conservation Dolby Vision requiert une image à l'échelle 1:1.",
                )
        self.operation_changed.emit()
        self._save_current_video_state()
        self._command_generation += 1
        self._command_dirty = True
        if self._command_future is not None:
            self._command_future.cancel()
        self._command_timer.start()

    def _start_command_preview(self) -> None:
        if self._closing:
            return
        config = self._current_config()
        if config is None:
            self._apply_command_preview(self._command_generation, "")
            return
        if self._command_future is not None:
            self._command_future.cancel()
        self._command_future = self._command_executor.submit(
            self._compile_command_preview, self._command_generation, copy.deepcopy(config),
        )

    def _compile_command_preview(self, generation: int, config: EncodeConfig) -> None:
        try:
            text = self._workflow.preview_command(config)
        except Exception:
            text = translate_text("(erreur de construction de la commande)")
        if not self._closing:
            self._command_preview_ready.emit(generation, text, self._trt_shortage_text(config))

    def _trt_shortage_text(self, config: EncodeConfig) -> str:
        """Accélération TensorRT écartée pour une piste au moins, faute de mémoire (« » : aucune)."""
        try:
            found = self._workflow.trt_shortages(config)
        except Exception:
            return ""      # source illisible : la commande affichée le dit déjà
        if not found:
            return ""
        rank, shortage = found[0]
        text = translate_text(TRT_SHORTAGE_TEXT, **shortage.fields())
        several = len(config.video_tracks or []) > 1
        return translate_text("Piste vidéo #{index}", index=rank) + " — " + text if several else text

    def _apply_command_preview(self, generation: int, text: str, trt_shortage: str = "") -> None:
        if self._closing or generation != self._command_generation:
            return
        self._show_trt_shortage(trt_shortage)
        self._command_dirty = False
        self._cmd_preview.setPlainText(text)
        if self._command_copy_pending:
            self._command_copy_pending = False
            self._copy_command()

    def _on_preview_mode_changed(self) -> None:
        if not hasattr(self, "_preview_mode_combo"):
            return
        is_video = self._preview_mode_combo.currentData() == "video"
        self._preview_duration_spin.setEnabled(is_video)
        # Image comme vidéo : instant choisi ou tiré au hasard (image de la sortie encodée à cet instant).
        self._preview_time_edit.setEnabled(True)
        self._preview_random_btn.setEnabled(True)
        self._preview_video_result_row.setVisible(is_video)

    def _on_preview_time_edited(self, _text: str) -> None:
        self._preview_random_scene = False

    def _on_random_preview_scene(self) -> None:
        duration = max(0.0, float(self._duration_s or 0.0))
        preview_duration = (
            float(self._preview_duration_spin.value())
            if self._preview_mode_combo.currentData() == "video"
            else 2.0
        )
        max_start = max(0.0, duration - preview_duration) if duration > 0 else 0.0
        import random
        seconds = random.uniform(0.0, max_start) if max_start > 0 else 0.0
        self._preview_random_scene = True
        self._preview_time_edit.blockSignals(True)
        self._preview_time_edit.setText(self._format_preview_timecode(seconds))
        self._preview_time_edit.blockSignals(False)
        if self._preview_mode_combo.currentData() == "video":
            self._preview_scene_status.setText("Scène aléatoire prête. Le recalage HDR sera appliqué à la génération.")
        else:  # image : l'instant affiché est exactement celui de l'image livrée (ou la suivante)
            self._preview_scene_status.setText(translate_text("Instant aléatoire prêt."))

    def _on_generate_preview(self) -> None:
        if getattr(self, "_operation_running", False):
            self._preview_status.setText(
                translate_text("Preview indisponible pendant une opération en cours.")
            )
            return
        guard = getattr(self, "_preview_guard", None)
        if guard is not None and not guard():
            self._preview_status.setText(
                translate_text("Preview indisponible : une extension est en cours d'installation, de mise à jour "
                               "ou de suppression.")
            )
            return
        config = self._current_preview_config()
        if config is None:
            self._preview_status.setText("Sélectionnez une piste vidéo source pour générer une preview.")
            return
        try:
            timecode_s = self._parse_preview_timecode(self._preview_time_edit.text())
        except ValueError as exc:
            self._preview_status.setText(str(exc))
            return
        mode = str(self._preview_mode_combo.currentData() or "image")
        duration_s = float(self._preview_duration_spin.value()) if mode == "video" else 2.0
        request = EncodePreviewRequest(
            mode=mode,
            timecode_s=timecode_s,
            duration_s=duration_s,
            # Image : l'instant tiré est déjà affiché et utilisé tel quel ; vidéo : recalage HDR du workflow.
            random_scene=self._preview_random_scene and mode == "video",
        )
        self._preview_random_scene = False
        self._set_preview_running(True)
        self._preview_status.setText("Génération de la preview…")
        self._preview_scene_status.setText("")
        self._preview_captures = []
        self._preview_current_index = 0
        self._preview_current_pixmap = None
        self._preview_image.setText("Génération…")
        self._preview_image.setPixmap(QPixmap())
        self._update_preview_nav_state()
        self._preview_video_path = None
        self._preview_video_path_label.setText("")
        self._preview_open_video_btn.setEnabled(False)
        self._preview_progress.setValue(0)
        self._preview_progress.setVisible(True)
        signals = self._workflow.run_preview(config, request)
        self._preview_signals = signals
        signals.progress.connect(self._on_preview_progress, Qt.ConnectionType.QueuedConnection)
        signals.progress_pct.connect(self._on_preview_progress_pct, Qt.ConnectionType.QueuedConnection)

        def if_current(callback: Callable[..., None]) -> Callable[..., None]:
            # Une fin déjà en file Qt peut arriver après la remise à zéro.
            def deliver(*args) -> None:
                if self._preview_signals is signals:
                    callback(*args)
            return deliver

        signals.connect_terminal(
            finished=if_current(self._on_preview_finished),
            failed=if_current(self._on_preview_failed),
            cancelled=if_current(self._on_preview_cancelled),
        )

    def _on_cancel_preview(self) -> None:
        if self._preview_signals is not None:
            self._preview_status.setText("Annulation de la preview…")
            self._preview_signals.cancel()

    _PREVIEW_SCAFFOLD_PREFIXES = (
        "Analyse des keyframes",
        "Probe HDR",
        "Scène preview",
        "Capture ",
        "Vignette ",
        "Préparation du segment",
        "Encodage du segment",
        "Extraction de l'image",
    )

    def _on_preview_progress(self, line: str) -> None:
        if self.sender() is not None and self.sender() is not self._preview_signals:
            return
        text = str(line or "").strip()
        if not text:
            return
        if text.startswith("$ "):
            return
        if text.startswith("Scène preview :"):
            self._preview_scene_status.setText(text.removeprefix("Scène preview :").strip())
            self.log_message.emit("INFO", text)
            return
        self._preview_status.setText(text[:300])
        if any(text.startswith(p) for p in self._PREVIEW_SCAFFOLD_PREFIXES):
            self.log_message.emit("INFO", text)

    def _on_preview_progress_pct(self, pct: int) -> None:
        if self.sender() is not None and self.sender() is not self._preview_signals:
            return
        value = max(0, min(100, int(pct)))
        if not self._preview_progress.isVisible():
            self._preview_progress.setVisible(True)
        self._preview_progress.setValue(value)

    def _on_preview_finished(self, result_text: str) -> None:
        try:
            payload = json.loads(result_text or "{}")
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict) or "mode" not in payload:
            return

        mode = str(payload.get("mode") or "")
        warning = str(payload.get("warning") or "").strip()
        raw_captures = payload.get("captures") or []
        captures: list[dict] = []
        for entry in raw_captures:
            if not isinstance(entry, dict):
                continue
            path_str = str(entry.get("image_path") or "")
            if not path_str:
                continue
            captures.append({
                "image_path": path_str,
                "scene_time_s": float(entry.get("scene_time_s") or 0.0),
                "label": str(entry.get("label") or ""),
            })
        self._preview_captures = captures
        self._preview_current_index = 0
        self._preview_current_pixmap = None

        if mode == "video":
            video_path = Path(str(payload.get("video_path") or ""))
            self._preview_video_path = video_path
            self._preview_video_path_label.setText(str(video_path))
            self._preview_open_video_btn.setEnabled(video_path.exists())
        else:
            self._preview_video_path = None
            self._preview_video_path_label.setText("")
            self._preview_open_video_btn.setEnabled(False)

        if captures:
            self._show_preview_capture(0)
            count = len(captures)
            if mode == "image":
                scene_text = translate_text("{count} image(s) disponible(s)", count=count)
                ready_text = translate_text("Preview image prête : {count} image(s).", count=count)
            else:
                scene_text = translate_text("{count} vignette(s) disponible(s)", count=count)
                ready_text = translate_text("Preview vidéo prête : {count} vignette(s).", count=count)
            if warning:
                scene_text += f" · {warning}"
            self._preview_scene_status.setText(scene_text)
            self._preview_status.setText(ready_text)
        else:
            self._preview_image.setText("Aucune image générée")
            self._preview_image.setPixmap(QPixmap())
            self._preview_current_pixmap = None
            self._preview_scene_status.setText(warning or "")
            self._preview_status.setText("Preview terminée sans image exploitable.")

        self._set_preview_running(False)
        self._update_preview_nav_state()

    def _show_preview_capture(self, index: int) -> None:
        if not self._preview_captures:
            self._preview_current_pixmap = None
            self._preview_image.setPixmap(QPixmap())
            self._preview_image.setText("Aucune image générée")
            self._update_preview_nav_state()
            return
        index = max(0, min(len(self._preview_captures) - 1, int(index)))
        self._preview_current_index = index
        capture = self._preview_captures[index]
        path = capture["image_path"]
        pix = QPixmap(path)
        if pix.isNull():
            self._preview_current_pixmap = None
            self._preview_image.setText(f"Image illisible : {path}")
        else:
            self._preview_current_pixmap = pix
            self._apply_preview_zoom()
        self._update_preview_nav_state()

    def _update_preview_nav_state(self) -> None:
        total = len(self._preview_captures)
        if total <= 0:
            self._preview_index_label.setText("— / —")
            self._preview_prev_btn.setEnabled(False)
            self._preview_next_btn.setEnabled(False)
            return
        idx = self._preview_current_index
        capture = self._preview_captures[idx]
        label_suffix = capture.get("label") or ""
        text = f"{idx + 1} / {total}"
        if label_suffix:
            text += f"  {label_suffix}"
        self._preview_index_label.setText(text)
        self._preview_prev_btn.setEnabled(total > 1)
        self._preview_next_btn.setEnabled(total > 1)

    def _on_preview_prev(self) -> None:
        if not self._preview_captures:
            return
        total = len(self._preview_captures)
        self._show_preview_capture((self._preview_current_index - 1) % total)

    def _on_preview_next(self) -> None:
        if not self._preview_captures:
            return
        total = len(self._preview_captures)
        self._show_preview_capture((self._preview_current_index + 1) % total)

    def _on_preview_zoom_changed(self, value: int) -> None:
        self._preview_zoom_percent = max(10, min(400, int(value)))
        self._preview_zoom_value_lbl.setText(f"{self._preview_zoom_percent} %")
        self._apply_preview_zoom()

    def _on_preview_zoom_fit(self) -> None:
        if self._preview_current_pixmap is None or self._preview_current_pixmap.isNull():
            return
        viewport = self._preview_scroll.viewport().size()
        pix = self._preview_current_pixmap
        if pix.width() <= 0 or pix.height() <= 0:
            return
        ratio_w = (viewport.width() - 8) / pix.width()
        ratio_h = (viewport.height() - 8) / pix.height()
        ratio = max(0.01, min(ratio_w, ratio_h))
        pct = max(10, min(400, int(round(ratio * 100))))
        if pct != self._preview_zoom_slider.value():
            self._preview_zoom_slider.blockSignals(True)
            self._preview_zoom_slider.setValue(pct)
            self._preview_zoom_slider.blockSignals(False)
        self._preview_zoom_percent = pct
        self._preview_zoom_value_lbl.setText(f"{pct} %")
        self._apply_preview_zoom()

    def _apply_preview_zoom(self) -> None:
        if self._preview_current_pixmap is None or self._preview_current_pixmap.isNull():
            return
        pix = self._preview_current_pixmap
        target_w = max(1, int(pix.width() * self._preview_zoom_percent / 100))
        target_h = max(1, int(pix.height() * self._preview_zoom_percent / 100))
        scaled = pix.scaled(
            target_w,
            target_h,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self._preview_image.setPixmap(scaled)
        self._preview_image.resize(scaled.size())

    def _on_preview_failed(self, message: str, _exc: object) -> None:
        self._preview_status.setText(translate_text("Preview échouée : {message}", message=message))
        self._set_preview_running(False)

    def _on_preview_cancelled(self) -> None:
        self._preview_status.setText("Preview annulée.")
        self._set_preview_running(False)

    def set_preview_guard(self, guard) -> None:
        """Garde de lancement d'un aperçu (fenêtre principale : aucune extension en cours de modification)."""
        self._preview_guard = guard

    def _set_preview_running(self, running: bool) -> None:
        if bool(running) != bool(getattr(self, "_preview_running_flag", False)):
            self._preview_running_flag = bool(running)
            QTimer.singleShot(0, self, lambda: self.preview_running_changed.emit(self.is_preview_running()))
        self._preview_generate_btn.setEnabled(not running and not getattr(self, "_operation_running", False))
        self._preview_cancel_btn.setEnabled(running)
        self._preview_mode_combo.setEnabled(not running)
        is_video = self._preview_mode_combo.currentData() == "video"
        self._preview_time_edit.setEnabled(not running)
        self._preview_random_btn.setEnabled(not running)
        self._preview_duration_spin.setEnabled((not running) and is_video)
        if not running:
            self._preview_signals = None
            self._preview_progress.setVisible(False)
            self._preview_progress.setValue(0)
            QTimer.singleShot(0, self, self._apply_deferred_runtime_settings)

    def _open_preview_video(self) -> None:
        if self._preview_video_path is None:
            return
        open_external(QUrl.fromLocalFile(str(self._preview_video_path)))

    def _current_preview_config(self) -> EncodeConfig | None:
        if self._file_info is None:
            return None
        self._save_current_video_state()
        video = self._current_video_settings()
        source = Path(video.source_path or self._file_info.path)
        output = self._output_provider()
        if output is None:
            output = source.with_name(f"{source.stem}.preview.mkv")
        return EncodeConfig(
            source=source,
            output=output,
            video=video,
            video_tracks=[video],
            audio_tracks=[],
            copy_subtitles=False,
            duration_s=self._duration_s,
            copy_dv=video.copy_dv,
            copy_hdr10plus=video.copy_hdr10plus,
            dovi_profile=video.dovi_profile,
            work_dir=self._config.work_dir,
            file_title="",
            extra_attachments=[],
            tmdb_cover=None,
            # genre de la sortie : il décide des réglages « animation » du moteur, comme au lancement
            tag_overrides={"GENRE": genre} if (genre := self._output_genre()) else {},
            chapter_overrides=[],
        )

    def _output_genre(self) -> str:
        """Balise GENRE que le Conteneur écrira dans la sortie (« » : aucune, celle de la source décide)."""
        tags = self._tag_overrides_provider() or {}
        return next((str(v).strip() for k, v in tags.items() if str(k).strip().upper() == "GENRE" and str(v).strip()), "")

    def follow_output_genre(self) -> None:
        """Genre modifié dans le Conteneur : commande affichée et copiée reconstruite."""
        if self._closing or (genre := self._output_genre()) == self._command_genre:
            return
        self._command_genre = genre
        self._sync_faces()   # genre « Animation » : visages laissés tels quels
        self._sync_film_row()
        self.refresh_command_preview()

    @staticmethod
    def _parse_preview_timecode(text: str) -> float:
        raw = str(text or "").strip()
        if not raw:
            return 0.0
        if re.fullmatch(r"\d+(?:[.,]\d+)?", raw):
            return max(0.0, float(raw.replace(",", ".")))
        match = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{1,2})(?:[.,](\d{1,3}))?", raw)
        if not match:
            raise ValueError("Timecode invalide. Format attendu : HH:MM:SS.mmm")
        hours = int(match.group(1) or 0)
        minutes = int(match.group(2) or 0)
        seconds = int(match.group(3) or 0)
        millis_raw = match.group(4) or "0"
        millis = int(millis_raw.ljust(3, "0")[:3])
        if minutes >= 60 or seconds >= 60:
            raise ValueError("Timecode invalide. Minutes et secondes doivent être inférieures à 60.")
        return hours * 3600 + minutes * 60 + seconds + millis / 1000.0

    @staticmethod
    def _format_preview_timecode(seconds: float) -> str:
        seconds = max(0.0, float(seconds or 0.0))
        whole = int(seconds)
        millis = int(round((seconds - whole) * 1000))
        if millis >= 1000:
            whole += 1
            millis -= 1000
        hours, rem = divmod(whole, 3600)
        minutes, secs = divmod(rem, 60)
        return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"

    # ------------------------------------------------------------------
    # Profils
    # ------------------------------------------------------------------

    def _refresh_profiles(self, *, select: str | None = None) -> None:
        self._profile_combo.blockSignals(True)
        self._profile_combo.clear()
        names = self._profiles.names()
        # Profils illisibles : conservés sur disque, signalés une seule fois.
        reported = self.__dict__.setdefault("_reported_profile_errors", set())
        for error in self._profiles.load_errors:
            if error.path not in reported:
                reported.add(error.path)
                self.log_message.emit(
                    "WARN",
                    translate_text("Profil illisible ignoré : {path} ({reason})", path=str(error.path), reason=error.reason),
                )
        if not names:
            self._profile_combo.addItem(translate_text("(aucun profil enregistré)"), None)
            self._profile_combo.setEnabled(False)
        else:
            self._profile_combo.setEnabled(True)
            for name in names:
                self._profile_combo.addItem(name, name)
            if select is not None:
                idx = next((i for i in range(self._profile_combo.count())
                            if self._profile_combo.itemData(i) == select), 0)
                self._profile_combo.setCurrentIndex(idx)
        self._profile_combo.blockSignals(False)

    def _load_profile(self) -> None:
        name = self._profile_combo.currentData()
        if not name:
            return
        presets = {p.name: p for p in self._profiles.load_all()}
        if name not in presets:
            self.log_message.emit("WARN", translate_text("Profil introuvable : {name}", name=name))
            self._refresh_profiles()
            return
        preset = presets[name]
        # Profil validé avant toute modification : un codec, mode ou preset
        # indisponible ne doit pas appliquer le reste au codec courant.
        problem = self._profile_incompatibility(preset.to_video_settings())
        if problem:
            self.log_message.emit(
                "WARN",
                translate_text("Profil « {name} » non chargé : {reason}", name=name, reason=problem),
            )
            return
        # Application partagée avec le CLI (`apply_preset_to_state`) : les options HDR (inject_hdr_meta,
        # master_display, max_cll, tonemap_to_sdr, copies DV / HDR10+) dépendent de la source, pas du profil.
        current = next(((info, track) for info, track, _color in self._video_tracks
                        if self._video_entry_id(track) == self._current_video_entry_id), None)
        ctx = self._source_context(*current) if current is not None else SourceVideoContext()
        if self._video_apply_all:
            # « Appliquer à toutes » : l'intention commune suit le preset (sinon elle le contredirait à la propagation).
            self._hdr_common_intent[HDR10PLUS_GENERATION_OPTION] = bool(preset.generate_hdr10plus)
        self._apply_video_state(apply_preset_to_state(self._current_video_state(), preset, ctx,
                                                      self._encoder_environment()))
        self._save_current_video_state()
        self._rebuild_preview()
        self.log_message.emit("OK", translate_text("Profil chargé : {name}", name=name))

    def _profile_incompatibility(self, vs: VideoEncodeSettings) -> str:
        """Raison pour laquelle un profil ne peut pas s'appliquer ("" si compatible) : règle du cœur, détection du panneau."""
        model = self._codec_combo.model()
        available = {
            self._codec_combo.itemData(i)
            for i in range(self._codec_combo.count())
            if model.flags(model.index(i, 0)) & Qt.ItemFlag.ItemIsEnabled
        }
        return preset_problem(
            vs,
            SourceVideoContext(hdr_type=self._selected_video_hdr_type(), transfer=self._selected_video_transfer()),
            self._encoder_environment(),
            tonemap=self._tonemap_cb.isChecked(),
            codecs=available,
            rate_controls={spec.rc_id for spec in self._available_rate_controls(vs.codec)},
            presets=self._available_presets(vs.codec),
        )

    def _save_profile(self) -> None:
        name = self._profile_name.text().strip()
        if not name:
            name, ok = QInputDialog.getText(
                self,
                translate_text("Enregistrer le profil"),
                translate_text("Nom du profil :"),
            )
            if not ok or not name.strip():
                return
            name = name.strip()

        if name in self._profiles.names():
            confirm = QMessageBox.question(
                self,
                translate_text("Écraser le profil ?"),
                translate_text("Un profil « {name} » existe déjà. L'écraser ?", name=name),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if confirm != QMessageBox.StandardButton.Yes:
                return

        vs = self._current_video_settings()
        # Les options HDR (inject_hdr_meta / master_display / max_cll /
        # tonemap_to_sdr) dépendent de la source — on ne les sauve PAS dans
        # le profil. tonemap_algorithm est un préréglage cohérent à garder
        # (algorithme préféré quand le tone-mapping est activé).
        preset = EncodePreset(
            name=name,
            codec=vs.codec,
            quality_mode=vs.quality_mode.value if isinstance(vs.quality_mode, QualityMode) else str(vs.quality_mode),
            rate_control=vs.rate_control,
            crf=vs.crf,
            cq=vs.cq,
            bitrate_kbps=vs.bitrate_kbps,
            target_size_mb=vs.target_size_mb,
            preset=vs.preset,
            extra_params=vs.extra_params,
            bit_depth=vs.bit_depth,
            resize=vs.resize,
            crop=vs.crop,
            filters=self._current_filter_settings(),
            interpolation=self._chosen_interpolation(),
            restoration=self._chosen_restoration(),
            sharpness=self._chosen_sharpness(),
            enhance=self._chosen_enhance(),
            enhance_faces=self._faces_wanted,
            bake_dovi_fel=vs.bake_dovi_fel,
            fel_device=vs.fel_device,
            fel_precision=vs.fel_precision,
            fel_hdr10plus=vs.fel_hdr10plus,
            # Intention (s'applique à toute source Dolby Vision), jamais la copie propre à la source.
            generate_hdr10plus=self._generate_hdr10plus_intent,
            inject_hdr_meta=False,
            master_display="",
            max_cll="",
            tonemap_to_sdr=False,
            tonemap_algorithm=vs.tonemap_algorithm,
        )
        try:
            self._profiles.save(preset)
        except OSError as exc:
            self.log_message.emit("ERROR", translate_text("Échec sauvegarde profil : {err}", err=str(exc)))
            return
        self._refresh_profiles(select=name)
        self._profile_name.clear()
        self.log_message.emit("OK", translate_text("Profil enregistré : {name}", name=name))

    def _delete_profile(self) -> None:
        name = self._profile_combo.currentData()
        if not name:
            return
        confirm = QMessageBox.question(
            self,
            translate_text("Supprimer le profil ?"),
            translate_text("Supprimer définitivement le profil « {name} » ?", name=name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        self._profiles.delete(name)
        self._refresh_profiles()
        self.log_message.emit("INFO", translate_text("Profil supprimé : {name}", name=name))

    # ------------------------------------------------------------------
    # API publique — exécution (déléguée à MainWindow)
    # ------------------------------------------------------------------

    def collect_config(self) -> "EncodeConfig | None":
        """Retourne la configuration d'encodage courante, ou None si incomplète."""
        return self._current_config()

    def get_duration_s(self) -> "float | None":
        """Durée du job (pour le calcul de progression dans MainWindow)."""
        return self._job_duration_s()

    def _job_duration_s(self) -> float | None:
        """Durée de référence du job : piste vidéo principale, jamais la sélection affichée."""
        if not self._video_tracks:
            return self._duration_s
        info, track, _color = self._video_tracks[0]
        video = self._video_track_for_entry(info, track)
        duration = getattr(video, "duration_s", None) if video is not None else None
        if isinstance(duration, (int, float)) and duration > 0:
            return float(duration)
        return info.duration_s

    def get_total_frames(self) -> "int | None":
        """Nombre total de frames de la source (fallback progression quand out_time=N/A)."""
        info = self._file_info
        if info is None:
            return None
        frames = getattr(info, "frame_count", None)
        if isinstance(frames, int) and frames > 0:
            return frames
        return None

    def get_video_progress_targets(self, config: "EncodeConfig") -> dict[int, dict[str, object]]:
        """
        Retourne les métriques de progression par piste vidéo routée.

        Clé : index 1-based de la piste dans `config.video_tracks`.
        Valeurs : `duration_s`, `total_frames`, `source_name`.
        """
        targets: dict[int, dict[str, object]] = {}
        video_tracks = self._routing_video_tracks(config)
        if not video_tracks:
            return targets

        entry_map: dict[str, tuple[FileInfo, TrackEntry]] = {}
        source_map: dict[tuple[Path, int], tuple[FileInfo, TrackEntry]] = {}
        for info, track, _color in self._video_tracks:
            entry_map[self._video_entry_id(track)] = (info, track)
            source_map[(Path(info.path), int(track.mkv_tid))] = (info, track)

        for index, video in enumerate(video_tracks, start=1):
            current_info: FileInfo | None = None
            current_track: TrackEntry | None = None
            entry_id = str(getattr(video, "track_entry_id", "") or "").strip()
            source_path = Path(getattr(video, "source_path", None) or config.source)
            stream_index = int(getattr(video, "stream_index", 0) or 0)

            if entry_id:
                resolved = entry_map.get(entry_id)
                if resolved is not None:
                    current_info, current_track = resolved
            if current_info is None:
                resolved = source_map.get((source_path, stream_index))
                if resolved is not None:
                    current_info, current_track = resolved
            if current_info is None and self._file_info is not None and Path(self._file_info.path) == source_path:
                current_info = self._file_info

            resolved_track = (
                self._video_track_for_entry(current_info, current_track) if current_info is not None else None
            )
            targets[index] = progress_target(current_info, resolved_track, config.duration_s, source_path.name)
        return targets

    def set_operation_running(self, running: bool) -> None:
        """Bloque la génération de preview pendant une opération globale (GPU / I/O partagés)."""
        self._operation_running = bool(running)
        self._preview_generate_btn.setEnabled(
            not self._operation_running and self._preview_signals is None
        )
        if not self._operation_running:
            QTimer.singleShot(0, self, self._apply_deferred_runtime_settings)

    def is_preview_running(self) -> bool:
        """Vrai tant qu'une preview est en cours de génération."""
        return getattr(self, "_preview_signals", None) is not None

    def run_operation(self, config: "EncodeConfig", *, existing: ExistingPolicy | None = None) -> "TaskSignals":
        """Lance l'encodage et retourne les signaux de progression.

        En cas d'échec, le dossier de travail qui contient déjà des fichiers produits
        est gardé : ``failed_work_dir_retained`` laisse l'utilisateur décider.
        ``existing`` : état de la sortie confirmé par l'utilisateur, exigé jusqu'à la publication.
        """
        # MainWindow valide juste avant l'appel ; éviter un second passage I/O
        # dans le thread UI au moment de démarrer l'encodage.
        policy = {"existing": existing} if existing is not None else {}
        return self._workflow.run(config, validate=False, retain_failed_work_dir=True, **policy)

    def validate_config(self, config: "EncodeConfig") -> list[str]:
        """Retourne la liste des erreurs de validation (vide = OK)."""
        return self._workflow.validate(config)

    def parse_progress_line(self, config: "EncodeConfig", line: str):
        """Normalise une ligne de progression via le backend actif."""
        return self._workflow.parse_progress(config, line)

    def is_pure_copy(self, config: "EncodeConfig") -> bool:
        """True si tout est en copie et qu'aucune transformation vidéo n'est demandée."""
        return is_pure_copy(config)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _video_entry_id(self, track: TrackEntry) -> str:
        if track.entry_id:
            return track.entry_id
        if track.source_entry_id:
            return track.source_entry_id
        return f"{track.file_id}:{track.track_type}:{track.mkv_tid}"

    @classmethod
    def _is_h264_codec(cls, codec: str) -> bool:
        return is_h264_video_codec(codec)

    @classmethod
    def _is_dynamic_hdr_codec(cls, codec: str) -> bool:
        return cls._backend_capabilities(codec).supports_dynamic_hdr

    @classmethod
    def _is_dovi_codec(cls, codec: str) -> bool:
        return getattr(cls._backend_capabilities(codec), "supports_dovi", False)

    @classmethod
    def _is_hdr10plus_codec(cls, codec: str) -> bool:
        return getattr(cls._backend_capabilities(codec), "supports_hdr10plus", False)

    @staticmethod
    def _backend_capabilities(codec: str):
        return backend_capabilities_for_codec(codec)

    @staticmethod
    def _effective_static_hdr_fields(
        state: dict[str, object],
        *,
        codec: str,
    ) -> tuple[str, str]:
        return effective_static_hdr_fields(state, codec=codec)

    @staticmethod
    def _state_allows_copy_static_hdr_edit(state: dict[str, object], codec: str) -> bool:
        return state_allows_copy_static_hdr_edit(state, codec)

    @staticmethod
    def _source_has_static_hdr10(source_hdr: HDRType | None, source_transfer: str = "") -> bool:
        """Source PQ portant (ou pouvant porter) des métadonnées HDR10 statiques (base HLG exclue)."""
        return source_has_static_hdr10(source_hdr, source_transfer)

    @staticmethod
    def _source_has_dv(source_hdr: HDRType) -> bool:
        return source_has_dv(source_hdr)

    @staticmethod
    def _source_has_hdr10plus(source_hdr: HDRType) -> bool:
        return source_has_hdr10plus(source_hdr)

    def _effective_dynamic_hdr_flags(
        self,
        state: dict[str, object],
        *,
        source_hdr: HDRType,
        target_codec: str | None = None,
    ) -> tuple[bool, bool]:
        return effective_dynamic_hdr_flags(state, source_hdr=source_hdr, target_codec=target_codec)

    def _normalized_video_state_for_track(
        self,
        *,
        info: FileInfo,
        track: TrackEntry,
        state: dict[str, object],
    ) -> dict[str, object]:
        return normalize_video_state(state, self._source_context(info, track), self._encoder_environment())

    def _apply_codec_hdr_policy_to_state(
        self,
        state: dict[str, object],
        *,
        source_hdr: HDRType,
        codec: str,
        source_transfer: str = "",
    ) -> None:
        """Politique HDR des widgets appliquée à un état de piste (``track_settings.apply_codec_hdr_policy``)."""
        apply_codec_hdr_policy(state, source_hdr=source_hdr, codec=codec, source_transfer=source_transfer)

    # Champs HDR propres à chaque source : jamais recopiés d'une piste à l'autre.
    _PER_SOURCE_HDR_KEYS = PER_SOURCE_HDR_KEYS

    def _state_propagated_to_track(
        self,
        *,
        info: FileInfo,
        track: TrackEntry,
        template: dict[str, object],
    ) -> dict[str, object]:
        """Applique les réglages communs de ``template`` à une piste (HDR statique propre à sa source)."""
        entry_id = self._video_entry_id(track)
        own = self._video_settings_by_entry_id.get(entry_id)
        if own is None:
            own = self._default_video_state_for_track(info=info, track=track)
        intent = self._hdr_intent()
        if intent:  # jamais stockée dans l'état d'une piste
            template = {**template, "hdr_common": intent}
        return propagate_state(template, own, self._source_context(info, track), self._encoder_environment())

    def _hdr_intent(self) -> dict[str, bool]:
        """Intention HDR commune de « Appliquer à toutes » (``propagate_state``) ; vide hors mode global."""
        if not self._video_apply_all:
            return {}
        intent = dict(self._hdr_common_intent)
        if self._tonemap_common_choice is not None:
            intent["tonemap_choice"] = self._tonemap_common_choice
        return intent

    def _initialize_hdr_intent(self) -> None:
        """À l'activation du mode global : piste affichée d'abord, puis les autres, option par option.

        Case de la piste si son codec porte l'option, sinon sa mémoire (piste affichée en H.264 : la mémoire
        fait foi) ; seulement une piste dont la source porte l'option, jamais une piste en Copy (cases imposées).
        """
        self._hdr_common_intent = {}
        self._tonemap_common_choice = self._tonemap_choice  # piste affichée seule : jamais celui d'une autre
        ordered = sorted(self._video_tracks, key=lambda item: self._video_entry_id(item[1]) != self._current_video_entry_id)
        for info, track, _color in ordered:
            entry_id = self._video_entry_id(track)
            state = (self._current_video_state() if entry_id == self._current_video_entry_id
                     else self._video_settings_by_entry_id.get(entry_id))
            if not state or state_target_codec(state) == "copy":
                continue
            ctx = self._source_context(info, track)
            codec = state_target_codec(state)
            if HDR10PLUS_GENERATION_OPTION not in self._hdr_common_intent and hdr_option_in_source(
                    HDR10PLUS_GENERATION_OPTION, ctx):
                # Intention de génération : l'état de la piste (mémorisée même si son codec ne la porte pas).
                self._hdr_common_intent[HDR10PLUS_GENERATION_OPTION] = bool(state.get(HDR10PLUS_GENERATION_OPTION))
            for option in HDR_COMMON_OPTIONS:
                if option in self._hdr_common_intent or not hdr_option_in_source(option, ctx):
                    continue
                if hdr_option_carried(option, codec):
                    self._hdr_common_intent[option] = bool(state.get(option))
                else:
                    memory = (state.get("hdr_disabled_by_codec") if option == "inject_hdr_meta"
                              else restore_flags(state)[0 if option == "copy_dv" else 1])
                    self._hdr_common_intent[option] = bool(memory)

    def _on_hdr_option_clicked(self, option: str, checked: bool) -> None:
        """Case HDR cliquée par l'utilisateur : seule action qui modifie l'intention commune (mode global)."""
        if not self._video_apply_all or self._loading_video_settings:
            return
        current = next(((info, track) for info, track, _color in self._video_tracks
                        if self._video_entry_id(track) == self._current_video_entry_id), None)
        codec = str(self._codec_combo.currentData() or "libx265")
        if (current is not None and codec != "copy" and hdr_option_carried(option, codec)
                and hdr_option_in_source(option, self._source_context(*current))):
            self._hdr_common_intent[option] = bool(checked)
            self._save_current_video_state()

    def _apply_hdr_intent_to_displayed(self) -> None:
        """Codec de la piste affichée changé (Copy → HEVC compris) : ses cases HDR suivent l'intention commune.

        Les cases imposées par Copy ou rétablies d'une mémoire ne deviennent jamais l'intention.
        """
        codec = str(self._codec_combo.currentData() or "libx265")
        if not self._video_apply_all or self._loading_video_settings or codec == "copy":
            return
        self._apply_common_tonemap_choice()
        current = next(((info, track) for info, track, _color in self._video_tracks
                        if self._video_entry_id(track) == self._current_video_entry_id), None)
        if current is None:
            return
        ctx = self._source_context(*current)
        boxes = {"inject_hdr_meta": self._inject_hdr_cb, "copy_dv": self._copy_dv_cb,
                 "copy_hdr10plus": self._copy_hdr10plus_cb}
        restore_dv, restore_hdr10plus = self._dynamic_hdr_disabled_by_codec
        changed = False
        for option, intent in self._hdr_common_intent.items():
            if option == HDR10PLUS_GENERATION_OPTION:
                # Intention propre (aucune mémoire de copie) : suivie dès que la source porte du Dolby Vision.
                if hdr_option_in_source(option, ctx) and self._generate_hdr10plus_intent != intent:
                    self._generate_hdr10plus_intent = intent
                    changed = True
                continue
            if not hdr_option_in_source(option, ctx) or not hdr_option_carried(option, codec):
                continue
            if boxes[option].isChecked() != intent:
                boxes[option].setChecked(intent)
                changed = True
            if option == "copy_hdr10plus" and not intent:
                self._hdr10plus_copy_replaced = False  # copie retirée par l'intention commune : jamais rétablie
            if option == "inject_hdr_meta":
                self._hdr_disabled_by_codec = False
            elif option == "copy_dv":
                restore_dv = False
            else:
                restore_hdr10plus = False
        self._dynamic_hdr_disabled_by_codec = (restore_dv, restore_hdr10plus)
        self._sync_generate_hdr10plus()
        if changed:
            self._save_current_video_state()

    def _propagate_state_to_active_tracks(self, template: dict[str, object]) -> None:
        for info, track, _color in self._video_tracks:
            entry_id = self._video_entry_id(track)
            if entry_id == self._current_video_entry_id:
                self._video_settings_by_entry_id[entry_id] = self._copy_video_state(template)
                continue
            self._video_settings_by_entry_id[entry_id] = self._state_propagated_to_track(
                info=info,
                track=track,
                template=template,
            )

    def _default_video_state_for_track(
        self,
        *,
        info: FileInfo,
        track: TrackEntry,
    ) -> dict[str, object]:
        source_video = self._video_track_for_entry(info, track)
        raw = source_video.raw if source_video is not None else {}
        master_display, max_cll = self._extract_hdr_meta_fields(
            raw,
            mediainfo_json=info.mediainfo_json or {},
            include_frame_probe=False,
            streams=[video.raw for video in info.video_tracks],
        )
        ctx = self._source_context(info, track, master_display=master_display, max_cll=max_cll)
        return default_video_state(ctx, self._encoder_environment())

    def _source_context(self, info: FileInfo, track: TrackEntry | None, *, master_display: str = "",
                        max_cll: str = "") -> SourceVideoContext:
        """Ce que la source de la piste impose aux réglages (``track_settings.SourceVideoContext``)."""
        ctx = SourceVideoContext.from_file_info(info, track.mkv_tid if track is not None else None,
                                                master_display=master_display, max_cll=max_cll)
        return ctx.bluray_base_layer() if track is not None and track.bluray_base_only else ctx

    def _encoder_environment(self) -> EncoderEnvironment:
        """Capacités détectées par ce panneau : 10 bits (NVEncC sondé), préréglage par défaut (pilote VAAPI)."""
        return EncoderEnvironment(supports_10bit=self._codec_supports_10bit, default_preset=self._default_preset,
                                  supports_sharpness=lambda: self._sharpness_available)

    def _should_propagate_global_state(self, state: dict[str, object] | None) -> bool:
        """Règle unique de « Appliquer à toutes » : réglages d'encodage, jamais Copy (passthrough par source)."""
        if not self._video_apply_all or state is None:
            return False
        return self._video_state_target_codec(state) != "copy"

    def _video_source_bit_depth(self, info: FileInfo, track: TrackEntry) -> int:
        return video_source_bit_depth(self._video_track_for_entry(info, track))

    @staticmethod
    def _video_source_pix_fmt(video: VideoTrack | None) -> str:
        """pix_fmt ffprobe de la piste ("" inconnu) : sous-échantillonnage de la source."""
        return video_source_pix_fmt(video)

    @staticmethod
    def _source_dovi_profile(video: VideoTrack | None) -> str:
        """Contexte inspecté pour la profondeur (P8.2 SDR), confirmé par le workflow."""
        return source_dovi_profile(video)

    def _video_source_row_text(
        self,
        info: FileInfo,
        track: TrackEntry,
        *,
        state: dict[str, object] | None,
    ) -> str:
        source_codec = (track.orig_codec or track.codec).upper()
        text = f"█  {info.path.name}    {source_codec}  {track.display_info}"
        if state is None:
            return text

        plan = self._video_plan_from_state(
            entry_id=self._video_entry_id(track),
            state=state,
            source_video=self._video_track_for_entry(info, track),
            info=info,
        )
        badges: list[str] = []
        target_codec = str(plan.target_codec or "copy").strip().lower()
        if target_codec != "copy":
            badges.append(encoder_badge(target_codec))
        if target_codec != "copy":
            settings = self._video_settings_from_state(file_info=info, track=track, state=state)
            badges.append(f"{resolve_output_bit_depth(settings)}-bit")
        badges.extend(self._sorted_video_hdr_badges(plan.hdr_badges))
        badges.extend(plan.filter_badges)
        if badges:
            text += "    " + " ".join(f"[{badge}]" for badge in badges)
        return text

    def _sorted_video_hdr_badges(self, badges: tuple[str, ...]) -> list[str]:
        order = {badge: idx for idx, badge in enumerate(self._VIDEO_HDR_BADGE_ORDER)}
        names = {"10+ADV": "10+Adv"}
        unique = {names.get(name, name) for badge in badges if (name := str(badge or "").strip().upper())}
        return sorted(unique, key=lambda badge: (order.get(badge, len(order)), badge))

    def _refresh_video_source_rows(self) -> None:
        if not hasattr(self, "_video_list"):
            return
        for row, (file_info, track, _color) in enumerate(self._video_tracks):
            item = self._video_list.item(row)
            if item is None:
                continue
            entry_id = self._video_entry_id(track)
            state = self._video_settings_by_entry_id.get(entry_id)
            item.setText(self._video_source_row_text(file_info, track, state=state))
            self._apply_video_source_item_style(item, state)

    @staticmethod
    def _video_state_target_codec(state: dict[str, object] | None) -> str:
        return state_target_codec(state)

    def _apply_video_source_item_style(
        self,
        item: QListWidgetItem,
        state: dict[str, object] | None,
    ) -> None:
        font = item.font()
        font.setBold(self._video_state_target_codec(state) != "copy")
        item.setFont(font)

    def _video_track_for_entry(
        self,
        info: FileInfo,
        track: TrackEntry | None,
    ) -> VideoTrack | None:
        """Retourne la piste vidéo réelle associée au TrackEntry remux."""
        if track is not None:
            for video in info.video_tracks:
                if video.index == track.mkv_tid:
                    if track.bluray_base_only:
                        hdr = (HDRType.HDR10PLUS if video.hdr_type is HDRType.DOLBY_VISION_HDR10PLUS
                               else HDRType.HDR10)
                        return dataclasses.replace(
                            video, hdr_type=hdr, dovi_profile=None, dovi_compat_id=None, dovi_el_type=None,
                        )
                    return video
        return info.primary_video

    def _hdr_type_for_entry(self, info: FileInfo, track: TrackEntry | None) -> HDRType:
        video = self._video_track_for_entry(info, track)
        return video.hdr_type if video is not None else info.hdr_type

    def _transfer_for_entry(self, info: FileInfo, track: TrackEntry | None) -> str:
        """color_transfer ffprobe de la piste ("" si inconnu)."""
        video = self._video_track_for_entry(info, track)
        return str(getattr(video, "color_transfer", "") or "").strip().lower() if video is not None else ""

    def _selected_video_transfer(self) -> str:
        row = self._video_list.currentRow() if hasattr(self, "_video_list") else -1
        if 0 <= row < len(self._video_tracks):
            file_info, track, _color = self._video_tracks[row]
            return self._transfer_for_entry(file_info, track)
        if self._file_info is not None:
            return self._transfer_for_entry(self._file_info, None)
        return ""

    def _selected_video_track(self) -> VideoTrack | None:
        row = self._video_list.currentRow() if hasattr(self, "_video_list") else -1
        if 0 <= row < len(self._video_tracks):
            file_info, track, _color = self._video_tracks[row]
            return self._video_track_for_entry(file_info, track)
        if self._file_info is not None:
            return self._video_track_for_entry(self._file_info, None)
        return None

    def _selected_source_is_p5(self) -> bool:
        source = self._selected_video_track()
        return int(getattr(source, "dovi_profile", 0) or 0) == 5

    def _selected_source_is_hdr(self) -> bool:
        """Source PQ / HLG ou Dolby Vision (P5 compris, transfert non déclaré) ; P8.2 (base SDR) exclue."""
        return source_is_hdr(self._selected_video_hdr_type(), self._selected_video_transfer())

    def _on_fel_device_changed(self, _index: int) -> None:
        self._fel_device_choice = str(self._fel_device_combo.currentData() or "auto")
        self._save_current_video_state()
        self._rebuild_preview()

    def _on_fel_precision_changed(self, _index: int) -> None:
        self._fel_precision_choice = self._fel_precision_combo.choice()
        self._save_current_video_state()
        self._rebuild_preview()

    def _on_fel_clicked(self, checked: bool) -> None:
        self._bake_fel_choice = checked
        self._sync_dovi_profile_options()
        self._save_current_video_state()
        self._rebuild_preview()

    @staticmethod
    def _sub_setting_row(label: str, field: QWidget) -> QWidget:
        """Ligne de réglage secondaire de la carte HDR (décalée sous l'option parente) : libellé puis champ."""
        row = QWidget()
        row.setStyleSheet("background:transparent;")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(20, 0, 0, 0)
        layout.setSpacing(8)
        text = QLabel(label)
        text.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:11px;background:transparent;")
        layout.addWidget(text)
        layout.addWidget(field)
        layout.addStretch()
        return row

    def _on_fel_hdr10plus_changed(self, _index: int) -> None:
        self._fel_hdr10plus_choice = str(self._fel_hdr10plus_combo.currentData() or "recompute")
        self._save_current_video_state()
        self._rebuild_preview()

    def _on_hdr10plus_toggled(self) -> None:
        self._sync_fel_hdr10plus_option()
        self._rebuild_preview()

    def _on_copy_hdr10plus_clicked(self, checked: bool) -> None:
        """Copie HDR10+ cochée : la génération depuis le Dolby Vision (exclusive) est retirée."""
        self._hdr10plus_copy_replaced = False
        if checked and self._generate_hdr10plus_intent:
            self._generate_hdr10plus_intent = False
            self._on_hdr_option_clicked(HDR10PLUS_GENERATION_OPTION, False)
            self._sync_generate_hdr10plus()
        self._on_hdr_option_clicked("copy_hdr10plus", checked)
        self._sync_fel_hdr10plus_option()

    def _on_generate_hdr10plus_clicked(self, checked: bool) -> None:
        """Génération HDR10+ cochée : remplace la copie HDR10+ de la source (exclusives)."""
        self._generate_hdr10plus_intent = bool(checked)
        self._on_hdr_option_clicked(HDR10PLUS_GENERATION_OPTION, checked)
        self._sync_hdr_controls_for_codec()
        self._sync_fel_hdr10plus_option()
        self._save_current_video_state()
        self._rebuild_preview()

    def _generation_support(self) -> EngineSupport:
        """Capacités de l'extension mvo-fel installée (relues à chaque installation / mise à jour)."""
        from core import plugins
        from core.hdr10plus_generation import EngineSupport, engine_generation_support

        installed = plugins.installed_plugin(plugins.FEL)
        key = None if installed is None else (str(installed.path), str(installed.version))
        if key != self._generation_support_key or self._generation_support_cache is None:
            self._generation_support_key = key
            self._generation_support_cache = (engine_generation_support() if installed is not None
                                              else EngineSupport())
        return self._generation_support_cache

    def _selected_source_context(self) -> SourceVideoContext:
        """Contexte source de la piste affichée (``track_settings.SourceVideoContext``)."""
        row = self._video_list.currentRow() if hasattr(self, "_video_list") else -1
        if 0 <= row < len(self._video_tracks):
            file_info, track, _color = self._video_tracks[row]
            return self._source_context(file_info, track)
        if self._file_info is not None:
            return self._source_context(self._file_info, None)
        return SourceVideoContext()

    def _generates_hdr10plus(self, codec: str | None = None) -> bool:
        """HDR10+ généré pour la piste affichée : règle effective du cœur (``hdr10plus_generation_available``)."""
        if not self._generate_hdr10plus_intent or self._file_info is None:
            return False
        target = str(codec or self._codec_combo.currentData() or "libx265")
        return hdr10plus_generation_available(self._selected_source_context(), target,
                                              tonemap=self._tonemap_cb.isChecked())

    @staticmethod
    def _generate_hdr10plus_reason(ctx: SourceVideoContext, codec: str, tonemap: bool) -> str:
        """Pourquoi la génération HDR10+ ne s'applique pas à la piste affichée."""
        profile = str(ctx.dovi_profile or "").lower()
        if not source_has_dv(ctx.hdr_type):
            return translate_text("Source sans Dolby Vision.")
        if tonemap:
            return translate_text("Indisponible avec le tone-mapping HDR → SDR (sortie SDR).")
        if not hdr_option_carried(HDR10PLUS_GENERATION_OPTION, codec):
            return translate_text("Le codec sélectionné ne porte pas de HDR10+.")
        if profile in {"p8_2", "p8_4"}:
            return translate_text("Image de base Dolby Vision non PQ (SDR ou HLG) : aucun HDR10+ possible.")
        return translate_text("En copie, l'image de base d'une source Dolby Vision P5 (IPT) ne peut pas porter de "
                              "HDR10+ ; réencoder la piste.")

    def _sync_generate_hdr10plus(self) -> None:
        """Case « Générer HDR10+ » : active si la génération s'applique, cochée selon l'intention de la piste ;
        copie HDR10+ décochée quand elle est remplacée ; méthode estimée signalée (repli L1)."""
        if not hasattr(self, "_generate_hdr10plus_cb"):
            return
        codec = str(self._codec_combo.currentData() or "libx265")
        tonemap = self._tonemap_cb.isChecked()
        ctx = self._selected_source_context() if self._file_info is not None else None
        available = ctx is not None and hdr10plus_generation_available(ctx, codec, tonemap=tonemap)
        generating = available and self._generate_hdr10plus_intent
        with QSignalBlocker(self._generate_hdr10plus_cb):
            self._generate_hdr10plus_cb.setEnabled(available)
            self._generate_hdr10plus_cb.setChecked(generating)
        self._generate_hdr10plus_cb.setToolTip(
            translate_text(
                "Statistiques HDR10+ (profil A) mesurées sur chaque image par l’extension mvo-fel, une scène par "
                "plan Dolby Vision ; sans extension ou source P5 : estimation depuis le L1 du RPU. Remplace le "
                "HDR10+ de la source ; en copie, le flux est patché sans réencodage.")
            if available or ctx is None else self._generate_hdr10plus_reason(ctx, codec, tonemap))
        if generating and self._copy_hdr10plus_cb.isChecked():
            self._copy_hdr10plus_cb.setChecked(False)  # remplacement du HDR10+ de la source
            self._hdr10plus_copy_replaced = True
        elif not generating and self._hdr10plus_copy_replaced and (
                self._copy_hdr10plus_cb.isEnabled() or codec == "copy"):
            # Génération retirée ou inapplicable : la copie qu'elle remplaçait revient (Copy : imposée par la
            # source). Codec sans HDR10+ : remplacement gardé jusqu'au retour d'un codec qui le porte.
            self._hdr10plus_copy_replaced = False
            if codec != "copy":
                self._copy_hdr10plus_cb.setChecked(True)
        note = ""
        if generating and ctx is not None:
            # Méthode prévue (règle du lancement) : estimation L1 annoncée, lien Extensions sans capacité de mesure.
            from types import SimpleNamespace

            from core.hdr10plus_generation import resolve_generation_method
            from core.workflows.encode.dovi_policy import sub_profile_from_value
            from core.workflows.encode.hdr10plus_output import hevc_output

            support = self._generation_support()
            track = self._selected_video_track()
            # FEL intégré au lancement : extension présente et couche FEL (une MEL est sans effet).
            fel = (self._bake_fel_cb.isChecked() and self._bake_fel_cb.isEnabled() and support.installed
                   and getattr(track, "dovi_profile", None) == 7 and getattr(track, "dovi_el_type", None) != "MEL")
            choice = resolve_generation_method(
                sub_profile=sub_profile_from_value(ctx.dovi_profile), fel_bake=fel,
                fel_statistics=fel and support.frame_statistics,
                hevc_output=hevc_output(SimpleNamespace(codec=codec)), measure_layers=support.layers)
            if choice.approximate:
                note = translate_text("HDR10+ généré : {reason}.", reason=choice.reason)
                if not support.layers:
                    note += " <a href='manage'>" + translate_text("Gérer les extensions") + "</a>"
        self._generate_hdr10plus_note.setText(note)
        self._generate_hdr10plus_note.setVisible(bool(note))

    def _sync_fel_hdr10plus_option(self) -> None:
        """Choix HDR10+ visible quand le FEL est intégré et la copie HDR10+ cochée."""
        if not hasattr(self, "_fel_hdr10plus_widget"):
            return
        codec = str(self._codec_combo.currentData() or "").lower()
        self._fel_hdr10plus_widget.setVisible(
            self._bake_fel_cb.isChecked() and self._bake_fel_cb.isEnabled()
            and self._copy_hdr10plus_cb.isChecked() and self._copy_hdr10plus_cb.isEnabled()
            # HDR10+ généré : toujours l'image produite, pas de choix.
            and not self._generates_hdr10plus()
            # Injection hdr10plus_tool : sorties HEVC seulement (recomputes_hdr10plus).
            and (codec == "libx265" or "hevc" in codec)
        )
        self._set_combo_data(self._fel_hdr10plus_combo, self._fel_hdr10plus_choice)

    def _sync_dovi_profile_options(self) -> None:
        """Option « Normaliser » grisée selon la matrice V30 ; bandeau du traitement prévu."""
        if not hasattr(self, "_dovi_plan_label"):
            return
        source = self._selected_video_track()
        sub_profile = sub_profile_from_track(
            getattr(source, "dovi_profile", None), getattr(source, "dovi_compat_id", None),
            getattr(source, "dovi_el_type", None),
        )
        codec = str(self._codec_combo.currentData() or "libx265")
        from core.workflows.encode.dovi_policy import wants_fel_bake
        self._bake_fel_cb.setChecked(
            not self._displayed_bluray_base_only and wants_fel_bake(self._bake_fel_choice, sub_profile)
        )
        self._bake_fel_cb.setEnabled(codec != "copy" and not self._displayed_bluray_base_only)
        # Analyse : sources à couche d'amélioration (profil 7) lisibles en une piste (pas un Blu-ray à deux flux).
        pair = getattr(self._file_info, "bluray_dolby_vision", None)
        self._fel_analyse_btn.setVisible(
            getattr(source, "dovi_profile", None) == 7
            and (pair is None or pair.base_index != getattr(source, "index", None))
        )
        self._fel_device_combo.setEnabled(codec != "copy" and self._bake_fel_cb.isChecked())
        self._fel_precision_combo.setEnabled(codec != "copy" and self._bake_fel_cb.isChecked())
        self._sync_fel_hdr10plus_option()
        normalize_plan = resolve_dovi_plan(
            codec=codec, copy_dv=True, dovi_profile=NORMALIZE_P81, sub_profile=sub_profile,
        )
        if normalize_plan.error and self._dovi_profile_choice == NORMALIZE_P81:
            self._dovi_profile_choice = "0"
            if not self._loading_video_settings:
                self._save_current_video_state()
        # P7 réencodé : sortie toujours P8.1 (affichage seulement, le choix pour la copie est gardé).
        always_p81 = codec != "copy" and sub_profile in {DoviSubProfile.P7_FEL, DoviSubProfile.P7_MEL}
        if normalize_plan.error:
            checked, tip = False, translate_text(normalize_plan.error)
        elif always_p81:
            checked, tip = True, translate_text(
                "Réencodage : la sortie est toujours P8.1. La couche d’amélioration ne s’applique qu’à "
                "l’image de base d’origine ; « Intégrer la couche FEL » en conserve l’apport."
            )
        else:
            checked, tip = self._dovi_profile_choice == NORMALIZE_P81, translate_text(
                "Retire la couche d’amélioration (EL) et convertit le RPU en P8.1. En copie, l’image de base "
                "est recopiée sans réencodage ; décochée, une piste P7 est recopiée telle quelle."
            )
        self._dovi_p81_cb.setChecked(checked)
        self._dovi_p81_cb.setEnabled(not normalize_plan.error and not always_p81)
        self._dovi_p81_cb.setToolTip(tip)
        plan = resolve_dovi_plan(
            codec=codec,
            copy_dv=self._copy_dv_cb.isChecked(),
            dovi_profile=self._dovi_profile_choice,
            sub_profile=sub_profile,
            bake_dovi_fel=self._bake_fel_choice,
        )
        notes = [translate_text(note) for note in plan.notes if note == FEL_BAKE_NOTE]
        conversion_notes = [translate_text(note) for note in plan.notes if note != FEL_BAKE_NOTE]
        self._fel_extensions_link.hide()
        if self._bake_fel_cb.isChecked():
            if codec == "copy":
                notes.append(translate_text("La reconstruction FEL nécessite un réencodage."))
            else:
                from core import plugins
                if plugins.installed_plugin(plugins.FEL) is None:
                    notes.append(translate_text("Extension mvo-fel absente : repli BL. Installation dans Extensions."))
                    self._fel_extensions_link.show()
        if self._tonemap_cb.isChecked() and plan.color_convert:
            conversion_notes.append(translate_text("Puis tone-mapping HDR → SDR."))
        if not self._copy_dv_cb.isChecked():
            # Case de conversion masquée : légende sous les options FEL.
            notes, conversion_notes = conversion_notes + notes, []
        self._dovi_p81_note.setText("\n".join(conversion_notes))
        self._dovi_p81_note.setVisible(bool(conversion_notes))
        self._dovi_plan_label.setText("\n".join(notes))
        self._dovi_plan_label.setVisible(bool(notes))
        self._sync_generate_hdr10plus()  # méthode HDR10+ annoncée d'après le choix FEL affiché

    def _selected_video_hdr_type(self) -> HDRType:
        row = self._video_list.currentRow() if hasattr(self, "_video_list") else -1
        if 0 <= row < len(self._video_tracks):
            file_info, track, _color = self._video_tracks[row]
            return self._hdr_type_for_entry(file_info, track)
        if self._file_info is not None:
            return self._hdr_type_for_entry(self._file_info, None)
        return HDRType.NONE

    def _combo_data(self, combo: QComboBox) -> object:
        return combo.currentData()

    def _set_combo_data(self, combo: QComboBox, value: object) -> None:
        for idx in range(combo.count()):
            if combo.itemData(idx) == value:
                combo.setCurrentIndex(idx)
                return

    def _active_video_entry_ids(self) -> list[str]:
        return [self._video_entry_id(track) for _info, track, _color in self._video_tracks]

    @staticmethod
    def _routing_video_tracks(config: object) -> list[object]:
        return routing_video_tracks(config)

    @staticmethod
    def _video_requires_dovi_profile_normalization(video: object) -> bool:
        return requires_dovi_profile_normalization(video)

    def _ensure_video_states_for_active_tracks(self) -> None:
        """Garantit un état UI pour chaque piste vidéo active du remux."""
        missing_tracks = [
            (info, track)
            for info, track, _color in self._video_tracks
            if self._video_entry_id(track) not in self._video_settings_by_entry_id
        ]
        if not missing_tracks:
            return

        template_state = (
            self._video_settings_by_entry_id.get(self._current_video_entry_id)
            if self._current_video_entry_id is not None
            else None
        )
        if template_state is None and self._video_settings_by_entry_id:
            template_state = next(iter(self._video_settings_by_entry_id.values()))
        if template_state is None and hasattr(self, "_codec_combo") and hasattr(self, "_copy_dv_cb"):
            template_state = self._current_video_state()
        if template_state is None:
            return

        propagate_global = self._should_propagate_global_state(template_state)
        for info, track in missing_tracks:
            entry_id = self._video_entry_id(track)
            if propagate_global:
                state = self._state_propagated_to_track(
                    info=info,
                    track=track,
                    template=template_state,
                )
            else:
                state = self._default_video_state_for_track(info=info, track=track)
            self._video_settings_by_entry_id[entry_id] = state
        self._emit_video_encoding_plans()

    def _current_resize_settings(self) -> VideoResizeSettings:
        if not hasattr(self, "_resize_enabled_cb"):
            return VideoResizeSettings()
        return VideoResizeSettings(
            enabled=self._resize_enabled_cb.isChecked(),
            mode=str(self._resize_mode_combo.currentData() or "preset"),
            preset=str(self._resize_preset_combo.currentData() or "720p"),
            percent=int(self._resize_percent_spin.value()),
            width=int(self._resize_width_spin.value()),
            height=int(self._resize_height_spin.value()),
            keep_aspect=self._resize_keep_aspect_cb.isChecked(),
            allow_upscale=self._resize_allow_upscale_cb.isChecked(),
            algorithm=str(self._resize_algo_combo.currentData() or "lanczos"),
        )

    def _current_crop_settings(self) -> VideoCropSettings:
        if not hasattr(self, "_crop_enabled_cb"):
            return VideoCropSettings()
        return VideoCropSettings(
            enabled=self._crop_enabled_cb.isChecked(),
            unit=str(self._crop_unit_combo.currentData() or "px"),
            top=int(self._crop_top_spin.value()),
            bottom=int(self._crop_bottom_spin.value()),
            left=int(self._crop_left_spin.value()),
            right=int(self._crop_right_spin.value()),
            auto=self._crop_auto_cb.isChecked(),
        )

    def _current_filter_settings(self) -> VideoFilterSettings:
        if not hasattr(self, "_yadif_cb"):
            return VideoFilterSettings()
        return VideoFilterSettings(
            yadif_enabled=self._yadif_cb.isChecked(),
            yadif_mode=str(self._yadif_mode_combo.currentData() or "send_frame"),
            yadif_parity=str(self._yadif_parity_combo.currentData() or "auto"),
            yadif_deint="all",
            deblock_enabled=self._deblock_cb.isChecked(),
            deblock_strength=str(self._deblock_strength_combo.currentData() or "medium"),
            deblock_block=int(str(self._deblock_block_combo.currentData() or "8")),
            nlmeans_enabled=self._denoise_cb.isChecked() and self._denoise_filter() != "mvo-r2",
            nlmeans_strength=str(self._nlmeans_strength_combo.currentData() or "light"),
            nlmeans_profile=str(self._nlmeans_profile_combo.currentData() or "standard"),
            denoise_filter="mvo-r2" if self._denoise_fallback and not self._denoise_cb.isChecked()
            else str(self._denoise_filter_combo.currentData() or "mvo-r2"),
            chroma_smooth_enabled=self._chroma_cb.isChecked(),
            chroma_smooth_strength=str(self._chroma_strength_combo.currentData() or "medium"),
        )

    def _current_video_state(self) -> dict[str, object]:
        # default_master_display / default_max_cll sont figés à la création
        # du state initial (cf. _default_video_state_for_track) — on les
        # préserve depuis le state existant pour qu'ils survivent aux
        # rebuilds successifs et restent disponibles pour reset UI.
        prev = (
            self._video_settings_by_entry_id.get(self._current_video_entry_id)
            if self._current_video_entry_id is not None
            else None
        ) or {}
        return {
            "codec": self._combo_data(self._codec_combo),
            "quality_mode": (
                QualityMode(self._current_rc_spec.family)
                if self._current_rc_spec is not None
                else QualityMode.CRF
            ),
            "rate_control": self._current_rc_spec.rc_id if self._current_rc_spec is not None else "",
            "preset": self._combo_data(self._preset_combo),
            "crf": self._crf_spin.value(),
            "cq": self._cq_spin.value(),
            "bitrate_kbps": self._bitrate_edit.text(),
            "target_size_mb": self._size_edit.text(),
            "extra_params": self._extra_params.text(),
            "extra_params_by_codec": dict(self._extra_params_by_codec),
            "bit_depth": self._bit_depth_combo.currentData() or "auto",
            "resize": self._current_resize_settings(),
            "crop": self._current_crop_settings(),
            **self._film_state(),
            "film_paused": self._film_paused,
            "inject_hdr_meta": self._inject_hdr_cb.isChecked(),
            "hdr_disabled_by_codec": self._hdr_disabled_by_codec,
            "dynamic_hdr_disabled_by_codec": self._dynamic_hdr_disabled_by_codec,
            "tonemap_enabled_by_codec": self._tonemap_enabled_by_codec,
            "master_display": self._master_display.text(),
            "max_cll": self._max_cll.text(),
            "static_hdr_manual": self._static_hdr_manual,
            "static_hdr_master_display_manual": self._static_hdr_field_manual["master_display"],
            "static_hdr_max_cll_manual": self._static_hdr_field_manual["max_cll"],
            "default_master_display": str(prev.get("default_master_display") or ""),
            "default_max_cll": str(prev.get("default_max_cll") or ""),
            "static_hdr_metadata_source": str(prev.get("static_hdr_metadata_source") or ""),
            "static_hdr_metadata_confidence": str(prev.get("static_hdr_metadata_confidence") or ""),
            "static_hdr_metadata_analysis_mode": str(prev.get("static_hdr_metadata_analysis_mode") or ""),
            "static_hdr_metadata_analysis_request": str(prev.get("static_hdr_metadata_analysis_request") or ""),
            "static_hdr_analysis_disabled_by_codec": str(prev.get("static_hdr_analysis_disabled_by_codec") or ""),
            "copy_dv": self._copy_dv_cb.isChecked(),
            "bake_dovi_fel": self._bake_fel_choice,
            "fel_device": self._fel_device_choice,
            "fel_precision": self._fel_precision_choice,
            "fel_hdr10plus": self._fel_hdr10plus_choice,
            # Intention de copie : gardée sous la génération qui la remplace (exclusion appliquée aux réglages).
            "copy_hdr10plus": self._copy_hdr10plus_cb.isChecked() or self._hdr10plus_copy_replaced,
            "generate_hdr10plus": self._generate_hdr10plus_intent,
            "dovi_profile": self._dovi_profile_choice,
            "tonemap_to_sdr": self._tonemap_cb.isChecked(),
            "tonemap_choice": self._tonemap_choice,
            "tonemap_algorithm": self._combo_data(self._tonemap_algo),
        }

    @staticmethod
    def _rate_control_probe(state: dict[str, object]) -> VideoEncodeSettings:
        """Réglages minimaux d'un état pour résoudre son mode de débit."""
        mode = state.get("quality_mode") or QualityMode.CRF
        return VideoEncodeSettings(
            codec=str(state.get("codec") or "libx265"),
            quality_mode=mode if isinstance(mode, QualityMode) else QualityMode(str(mode)),
            rate_control=str(state.get("rate_control") or ""),
            crf=EncodePanel._state_int(state, "crf", 18),
            cq=EncodePanel._state_int(state, "cq", 26),
        )

    def _state_rate_control_id(self, state: dict[str, object]) -> str:
        spec = rate_control_values(self._rate_control_probe(state))[0]
        return spec.rc_id if spec is not None else ""

    def _copy_video_state(self, state: dict[str, object]) -> dict[str, object]:
        return copy_state(state)

    def _propagate_current_video_state_to_all(self, *, force_current: bool = True) -> None:
        if not self._video_tracks:
            return
        if force_current:
            self._save_current_video_state()
        source_id = self._current_video_entry_id or self._active_video_entry_ids()[0]
        state = self._video_settings_by_entry_id.get(source_id)
        if state is None:
            state = self._current_video_state()
        if self._should_propagate_global_state(state):
            self._propagate_state_to_active_tracks(state)
        self._emit_video_encoding_plans()

    @classmethod
    def _rate_control_summary(cls, state: dict[str, object]) -> str:
        """Résumé « Mode (valeur) » d'un état vidéo, ex. « QVBR (Q 24, 8000 kbps) »."""
        spec, quality = rate_control_values(cls._rate_control_probe(state))
        if spec is None:
            return f"CRF ({state.get('crf') or 18})"
        values: list[str] = []
        if spec.uses_quality:
            values.append(str(quality) if spec.family == QualityMode.CRF.value else f"{spec.quality_label} {quality}")
        if spec.bitrate:
            bitrate = state.get("bitrate_kbps")
            values.append(f"{bitrate if bitrate is not None and bitrate != '' else '?'} kbps")
        if spec.family == QualityMode.SIZE.value:
            values.append(f"{state.get('target_size_mb') or '?'} Mo")
        return f"{translate_text(spec.label)} ({', '.join(values)})" if values else translate_text(spec.label)

    def _video_hdr_badges_from_state(
        self,
        state: dict[str, object],
        *,
        source_video: VideoTrack | None,
    ) -> tuple[str, ...]:
        source_hdr = source_video.hdr_type if source_video is not None else HDRType.NONE
        target_codec = self._video_state_target_codec(state)
        copy_dv, copy_hdr10plus = self._effective_dynamic_hdr_flags(
            state,
            source_hdr=source_hdr,
            target_codec=target_codec,
        )
        generated = effective_hdr10plus_generation(
            state, SourceVideoContext(hdr_type=source_hdr, dovi_profile=source_dovi_profile(source_video)),
            codec=target_codec)
        if target_codec == "copy":
            copied = self._source_hdr_badges(source_hdr, source_video)
            if copy_dv and str(state.get("dovi_profile") or "0").strip() == "2":
                # P8.1 : base HDR10 ; l'image et ses SEI HDR10+ sont recopiés.
                copied = ("DV", *([badge for badge in copied if badge.startswith("10+")] or ["HDR"]))
            return ((*copied, "10+") if generated and not any(badge.startswith("10+") for badge in copied)
                    else copied)
        if bool(state.get("tonemap_to_sdr")):
            return ("SDR",)

        badges: list[str] = []
        if supports_hdr_output(target_codec):
            # La sortie suit le transfert source, même sans HDR10 statique.
            transfer = transfer_kind(getattr(source_video, "color_transfer", ""))
            if transfer == "hlg":
                badges.append("HLG")
            elif transfer == "pq" or bool(state.get("inject_hdr_meta")):
                badges.append("HDR")
        if copy_dv:
            badges.append("DV")
        if copy_hdr10plus or generated:
            badges.append("10+")

        return tuple(badges)

    @classmethod
    def _source_hdr_badges(cls, source_hdr: HDRType, source_video: VideoTrack | None) -> tuple[str, ...]:
        """Badges d'une image recopiée : le HDR10+ Advanced remplace HDR10+ et HDR10."""
        badges = cls._hdr_type_badges(source_hdr, source_video)
        if source_video is not None and source_video.hdr10plus_advanced:
            return (*(badge for badge in badges if badge not in ("10+", "HDR")), "10+Adv")
        return badges

    @staticmethod
    def _hdr_type_badges(source_hdr: HDRType, source_video: VideoTrack | None) -> tuple[str, ...]:
        if source_hdr == HDRType.HDR10:
            return ("HDR",)
        if source_hdr == HDRType.HDR10PLUS:
            return ("10+",)
        if source_hdr == HDRType.HLG:
            return ("HLG",)
        if source_hdr == HDRType.DOLBY_VISION:
            compat_label = source_video.dovi_compat_label if source_video is not None else None
            if compat_label == "HDR10":
                return ("DV", "HDR")
            if compat_label == "HLG":
                return ("DV", "HLG")
            # P8.0 (compat_id=0) ou P8.2 (SDR) → pas de badge fallback HDR
            return ("DV",)
        if source_hdr == HDRType.DOLBY_VISION_HDR10PLUS:
            return ("DV", "10+")
        return ()

    def _video_filter_badges_from_state(self, state: dict[str, object], info: FileInfo | None = None) -> tuple[str, ...]:
        badges: list[str] = []
        if str(state.get("codec") or "").lower() == "copy":  # traitements du moteur mémorisés, sans effet en Copy
            state = {**state, "interpolation": None, "restoration": None, "sharpness": None, "enhance": False}
        state = {**state, "interpolation": self._usable_interpolation(state.get("interpolation")),
                 "restoration": self._usable_restoration(state.get("restoration"))}
        resize = VideoResizeSettings.from_value(state.get("resize"))
        crop = VideoCropSettings.from_value(state.get("crop"))
        filters = VideoFilterSettings.from_value(state.get("filters"))
        enhanced = self._usable_enhance(state.get("enhance"))
        if enhanced:
            applied = with_enhancement(VideoEncodeSettings(filters=filters, enhance=True))
            filters = applied.filters
            state = {**state, "restoration": applied.restoration, "sharpness": applied.sharpness}
        if resize.is_active():
            if resize.mode == "preset":
                badges.append(str(resize.preset or "Resize"))
            elif resize.mode == "percent":
                badges.append(f"{int(resize.percent or 100)}%")
            else:
                badges.append(f"{int(resize.width or 0)}x{int(resize.height or 0)}")
        if crop.is_active():
            badges.append("AutoCrop" if crop.auto else "Crop")
        if filters.yadif_enabled:
            badges.append("Yadif")
        if filters.deblock_enabled:
            badges.append("Deblock")
        if filters.nlmeans_enabled:
            codec_id = self._video_state_target_codec(state)
            engine = any(cls.from_value(state.get(key)).is_active() for key, cls in (
                ("interpolation", FrameInterpolationSettings), ("restoration", RestoreSettings),
            )) or self._usable_sharpness(state.get("sharpness")).is_active()
            gpu = self._vulkan_nlmeans and (engine or (codec_id not in VAAPI_VIDEO_CODECS and not (
                codec_id in AMF_VIDEO_CODECS and sys.platform == "win32")))
            native = is_nvencc_codec(codec_id) and not (   # débruitage de NVEncC, sans réduction à 8 bits
                engine or filters.deblock_enabled or filters.chroma_smooth_enabled
                or any(item.is_active() and "percent" in (getattr(item, "unit", ""), getattr(item, "mode", "")) for item in (crop, resize)))
            badges.append("NLMeans" if native else "NLMeans·CPU" if filters.nlmeans_on_cpu() else "NLMeans·Vulkan" if gpu else "NLMeans")
        if filters.chroma_smooth_enabled:
            badges.append("Chroma")
        restoration = RestoreSettings.from_value(state.get("restoration"))
        if restoration.is_active():
            badge = translate_text("Image améliorée") + (
                " + " + translate_text("visages") if self._usable_faces(state.get("enhance"), state.get("enhance_faces"), info)
                else "") if enhanced else (
                "MVO-R2 " + translate_text(_RESTORE_LEVEL_BADGES.get(restoration.level, "Auto")))
            if restoration.mode == "fast":
                badge += " " + translate_text("Rapide")
            if self._uses_trt():
                badge += " TRT"
            badges.append(badge)
        interpolation = FrameInterpolationSettings.from_value(state.get("interpolation"))
        if interpolation.is_active():
            badge = (
                f"MVO-RIFE {_interpolation_target_label(interpolation.target_fps)}"
                if interpolation.target_fps
                else "MVO-RIFE x" + f"{interpolation.factor:g}".replace(".", ",")
            )
            if interpolation.quality == "light":
                badge += " Light"
            elif interpolation.quality == "ultra":
                badge += " Ultra"
            elif interpolation.quality == "quality":
                badge += " " + translate_text("Qualité")
            elif interpolation.quality == "fast":
                badge += " " + translate_text("Rapide")
            if interpolation.fast_mode():
                badge += " Fast"
            if interpolation.tta_passes() > 1:
                badge += f" TTA ×{interpolation.tta_passes()}"
            if self._uses_trt():
                badge += " TRT"
            badges.append(badge)
        sharpness = self._usable_sharpness(state.get("sharpness")).resolved(
            interpolates=interpolation.is_active(), supported=self._sharpness_available)
        if sharpness.is_active() and not enhanced:
            badges.append(translate_text(
                next(badge for _label, value, badge in _SHARPNESS_LEVEL_ITEMS if value == sharpness.level)))
        codec = self._video_state_target_codec(state)
        if badges and is_nvencc_codec(codec):
            # V18b : NVEncC filtre lui-même, sauf préfiltres sans équivalent ou RIFE (pipe FFmpeg).
            piped = nvencc_requires_ffmpeg_filter_pipe(VideoEncodeSettings(
                codec=codec, resize=resize, crop=crop, filters=filters, interpolation=interpolation,
                restoration=restoration, sharpness=sharpness,
            ))
            badges.append(translate_text("Filtres FFmpeg") if piped else translate_text("Filtres NVEncC"))
        return tuple(badges)

    def _video_plan_from_state(
        self,
        *,
        entry_id: str,
        state: dict[str, object],
        source_video: VideoTrack | None,
        info: FileInfo | None = None,
    ) -> VideoTrackEncodePlan:
        source_hdr = source_video.hdr_type if source_video is not None else HDRType.NONE
        codec = str(state.get("codec") or "copy")
        target_codec = str(codec or "copy").strip().lower()
        copy_dv, copy_hdr10plus = self._effective_dynamic_hdr_flags(
            state,
            source_hdr=source_hdr,
            target_codec=target_codec,
        )
        if codec == "copy":
            summary = "Copy"
        else:
            summary = " - ".join(
                part
                for part in (codec, str(state.get("preset") or ""), self._rate_control_summary(state))
                if part
            )

        is_modified = bool(
            codec != "copy"
            or bool(VideoResizeSettings.from_value(state.get("resize")).is_active())
            or bool(VideoCropSettings.from_value(state.get("crop")).is_active())
            or bool(VideoFilterSettings.from_value(state.get("filters")).is_active())
            or bool(state.get("inject_hdr_meta"))
            or bool(state.get("tonemap_to_sdr"))
            or bool(state.get("extra_params"))
            or (codec != "copy" and copy_dv)
            or (codec != "copy" and copy_hdr10plus)
            or (copy_dv and str(state.get("dovi_profile") or "0").strip() == "2")
            or effective_hdr10plus_generation(
                state, SourceVideoContext(hdr_type=source_hdr, dovi_profile=source_dovi_profile(source_video)),
                codec=target_codec)
        )
        return VideoTrackEncodePlan(
            track_entry_id=entry_id,
            codec_summary=summary,
            target_codec=codec,
            hdr_badges=self._video_hdr_badges_from_state(state, source_video=source_video),
            filter_badges=self._video_filter_badges_from_state(state, info),
            is_modified=is_modified,
        )

    def _emit_video_encoding_plans(self) -> None:
        plans: list[VideoTrackEncodePlan] = []
        for info, track, _color in self._video_tracks:
            entry_id = self._video_entry_id(track)
            state = self._video_settings_by_entry_id.get(entry_id)
            if state is None:
                continue
            plans.append(
                self._video_plan_from_state(
                    entry_id=entry_id,
                    state=state,
                    source_video=self._video_track_for_entry(info, track),
                    info=info,
                )
            )
        self._refresh_video_source_rows()
        if hasattr(self, "_codec_combo"):
            self._update_bit_depth_control(self._codec_combo.currentData() or "libx265")
        self.video_tracks_encoding_changed.emit(plans)

    def _save_current_video_state(self) -> None:
        if self._loading_video_settings or self._current_video_entry_id is None:
            return
        if not hasattr(self, "_codec_combo") or not hasattr(self, "_copy_dv_cb"):
            return
        state = self._current_video_state()
        request_before = str(state.get("static_hdr_metadata_analysis_request") or "")
        state, analysis_cancelled = self._normalize_pending_static_hdr_analysis(
            self._current_video_entry_id,
            state,
        )
        self._video_settings_by_entry_id[self._current_video_entry_id] = state
        if str(state.get("static_hdr_metadata_analysis_request") or "") != request_before:
            self._sync_hdr_metadata_provenance()  # analyse déprogrammée ou reprise : libellé à jour
        # V43 : une seule règle de propagation (Copy reste propre à chaque source).
        if self._should_propagate_global_state(state):
            self._propagate_state_to_active_tracks(state)
        if analysis_cancelled:
            self.log_message.emit(
                "INFO",
                (
                    "Analyse HDR10 estimée déprogrammée : les options P5→P8.1 "
                    "ont changé ou des valeurs HDR10 manuelles ont été saisies."
                ),
            )
        self._emit_video_encoding_plans()

    def _apply_video_state(self, state: dict[str, object]) -> None:
        choice = state.get("bake_dovi_fel")
        self._bake_fel_choice = choice if isinstance(choice, bool) else None
        from core.fel.devices import device_choice, precision_choice
        self._fel_device_choice = device_choice(state.get("fel_device"))
        self._fel_device_combo.set_choice(self._fel_device_choice)
        self._fel_precision_choice = precision_choice(state.get("fel_precision"))
        self._fel_precision_combo.set_choice(self._fel_precision_choice)
        from core.workflows.encode.models import fel_hdr10plus_choice
        self._fel_hdr10plus_choice = fel_hdr10plus_choice(state.get("fel_hdr10plus"))
        self._set_combo_data(self._fel_hdr10plus_combo, self._fel_hdr10plus_choice)
        self._hdr_disabled_by_codec = False
        self._dynamic_hdr_disabled_by_codec = (False, False)
        self._tonemap_enabled_by_codec = False
        self._loading_video_settings = True
        try:
            self._set_combo_data(self._codec_combo, state.get("codec"))
            self._set_combo_data(self._mode_combo, self._state_rate_control_id(state))
            self._set_combo_data(self._preset_combo, state.get("preset"))
            self._crf_spin.setValue(self._state_int(state, "crf", self._crf_spin.value()))
            self._cq_spin.setValue(self._state_int(state, "cq", self._cq_spin.value()))
            if not state.get("rate_control"):
                # Ancien format : valeur de qualité reportée dans le champ du mode.
                spec, quality = rate_control_values(self._rate_control_probe(state))
                if spec is not None and spec.uses_quality:
                    target = self._crf_spin if spec.family == QualityMode.CRF.value else self._cq_spin
                    target.setValue(quality)
            self._bitrate_edit.setText(str(state.get("bitrate_kbps", "5000")))
            self._size_edit.setText(str(state.get("target_size_mb") or "4000"))
            self._extra_params.setText(str(state.get("extra_params") or ""))
            by_codec = state.get("extra_params_by_codec")
            self._extra_params_by_codec = dict(by_codec) if isinstance(by_codec, dict) else {}
            self._extra_params_codec = str(self._codec_combo.currentData() or "libx265")
            self._set_combo_data(self._bit_depth_combo, state.get("bit_depth") or "auto")
            self._apply_resize_settings(VideoResizeSettings.from_value(state.get("resize")))
            self._apply_crop_settings(VideoCropSettings.from_value(state.get("crop")))
            self._apply_filter_settings(VideoFilterSettings.from_value(state.get("filters")))
            self._apply_film_state(state)
            # Profil Dolby Vision avant les cases : leurs signaux lisent l'état complet de la piste.
            self._dovi_profile_choice = NORMALIZE_P81 if str(state.get("dovi_profile") or "0").strip() == NORMALIZE_P81 else "0"
            self._inject_hdr_cb.setChecked(bool(state.get("inject_hdr_meta")))
            self._static_hdr_manual = bool(state.get("static_hdr_manual"))
            target_codec = str(state.get("codec") or "copy").strip().lower()
            md_state, cll_state = self._effective_static_hdr_fields(
                state,
                codec=target_codec,
            )
            # Réaffichage : la saisie reste explicite ; valeur remplacée (source, champ vide) : non.
            self._static_hdr_field_manual = {
                name: bool(state.get(f"static_hdr_{name}_manual"))
                and str(state.get(name) or "").strip() == shown
                for name, shown in (("master_display", md_state), ("max_cll", cll_state))
            }
            self._master_display.setText(md_state)
            self._max_cll.setText(cll_state)
            self._copy_dv_cb.setChecked(bool(state.get("copy_dv")))
            self._copy_hdr10plus_cb.setChecked(bool(state.get("copy_hdr10plus")))
            self._generate_hdr10plus_intent = bool(state.get("generate_hdr10plus"))
            self._hdr10plus_copy_replaced = False  # reposé par la synchro si la génération remplace la copie
            self._tonemap_cb.setChecked(bool(state.get("tonemap_to_sdr")))
            self._set_combo_data(self._tonemap_algo, state.get("tonemap_algorithm"))
        finally:
            self._loading_video_settings = False

        # Les choix désactivés temporairement par un codec suivent leur piste,
        # même si une autre piste est affichée avant le retour au codec HDR.
        self._hdr_disabled_by_codec = bool(state.get("hdr_disabled_by_codec"))
        # Tuple ou liste (état relu d'un JSON : session, preset) : même lecture que le cœur.
        self._dynamic_hdr_disabled_by_codec = restore_flags(state)
        self._tonemap_enabled_by_codec = bool(state.get("tonemap_enabled_by_codec"))
        # Ancien état sans choix : déduit avec le codec de cet état (``tonemap_choice_of``).
        self._tonemap_choice = tonemap_choice_of(state, source_hdr=self._selected_source_is_hdr())
        # État restauré tel quel : pas de nouveau défaut pour ce couple codec / piste.
        self._tonemap_policy_key = (str(self._codec_combo.currentData() or "libx265"), self._current_video_entry_id)
        self._video_encode_controls.setVisible((self._codec_combo.currentData() or "libx265") != "copy")
        self._hdr_meta_widget.setVisible(self._inject_hdr_cb.isChecked())
        self._dovi_profile_widget.setVisible(self._copy_dv_cb.isChecked())
        self._sync_generate_hdr10plus()
        self._tonemap_algo_widget.setVisible(self._tonemap_cb.isChecked())
        self._update_bit_depth_control(self._codec_combo.currentData() or "libx265")
        self._sync_hdr_metadata_field_editability(self._codec_combo.currentData() or "libx265")
        self._sync_hdr_controls_for_codec()
        self._sync_transform_controls_enabled()
        self._sync_hdr_metadata_provenance()
        self._apply_common_tonemap_choice()
        self._sync_film_row()

    def _apply_resize_settings(self, resize: VideoResizeSettings) -> None:
        if not hasattr(self, "_resize_enabled_cb"):
            return
        self._resize_enabled_cb.setChecked(bool(resize.enabled))
        self._set_combo_data(self._resize_mode_combo, resize.mode)
        self._set_combo_data(self._resize_preset_combo, resize.preset)
        self._resize_percent_spin.setValue(int(resize.percent or 100))
        self._resize_width_spin.setValue(int(resize.width or 1280))
        self._resize_height_spin.setValue(int(resize.height or 720))
        self._resize_keep_aspect_cb.setChecked(bool(resize.keep_aspect))
        self._resize_allow_upscale_cb.setChecked(bool(resize.allow_upscale))
        self._set_combo_data(self._resize_algo_combo, resize.algorithm)
        if str(resize.mode or "preset") == "preset":
            width, height = self._resize_preset_dimensions(resize.preset)
            self._resize_width_spin.setValue(width)
            self._resize_height_spin.setValue(height)
        self._sync_resize_mode_ui()

    def _apply_crop_settings(self, crop: VideoCropSettings) -> None:
        if not hasattr(self, "_crop_enabled_cb"):
            return
        self._crop_enabled_cb.setChecked(bool(crop.enabled))
        self._set_combo_data(self._crop_unit_combo, crop.unit)
        self._crop_top_spin.setValue(int(crop.top or 0))
        self._crop_bottom_spin.setValue(int(crop.bottom or 0))
        self._crop_left_spin.setValue(int(crop.left or 0))
        self._crop_right_spin.setValue(int(crop.right or 0))
        self._crop_auto_cb.setChecked(bool(crop.auto))

    def _apply_filter_settings(self, filters: VideoFilterSettings) -> None:
        if not hasattr(self, "_yadif_cb"):
            return
        self._yadif_cb.setChecked(bool(filters.yadif_enabled))
        self._set_combo_data(self._yadif_mode_combo, filters.yadif_mode)
        self._set_combo_data(self._yadif_parity_combo, filters.yadif_parity)
        self._deblock_cb.setChecked(bool(filters.deblock_enabled))
        self._set_combo_data(self._deblock_strength_combo, filters.deblock_strength)
        self._set_combo_data(self._deblock_block_combo, str(filters.deblock_block))
        self._chroma_cb.setChecked(bool(filters.chroma_smooth_enabled))
        self._set_combo_data(self._chroma_strength_combo, filters.chroma_smooth_strength)

    def _geometry_source(self) -> tuple[Path | None, tuple[int, int]]:
        source_path = None
        dimensions = (0, 0)
        row = self._video_list.currentRow() if hasattr(self, "_video_list") else -1
        if 0 <= row < len(self._video_tracks):
            file_info, track, _color = self._video_tracks[row]
            source_path = file_info.path
            if file_info.video_tracks:
                stream_index = self._current_video_settings().stream_index
                vt = next((v for v in file_info.video_tracks if v.index == stream_index), file_info.video_tracks[0])
                dimensions = (int(vt.width or 0), int(vt.height or 0))

        elif self._file_info is not None:
            source_path = self._file_info.path
            if self._file_info.video_tracks:
                vt = self._file_info.video_tracks[0]
                dimensions = (int(vt.width or 0), int(vt.height or 0))

        return source_path, dimensions

    def _on_auto_crop_clicked(self) -> None:
        source_path, dimensions = self._geometry_source()

        if source_path is None or dimensions[0] <= 0 or dimensions[1] <= 0:
            self.log_message.emit("WARN", "Auto-crop impossible : aucune source vidéo ou dimensions introuvables.")
            return

        codec = str(self._codec_combo.currentData() or "libx265")
        copy_dv = bool(self._copy_dv_cb.isChecked())
        duration_s = self._duration_s

        from core.workflows.encode.runtime.crop_detector import detect_video_crop

        self.setCursor(QCursor(Qt.CursorShape.WaitCursor))
        try:
            crop_result = detect_video_crop(
                source_path,
                dimensions=dimensions,
                codec=codec,
                copy_dv=copy_dv,
                duration_s=duration_s,
                ffmpeg_bin=self._config.tool_ffmpeg,
                dovi_tool_bin=self._config.tool_dovi_tool,
                ffprobe_bin=self._workflow._ffprobe_bin_from_ffmpeg(self._config.tool_ffmpeg),
                stream_index=self._current_video_settings().stream_index,
            )
            top, bottom, left, right = crop_result
            if top == 0 and bottom == 0 and left == 0 and right == 0:
                self.log_message.emit(
                    "INFO",
                    translate_text(
                        "Auto-crop : aucune bande noire détectée ({width}×{height}).",
                        width=dimensions[0], height=dimensions[1],
                    ),
                )
                self._apply_crop_settings(VideoCropSettings(enabled=False, unit="px"))
            else:
                act_w = dimensions[0] - (left + right)
                act_h = dimensions[1] - (top + bottom)
                new_crop = VideoCropSettings(
                    enabled=True,
                    unit="px",
                    top=top,
                    bottom=bottom,
                    left=left,
                    right=right,
                    auto=False,
                )
                self._apply_crop_settings(new_crop)
                mult_desc = (
                    translate_text("multiple de 32 (NVENC+DV)")
                    if (is_nvenc_hevc(codec) and copy_dv)
                    else translate_text("multiple de 2")
                )
                self.log_message.emit(
                    "INFO",
                    translate_text(
                        "Auto-crop appliqué [{mode}] : Haut={top}px, Bas={bottom}px, Gauche={left}px, "
                        "Droite={right}px → Résolution active {width}×{height}",
                        mode=mult_desc, top=top, bottom=bottom, left=left, right=right, width=act_w, height=act_h,
                    ),
                )
            self._save_current_video_state()
            self._rebuild_preview()
        finally:
            self.unsetCursor()

    def confirm_dovi_geometry_alignment_if_needed(self, parent: QWidget | None = None) -> bool:
        """Géométrie Dolby Vision NVENC (``hevc_nvenc``, NVEncC) avant encodage.

        Bandes noires : recadrage aligné sur 32, appliqué dans l'onglet
        'Géométrie / Filtres'. Plein cadre dont l'image codée dépasserait le
        canevas UHD : recadrage proposé, ou encodeur Dolby Vision sans cette contrainte.
        """
        vs = self._current_video_settings()
        if not is_nvenc_hevc(vs.codec) or not getattr(vs, "copy_dv", False):
            return True

        source_path, dimensions = self._geometry_source()

        src_w, src_h = dimensions
        if src_w <= 0 or src_h <= 0 or source_path is None:
            return True

        from core.workflows.encode.runtime.dovi_geometry import align_nvenc_dovi_geometry

        l5_offsets = None
        try:
            l5_offsets = self._workflow._probe_dovi_l5_offsets(source_path, stream_index=vs.stream_index)
        except Exception:
            l5_offsets = None

        res = align_nvenc_dovi_geometry(vs, dimensions, l5_offsets=l5_offsets)
        if res.full_frame_crop:
            return self._confirm_dovi_full_frame_crop(res, dimensions, parent)

        # 1. Branche 1 : Recadrage requis
        if res.crop_offsets is not None:
            curr_crop = vs.crop
            curr_top = int(curr_crop.top or 0) if (curr_crop.enabled and not curr_crop.auto) else 0
            curr_bottom = int(curr_crop.bottom or 0) if (curr_crop.enabled and not curr_crop.auto) else 0
            curr_left = int(curr_crop.left or 0) if (curr_crop.enabled and not curr_crop.auto) else 0
            curr_right = int(curr_crop.right or 0) if (curr_crop.enabled and not curr_crop.auto) else 0

            req_crop = res.video.crop
            req_top = int(req_crop.top or 0)
            req_bottom = int(req_crop.bottom or 0)
            req_left = int(req_crop.left or 0)
            req_right = int(req_crop.right or 0)

            act_w = src_w - (req_left + req_right)
            act_h = src_h - (req_top + req_bottom)

            needs_alignment = (
                curr_crop.unit != "px"
                or curr_top != req_top
                or curr_bottom != req_bottom
                or curr_left != req_left
                or curr_right != req_right
            )
            if not needs_alignment:
                return True

            dlg = QMessageBox(parent or self)
            dlg.setIcon(QMessageBox.Icon.Information)
            dlg.setWindowTitle(translate_text("Alignement géométrique Dolby Vision (NVENC)"))
            dlg.setText(translate_text(
                "<h3>Alignement matériel requis pour Dolby Vision</h3>"
                "<p>Pour garantir la compatibilité Dolby Vision avec NVENC et éviter le basculement "
                "en SDR sur téléviseur ou box Android TV (lié à la fenêtre de conformité HEVC SPS), "
                "la résolution encodée doit être un <b>multiple de 32</b> pixels.</p>"
                "<p><b>Résolution recommandée :</b> {width} × {height} (multiple de 32)<br>"
                "<b>Recadrage calculé :</b> Haut: {top} px, Bas: {bottom} px, "
                "Gauche: {left} px, Droite: {right} px</p>"
                "<p>Souhaitez-vous appliquer automatiquement ce recadrage dans l'onglet 'Géométrie / Filtres' "
                "et continuer l'encodage ?</p>",
                width=act_w, height=act_h, top=req_top, bottom=req_bottom, left=req_left, right=req_right,
            ))
            apply_btn = dlg.addButton(translate_text("Appliquer et continuer"), QMessageBox.ButtonRole.AcceptRole)
            dlg.addButton(translate_text("Annuler"), QMessageBox.ButtonRole.RejectRole)
            dlg.setDefaultButton(apply_btn)
            dlg.exec()

            if dlg.clickedButton() == apply_btn:
                self._apply_crop_settings(res.video.crop)
                self._save_current_video_state()
                self._tabs.setCurrentIndex(2)  # Géométrie / Filtres
                self._rebuild_preview()
                return True
            else:
                self._tabs.setCurrentIndex(2)
                return False

        return True

    #: Encodeurs Dolby Vision sans débordement du canevas UHD, par ordre de préférence.
    _DOVI_FULL_FRAME_ENCODERS = ("libx265", "hevc_qsv", "hevc_vaapi", "hevc_amf")

    def _dovi_full_frame_alternatives(self) -> list[str]:
        """Encodeurs détectés et sélectionnables qui gardent un plein cadre UHD entier."""
        model = self._codec_combo.model()
        alternatives: list[str] = []
        for codec in self._DOVI_FULL_FRAME_ENCODERS:
            index = self._codec_combo.findData(codec)
            if index >= 0 and model.flags(model.index(index, 0)) & Qt.ItemFlag.ItemIsEnabled:
                alternatives.append(codec)
        return alternatives

    @staticmethod
    def _format_percent(value: float) -> str:
        """Pourcentage à une décimale, virgule décimale en français."""
        text = f"{value:.1f}"
        return text.replace(".", ",") if current_language() == "fra" else text

    def _confirm_dovi_full_frame_crop(
        self,
        res: NvencDoviGeometryResult,
        dimensions: tuple[int, int],
        parent: QWidget | None,
    ) -> bool:
        """Plein cadre NVENC + Dolby Vision : recadrer et continuer, ou annuler pour changer d'encodeur."""
        src_w, src_h = dimensions
        coded_w, coded_h = res.coded_dimensions or dimensions
        left, top, right, bottom = res.crop_offsets or (0, 0, 0, 0)
        out_w, out_h = src_w - left - right, src_h - top - bottom
        alternatives = self._dovi_full_frame_alternatives()
        labels = [self._codec_combo.itemText(self._codec_combo.findData(codec)) for codec in alternatives]

        text = translate_text(
            "<h3>Réencodage Dolby Vision plein cadre : limitation de NVENC</h3>"
            "<p>NVENC code l'image par blocs de 32 lignes : la source {src_w} × {src_h} devient "
            "{coded_w} × {coded_h} dans le flux HEVC. Au-delà de {canvas_w} × {canvas_h} codés, "
            "les téléviseurs et box Dolby Vision rejettent le flux (repli HDR10 ou image SDR délavée), "
            "que les lignes ajoutées soient masquées ou visibles.</p>"
            "<p><b>Recadrer à {out_w} × {out_h}</b> : {edges} retirés ({lost} % de l'image). "
            "Dolby Vision est conservé.</p>",
            src_w=src_w, src_h=src_h, coded_w=coded_w, coded_h=coded_h,
            canvas_w=DOVI_UHD_CANVAS[0], canvas_h=DOVI_UHD_CANVAS[1], out_w=out_w, out_h=out_h,
            edges=", ".join(
                translate_text(template, n=value)
                for template, value in (
                    ("{n} px en haut", top), ("{n} px en bas", bottom),
                    ("{n} px à gauche", left), ("{n} px à droite", right),
                )
                if value
            ),
            lost=self._format_percent(100 * (1 - (out_w * out_h) / (src_w * src_h))),
        )
        if alternatives:
            text += translate_text(
                "<p><b>Encodeur recommandé pour garder l'image entière</b> : {encoders} "
                "codent {src_w} × {src_h} sans débordement, avec Dolby Vision.</p>",
                encoders=", ".join(labels), src_w=src_w, src_h=src_h,
            )
        else:
            text += translate_text(
                "<p>Aucun autre encodeur Dolby Vision détecté (x265, QSV, VAAPI, AMF) : "
                "avec NVENC, seul le recadrage conserve Dolby Vision.</p>"
            )

        dlg = QMessageBox(parent or self)
        dlg.setIcon(QMessageBox.Icon.Warning)
        dlg.setWindowTitle(translate_text("Dolby Vision et NVENC : plein cadre"))
        dlg.setText(text)
        crop_btn = dlg.addButton(translate_text("Recadrer et continuer"), QMessageBox.ButtonRole.AcceptRole)
        cancel_btn = dlg.addButton(
            translate_text("Annuler et utiliser un autre codec") if alternatives else translate_text("Annuler"),
            QMessageBox.ButtonRole.RejectRole,
        )
        # Encodeur sans recadrage mis en avant ; le recadrage reste proposé.
        dlg.setDefaultButton(cancel_btn if alternatives else crop_btn)
        dlg.exec()

        if dlg.clickedButton() == crop_btn:
            self._apply_crop_settings(res.video.crop)
            self._save_current_video_state()
            self._tabs.setCurrentIndex(2)  # Géométrie / Filtres
            self._rebuild_preview()
            return True
        self._tabs.setCurrentIndex(1)  # Video : choix de l'encodeur
        return False

    def _current_video_settings(self) -> VideoEncodeSettings:
        video_source = self._file_info.path if self._file_info is not None else None
        stream_index = 0
        track_entry_id = self._current_video_entry_id
        selected_file_info: FileInfo | None = None
        selected_track: TrackEntry | None = None
        row = self._video_list.currentRow() if hasattr(self, "_video_list") else -1
        if 0 <= row < len(self._video_tracks):
            file_info, track, _color = self._video_tracks[row]
            video_source = file_info.path
            stream_index = int(track.mkv_tid)
            track_entry_id = self._video_entry_id(track)
            selected_file_info = file_info
            selected_track = track
        codec = self._codec_combo.currentData() or "libx265"
        rc_spec = self._current_rc_spec
        mode = QualityMode(rc_spec.family) if rc_spec is not None else QualityMode.CRF
        preset_data = self._preset_combo.currentData()
        # "" = preset « Aucun » (VAAPI) : valeur valide, distincte d'une liste vide.
        preset = self._default_preset(str(codec)) if preset_data is None else str(preset_data)
        # Débit invalide → -1 : ne pas le confondre avec le 0 illimité (VBR NVENC / NVEncC).
        try:
            bitrate = int(self._bitrate_edit.text())
        except ValueError:
            bitrate = -1
        try:
            size = int(self._size_edit.text())
        except ValueError:
            size = 0
        source_hdr = (
            self._hdr_type_for_entry(selected_file_info, selected_track)
            if selected_file_info is not None and selected_track is not None
            else HDRType.NONE
        )
        current_state = self._current_video_state()
        tonemap = self._tonemap_cb.isChecked()
        copy_dv, copy_hdr10plus = self._effective_dynamic_hdr_flags(
            current_state,
            source_hdr=source_hdr,
            target_codec=str(codec),
        )
        # Tone-mapping : sortie SDR, les cases HDR restent mémorisées mais inactives.
        generate_hdr10plus = self._generates_hdr10plus(str(codec))
        copy_dv, copy_hdr10plus = copy_dv and not tonemap, copy_hdr10plus and not tonemap and not generate_hdr10plus
        source_transfer = (
            self._transfer_for_entry(selected_file_info, selected_track)
            if selected_file_info is not None and selected_track is not None
            else ""
        )
        # Même règle que le lancement (``video_settings_from_state``) : aperçu et commandes identiques.
        inject_hdr_meta = effective_static_hdr_injection(
            {**current_state, "inject_hdr_meta": self._inject_hdr_cb.isChecked()},
            SourceVideoContext(hdr_type=source_hdr, transfer=source_transfer),
            codec=str(codec), tonemap=tonemap,
        )
        master_display, max_cll = (
            self._effective_static_hdr_fields(current_state, codec=str(codec))
            if inject_hdr_meta
            else ("", "")
        )
        base_only = bool(selected_track is not None and selected_track.bluray_base_only)
        return self._without_engine_in_copy(with_enhancement(VideoEncodeSettings(
            stream_index=stream_index,
            source_path=video_source,
            track_entry_id=track_entry_id,
            bluray_base_only=base_only,
            bluray_dolby_vision_pair=bool(selected_track is not None
                                          and selected_track.bluray_dolby_vision is not None),
            codec=codec,
            quality_mode=mode,
            rate_control=rc_spec.rc_id if rc_spec is not None else "",
            crf=self._crf_slider.value(),
            cq=self._cq_slider.value(),
            bitrate_kbps=bitrate,
            target_size_mb=size,
            preset=preset,
            extra_params=self._extra_params.text().strip(),
            bit_depth=self._bit_depth_combo.currentData() or "auto",
            source_bit_depth=self._video_source_bit_depth(selected_file_info, selected_track) if selected_file_info is not None and selected_track is not None else 0,
            source_codec=str(getattr(self._selected_video_track(), "codec", "") or ""),
            source_pix_fmt=self._video_source_pix_fmt(self._selected_video_track()),
            dovi_source_profile=(self._source_dovi_profile(self._selected_video_track())
                                 if codec != "copy" or generate_hdr10plus else ""),
            encoder_supports_10bit=self._codec_supports_10bit(str(codec)),
            resize=self._current_resize_settings(),
            crop=self._current_crop_settings(),
            filters=self._current_filter_settings(),
            interpolation=self._current_interpolation_settings(),
            restoration=self._current_restore_settings(),
            sharpness=self._current_sharpness_settings(),
            enhance=self._usable_enhance(self._chosen_enhance()),
            enhance_faces=self._usable_faces(self._chosen_enhance(), self._faces_wanted),
            inject_hdr_meta=inject_hdr_meta,
            master_display=master_display,
            max_cll=max_cll,
            bake_dovi_fel=None if base_only else self._bake_fel_choice,
            fel_device=self._fel_device_choice,
            fel_precision=self._fel_precision_choice,
            fel_hdr10plus=self._fel_hdr10plus_choice,
            static_hdr_light_level_source="manual" if static_hdr_field_manual(current_state, "max_cll") else "source",
            static_hdr_master_display_source=(
                "manual" if static_hdr_field_manual(current_state, "master_display") else "source"),
            static_hdr_metadata_source=str(current_state.get("static_hdr_metadata_source") or ""),
            static_hdr_metadata_confidence=str(current_state.get("static_hdr_metadata_confidence") or ""),
            static_hdr_metadata_analysis_mode=str(current_state.get("static_hdr_metadata_analysis_mode") or ""),
            static_hdr_metadata_analysis_request=str(current_state.get("static_hdr_metadata_analysis_request") or ""),
            copy_dv=copy_dv,
            copy_hdr10plus=copy_hdr10plus,
            generate_hdr10plus=generate_hdr10plus,
            dovi_profile="0" if base_only else self._dovi_profile_choice,
            source_color_transfer=source_transfer,
            tonemap_to_sdr=tonemap,
            tonemap_algorithm=self._tonemap_algo.currentData() or "hable",
        )))

    @staticmethod
    def _without_engine_in_copy(video: VideoEncodeSettings) -> VideoEncodeSettings:
        """Piste copiée : traitements du moteur mémorisés dans son état, jamais transmis à l'encodage."""
        if video.codec != "copy":
            return video
        return dataclasses.replace(
            video, interpolation=dataclasses.replace(video.interpolation, enabled=False),
            restoration=dataclasses.replace(video.restoration, enabled=False),
            sharpness=dataclasses.replace(video.sharpness, enabled=False), enhance=False, enhance_faces=False)

    def _video_settings_from_state(
        self,
        *,
        file_info: FileInfo,
        track: TrackEntry,
        state: dict[str, object],
    ) -> VideoEncodeSettings:
        return self._without_engine_in_copy(video_settings_from_state(
            {**state, "interpolation": self._usable_interpolation(state.get("interpolation")),
             "restoration": self._usable_restoration(state.get("restoration")),
             "sharpness": self._usable_sharpness(state.get("sharpness")),
             "enhance": self._usable_enhance(state.get("enhance")),
             "enhance_faces": self._usable_faces(state.get("enhance"), state.get("enhance_faces"),
                                                         file_info)},
            self._source_context(file_info, track),
            stream_index=int(track.mkv_tid),
            source_path=file_info.path,
            track_entry_id=self._video_entry_id(track),
            bluray_base_only=bool(track.bluray_base_only),
            env=self._encoder_environment(),
            bluray_dolby_vision_pair=track.bluray_dolby_vision is not None,
        ))

    @staticmethod
    def _state_int(state: dict[str, object], key: str, default: int) -> int:
        value = state.get(key, default)
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value)
        if isinstance(value, str):
            try:
                return int(value.strip())
            except ValueError:
                return default
        return default

    def _current_video_settings_list(self) -> list[VideoEncodeSettings]:
        self._save_current_video_state()
        settings: list[VideoEncodeSettings] = []
        template_state = (
            self._video_settings_by_entry_id.get(self._current_video_entry_id)
            if self._current_video_entry_id is not None
            else None
        )
        if template_state is None and self._video_settings_by_entry_id:
            template_state = next(iter(self._video_settings_by_entry_id.values()))
        if template_state is None and hasattr(self, "_codec_combo") and hasattr(self, "_copy_dv_cb"):
            template_state = self._current_video_state()

        for file_info, track, _color in self._video_tracks:
            entry_id = self._video_entry_id(track)
            state = self._video_settings_by_entry_id.get(entry_id)
            if state is None:
                if entry_id == self._current_video_entry_id:
                    settings.append(self._current_video_settings())
                    continue
                if self._should_propagate_global_state(template_state):
                    state = self._state_propagated_to_track(
                        info=file_info,
                        track=track,
                        template=template_state or {},
                    )
                else:
                    state = self._default_video_state_for_track(
                        info=file_info,
                        track=track,
                    )
                self._video_settings_by_entry_id[entry_id] = self._copy_video_state(state)
            settings.append(
                self._video_settings_from_state(
                    file_info=file_info,
                    track=track,
                    state=state,
                )
            )
        return settings

    def set_output_provider(self, provider: Callable[[], "Path | None"]) -> None:
        """
        Fournit un callable qui retourne le chemin de sortie courant (depuis RemuxPanel).
        Appelé par MainWindow après création des panneaux.
        """
        self._output_provider = provider

    def set_file_title_provider(self, provider: Callable[[], str]) -> None:
        """
        Fournit un callable qui retourne le titre de fichier courant (depuis RemuxPanel).
        Appelé par MainWindow après création des panneaux.
        """
        self._file_title_provider = provider

    def set_extra_attachments_provider(self, provider: Callable[[], list]) -> None:
        """
        Fournit un callable qui retourne les pièces jointes manuelles (depuis RemuxPanel).
        Appelé par MainWindow après création des panneaux.
        """
        self._extra_attachments_provider = provider

    def set_tmdb_cover_provider(self, provider: "Callable[[], tuple[str, str] | None]") -> None:
        """
        Fournit un callable qui retourne (url, filename) de la cover TMDB en attente,
        ou None si aucune. Appelé par MainWindow après création des panneaux.
        """
        self._tmdb_cover_provider = provider

    def set_tag_overrides_provider(self, provider: "Callable[[], dict | None]") -> None:
        """
        Fournit un callable qui retourne les balises MKV éditées (depuis RemuxPanel).
        Appelé par MainWindow après création des panneaux.
        """
        self._tag_overrides_provider = provider

    def set_chapters_provider(self, provider: "Callable[[], list | None]") -> None:
        """
        Fournit un callable qui retourne les chapter_overrides (depuis RemuxPanel).
        Appelé par MainWindow après création des panneaux.
        """
        self._chapters_provider = provider

    def set_mux_backend_provider(self, provider: Callable[[], str]) -> None:
        """Lie la preview encode au choix courant du panneau Remux."""
        self._mux_backend_provider = provider
        self._rebuild_preview()

    def refresh_command_preview(self) -> None:
        """Reconstruit publiquement la preview après un changement partagé."""
        self._rebuild_preview()

    def _on_file_size_changed(self, text: str) -> None:
        """Taille du fichier : une seule valeur, partagée par toutes les pistes vidéo."""
        if not self._loading_video_settings:
            for state in self._video_settings_by_entry_id.values():
                state["target_size_mb"] = text
        self._rebuild_preview()

    def _file_target_size_mb(self, video_tracks: list[VideoEncodeSettings]) -> int | None:
        """Taille du fichier (Mio) si une piste vidéo est en mode taille, sinon None."""
        if not any(v.codec != "copy" and v.quality_mode == QualityMode.SIZE for v in video_tracks):
            return None
        try:
            return int(self._size_edit.text())
        except ValueError:
            return 0  # saisie invalide : refusée par la validation

    def _current_config(self) -> EncodeConfig | None:
        if self._file_info is None:
            return None
        output = self._output_provider()
        if output is None:
            return None
        video_tracks = self._current_video_settings_list()
        if not video_tracks:
            return None
        target_size_mb = self._file_target_size_mb(video_tracks)
        if target_size_mb is not None:
            video_tracks = [
                dataclasses.replace(v, target_size_mb=target_size_mb) if v.quality_mode == QualityMode.SIZE else v
                for v in video_tracks
            ]
        primary_source = video_tracks[0].source_path or self._file_info.path
        return EncodeConfig(
            target_size_mb=target_size_mb,
            source=primary_source,
            output=output,
            video=video_tracks[0],
            video_tracks=video_tracks,
            audio_tracks=self._audio_table.current_audio_settings(),
            copy_subtitles=True,
            duration_s=self._job_duration_s(),
            copy_dv=video_tracks[0].copy_dv,
            copy_hdr10plus=video_tracks[0].copy_hdr10plus,
            dovi_profile=video_tracks[0].dovi_profile,
            work_dir=self._config.work_dir,
            file_title=self._file_title_provider(),
            extra_attachments=self._extra_attachments_provider(),
            tmdb_cover=self._tmdb_cover_provider(),
            tag_overrides=self._tag_overrides_provider(),
            chapter_overrides=self._chapters_provider(),
            mux_backend=str(
                self._mux_backend_provider() or self._config.matroska_mux_backend
            ),
        )

    def _on_add_audio_track(self) -> None:
        """Ouvre le popup de sélection pour ajouter une piste audio custom."""
        source_tracks = [t for t in self._audio_tracks_data if self._is_original_audio_source(t)]
        if not source_tracks:
            return
        dlg = _AudioSourceDialog(source_tracks, config=self._config, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        track = dlg.selected_track()
        if track is None:
            return
        template_entry = dlg.selected_track_entry()
        if template_entry is None:
            return
        new_entry_id = uuid4().hex
        self._audio_table.add_custom_row(
            track,
            dlg.selected_color(),
            dlg.selected_codec(),
            dlg.selected_bitrate(),
            dlg.selected_source_path(),
            track_entry_id=new_entry_id,
        )
        self.audio_track_add_requested.emit(
            template_entry,
            new_entry_id,
            dlg.selected_codec(),
            dlg.selected_bitrate(),
        )
        self.log_message.emit(
            "INFO",
            translate_text(
                "Piste audio ajoutée : #{index} {codec} {channels} → {target}",
                index=track.index,
                codec=track.codec.upper(),
                channels=track.channels_label,
                target=dlg.selected_codec(),
            ),
        )

    @staticmethod
    def _is_original_audio_source(track_tuple: tuple) -> bool:
        entry = track_tuple[3] if len(track_tuple) > 3 else None
        return not bool(getattr(entry, "is_new", False))

    def _runtime_busy(self) -> bool:
        """Opération globale ou aperçu en cours : le workflow garde ses outils et réglages."""
        return bool(getattr(self, "_operation_running", False)) or self.is_preview_running()

    def _apply_deferred_runtime_settings(self) -> None:
        """Fin d'une opération ou d'un aperçu : réglages enregistrés et détection matérielle en attente."""
        if getattr(self, "_closing", False) or self._runtime_busy():
            return
        if getattr(self, "_runtime_refresh_pending", False):
            self.refresh_runtime_settings()
        pending_tools = self.__dict__.pop("_pending_tool_refresh", {})
        if "nvencc" in pending_tools:
            self.refresh_nvencc_tool()
        if "rife" in pending_tools:
            self.refresh_rife_tool()
        if "trt" in pending_tools:
            self.set_trt_plugin(str(pending_tools["trt"] or ""))
        pending_hw = self.__dict__.pop("_pending_hw_result", None)
        if pending_hw is not None:
            self._on_hw_detected(*pending_hw)

    def refresh_runtime_settings(self) -> None:
        if getattr(self, "_closing", False):
            return
        if self._runtime_busy():
            # Le traitement ou l'aperçu en cours garde ses outils : réglages appliqués à sa fin.
            self._runtime_refresh_pending = True
            return
        self._runtime_refresh_pending = False
        self._audio_table.refresh_runtime_settings()
        self._workflow.set_ffprobe_bin(getattr(self._config, "tool_ffprobe", None) or None)
        self._workflow.set_ffmpeg_threads(self._config.ffmpeg_threads)
        self._workflow.set_x265_frame_threads(getattr(self._config, "x265_frame_threads", 0))
        self._workflow.set_max_parallel_video_encodes(self._config.max_parallel_video_encodes)
        self._workflow.set_ram_buffer_threshold_pct(self._config.ram_buffer_threshold_pct)
        self._workflow.set_mediainfo_bin(self._config.tool_mediainfo)
        self._workflow.set_metadata_tools(self._config.tool_dovi_tool, self._config.tool_hdr10plus)
        self._workflow.set_rife_bin(getattr(self._config, "tool_muxiveo_rife", None) or None)
        self._sync_interpolation_availability()
        # FFmpeg ou NVEncC changés : encodeurs disponibles (et FFmpeg matériel) détectés à nouveau.
        detection_tools = (self._config.tool_ffmpeg, getattr(self._config, "tool_nvencc", None) or None)
        if detection_tools != getattr(self, "_detection_tools", detection_tools):
            self._workflow.set_ffmpeg(self._config.tool_ffmpeg)
            self._workflow.set_nvencc_bin(detection_tools[1])
            self._executor.submit(self._detect_hw_encoders)
        self._detection_tools = detection_tools
        self._workflow.set_generate_nfo(self._config.generate_nfo)
        self._workflow.set_regenerate_statistics(getattr(self._config, "matroska_regenerate_statistics", True))
        self._workflow.set_sync_rewrite_enabled(self._config.sync_rewrite_enabled)
        self._workflow.set_sync_rewrite_audio_bitrates(
            aac_bitrate_per_channel_kbps=self._config.aac_bitrate_per_channel_kbps,
            eac3_bitrate_per_channel_kbps=self._config.eac3_bitrate_per_channel_kbps,
        )
        self._rebuild_preview()

    def _copy_command(self) -> None:
        from PySide6.QtWidgets import QApplication
        if self._command_dirty:
            self._command_copy_pending = True
            if self._command_timer.isActive():
                self._command_timer.stop()
                self._start_command_preview()
            return
        text = self._cmd_preview.toPlainText()
        if text:
            QApplication.clipboard().setText(text)

    def closeEvent(self, event) -> None:
        if not hasattr(self, "_shutdown"):
            self._closing = True
            self.setEnabled(False)
            self._command_timer.stop()
            self._shutdown = Shutdown(
                executors=(self._command_executor, self._hdr_meta_executor, self._executor),
                tasks=(self._preview_signals,),
            )
        if defer_close(self, event, ready=self._shutdown.done.is_set()):
            return
        try:
            EncodeWorkflow.cleanup_preview_dir(self._config.work_dir)
        except Exception:
            pass
        super().closeEvent(event)
