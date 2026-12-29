"""
ui/main_window.py — Fenêtre principale de Muxiveo.

Architecture :
    ┌────────────────────────────────────────────────────────────┐
    │  MainWindow (QMainWindow)                               │
    │  ┌──────────┬────────────────────────────────────────┐  │
    │  │ Sidebar  │  QStackedWidget                        │  │
    │  │          │   └─ Pages à défilement interne       │  │
    │  │          │      ─ DashboardPage      (index 0)    │  │
    │  │          │      ─ MergeDoviPanel     (index 1)    │  │
    │  │          │      ─ EncodePanel        (index 2)    │  │
    │  │          │      ─ RemuxPanel         (index 3)    │  │
    │  │          │      ─ SettingsPanel      (index 5)    │  │
    │  └──────────┴────────────────────────────────────────┘  │
    │  ┌────────────────────────────────────────────────────┐  │
    │  │ Action bar globale : état, progression, exécuter, │  │
    │  │ annuler                                            │  │
    │  └────────────────────────────────────────────────────┘  │
    │  ┌────────────────────────────────────────────────────┐  │
    │  │ LogPanel global (INFO / OK / WARN / ERROR)        │  │
    │  └────────────────────────────────────────────────────┘  │
    └────────────────────────────────────────────────────────────┘

Liaisons principales :
    - la sidebar pilote l'index du QStackedWidget
    - MergeDoviPanel / EncodePanel / RemuxPanel poussent leurs logs vers LogPanel
    - RemuxPanel partage ses pistes et métadonnées de sortie avec EncodePanel
    - SettingsPanel notifie MainWindow quand la configuration est sauvegardée

Signal exposé :
    MainWindow.log_requested(level: str, message: str)
        → point d'entrée global pour envoyer un log vers l'interface
"""

from __future__ import annotations

import copy
import html
import json
import re
import shutil
import subprocess
import threading
import time
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from functools import partial
from typing import Callable, TYPE_CHECKING, cast

from PySide6.QtCore import QEvent, QObject, QSize, Qt, Signal, QTimer, QUrl
from PySide6.QtGui import (
    QColor, QGuiApplication, QPainter, QPen,
)
from PySide6.QtWidgets import (
    QApplication, QCheckBox,
    QDialog, QFrame, QHBoxLayout, QLabel, QMainWindow, QMenu, QMessageBox,
    QProgressDialog, QPushButton, QScrollArea, QSizePolicy,
    QSplitter, QStackedWidget, QVBoxLayout, QWidget,
)

from core.config import AppConfig, write_ini_settings
from core.bluray_p7.progress import progress_label as bluray_progress_label
from core.matroska.progress import native_mux_progress_label
from core.bluray import discover_titles, find_disc_root
from core.file_types import is_accepted
from core.i18n import apply_translations, install_qt_translations, set_current_language, translate_text
from core.logging import LogLevel, VerboseFileLogger, parse_log_level
from core.runner import TaskSignals, _PCT_SENTINEL
from core.subprocess_utils import subprocess_text_kwargs
from core.tool_versions import ToolVersionReport
from core.update_check import (
    UPDATE_CHECK_TIMEOUT_S,
    UpdateInfo,
    UpdateCheckError,
    query_latest_release,
    normalize_update_channel,
)
from core.update_install import (
    InstallKind,
    apply_update,
    can_self_update,
    collect_update_results,
    mark_update_results_reported,
    start_update_cleanup,
    detect_install_kind,
    download_update,
    manual_update_hint,
    self_install_blocker,
)
from core.version import (
    APP_BUILD_VERSION, APP_DONATION_URL, APP_IS_UNSTABLE_BUILD,
    APP_VERSION_LABEL, WRITING_APPLICATION_TAG,
)
from core.workdir import RetainedProcessWorkDir
from core.workflows.encode.backends import backend_id_for_codec
from core.workflows.encode.interpolation import parse_rife_progress
from core.output_commit import OutputRefusedError
from core.workflows.encode import EncodeError, HardwareEncoderDetector
from core.workflows.encode.runtime.storage_guard import format_bytes
from core.workflows.encode.vulkan import detect_vulkan
from core.workflows.common.sync_rewrite import SYNC_REWRITE_STAGE_PREFIX
from core.workflows.remux_models import RemuxError
from ui.confirm import confirm_close_while_running, confirm_output, destination_changed_message
from ui.shutdown import Shutdown, defer_close
from ui.panels.encode_panel import EncodePanel
from ui.panels.encode_panel.theme import (
    _FRAME_RE,
    EtaTracker,
    _fmt_eta,
    ffmpeg_progress_seconds,
)
from core.workflows.encode.progress_tracking import (
    EncodeProgressTracker,
    ProgressSnapshot,
    parse_encode_internal_progress as _parse_encode_internal_progress,
)
from ui.panels.merge_dovi_panel import MergeDoviPanel
from ui.panels.remux_panel import RemuxPanel
from ui.panels.hdr_studio import HdrStudio
from ui.panels.subtitle_studio import SubtitleStudio
from ui.panels.hybrid_studio import HybridStudio
from ui.panels.settings_panel import SettingsPanel
from ui.dialogs.update_dialog import UpdateDialog, install_unavailable_reason
from ui.panels.extensions_panel import ExtensionsPanel
from ui.plugin_controller import (
    FelPluginController,
    OcrPluginController,
    NvenccController,
    PluginController,
    RifePluginController,
    TrtPluginController,
)
from ui.operation_bar import OperationBar, OperationState
from ui.operation_summary import media_operation_summary
from ui.tool_admission import ToolAdmission
from ui.styles import workflow_icon
from ui.widgets.log_panel import LogPanel, split_log_source
from ui.desktop import open_external
from ui.design_system import DesignSystem, colors as _Colors, font_px as _font_px, scale as _scale

if TYPE_CHECKING:
    from core.workflows.encode.models import EncodeConfig
    from core.workflows.remux_models import RemuxConfig
    from ui.panels.remux_panel.models import CueEditRequest


# ---------------------------------------------------------------------------
# Niveaux de log
# ---------------------------------------------------------------------------


def _level_color(level: LogLevel) -> str:
    if level == LogLevel.OK:
        return _Colors.LOG_OK
    if level == LogLevel.WARN:
        return _Colors.LOG_WARN
    if level == LogLevel.ERROR:
        return _Colors.LOG_ERROR
    return _Colors.LOG_INFO

_LEVEL_LABELS: dict[LogLevel, str] = {
    LogLevel.INFO:  " INFO ",
    LogLevel.OK:    "  OK  ",
    LogLevel.WARN:  " WARN ",
    LogLevel.ERROR: " ERR  ",
}

_ENCODE_STAGE_PREFIXES: tuple[str, ...] = (
    "Extraction HEVC source",
    "Extraction HEVC annexB",
    "Extraction RPU Dolby Vision",
    "Réalignement RPU Dolby Vision",
    "Extraction métadonnées HDR10+",
    "Conversion P5 → P8",
    "Conversion P7 FEL → P8.1",
    "Conversion P7 MEL → P8.1",
    "Encodage vidéo",
    "Encodage NVEncC",
    "Injection métadonnées HDR10+",
    "Injection RPU Dolby Vision",
    "Encapsulation vidéo injectée",
    "Reconstitution finale",
    "Injection balises MKV",
    "Écriture balises MKV",
)

# Étapes pilotées par des outils sans progression ffmpeg parsable
# (dovi_tool, hdr10plus_tool, patch EBML…). Pendant ces étapes, on
# anime la barre en mode indéterminé pour montrer que ça travaille.
_ENCODE_INDETERMINATE_STAGE_PREFIXES: tuple[str, ...] = (
    "Extraction RPU Dolby Vision",
    "Réalignement RPU Dolby Vision",
    "Extraction métadonnées HDR10+",
    "Conversion P5 → P8",
    "Conversion P7 FEL → P8.1",
    "Conversion P7 MEL → P8.1",
    "Injection métadonnées HDR10+",
    "Injection RPU Dolby Vision",
    "Injection balises MKV",
    "Écriture balises MKV",
)


def _is_encode_indeterminate_stage(line: str) -> bool:
    return any(line.startswith(prefix) for prefix in _ENCODE_INDETERMINATE_STAGE_PREFIXES)

_ENCODE_PROGRESS_NOISE_PREFIXES: tuple[str, ...] = (
    "frame=",
    "fps=",
    "stream_",
    "bitrate=",
    "total_size=",
    "out_time=",
    "out_time_ms=",
    "out_time_us=",
    "dup_frames=",
    "drop_frames=",
    "speed=",
    "progress=",
)

# Lignes informatives bruyantes ffmpeg (banner, listing streams, chapitres,
# metadata side-data) qu'on n'affiche PAS dans le LogPanel UI mais qu'on
# laisse passer au verbose file logger via _capture_verbose_progress_line.
# Sans ce filtre, charger un MKV avec 45 sous-titres pollue l'UI de
# centaines de lignes "Stream #0:N(xxx): Subtitle: ..." à chaque appel
# ffmpeg (extract annexB, encode, remux final, etc.).
_FFMPEG_INFO_PREFIXES: tuple[str, ...] = (
    "ffmpeg version ",
    "  built with ",
    "  configuration: ",
    "  libavutil",
    "  libavcodec",
    "  libavformat",
    "  libavdevice",
    "  libavfilter",
    "  libswscale",
    "  libswresample",
    "  libpostproc",
    "Input #",
    "Output #",
    "Stream mapping:",
    "Press [q] to stop",
    "  Stream #",
    "  Duration:",
    "  Metadata:",
    "  Chapters:",
    "    Chapter #",
    "    Stream #",
    "    Metadata:",
    "      Metadata:",
    "      Side data:",
    "        ",
    "      title           :",
    "      encoder         :",
    "      creation_time   :",
    "      Source          :",
    "[matroska,",
    "[mov,",
    "[mp4 @",
    "[hevc @",
    "[h264 @",
    "Consider increasing the value for the 'analyzeduration'",
)


def _is_ffmpeg_info_noise(line: str) -> bool:
    """Vrai pour les lignes ffmpeg purement informatives (banner, streams,
    metadata side-data) qu'on ne veut pas afficher dans le LogPanel UI.

    Ne filtre PAS les warnings/errors réels (lignes ne matchant aucun préfixe
    sont laissées passer au LogPanel pour visibilité utilisateur).
    """
    return any(line.startswith(prefix) for prefix in _FFMPEG_INFO_PREFIXES)


# libx265 compilé avec libvmaf sans ses modèles (hôte sans libvmaf) : deux messages par image, sans
# effet sur l'encodage, écrits par plusieurs fils à la fois (lignes déchirées : « son »,
# « ing model file: … », « problem loadlibvmaf ERROR … »).
_LIBVMAF_NOISE_RE = re.compile(r"libvmaf|vmaf_v\d|model file:|read model from path|problem load", re.IGNORECASE)
_LIBVMAF_NOISE_TEMPLATE = (
    'problem loading model file: libvmaf ERROR could not read model from path: '
    '"/usr/local/share/model/vmaf_v0.6.1.json"'
)


# Diagnostic de FFmpeg (« [libx265 @ 0x…] Unknown option: libvmaf. ») : jamais du bruit, libvmaf écrit
# ses messages sans ce préfixe.
_FFMPEG_LOG_CONTEXT_RE = re.compile(r"^\[[^\]]+ @ (?:0x)?[0-9A-Fa-f]+\]")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")  # couleurs forcées (AV_LOG_FORCE_COLOR)


def _is_libvmaf_noise(line: str) -> bool:
    """Bruit libvmaf de libx265, fragments de lignes déchirées compris (morceau court du message)."""
    text = _ANSI_ESCAPE_RE.sub("", line).strip()
    if not text or _FFMPEG_LOG_CONTEXT_RE.match(text):
        return False
    return bool(_LIBVMAF_NOISE_RE.search(text)) or (len(text) <= 16 and text in _LIBVMAF_NOISE_TEMPLATE)


def _encode_uses_nvencc(encode_config: object) -> bool:
    """Encodage vidéo par NVEncC : ni libx265 ni son bruit libvmaf (ses lignes VMAF sont les siennes)."""
    codec = str(getattr(getattr(encode_config, "video", None), "codec", "") or "").strip().lower()
    return bool(codec) and backend_id_for_codec(codec) == "nvencc"
# Hauteur réservée au cadre/titre de fenêtre dans la zone utile de l'écran.
_WINDOW_FRAME_MARGIN_PX = 40
_STEP_PROGRESS_RE = re.compile(r"^STEP\s+\d+\s*-\s*(.+)$")


def _is_encode_stage_message(line: str) -> bool:
    return any(line.startswith(prefix) for prefix in _ENCODE_STAGE_PREFIXES)


def _is_encode_progress_noise(line: str) -> bool:
    return any(line.startswith(prefix) for prefix in _ENCODE_PROGRESS_NOISE_PREFIXES)


def _parse_sync_rewrite_stage_progress(line: str) -> tuple[str, str] | None:
    if not line.startswith(SYNC_REWRITE_STAGE_PREFIX):
        return None
    payload = line[len(SYNC_REWRITE_STAGE_PREFIX):].strip()
    if not payload:
        return None
    try:
        obj = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    track_type = str(obj.get("track_type") or "").strip().lower()
    name = " ".join(str(obj.get("name") or "").split())
    if track_type not in {"audio", "subtitle"} or not name:
        return None
    return track_type, name


def _sync_rewrite_stage_label(track_type: str, name: str) -> str:
    if track_type == "audio":
        return translate_text("Synchro piste audio {name}", name=name)
    return translate_text("Synchro sous-titre {name}", name=name)


def _config_file_logging_enabled(config: object) -> bool:
    if hasattr(config, "enable_file_logging"):
        return bool(getattr(config, "enable_file_logging", False))
    return bool(getattr(config, "verbose_file_logging", False))


def _config_file_logging_level(config: object) -> str:
    if hasattr(config, "file_logging_level"):
        raw = str(getattr(config, "file_logging_level", "")).strip().lower()
        if raw in {"standard", "verbose"}:
            return raw
        return "standard"
    return "verbose" if bool(getattr(config, "verbose_file_logging", False)) else "standard"


def _config_file_logging_is_verbose(config: object) -> bool:
    return _config_file_logging_enabled(config) and _config_file_logging_level(config) == "verbose"


def _ensure_verbose_file_logger(window: object) -> VerboseFileLogger:
    logger = getattr(window, "_verbose_file_logger", None)
    if isinstance(logger, VerboseFileLogger):
        logger.configure(
            app_data_dir=Path(getattr(window, "_config").app_data_dir),
            verbose_log_dir=getattr(getattr(window, "_config"), "verbose_log_dir", None),
            enabled=_config_file_logging_enabled(getattr(window, "_config")),
        )
        return logger

    def _on_write_error() -> None:
        log_panel = getattr(window, "_log_panel", None)
        if log_panel is not None:
            log_panel.log(
                "Impossible d'écrire le fichier de logging.",
                LogLevel.WARN,
            )

    logger = VerboseFileLogger(
        app_data_dir=Path(getattr(window, "_config").app_data_dir),
        verbose_log_dir=getattr(getattr(window, "_config"), "verbose_log_dir", None),
        enabled=_config_file_logging_enabled(getattr(window, "_config")),
        on_write_error=_on_write_error,
    )
    setattr(window, "_verbose_file_logger", logger)
    return logger


# ---------------------------------------------------------------------------
# LogPanel
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Page placeholder (remplacée en Phase 2 par des pages réelles)
# ---------------------------------------------------------------------------

class _PlaceholderPage(QWidget):
    def __init__(self, title: str, icon: str, description: str) -> None:
        super().__init__()
        self.setStyleSheet(f"background: {_Colors.BG_DEEP};")
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(_scale(16))

        icon_lbl = QLabel(icon)
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_lbl.setStyleSheet(f"font-size: {_font_px(48)}px; color: {_Colors.TEXT_DIM}; background: transparent;")
        layout.addWidget(icon_lbl)

        title_lbl = QLabel(title)
        title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title_lbl.setStyleSheet(f"""
            font-size: {_font_px(18)}px;
            font-weight: 700;
            color: {_Colors.TEXT_PRI};
            background: transparent;
            letter-spacing: {_scale(1)}px;
        """)
        layout.addWidget(title_lbl)

        desc_lbl = QLabel(description)
        desc_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        desc_lbl.setWordWrap(True)
        desc_lbl.setMaximumWidth(_scale(400))
        desc_lbl.setStyleSheet(f"color: {_Colors.TEXT_SEC}; font-size: {_font_px(12)}px; background: transparent;")
        layout.addWidget(desc_lbl)


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

class _ClickableBadge(QLabel):
    """Badge de tableau de bord cliquable (extensions : interpolation, accélération NVIDIA)."""

    clicked = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class DashboardPage(QWidget):
    """Page d'accueil — résumé des outils disponibles et raccourcis."""

    _hw_detected = Signal(object)   # set[str] — encodeurs HW disponibles
    # (binaire FFmpeg, VulkanCapability) : sonde du thread de détection.
    _vulkan_detected = Signal(str, object)
    # Réémis depuis le thread principal (après le câblage de la fenêtre) vers les panneaux.
    vulkan_ready = Signal(str, object)
    # GpuAcceleration : flux optique NVIDIA (badge informatif) et TensorRT, sondés en une fois.
    _accel_detected = Signal(object)
    # TrtCapability : compatibilité de l'accélération NVIDIA (TensorRT), pour le contrôleur d'extension.
    trt_capability = Signal(object)
    trt_badge_clicked = Signal()
    rife_badge_clicked = Signal()       # badge muxiveo-rife → page Extensions
    _sw_detected = Signal(object)   # dict[str, bool] — encodeurs logiciels/audio
    # dict[str, ToolVersionReport] — versions des outils (sondes du thread de détection).
    _tool_versions_detected = Signal(object)

    # codec_id → (label affiché, badge QLabel) pour mise à jour async
    _HW_VIDEO: list[tuple[str, str]] = [
        ("hevc_nvenc", "NVENC·HEVC"), ("hevc_amf", "AMF·HEVC"), ("hevc_vaapi", "VAAPI·HEVC"), ("hevc_qsv", "QSV·HEVC"),
        ("h264_nvenc", "NVENC·H264"), ("h264_amf", "AMF·H264"), ("h264_vaapi", "VAAPI·H264"), ("h264_qsv", "QSV·H264"),
        ("av1_nvenc",  "NVENC·AV1"),  ("av1_amf",  "AMF·AV1"),  ("av1_vaapi",  "VAAPI·AV1"),  ("av1_qsv",  "QSV·AV1"),
    ]
    # Encodeurs NVEncC (rigaya) — wrapper standalone NVIDIA. Affichés sur une
    # ligne distincte pour bien indiquer qu'ils utilisent un binaire séparé.
    _HW_VIDEO_NVENCC: list[tuple[str, str]] = [
        ("nvencc_hevc", "NVEncC·HEVC"),
        ("nvencc_h264", "NVEncC·H264"),
        ("nvencc_av1",  "NVEncC·AV1"),
    ]
    _SW_VIDEO: list[tuple[str, str]] = [
        ("libx265", "x265"), ("libx264", "x264"), ("libsvtav1", "SVT-AV1"),
    ]
    _AUDIO: list[tuple[str, str]] = [
        ("aac", "AAC"), ("eac3", "EAC-3"), ("flac", "FLAC"), ("ac3", "AC-3"), ("libopus", "Opus"),
    ]

    def __init__(self, config: AppConfig, log: Callable[[str, LogLevel], None]) -> None:
        super().__init__()
        self._config = config
        self._log = log
        self._hw_badges: dict[str, tuple[QLabel, str]] = {}   # codec_id → (badge, label)
        self._sw_badges: dict[str, tuple[QLabel, str]] = {}   # codec_id → (badge, label)
        self._executor = ThreadPoolExecutor(max_workers=1)
        self._hw_detected.connect(self._on_hw_detected, Qt.ConnectionType.QueuedConnection)
        self._sw_detected.connect(self._on_sw_detected, Qt.ConnectionType.QueuedConnection)
        self._vulkan_detected.connect(self._on_vulkan_detected, Qt.ConnectionType.QueuedConnection)
        self._accel_detected.connect(self._on_accel_detected, Qt.ConnectionType.QueuedConnection)
        self._tool_versions_detected.connect(self._on_tool_versions_detected, Qt.ConnectionType.QueuedConnection)
        # Badges « Outils disponibles » : info-bulle = version et provenance (diagnostic).
        self._tool_badges: dict[str, QLabel] = {}
        self._tool_base_tooltips: dict[str, str] = {}
        self._tool_reports: dict[str, ToolVersionReport] = {}
        self._vulkan_badge: QLabel | None = None
        self._nvof_badge: QLabel | None = None
        self._trt_badge: _ClickableBadge | None = None
        self._rife_badge: _ClickableBadge | None = None
        self._build_ui()
        self._start_hw_detection()

    def _build_ui(self) -> None:
        self.setStyleSheet(f"background: {_Colors.BG_DEEP};")
        root = QVBoxLayout(self)
        root.setContentsMargins(_scale(32), _scale(32), _scale(32), _scale(32))
        root.setSpacing(_scale(24))
        root.setAlignment(Qt.AlignmentFlag.AlignTop)

        # Titre
        title = QLabel("Muxiveo")
        title.setStyleSheet(f"""
            font-size: {_font_px(26)}px;
            font-weight: 800;
            color: {_Colors.TEXT_PRI};
            background: transparent;
            letter-spacing: -{_scale(1)}px;
        """)
        root.addWidget(title)

        subtitle = QLabel("Manipulation, encodage et injection de métadonnées HDR")
        subtitle.setStyleSheet(f"color: {_Colors.TEXT_SEC}; font-size: {_font_px(13)}px; background: transparent;")
        root.addWidget(subtitle)

        # Séparateur
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {_Colors.BORDER};")
        root.addWidget(sep)

        # Statut des outils
        status_title = QLabel("Outils disponibles")
        status_title.setStyleSheet(f"""
            font-size: {_font_px(11)}px;
            font-weight: 700;
            color: {_Colors.TEXT_DIM};
            letter-spacing: {_scale(2)}px;
            background: transparent;
        """)
        root.addWidget(status_title)

        tools_grid = QWidget()
        tools_grid.setStyleSheet("background: transparent;")
        grid_layout = QHBoxLayout(tools_grid)
        grid_layout.setContentsMargins(0, 0, 0, 0)
        grid_layout.setSpacing(_scale(8))
        grid_layout.setAlignment(Qt.AlignmentFlag.AlignLeft)

        availability = self._config.all_tools_available()
        self._tool_badges = {}
        self._tool_base_tooltips = {}
        for tool_name, available in availability.items():
            if tool_name == "muxiveo-rife":
                # Moteur vidéo MVO (extension mvo-rife) : badge cliquable vers la page Extensions.
                self._rife_badge = _ClickableBadge()
                self._rife_badge.clicked.connect(self.rife_badge_clicked.emit)
                badge = self._make_tool_badge(tool_name, available, self._rife_badge)
                self._tool_base_tooltips[tool_name] = translate_text(
                    "Moteur vidéo MVO (débruitage, interpolation) : page Extensions."
                )
            else:
                badge = self._make_tool_badge(tool_name, available)
            self._tool_badges[tool_name] = badge
            grid_layout.addWidget(badge)
        # Outils embarqués : version lue dans le manifeste, sans lancer de processus ;
        # outils système : version complétée par la détection asynchrone.
        self._tool_reports = self._config.tool_version_reports(probe=False)
        self._apply_tool_tooltips()
        tools_grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        tools_grid.customContextMenuRequested.connect(
            lambda pos, grid=tools_grid: self._show_tools_menu(grid.mapToGlobal(pos))
        )

        root.addWidget(tools_grid)

        # Vérification manuelle
        check_btn = QPushButton("↻  Vérifier les outils")
        check_btn.setFixedWidth(_scale(200))
        check_btn.setFixedHeight(_scale(34))
        check_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        check_btn.setStyleSheet(f"""
            QPushButton {{
                background: {_Colors.BG_CARD};
                color: {_Colors.TEXT_SEC};
                border: 1px solid {_Colors.BORDER};
                border-radius: {_scale(6)}px;
                font-size: {_font_px(12)}px;
                font-weight: 600;
                padding: 0 {_scale(16)}px;
            }}
            QPushButton:hover {{
                background: {_Colors.BG_HOVER};
                color: {_Colors.TEXT_PRI};
                border-color: {_Colors.BORDER_LT};
            }}
            QPushButton:pressed {{
                background: {_Colors.BG_ACTIVE};
            }}
        """)
        check_btn.clicked.connect(self._check_tools)
        root.addWidget(check_btn)

        self._build_encoder_section(root)

        root.addStretch()

        # Infos de chemins
        paths_title = QLabel("Chemins configurés")
        paths_title.setStyleSheet(f"""
            font-size: {_font_px(11)}px;
            font-weight: 700;
            color: {_Colors.TEXT_DIM};
            letter-spacing: {_scale(2)}px;
            background: transparent;
        """)
        root.addWidget(paths_title)

        for label, value in [
            ("Dossier travail", self._config.work_dir),
            ("Dossier sortie",  self._config.output_dir),
            ("App data",        self._config.app_data_dir),
        ]:
            row = QWidget()
            row.setStyleSheet("background: transparent;")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(_scale(12))

            key_lbl = QLabel(label)
            key_lbl.setFixedWidth(_scale(110))
            key_lbl.setStyleSheet(
                f"color: {_Colors.TEXT_SEC}; font-size: {_font_px(11)}px; background: transparent;"
            )

            val_lbl = QLabel(str(value))
            val_lbl.setStyleSheet(f"""
                color: {_Colors.TEXT_DIM};
                font-size: {_font_px(11)}px;
                font-family: 'JetBrains Mono', monospace;
                background: transparent;
            """)
            rl.addWidget(key_lbl)
            rl.addWidget(val_lbl)
            rl.addStretch()
            root.addWidget(row)

    @staticmethod
    def _tool_tooltip(report: ToolVersionReport) -> str:
        """Info-bulle d'un outil : version, emplacement et provenance."""
        if report.path is None:
            return translate_text("{name} : introuvable", name=report.name)
        lines = [translate_text("Version : {version}", version=report.version or translate_text("inconnue"))]
        if report.libraries:
            lines.append(", ".join(f"{name} {version}" for name, version in sorted(report.libraries.items())))
        lines.append(translate_text("Emplacement : {path}", path=report.path))
        if report.bundled:
            origin = ", ".join(part for part in (report.release, report.published) if part)
            lines.append(translate_text("Provenance : outil embarqué ({origin})", origin=origin or "?"))
        else:
            lines.append(translate_text("Provenance : outil du système"))
        return "\n".join(lines)

    def _apply_tool_tooltips(self) -> None:
        for name, badge in self._tool_badges.items():
            report = self._tool_reports.get(name)
            parts = [self._tool_base_tooltips.get(name, "")]
            if report is not None:
                parts.append(self._tool_tooltip(report))
            badge.setToolTip("\n".join(part for part in parts if part))

    @staticmethod
    def _probe_tool_versions(config: AppConfig) -> dict[str, ToolVersionReport]:
        """Thread worker : versions des outils (``-version`` / ``--version`` des outils système)."""
        return config.tool_version_reports(probe=True)

    def _run_tool_versions(self) -> None:
        self._tool_versions_detected.emit(self._probe_tool_versions(self._config))

    def _on_tool_versions_detected(self, reports: dict[str, ToolVersionReport]) -> None:
        """Slot Qt (thread principal) : info-bulles complétées par les versions sondées."""
        self._tool_reports.update(reports)
        self._apply_tool_tooltips()

    def tool_versions_text(self) -> str:
        """Versions des outils, une ligne chacun (rapport de bug)."""
        return "\n".join(
            f"{name} : {report.label(translate_text)}" for name, report in self._tool_reports.items()
        )

    def _show_tools_menu(self, global_pos) -> None:
        menu = QMenu(self)
        copy = menu.addAction(translate_text("Copier les versions des outils"))
        copy.triggered.connect(self._copy_tool_versions)
        menu.exec(global_pos)

    def _copy_tool_versions(self) -> None:
        QGuiApplication.clipboard().setText(self.tool_versions_text())
        self._log(translate_text("Versions des outils copiées dans le presse-papiers."), LogLevel.INFO)

    def _make_tool_badge(self, name: str, available: bool, lbl: QLabel | None = None) -> QLabel:
        color  = _Colors.LOG_OK  if available else _Colors.LOG_ERROR
        bg     = _Colors.BADGE_OK_BG if available else _Colors.BADGE_ERROR_BG
        border = _Colors.BADGE_OK_BORDER if available else _Colors.BADGE_ERROR_BORDER
        symbol = "●"             if available else "○"
        lbl = lbl if lbl is not None else QLabel()
        lbl.setText(f" {symbol}  {name} ")
        lbl.setStyleSheet(f"""
            QLabel {{
                background: {bg};
                color: {color};
                border: 1px solid {border};
                border-radius: {_scale(4)}px;
                font-size: {_font_px(11)}px;
                font-family: 'JetBrains Mono', monospace;
                padding: {_scale(3)}px {_scale(8)}px;
            }}
        """)
        return lbl

    # ------------------------------------------------------------------
    # Section encodeurs
    # ------------------------------------------------------------------

    def _build_encoder_section(self, root: QVBoxLayout) -> None:
        """Ajoute la section encodeurs au layout root (détections SW et HW asynchrones).

        Aucun appel outil ici : au premier lancement Windows, l'analyse
        antivirus des binaires fraîchement installés retardait l'affichage
        de la fenêtre de plusieurs secondes.
        """
        self._hw_badges = {}
        self._sw_badges = {}

        # Séparateur + titre
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {_Colors.BORDER};")
        root.addWidget(sep)

        section_title = QLabel("ENCODEURS DISPONIBLES")
        section_title.setStyleSheet(f"""
            font-size: {_font_px(11)}px; font-weight: 700;
            color: {_Colors.TEXT_DIM}; letter-spacing: {_scale(2)}px; background: transparent;
        """)
        root.addWidget(section_title)

        def _row(sub_label: str) -> tuple[QWidget, QHBoxLayout]:
            row = QWidget()
            row.setStyleSheet("background: transparent;")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(_scale(8))
            lbl = QLabel(sub_label)
            lbl.setFixedWidth(_scale(130))
            lbl.setStyleSheet(
                f"color:{_Colors.TEXT_SEC};font-size:{_font_px(11)}px;background:transparent;"
            )
            rl.addWidget(lbl)
            return row, rl

        # Vidéo logiciel
        row, rl = _row("Vidéo — logiciel")
        for codec_id, label in self._SW_VIDEO:
            badge = self._make_encoder_badge(label, "pending")
            self._sw_badges[codec_id] = (badge, label)
            rl.addWidget(badge)
        rl.addStretch()
        root.addWidget(row)

        # Vidéo matériel — ligne 1 : HEVC + H.264
        row, rl = _row("Vidéo — matériel")
        for codec_id, label in self._HW_VIDEO[:8]:
            badge = self._make_encoder_badge(label, "pending")
            self._hw_badges[codec_id] = (badge, label)
            rl.addWidget(badge)
        rl.addStretch()
        root.addWidget(row)

        # Vidéo matériel — ligne 2 : AV1
        row, rl = _row("  ↳ AV1")
        for codec_id, label in self._HW_VIDEO[8:]:
            badge = self._make_encoder_badge(label, "pending")
            self._hw_badges[codec_id] = (badge, label)
            rl.addWidget(badge)
        rl.addStretch()
        root.addWidget(row)

        # Vidéo matériel — ligne 3 : NVEncC (rigaya)
        row, rl = _row("  ↳ NVEncC")
        for codec_id, label in self._HW_VIDEO_NVENCC:
            badge = self._make_encoder_badge(label, "pending")
            self._hw_badges[codec_id] = (badge, label)
            rl.addWidget(badge)
        rl.addStretch()
        root.addWidget(row)

        # Filtres GPU : Vulkan (NLMeans 10 bits), sondé sur le matériel réel.
        row, rl = _row("Filtres GPU")
        self._vulkan_badge = self._make_encoder_badge("Vulkan", "pending")
        rl.addWidget(self._vulkan_badge)
        # Flux optique NVIDIA (CUDA) de l'interpolation hybride, sondé par muxiveo-rife.
        self._nvof_badge = self._make_encoder_badge("NVOF·CUDA", "pending")
        rl.addWidget(self._nvof_badge)
        # Extension d'accélération NVIDIA (TensorRT) : visible seulement sur machine compatible ou si installée.
        self._trt_badge = _ClickableBadge()
        self._trt_badge.clicked.connect(self.trt_badge_clicked.emit)
        self._trt_badge.hide()
        rl.addWidget(self._trt_badge)
        rl.addStretch()
        root.addWidget(row)

        # Audio
        row, rl = _row("Audio")
        for codec_id, label in self._AUDIO:
            badge = self._make_encoder_badge(label, "pending")
            self._sw_badges[codec_id] = (badge, label)
            rl.addWidget(badge)
        rl.addStretch()
        root.addWidget(row)

    def _make_encoder_badge(self, label: str, state: str) -> QLabel:
        """Crée un badge d'encodeur. state ∈ {"available", "unavailable", "pending"}."""
        badge = QLabel()
        self._apply_encoder_badge_state(badge, label, state)
        return badge

    @staticmethod
    def _scan_encoder_availability(ffmpeg_bin: str, codec_ids: list[str]) -> dict[str, bool]:
        """Retourne l'état de disponibilité des codecs présents dans `ffmpeg -encoders`."""
        import shutil
        resolved = shutil.which(ffmpeg_bin) or ffmpeg_bin
        try:
            result = subprocess.run(
                [resolved, "-hide_banner", "-encoders"],
                capture_output=True,
                check=False,
                timeout=120,
                **subprocess_text_kwargs(),
            )
            encoders_output = "\n".join(part for part in (result.stdout, result.stderr) if part)
            return {
                codec_id: bool(re.search(rf"\b{re.escape(codec_id)}\b", encoders_output))
                for codec_id in codec_ids
            }
        except (OSError, subprocess.TimeoutExpired):
            return {codec_id: False for codec_id in codec_ids}

    def _apply_encoder_badge_state(self, badge: QLabel, label: str, state: str) -> None:
        if state == "available":
            symbol, color, bg, border = "●", _Colors.LOG_OK, _Colors.BADGE_OK_BG, _Colors.BADGE_OK_BORDER
        elif state == "unavailable":
            symbol, color, bg, border = "○", _Colors.LOG_ERROR, _Colors.BADGE_ERROR_BG, _Colors.BADGE_ERROR_BORDER
        else:  # pending
            symbol, color, bg, border = "…", _Colors.TEXT_DIM, _Colors.BADGE_PENDING_BG, _Colors.BADGE_PENDING_BORDER
        badge.setText(f" {symbol}  {label} ")
        badge.setStyleSheet(f"""
            QLabel {{
                background: {bg}; color: {color};
                border: 1px solid {border}; border-radius: {_scale(4)}px;
                font-size: {_font_px(11)}px; font-family: 'JetBrains Mono', monospace;
                padding: {_scale(3)}px {_scale(8)}px;
            }}
        """)

    # ------------------------------------------------------------------
    # Détection asynchrone des encodeurs matériels
    # ------------------------------------------------------------------

    def _start_hw_detection(self) -> None:
        """Remet les badges SW/HW en état "pending" et soumet les détections à l'executor."""
        for badge, label in (*self._sw_badges.values(), *self._hw_badges.values()):
            self._apply_encoder_badge_state(badge, label, "pending")
        if self._vulkan_badge is not None:
            self._apply_encoder_badge_state(self._vulkan_badge, "Vulkan", "pending")
        if self._nvof_badge is not None:
            self._apply_encoder_badge_state(self._nvof_badge, "NVOF·CUDA", "pending")
        self._executor.submit(self._run_sw_detection)
        self._executor.submit(self._run_hw_detection)
        self._executor.submit(self._run_vulkan_detection)
        self._executor.submit(self._run_accel_detection)
        self._executor.submit(self._run_tool_versions)

    def _run_sw_detection(self) -> None:
        """Thread worker : encodeurs logiciels/audio listés par ``ffmpeg -encoders``."""
        codec_ids = [c for c, _ in self._SW_VIDEO] + [c for c, _ in self._AUDIO]
        self._sw_detected.emit(self._scan_encoder_availability(self._config.tool_ffmpeg, codec_ids))

    def _on_sw_detected(self, available: dict[str, bool]) -> None:
        """Slot Qt (thread principal) : met à jour les badges logiciels/audio."""
        for codec_id, (badge, label) in self._sw_badges.items():
            state = "available" if available.get(codec_id) else "unavailable"
            self._apply_encoder_badge_state(badge, label, state)

    def _run_hw_detection(self) -> None:
        """Thread worker : probe runtime de chaque encodeur HW."""
        detector = HardwareEncoderDetector()
        ffmpeg = self._config.tool_ffmpeg
        nvencc = getattr(self._config, "tool_nvencc", None) or None
        result = detector.detect(ffmpeg, nvencc_bin=nvencc)
        # Compatibilité : certains tests/mocks retournent encore un set simple.
        if isinstance(result, tuple):
            available = result[0]
        else:
            available = result
        self._hw_detected.emit(available)

    def _run_vulkan_detection(self) -> None:
        """Thread worker : Vulkan utilisable par FFmpeg (périphérique + nlmeans_vulkan sur une image)."""
        ffmpeg = self._config.tool_ffmpeg
        self._vulkan_detected.emit(ffmpeg, detect_vulkan(ffmpeg))

    def _on_vulkan_detected(self, ffmpeg: str, capability: object) -> None:
        """Slot Qt (thread principal) : badge Vulkan et info-bulle, puis propagation aux panneaux."""
        self.vulkan_ready.emit(ffmpeg, capability)
        if self._vulkan_badge is None:
            return
        ok = bool(getattr(capability, "nlmeans", False))
        self._apply_encoder_badge_state(self._vulkan_badge, "Vulkan", "available" if ok else "unavailable")
        device = str(getattr(capability, "device", "") or "")
        reason = str(getattr(capability, "reason", "") or "")
        self._vulkan_badge.setToolTip(
            translate_text("NLMeans 10 bits sur le GPU (nlmeans_vulkan) : {device}", device=device or "?")
            if ok
            else translate_text("Vulkan indisponible pour FFmpeg : {reason}", reason=reason or "?")
        )

    def _run_accel_detection(self) -> None:
        """Thread worker : flux optique NVIDIA et TensorRT sur le GPU de muxiveo-rife (``--list-gpus``)."""
        from core import plugins
        from core.workflows.encode import interpolation

        rife = getattr(self._config, "tool_muxiveo_rife", None) or ""
        installed = plugins.installed_plugin(plugins.TRT)
        self._accel_detected.emit(
            interpolation.detect_gpu_acceleration(str(rife), trt_plugin=str(installed.path) if installed else "")
        )

    def start_accel_detection(self) -> None:
        """Nouvelle sonde des accélérations NVIDIA (après installation ou suppression de l'extension)."""
        if self._nvof_badge is not None:
            self._apply_encoder_badge_state(self._nvof_badge, "NVOF·CUDA", "pending")
        self._executor.submit(self._run_accel_detection)

    def _on_accel_detected(self, acceleration: object) -> None:
        """Slot Qt (thread principal) : badge NVOF, puis compatibilité TensorRT au contrôleur d'extension."""
        self._on_nvof_detected(getattr(acceleration, "nvof", None))
        trt = getattr(acceleration, "trt", None)
        if trt is not None:
            self.trt_capability.emit(trt)

    def set_rife_state(self, state: object) -> None:
        """Badge muxiveo-rife selon le moteur vidéo MVO (RifeState) : disponible, téléchargement."""
        badge = self._rife_badge
        if badge is None:
            return
        busy = str(getattr(state, "busy", "") or "")
        progress = int(getattr(state, "progress", -1))
        self._make_tool_badge("muxiveo-rife", bool(getattr(state, "ready", False)), badge)
        if busy in {"install", "update"}:
            badge.setText(f" ○  muxiveo-rife {progress} % " if progress >= 0 else " ○  muxiveo-rife … ")

    def set_trt_state(self, state: object) -> None:
        """Badge « TensorRT » selon l'état de l'extension (TrtState)."""
        badge = self._trt_badge
        if badge is None:
            return
        if not getattr(state, "visible", False):
            badge.hide()
            return
        badge.show()
        capability = getattr(state, "capability", None)
        device = str(getattr(capability, "device", "") or "")
        installed = getattr(state, "installed", None)
        busy = str(getattr(state, "busy", "") or "")
        if busy:
            progress = int(getattr(state, "progress", -1))
            label = f"TensorRT {progress} %" if busy in {"install", "update"} and progress >= 0 else "TensorRT …"
            self._apply_encoder_badge_state(badge, label, "pending")
            badge.setToolTip(translate_text("Accélération NVIDIA (TensorRT) : opération en cours."))
        elif installed is None:
            self._apply_encoder_badge_state(badge, "TensorRT +", "pending")
            badge.setToolTip(translate_text(
                "Accélération NVIDIA (TensorRT) disponible pour {device} : cliquez pour l'installer.",
                device=device or "?",
            ))
        elif getattr(state, "update_available", False):
            self._apply_encoder_badge_state(badge, "TensorRT ↑", "pending")
            badge.setToolTip(translate_text(
                "Accélération NVIDIA (TensorRT) : mise à jour disponible. Cliquez pour ouvrir les extensions."
            ))
        elif getattr(state, "ready", False):
            self._apply_encoder_badge_state(badge, "TensorRT", "available")
            badge.setToolTip(translate_text(
                "Accélération NVIDIA (TensorRT) active : interpolation MVO-RIFE sur {device}.", device=device or "?",
            ))
        else:
            reason = str(getattr(capability, "reason", "") or "?")
            self._apply_encoder_badge_state(badge, "TensorRT", "unavailable")
            badge.setToolTip(translate_text(
                "Accélération NVIDIA (TensorRT) installée mais inutilisable : {reason}. L'interpolation reste sur Vulkan.",
                reason=reason,
            ))

    def _on_nvof_detected(self, capability: object) -> None:
        """Slot Qt (thread principal) : badge NVOF et info-bulle (information seulement)."""
        if self._nvof_badge is None:
            return
        ok = bool(getattr(capability, "available", False))
        self._apply_encoder_badge_state(self._nvof_badge, "NVOF·CUDA", "available" if ok else "unavailable")
        device = str(getattr(capability, "device", "") or "")
        reason = str(getattr(capability, "reason", "") or "")
        self._nvof_badge.setToolTip(
            translate_text(
                "Flux optique NVIDIA utilisé par l'interpolation hybride (préréglages Équilibré et Qualité) : {device}",
                device=device or "?",
            )
            if ok
            else translate_text(
                "Flux optique NVIDIA indisponible : {reason}. L'interpolation hybride reste disponible sur le GPU Vulkan seul.",
                reason=reason or "?",
            )
        )

    def start_hw_detection(self) -> None:
        """Relance la détection des encodeurs (outil NVEncC installé ou supprimé depuis la page Extensions)."""
        self._start_hw_detection()

    def _on_hw_detected(self, available: set[str]) -> None:
        """Slot Qt (thread principal) : met à jour les badges HW."""
        for codec_id, (badge, label) in self._hw_badges.items():
            state = "available" if codec_id in available else "unavailable"
            self._apply_encoder_badge_state(badge, label, state)

    def closeEvent(self, event) -> None:
        if not hasattr(self, "_shutdown"):
            self._shutdown = Shutdown(executors=(self._executor,))
        if defer_close(self, event, ready=self._shutdown.done.is_set()):
            return
        super().closeEvent(event)

    # ------------------------------------------------------------------
    # Vérification manuelle des outils
    # ------------------------------------------------------------------

    def _check_tools(self) -> None:
        self._log("Vérification des outils...", LogLevel.INFO)
        availability = self._config.all_tools_available()
        all_ok = True
        for name, available in availability.items():
            if available:
                self._log(f"{name} — trouvé", LogLevel.OK)
            else:
                self._log(f"{name} — introuvable", LogLevel.WARN)
                all_ok = False
        if all_ok:
            self._log("Tous les outils sont disponibles.", LogLevel.OK)
        else:
            self._log("Certains outils sont manquants. Vérifiez votre PATH ou les paramètres.", LogLevel.WARN)
        # Rafraîchit l'affichage des badges + relance la détection HW
        self._build_ui()
        apply_translations(self)
        self._start_hw_detection()


# ---------------------------------------------------------------------------
# Bouton de navigation sidebar
# ---------------------------------------------------------------------------

class _NavButton(QWidget):
    """Bouton sidebar avec icône à largeur fixe et label aligné."""

    clicked = Signal()

    def __init__(
        self,
        label: str,
        icon_char: str,
        page_index: int,
        is_sub: bool = False,
        *,
        compact: bool = False,
    ) -> None:
        super().__init__()
        self.page_index = page_index
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self._checked  = False
        self._ready    = False
        self._has_update = False
        self._label    = label
        self._is_sub   = is_sub
        self._compact  = compact
        self._icon_char = icon_char
        self._full_height = _scale(36 if is_sub else 40)
        self._compact_height = _scale(56)
        self.setFixedHeight(self._compact_height if compact else self._full_height)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setToolTip(label)
        self.setAccessibleName(label)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._stack = QStackedWidget()
        self._stack.setStyleSheet("background: transparent; border: none;")
        root.addWidget(self._stack)

        full_page = QWidget()
        full_page.setStyleSheet("background: transparent; border: none;")
        full_lay = QHBoxLayout(full_page)
        full_lay.setContentsMargins(_scale(28 if is_sub else 14), 0, _scale(14), 0)
        full_lay.setSpacing(_scale(10))

        self._full_icon_lbl = QLabel(icon_char)
        self._full_icon_lbl.setFixedWidth(_scale(20))
        self._full_icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._full_icon_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        self._text_lbl = QLabel(label)
        self._text_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        self._text_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        full_lay.addWidget(self._full_icon_lbl)
        full_lay.addWidget(self._text_lbl)
        full_lay.addStretch()
        self._ready_dot = QLabel("●")
        self._ready_dot.setStyleSheet(f"color:{_Colors.OK};font-size:{_font_px(8)}px;background:transparent;border:none;")
        self._ready_dot.hide()
        full_lay.addWidget(self._ready_dot)
        self._stack.addWidget(full_page)

        compact_page = QWidget()
        compact_page.setStyleSheet("background: transparent; border: none;")
        compact_lay = QHBoxLayout(compact_page)
        compact_lay.setContentsMargins(0, 0, 0, 0)
        compact_lay.setSpacing(0)
        self._compact_icon_lbl = QLabel(icon_char)
        self._compact_icon_lbl.setFixedWidth(_scale(64))
        self._compact_icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._compact_icon_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        compact_lay.addStretch()
        compact_lay.addWidget(self._compact_icon_lbl)
        compact_lay.addStretch()
        self._stack.addWidget(compact_page)

        self._stack.setCurrentIndex(1 if self._compact else 0)

        self._update_style(False)

    # ------------------------------------------------------------------

    def mousePressEvent(self, event) -> None:
        self.clicked.emit()
        super().mousePressEvent(event)

    def setChecked(self, checked: bool) -> None:
        self._checked = checked
        self._update_style(checked)

    def set_compact(self, compact: bool) -> None:
        self._compact = compact
        self._stack.setCurrentIndex(1 if compact else 0)
        self.setFixedHeight(self._compact_height if compact else self._full_height)
        self._update_style(self._checked)

    def isCheckable(self) -> bool:
        return True

    def set_ready(self, ready: bool) -> None:
        """Point vert du mode étendu : opération prête à lancer depuis cette page."""
        self._ready = ready
        self._ready_dot.setVisible(ready or self._has_update)

    def set_update_available(self, available: bool) -> None:
        """Point vert de mise à jour : à droite du libellé, en pastille sur l'icône en mode compact."""
        if available == self._has_update:
            return
        self._has_update = available
        self._ready_dot.setVisible(self._ready or available)
        tooltip = translate_text(self._label)
        if available:
            tooltip += " — " + translate_text("Mise à jour d'extension disponible")
        self.setToolTip(tooltip)
        self._update_style(self._checked)

    def _update_style(self, checked: bool) -> None:
        if checked:
            bg     = _Colors.BG_ACTIVE
            color  = _Colors.TEXT_PRI
            icon_c = _Colors.ACCENT
            border = f"border-left: {_scale(2)}px solid {_Colors.ACCENT};"
            weight = "600"
        else:
            bg     = "transparent"
            color  = _Colors.TEXT_SEC
            icon_c = _Colors.TEXT_DIM
            border = f"border-left: {_scale(2)}px solid transparent;"
            weight = "400"

        self.setStyleSheet(f"""
            _NavButton {{
                background: {bg};
                {border}
                border-right: none;
                border-top: none;
                border-bottom: none;
                border-radius: {_scale(6)}px;
            }}
            _NavButton:hover {{
                background: {_Colors.BG_HOVER};
            }}
        """)
        icon_style_full = (
            f"color: {icon_c}; font-size: {_font_px(14)}px; background: transparent; border: none;"
        )
        compact_px = _font_px(32 if self._icon_char == "▶" else 56)
        icon_style_compact = (
            f"color: {icon_c}; font-size: {compact_px}px; background: transparent; border: none;"
        )
        self._full_icon_lbl.setStyleSheet(icon_style_full)
        self._compact_icon_lbl.setStyleSheet(icon_style_compact)
        key = {0: "home", 1: "merge_dovi", 2: "encode", 3: "media", 4: "hybrid", 5: "settings", 6: "extensions",
               7: "hdr", 8: "subtitles"}[self.page_index]
        self._full_icon_lbl.setPixmap(workflow_icon(key, icon_c).pixmap(_scale(18), _scale(18)))
        compact_pixmap = workflow_icon(key, icon_c, 26).pixmap(_scale(26), _scale(26))
        if self._has_update:
            # Pastille en haut à droite de l'icône, détourée de la couleur du fond.
            size = _scale(26)
            dot = _scale(9)
            ring = max(1, _scale(2))
            painter = QPainter(compact_pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(QColor(_Colors.BG_ACTIVE if checked else _Colors.BG_SIDEBAR), ring))
            painter.setBrush(QColor(_Colors.OK))
            painter.drawEllipse(size - dot - ring // 2, ring // 2, dot, dot)
            painter.end()
        self._compact_icon_lbl.setPixmap(compact_pixmap)
        font_size = f"{_font_px(11 if self._is_sub else 12)}px"
        self._text_lbl.setStyleSheet(
            f"color: {color}; font-size: {font_size}; font-weight: {weight};"
            f" background: transparent; border: none;"
        )


# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------

class _UpdateDownloadBridge(QObject):
    """Relais thread worker → UI pour le téléchargement d'une mise à jour."""

    progress = Signal(object, object)   # octets reçus, total (0 si inconnu)
    finished = Signal(object)           # Path téléchargé ou exception


class _Sidebar(QWidget):
    page_changed = Signal(int)
    update_requested = Signal()

    _NAV_ITEMS = [
        ("Tableau de bord", "⌂", 0, False),
        ("Conteneur", "⊞", 3, False),
        ("Encodage", "▶", 2, True),
        ("Hybrid Studio", "⧉", 4, False),
        ("HDR Studio", "◐", 7, False),
        ("Sous-titres Studio", "≣", 8, False),
        ("Merge DoVi / HDR10+", "◈", 1, False),
        ("Paramètres", "⚙", 5, False),
        ("Extensions", "⊕", 6, False),
    ]
    _FULL_WIDTH = 208
    _COMPACT_WIDTH = 72

    def __init__(self, parent: QWidget | None = None, *, compact: bool = False) -> None:
        super().__init__(parent)
        self._compact = compact
        self._update_info: UpdateInfo | None = None
        self.setFixedWidth(_scale(self._COMPACT_WIDTH if compact else self._FULL_WIDTH))
        self.setStyleSheet(f"""
            QWidget {{
                background: {_Colors.BG_SIDEBAR};
                border-right: 1px solid {_Colors.BORDER};
            }}
        """)
        self._buttons: list[_NavButton] = []
        self._group_labels: list[QLabel] = []
        self._build_ui()
        self.set_compact(self._compact)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Logo / App name
        logo_area = QWidget()
        logo_area.setFixedHeight(_scale(38))
        logo_area.setStyleSheet(f"""
            QWidget {{
                background: {_Colors.BG_SIDEBAR};
                border-bottom: 1px solid {_Colors.BORDER};
                border-right: none;
            }}
        """)
        la = QHBoxLayout(logo_area)
        la.setContentsMargins(_scale(12), 0, _scale(8), 0)
        la.setSpacing(_scale(8))

        self._logo_icon = QLabel("≡")
        self._logo_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._logo_icon.setToolTip("Muxiveo")
        self._logo_icon.setStyleSheet(
            f"color: {_Colors.ACCENT}; font-size: {_font_px(18)}px; background: transparent; border: none;"
        )
        la.addWidget(self._logo_icon)
        self._logo_text = QLabel(translate_text("ESPACE DE TRAVAIL"))
        self._logo_text.setStyleSheet(f"""
            color: {_Colors.TEXT_PRI};
            font-size: {_font_px(13)}px;
            font-weight: 700;
            background: transparent;
            border: none;
            letter-spacing: {_scale(1)}px;
        """)
        la.addWidget(self._logo_text)
        la.addStretch()
        self._toggle_btn = QPushButton("◀")
        self._toggle_btn.setFixedSize(_scale(22), _scale(22))
        self._toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent;
                color: {_Colors.TEXT_DIM};
                border: 1px solid {_Colors.BORDER};
                border-radius: 4px;
                font-size: {_font_px(11)}px;
                padding: 0;
            }}
            QPushButton:hover {{
                color: {_Colors.TEXT_PRI};
                border-color: {_Colors.BORDER_LT};
                background: {_Colors.BG_HOVER};
            }}
        """)
        self._toggle_btn.clicked.connect(self.toggle_compact)
        la.addWidget(self._toggle_btn)
        layout.addWidget(logo_area)

        # Navigation
        self._nav_label = QLabel(translate_text("TRAITEMENT MÉDIA"))
        self._nav_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._nav_label.setContentsMargins(_scale(16), _scale(16), 0, _scale(8))
        self._nav_label.setStyleSheet(f"""
            color: {_Colors.TEXT_DIM};
            font-size: {_font_px(9)}px;
            font-weight: 700;
            letter-spacing: {_scale(2)}px;
            background: transparent;
            border: none;
        """)
        self._group_labels.append(self._nav_label)

        for label, icon, idx, is_sub in self._NAV_ITEMS:
            if idx == 3:
                layout.addWidget(self._nav_label)
            elif idx == 4:
                group_label = QLabel(translate_text("STUDIOS"))
                group_label.setContentsMargins(_scale(16), _scale(18), 0, _scale(8))
                group_label.setStyleSheet(self._nav_label.styleSheet())
                self._group_labels.append(group_label)
                layout.addWidget(group_label)
            elif idx == 5:
                layout.addStretch()
            btn = _NavButton(label, icon, idx, is_sub, compact=self._compact)
            btn.clicked.connect(lambda b=btn: self._on_nav_click(b))
            self._buttons.append(btn)
            layout.addWidget(btn)

        layout.addSpacing(_scale(12))

        # Version et soutien : une seule ligne, à la même taille de police.
        footer = QWidget()
        footer.setStyleSheet("background: transparent; border: none;")
        self._footer_layout = QHBoxLayout(footer)
        self._footer_layout.setSpacing(_scale(4))
        footer_style = (
            f"color: {_Colors.TEXT_DIM}; font-size: {_font_px(9)}px;"
            "background: transparent; border: none;"
        )
        self._version_lbl = QLabel(APP_VERSION_LABEL)
        self._version_lbl.setToolTip("")
        self._version_lbl.linkActivated.connect(lambda _url: self.update_requested.emit())
        self._version_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._version_lbl.setMinimumWidth(0)
        self._version_lbl.setStyleSheet(footer_style)
        self._footer_layout.addWidget(self._version_lbl)

        separator = QLabel("·")
        separator.setStyleSheet(footer_style)
        self._footer_layout.addWidget(separator)

        self._support_btn = QPushButton()
        self._support_btn.setProperty("_i18n_skip", True)
        self._support_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._support_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._support_btn.setIcon(workflow_icon("heart", _Colors.WARN, 9))
        self._support_btn.setIconSize(QSize(_scale(9), _scale(9)))
        self._support_btn.setStyleSheet(f"""
            QPushButton {{
                color: {_Colors.TEXT_DIM};
                font-size: {_font_px(9)}px;
                background: transparent;
                border: 1px solid transparent;
                padding: 0;
            }}
            QPushButton:hover {{ color: {_Colors.TEXT_PRI}; }}
            QPushButton:focus {{ border: 1px dotted {_Colors.BORDER_LT}; }}
        """)
        self._support_btn.clicked.connect(lambda: open_external(QUrl(APP_DONATION_URL)))
        self._footer_layout.addWidget(self._support_btn)
        layout.addWidget(footer)

        # Sélectionner le premier bouton
        if self._buttons:
            self._buttons[0].setChecked(True)

    def _on_nav_click(self, clicked: _NavButton) -> None:
        for btn in self._buttons:
            if btn is not clicked:
                btn.setChecked(False)
        clicked.setChecked(True)
        self.page_changed.emit(clicked.page_index)

    def select_page(self, index: int) -> None:
        for btn in self._buttons:
            btn.setChecked(btn.page_index == index)

    def is_compact(self) -> bool:
        return self._compact

    def toggle_compact(self, _checked: bool = False) -> None:
        self.set_compact(not self._compact)

    def set_compact(self, compact: bool) -> None:
        self._compact = compact
        self.setFixedWidth(_scale(self._COMPACT_WIDTH if compact else self._FULL_WIDTH))
        self._logo_text.setVisible(not compact)
        self._logo_text.setStyleSheet(f"color:{_Colors.TEXT_SEC};font-size:{_font_px(9)}px;letter-spacing:1px;background:transparent;border:none;")
        for label in self._group_labels:
            label.setVisible(not compact)
        for btn in self._buttons:
            btn.set_compact(compact)

        if compact:
            self._toggle_btn.setText("▶")
            self._toggle_btn.setToolTip(translate_text("Agrandir le menu"))
            self._version_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._footer_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._footer_layout.setContentsMargins(0, 0, 0, _scale(12))
        else:
            self._toggle_btn.setText("◀")
            self._toggle_btn.setToolTip(translate_text("Réduire le menu"))
            self._version_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self._footer_layout.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self._footer_layout.setContentsMargins(_scale(16), 0, _scale(8), _scale(12))
        self._refresh_version_label()
        self._refresh_support_button()

    def _refresh_support_button(self) -> None:
        self._support_btn.setText("" if self._compact else translate_text("Soutenir"))
        description = translate_text("Soutenir Muxiveo via PayPal")
        self._support_btn.setToolTip(description)
        self._support_btn.setAccessibleName(description)

    def set_ready_operations(self, pages: set[int]) -> None:
        for button in self._buttons:
            button.set_ready(button.page_index in pages)

    def set_page_update_available(self, index: int, available: bool) -> None:
        """Point vert de mise à jour sur l'entrée de la page `index` (Extensions)."""
        for button in self._buttons:
            if button.page_index == index:
                button.set_update_available(available)

    def set_update_available(self, info: UpdateInfo | None) -> None:
        """Affiche une nouvelle version, ou efface le badge si elle est obsolète."""
        self._update_info = info
        self._refresh_version_label()

    def _refresh_version_label(self) -> None:
        info = self._update_info
        if info is None:
            self._version_lbl.setText(APP_VERSION_LABEL.split()[-1] if self._compact else APP_VERSION_LABEL)
            self._version_lbl.setToolTip(f"v{APP_BUILD_VERSION}" if self._compact or APP_IS_UNSTABLE_BUILD else "")
            return
        short = info.display_version
        if not self._compact:
            text = f"{APP_VERSION_LABEL} → v{short}"
        elif "-unstable." in short:
            text = f"↑ #{short.rsplit('.', 1)[-1]}"
        else:
            text = f"↑ v{short}"
        self._version_lbl.setText(
            f'<a href="{html.escape(info.url, quote=True)}" style="color:{_Colors.ACCENT}; text-decoration:none;">'
            f"{html.escape(text)}</a>"
        )
        self._version_lbl.setToolTip(
            translate_text("Nouvelle version disponible : v{version}", version=info.version)
        )


# ---------------------------------------------------------------------------
# MainWindow
# ---------------------------------------------------------------------------

class _PageStack(QStackedWidget):
    """Pile des pages : une page peut retenir l'utilisateur (réglages non enregistrés)."""

    leave_refused = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._leave_guards: dict[QWidget, Callable[[], bool]] = {}

    def set_leave_guard(self, page: QWidget, guard: Callable[[], bool]) -> None:
        self._leave_guards[page] = guard

    def setCurrentIndex(self, index: int) -> None:
        current = self.currentWidget()
        guard = self._leave_guards.get(current) if current is not None else None
        if index != self.currentIndex() and guard is not None and not guard():
            self.leave_refused.emit()
            return
        super().setCurrentIndex(index)


class MainWindow(QMainWindow):
    """
    Fenêtre principale de l'application.

    Signal :
        log_requested(level: str, message: str)
            Émet un message de log depuis n'importe quel composant.
            Les workers peuvent s'y connecter via Qt.QueuedConnection
            pour poster des logs depuis des threads secondaires.
    """

    log_requested = Signal(str, str)
    _update_available = Signal(int, str, object, bool)
    _update_check_failed = Signal(int, str, str, bool)
    WRITING_APPLICATION = WRITING_APPLICATION_TAG
    _PAGE_INDEX_BY_PANEL_KEY = {
        "dashboard": 0,
        "dovi": 1,
        "encoding": 2,
        "container": 3,
        "hybrid": 4,
        "settings": 5,
        "extensions": 6,
        "hdr": 7,
        "subtitles": 8,
    }

    @property
    def _running(self) -> bool:
        """Opération globale en cours (encodage, remux, extraction, DoVi…)."""
        return getattr(self, "_running_flag", False)

    @_running.setter
    def _running(self, value: bool) -> None:
        # Toute transition propage l'état au panneau Encodage (preview bloquée
        # pendant une opération : GPU / disque partagés, état du workflow commun).
        self._running_flag = bool(value)
        set_operation_running = getattr(getattr(self, "_encode_panel", None), "set_operation_running", None)
        if callable(set_operation_running):
            set_operation_running(self._running_flag)
        if (not self._running_flag and getattr(self, "_runtime_refresh_pending", False)
                and not hasattr(self, "_shutdown")):
            # Réglages enregistrés pendant l'opération : appliqués maintenant qu'elle est finie.
            QTimer.singleShot(0, self, self._refresh_panels_runtime_settings)
        timer = getattr(self, "_operation_refresh_timer", None)
        if timer is not None:
            timer.start()
        admission = getattr(self, "_tool_admission", None)
        if admission is not None:
            admission.usage_changed()  # fin d'usage : mises à jour d'extensions en attente relancées

    def __init__(self, config: AppConfig) -> None:
        super().__init__()
        self._config = config
        DesignSystem.set_theme(config.theme)
        self._running   = False
        self._update_info: UpdateInfo | None = None
        self._last_operation_result: tuple[str, str, str] | None = None
        self._last_operation_signature: object = None
        self._signals: TaskSignals | None = None
        self._op_start: float = 0.0
        self._op_mode: str = ""   # "remux", "encode", "extract", "audio_sync" ou "merge_dovi"
        # Trace one-shot du banner ffmpeg : on logge la version la 1re fois
        # vue dans la session (en INFO standard), les suivantes restent
        # silencieuses côté UI (mais visibles dans le verbose file).
        self._ffmpeg_version_logged: bool = False
        self._op_encode_config: EncodeConfig | None = None
        # Encodage en échec : dossier de travail gardé jusqu'au choix de l'utilisateur (popup).
        self._failed_work_dir: RetainedProcessWorkDir | None = None
        self._op_extract_duration_s: float | None = None
        # Tracker ETA lissé (EWMA) des barres remux / extraction. L'encodage utilise le suivi du cœur
        # (``EncodeProgressTracker`` : une commande, ou une progression par piste / passe), partagé avec l'API.
        self._eta_tracker_video = EtaTracker(warmup_progress=1.0)
        self._op_encode_progress = EncodeProgressTracker()
        # Légende de l'étape en cours (« Encodage vidéo… », « Injection RPU
        # Dolby Vision… »…). Mise à jour quand un message d'étape arrive et
        # préfixée aux métriques ffmpeg sur la barre de progression.
        self._op_stage_label: str = ""
        self._op_encode_multi_reselect_timer = QTimer(self)
        self._op_encode_multi_reselect_timer.setInterval(60_000)
        self._op_encode_multi_reselect_timer.timeout.connect(self._reevaluate_multi_encode_progress)
        self._verbose_file_logger = VerboseFileLogger(
            app_data_dir=Path(self._config.app_data_dir),
            verbose_log_dir=getattr(self._config, "verbose_log_dir", None),
            enabled=_config_file_logging_enabled(self._config),
            on_write_error=lambda: self._log_panel.log(
                "Impossible d'écrire le fichier de logging.",
                LogLevel.WARN,
            ),
        )
        self._prep_progress_active = False
        self._prep_progress_value = 0
        self._prep_progress_direction = 1
        self._prep_progress_timer = QTimer(self)
        self._prep_progress_timer.setInterval(120)
        self._prep_progress_timer.timeout.connect(self._tick_prep_progress)
        self._operation_refresh_timer = QTimer(self)
        self._operation_refresh_timer.setSingleShot(True)
        self._operation_refresh_timer.setInterval(60)
        self._operation_refresh_timer.timeout.connect(self._refresh_operation_bar)
        self._setup_window()
        self._build_ui()
        self._apply_startup_panel()
        self._restore_geometry()
        self._connect_signals()
        self._apply_locale()
        self._refresh_operation_bar()
        self._post_init_log()
        self._schedule_update_check()

    # ------------------------------------------------------------------
    # Fenêtre
    # ------------------------------------------------------------------

    def _setup_window(self) -> None:
        self.setWindowTitle("Muxiveo")
        # Bornée à la zone utile de l'écran (barre des tâches déduite, marge de
        # cadre) : sur 1280×720 la fenêtre 1280×800 débordait sous la barre des tâches.
        min_w, min_h, init_w, init_h = 1024, 680, 1280, 800
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            max_w, max_h = avail.width(), avail.height() - _WINDOW_FRAME_MARGIN_PX
            min_w, min_h = min(min_w, max_w), min(min_h, max_h)
            init_w, init_h = min(init_w, max_w), min(init_h, max_h)
        self.setMinimumSize(min_w, min_h)
        self.resize(init_w, init_h)

        # Fond global
        self.setStyleSheet(f"""
            QMainWindow {{
                background: {_Colors.BG_DEEP};
            }}
            QSplitter::handle {{
                background: {_Colors.BORDER};
                height: 1px;
            }}
        """)

    # ------------------------------------------------------------------
    # Construction de l'interface
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        writing_application = self.writing_application_tag()

        central = QWidget()
        central.setStyleSheet(f"background: {_Colors.BG_DEEP};")
        self.setCentralWidget(central)

        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        workspace_header = QWidget()
        workspace_header.setObjectName("workspaceHeader")
        workspace_header.setFixedHeight(_scale(52))
        workspace_header.setStyleSheet(f"QWidget#workspaceHeader{{background:{_Colors.BG_PANEL};border-bottom:1px solid {_Colors.BORDER};}}QLabel{{background:transparent;border:none;}}")
        header = QHBoxLayout(workspace_header)
        header.setContentsMargins(_scale(24), 0, _scale(24), 0)
        brand_icon = QLabel()
        brand_icon.setPixmap(workflow_icon("brand", _Colors.ACCENT, 25).pixmap(_scale(25), _scale(25)))
        header.addWidget(brand_icon)
        brand = QLabel("Muxiveo")
        brand.setStyleSheet(f"color:{_Colors.TEXT_PRI};font-size:{_font_px(18)}px;font-weight:800;")
        header.addWidget(brand)
        self._workspace_title = QLabel(translate_text("Espace de travail"))
        self._workspace_title.setMinimumWidth(0)
        self._workspace_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._workspace_title.setStyleSheet(f"color:{_Colors.TEXT_SEC};font-size:{_font_px(11)}px;padding-left:16px;")
        header.addWidget(self._workspace_title, 1)
        header.addStretch()
        self._ready_badge = QLabel()
        self._ready_badge.setStyleSheet(f"color:{_Colors.OK};background:{_Colors.BADGE_OK_BG};border:1px solid {_Colors.BADGE_OK_BORDER};border-radius:5px;padding:5px 10px;font-size:{_font_px(10)}px;")
        header.addWidget(self._ready_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        main_layout.addWidget(workspace_header)

        # ── Splitter vertical : (sidebar + stack + action bar) / log panel ──
        self._vsplit = QSplitter(Qt.Orientation.Vertical)
        vsplit = self._vsplit
        vsplit.setHandleWidth(5)
        vsplit.setChildrenCollapsible(False)
        vsplit.setStretchFactor(0, 1)
        vsplit.setStretchFactor(1, 0)

        # Partie haute : sidebar + pages + barre d'action globale
        top_widget = QWidget()
        top_widget.setStyleSheet(f"background: {_Colors.BG_DEEP};")
        top_widget.setMinimumHeight(1)
        top_vbox = QVBoxLayout(top_widget)
        top_vbox.setContentsMargins(0, 0, 0, 0)
        top_vbox.setSpacing(0)

        # Ligne principale : sidebar + stack
        content_widget = QWidget()
        content_widget.setStyleSheet(f"background: {_Colors.BG_DEEP};")
        content_widget.setMinimumHeight(1)
        top_layout = QHBoxLayout(content_widget)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(0)

        # Sidebar
        self._sidebar = _Sidebar(compact=self._config.startup_menu_compact)
        top_layout.addWidget(self._sidebar)

        # Stack de pages
        self._stack = _PageStack()
        self._stack.setStyleSheet(f"background: {_Colors.BG_DEEP};")
        self._stack.setMinimumSize(0, 0)
        self._stack.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)

        # Extensions (interpolation, accélération NVIDIA) : état partagé par tableau de bord, page Extensions et Encodage.
        self._rife_controller = RifePluginController(self._config, self)
        self._fel_controller = FelPluginController(self._config, self)
        self._ocr_controller = OcrPluginController(self._config, self)
        self._trt_controller = TrtPluginController(self._config, self)
        self._nvencc_controller = NvenccController(self._config, self)
        # Modifications d'extensions et usages des outils : exclusion réciproque, dans le fil Qt.
        self._tool_admission = ToolAdmission(self._tools_in_use, self)
        for plugin_id, ctrl in (
            (self._rife_controller.spec.id, self._rife_controller), (self._fel_controller.spec.id, self._fel_controller),
            (self._ocr_controller.spec.id, self._ocr_controller), (self._trt_controller.spec.id, self._trt_controller),
            (NvenccController.plugin_id, self._nvencc_controller),
        ):
            ctrl.mutation_finished.connect(partial(self._tool_admission.release_mutation, plugin_id),
                                           Qt.ConnectionType.QueuedConnection)

        # Page 0 — Dashboard (fonctionnelle)
        self._dashboard = DashboardPage(self._config, self._log_from_page)
        self._dashboard_scroll = QScrollArea()
        self._dashboard_scroll.setWidgetResizable(True)
        self._dashboard_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._dashboard_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self._dashboard_scroll.setWidget(self._dashboard)
        self._stack.addWidget(self._dashboard_scroll)

        # Page 1 — DoVi / HDR10+ (fonctionnelle)
        self._dovi_panel = MergeDoviPanel(self._config)
        self._stack.addWidget(self._dovi_panel)

        # Page 2 — Encodage (fonctionnelle)
        self._encode_panel = EncodePanel(
            self._config,
            writing_application=writing_application,
        )
        self._stack.addWidget(self._encode_panel)

        # Page 3 — Manipulation Conteneur (fonctionnelle)
        self._remux_panel = RemuxPanel(
            self._config,
            writing_application=writing_application,
        )
        self._stack.addWidget(self._remux_panel)

        # Page 4 — Studio Hybridation (fonctionnelle)
        self._hybrid_panel = HybridStudio(self._config)
        self._stack.addWidget(self._hybrid_panel)
        # Épisodes refusés pour synchro impossible : récapitulatif après l'opération (fenêtre différée).
        self._hybrid_panel.sync_refusals_ready.connect(self._show_sync_refusals, Qt.ConnectionType.QueuedConnection)

        # Page 5 — Paramètres (fonctionnelle)
        self._settings_panel = SettingsPanel(self._config)
        self._stack.addWidget(self._settings_panel)
        self._stack.set_leave_guard(self._settings_panel, self._settings_allow_leave)

        # Page 6 — Extensions (installation, mise à jour, suppression)
        self._extensions_panel = ExtensionsPanel(self._config)
        self._stack.addWidget(self._extensions_panel)

        # Page 7 — HDR Studio (inspection HDR à la demande)
        self._hdr_panel = HdrStudio(self._config)
        self._stack.addWidget(self._hdr_panel)

        # Page 8 — Sous-titres Studio (éditeur des répliques)
        self._subtitle_panel = SubtitleStudio(
            self._config, lookup=self._remux_panel.cue_edit_request, apply=self._remux_panel.apply_cue_plan,
            export=self._remux_panel.export_cues, listen=self._remux_panel.cue_listen_plan)
        self._stack.addWidget(self._subtitle_panel)
        self._stack.set_leave_guard(self._subtitle_panel, self._subtitles_allow_leave)

        self._install_source_drop_targets(self._dashboard)
        self._install_source_drop_targets(self._encode_panel)

        # Chaque panneau possède déjà son défilement. Une enveloppe autour
        # du stack ajoutait une seconde barre verticale et scrollait le panneau.
        top_layout.addWidget(self._stack, stretch=1)
        top_vbox.addWidget(content_widget, stretch=1)

        # ── Barre d'action globale ───────────────────────────────────────────
        top_vbox.addWidget(self._build_action_bar())

        vsplit.addWidget(top_widget)

        # Partie basse : log panel
        self._log_panel = LogPanel(max_lines=self._config.log_max_lines)
        self._log_panel.setMinimumHeight(_scale(32))
        vsplit.addWidget(self._log_panel)

        self._apply_startup_log_panel_state()

        main_layout.addWidget(vsplit)

    @classmethod
    def writing_application_tag(cls) -> str:
        return cls.WRITING_APPLICATION

    def _build_action_bar(self) -> QWidget:
        self._action_bar = OperationBar(self)
        self._run_btn = self._action_bar.run_button
        self._cancel_btn = self._action_bar.cancel_button
        self._prog_widget = self._action_bar.progress_widget
        self._prog_bar = self._action_bar.progress_bar
        self._prog_lbl = self._action_bar.progress_label
        self._status_lbl = self._action_bar.status_label
        self._action_bar.launch_requested.connect(self._launch_operation)
        self._action_bar.cancel_requested.connect(self._on_cancel_op)
        return self._action_bar

    @staticmethod
    def _progress_bar_stylesheet(chunk_color: str) -> str:
        return (
            f"QProgressBar{{background:{_Colors.BG_CARD};border:none;border-radius:{_scale(3)}px;}}"
            f"QProgressBar::chunk{{background:{chunk_color};border-radius:{_scale(3)}px;}}"
        )

    def _format_progress_label(self, *parts: str) -> str:
        """Concatène la légende d'étape et les métriques (pct/fps/ETA).

        Sans cette concaténation, la barre n'affiche que les métriques
        chiffrées et l'utilisateur perd la trace de l'étape en cours
        (extraction, conversion DV, encode, injection RPU…).
        """
        merged = [p for p in parts if p]
        if self._op_stage_label:
            return f"{self._op_stage_label}  ·  " + "  ·  ".join(merged) if merged else self._op_stage_label
        return "  ·  ".join(merged)

    def _start_prep_progress(self) -> None:
        if not self._running:
            return
        if self._prep_progress_active:
            return
        self._prep_progress_active = True
        self._prep_progress_direction = 1
        self._prep_progress_value = max(4, min(30, self._prog_bar.value() or 0))
        self._prog_bar.setRange(0, 100)
        self._prog_bar.setStyleSheet(self._progress_bar_stylesheet(_Colors.WARN))
        if self._prog_bar.value() <= 0:
            self._prog_bar.setValue(self._prep_progress_value)
        self._prep_progress_timer.start()

    def _stop_prep_progress(self) -> None:
        if self._prep_progress_timer.isActive():
            self._prep_progress_timer.stop()
        self._prep_progress_active = False
        self._prog_bar.setStyleSheet(self._progress_bar_stylesheet(_Colors.ACCENT))

    def _tick_prep_progress(self) -> None:
        if not self._prep_progress_active:
            return
        value = self._prep_progress_value + self._prep_progress_direction
        if value >= 32:
            value = 32
            self._prep_progress_direction = -1
        elif value <= 6:
            value = 6
            self._prep_progress_direction = 1
        self._prep_progress_value = value
        self._prog_bar.setValue(value)

    def _sync_prep_progress_from_log(self, message: str) -> None:
        if not self._running:
            return
        message = split_log_source(message)[1]
        if self._op_mode == "hybrid":
            message = re.sub(r"^\[[^]]+\]\s*", "", message)
        match = _STEP_PROGRESS_RE.match(message.strip())
        if match is None:
            return
        step_text = match.group(1).strip()
        if "Exécution ffmpeg" in step_text or "Exécution du remux ffmpeg" in step_text:
            self._stop_prep_progress()
            return
        self._start_prep_progress()
        self._prog_lbl.setText(
            translate_text(
                "{step} - veuillez patienter",
                step=translate_text(step_text),
            )
        )

    @classmethod
    def startup_page_index(cls, panel_key: str | None) -> int:
        if not panel_key:
            return 0
        return cls._PAGE_INDEX_BY_PANEL_KEY.get(panel_key.strip().lower(), 0)

    def _apply_startup_panel(self) -> None:
        startup_panel = getattr(self._config, "startup_panel", "dashboard")
        self._show_page(self.startup_page_index(startup_panel))

    def _apply_startup_log_panel_state(self) -> None:
        logs_expanded = bool(getattr(self._config, "startup_logs_expanded", False))
        self._log_panel.set_startup_expanded(logs_expanded)
        self._log_panel.set_collapsed(not logs_expanded)
        if logs_expanded:
            self._vsplit.setSizes([620, 180])
            return
        self._vsplit.setSizes([768, 32])

    def _show_page(self, index: int) -> bool:
        """Affiche la page ``index`` ; faux si la page courante retient l'utilisateur.

        Refus = réglages non enregistrés et « Annuler » : l'appelant abandonne son action.
        Le menu latéral suit toujours la page réellement affichée.
        """
        self._stack.setCurrentIndex(index)
        current = self._stack.currentIndex()
        self._sidebar.select_page(current)
        return current == index

    def _settings_allow_leave(self) -> bool:
        """Vrai si aucun réglage n'attend (ou s'il vient d'être enregistré ou ignoré) et que
        l'application ne se ferme pas : sinon l'appelant abandonne son action."""
        settings_panel = getattr(self, "_settings_panel", None)
        allowed = settings_panel is None or settings_panel.confirm_leave()
        return allowed and not hasattr(self, "_shutdown")

    def _subtitles_allow_leave(self) -> bool:
        """Vrai si aucune réplique d'une piste du Conteneur n'attend d'être validée ou abandonnée."""
        return self._subtitle_panel.confirm_leave() and not hasattr(self, "_shutdown")

    def _closing_allowed(self) -> bool:
        """Fermeture ou redémarrage : réglages puis répliques modifiées tranchés par l'utilisateur."""
        panel = getattr(self, "_subtitle_panel", None)
        return MainWindow._settings_allow_leave(self) and (panel is None or panel.confirm_close())

    def _open_subtitle_studio(self, request: CueEditRequest) -> None:
        """Éditeur des répliques d'une piste du Conteneur."""
        if self._subtitle_panel.open_request(request):
            self._show_page(self._PAGE_INDEX_BY_PANEL_KEY["subtitles"])

    def _open_container_panel(self) -> bool:
        return MainWindow._show_page(self, self._PAGE_INDEX_BY_PANEL_KEY["container"])

    def _open_hdr_studio(self, path: Path, stream_index: int) -> bool:
        """Ouvre HDR Studio sur la piste vidéo ``stream_index`` de ``path``."""
        if not self._show_page(self._PAGE_INDEX_BY_PANEL_KEY["hdr"]):
            return False
        self._hdr_panel.load_source(Path(path), int(stream_index))
        return True

    def _open_fel_analyzer(self, path: Path, stream_index: int) -> None:
        """HDR Studio sur l'onglet FEL de la piste (bouton du panneau Encodage)."""
        if self._open_hdr_studio(path, stream_index):
            self._hdr_panel.show_fel_tab()

    def _apply_hdr_levels_to_encode(self, path: Path, stream_index: int, max_cll: int, max_fall: int) -> None:
        """MaxCLL/MaxFALL choisis dans HDR Studio, appliqués à la piste du panneau Encodage."""
        if self._encode_panel.apply_static_light_levels(Path(path), int(stream_index), max_cll, max_fall):
            self.log_requested.emit("OK", "[HDR] " + translate_text(
                "MaxCLL/MaxFALL {cll}/{fall} appliqués au panneau Encodage.", cll=max_cll, fall=max_fall))
            self._show_page(self._PAGE_INDEX_BY_PANEL_KEY["encoding"])
            return
        self.log_requested.emit("WARN", "[HDR] " + translate_text(
            "Piste absente du panneau Encodage (ajouter la source dans Conteneur) "
            "ou codec sans métadonnées HDR10 modifiables."))

    def _on_hybrid_open_in_remux(self, config_or_sources) -> None:
        if not self._open_container_panel():
            return
        if hasattr(config_or_sources, "sources"):
            paths = [s.path for s in config_or_sources.sources]
            self._remux_panel.add_sources(paths)
        elif isinstance(config_or_sources, (list, tuple)):
            self._remux_panel.add_sources(list(config_or_sources))
        elif isinstance(config_or_sources, (str, Path)):
            self._remux_panel.add_sources([Path(config_or_sources)])

    def open_startup_paths(self, paths: list[Path | str]) -> None:
        """Charge automatiquement des fichiers transmis au lancement de l'app."""
        normalized = []
        for raw in paths:
            path = Path(raw)
            if not path.exists():
                continue
            normalized.append(path)

        if not normalized:
            return

        if not MainWindow._open_container_panel(self):
            return
        self._remux_panel.add_sources(normalized)

    def _install_source_drop_targets(self, root: QWidget) -> None:
        for target in (root, *root.findChildren(QWidget)):
            target.setAcceptDrops(True)
            target.installEventFilter(self)

    @staticmethod
    def _local_paths_from_drop_event(event: QEvent) -> list[Path]:
        mime = getattr(event, "mimeData", lambda: None)()
        urls = mime.urls() if mime is not None and mime.hasUrls() else []
        paths: list[Path] = []
        for url in urls:
            if not url.isLocalFile():
                continue
            path = Path(url.toLocalFile())
            if path.exists():
                paths.append(path)
        return paths

    @staticmethod
    def _collect_drop_source_paths(paths: list[Path]) -> list[Path]:
        sources: list[Path] = []
        seen: set[str] = set()

        def add_source(path: Path) -> None:
            path_key = str(path)
            if path_key in seen or not is_accepted(path):
                return
            sources.append(path)
            seen.add(path_key)

        for path in paths:
            if path.is_dir():
                titles = discover_titles(path, min_duration_s=60.0)
                if titles:
                    add_source(titles[0].playlist_path)
                    continue
                if find_disc_root(path) is not None:
                    continue
                for child in sorted(path.rglob("*")):
                    if child.is_file():
                        add_source(child)
                continue
            if path.is_file():
                add_source(path)

        return sources

    def _handle_source_drop_paths(self, paths: list[Path]) -> bool:
        sources = MainWindow._collect_drop_source_paths(paths)
        if not sources:
            return False
        # Page quittée d'abord : refusée (réglages non enregistrés, « Annuler »), le dépôt
        # est consommé sans rien ajouter.
        if MainWindow._open_container_panel(self):
            self._remux_panel.add_sources(sources)
        return True

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        event_type = event.type()
        if event_type in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop):
            local_paths = self._local_paths_from_drop_event(event)
            if not local_paths:
                return super().eventFilter(watched, event)

            has_possible_source = any(
                path.is_dir() or (path.is_file() and is_accepted(path))
                for path in local_paths
            )
            if not has_possible_source:
                return super().eventFilter(watched, event)

            if event_type == QEvent.Type.Drop and not self._handle_source_drop_paths(local_paths):
                return super().eventFilter(watched, event)

            accept = getattr(event, "acceptProposedAction", None)
            if callable(accept):
                accept()
            return True

        return super().eventFilter(watched, event)

    # ------------------------------------------------------------------
    # Signaux
    # ------------------------------------------------------------------

    def _connect_signals(self) -> None:
        self._encode_panel.set_preview_guard(self._extensions_idle)
        self._hdr_panel.set_extensions_guard(self._extensions_idle)
        self._encode_panel.preview_running_changed.connect(self._on_tools_usage_changed)
        self._hdr_panel.tools_in_use_changed.connect(self._on_tools_usage_changed)
        self._tool_admission.changed.connect(self._sync_extension_actions)
        self._dovi_panel.set_operation_start_guard(self._can_start_operation)
        self._remux_panel.set_operation_start_guard(self._can_start_operation)
        self._sidebar.page_changed.connect(self._stack.setCurrentIndex)
        self._stack.leave_refused.connect(lambda: self._sidebar.select_page(self._stack.currentIndex()))
        self._stack.currentChanged.connect(self._on_active_page_changed)
        self._hybrid_panel.set_operation_start_guard(self._can_start_operation)
        self._hybrid_panel.use_global_controls()
        self._dovi_panel.use_global_controls()
        self._dovi_panel.forced_rerun_requested.connect(lambda: self._launch_operation("merge_dovi"))
        self._hybrid_panel.ready_changed.connect(self._on_ready_changed)
        self._dovi_panel.ready_changed.connect(self._on_ready_changed)
        self._hybrid_panel.op_state_changed.connect(self._on_hybrid_op_state)
        self._hybrid_panel.op_progress.connect(self._on_hybrid_progress)
        self._hybrid_panel.op_progress_pct.connect(self._on_hybrid_progress_pct)
        self._encode_panel.operation_changed.connect(self._request_operation_refresh)
        self._remux_panel.operation_changed.connect(self._request_operation_refresh)
        self._remux_panel.operation_changed.connect(self._encode_panel.follow_output_genre)
        self.log_requested.connect(self._on_log_requested)
        # Migrations de la configuration : écrites et journalisées une fois, au démarrage.
        persist_migrations = getattr(self._config, "persist_load_migrations", None)
        for notice in list(persist_migrations() or []) if callable(persist_migrations) else []:
            self.log_requested.emit("INFO", translate_text(str(notice)))
        self._log_panel.collapse_toggled.connect(self._on_log_collapsed)
        self._log_panel.startup_expanded_changed.connect(self._on_log_startup_changed)
        # MergeDoviPanel → LogPanel global (QueuedConnection : signal émis depuis threads)
        self._dovi_panel.log_message.connect(
            lambda level, message: self.log_requested.emit(level, "[DOVI] " + message),
            Qt.ConnectionType.QueuedConnection,
        )
        # MergeDoviPanel → bandeau de progression global (barre indéterminée jaune
        # + libellé d'étape, faute de progression chiffrée native sur ce workflow)
        self._dovi_panel.op_state_changed.connect(self._on_dovi_op_state)
        # Pourcentage des outils dovi_tool / hdr10plus_tool → barre globale.
        # Reset implicite à 0 émis par le panel à chaque step_started.
        self._dovi_panel.op_progress_pct.connect(
            self._on_dovi_op_progress_pct, Qt.ConnectionType.QueuedConnection
        )
        self._dovi_panel.op_progress.connect(self._on_dovi_progress, Qt.ConnectionType.QueuedConnection)
        self._dovi_panel.tool_output.connect(self._on_tool_output_requested, Qt.ConnectionType.QueuedConnection)
        # EncodePanel → LogPanel global
        self._encode_panel.log_message.connect(
            lambda level, message: self.log_requested.emit(level, "[ENCODE] " + message),
            Qt.ConnectionType.QueuedConnection,
        )
        self._encode_panel.failed_work_dir_retained.connect(self._on_failed_work_dir_retained)
        # RemuxPanel → LogPanel global
        self._remux_panel.log_message.connect(
            lambda level, message: self.log_requested.emit(level, "[REMUX] " + message),
            Qt.ConnectionType.QueuedConnection,
        )
        # HybridStudio → LogPanel global
        self._hybrid_panel.log_message.connect(
            lambda level, message: self.log_requested.emit(level, "[HYBRID] " + message),
            Qt.ConnectionType.QueuedConnection,
        )
        self._hybrid_panel.open_in_remux.connect(self._on_hybrid_open_in_remux)
        # HDR Studio → LogPanel global ; clic droit « Inspecter le HDR… » des panneaux
        self._hdr_panel.log_message.connect(
            lambda level, message: self.log_requested.emit(level, "[HDR] " + message),
            Qt.ConnectionType.QueuedConnection,
        )
        self._remux_panel.hdr_studio_requested.connect(self._open_hdr_studio)
        # Sous-titres Studio : « Éditer les répliques… » du Conteneur, retour après validation
        self._subtitle_panel.log_message.connect(
            lambda level, message: self.log_requested.emit(level, "[MEDIA] " + message))
        self._remux_panel.cue_editor_requested.connect(self._open_subtitle_studio)
        self._subtitle_panel.container_requested.connect(self._open_container_panel)
        self._hdr_panel.apply_to_encode_requested.connect(self._apply_hdr_levels_to_encode)
        # HDR Studio → barre d'exécution (écriture du fichier corrigé) ; sortie des outils → journal verbose
        self._hdr_panel.op_state_changed.connect(lambda state, label: self._on_studio_op_state("hdr", state, label))
        self._hdr_panel.op_progress_pct.connect(self._on_hdr_progress_pct)
        self._hdr_panel.ready_changed.connect(self._on_ready_changed)
        self._hdr_panel.tool_output.connect(self._on_tool_output_requested, Qt.ConnectionType.QueuedConnection)
        self._encode_panel.fel_analysis_requested.connect(self._open_fel_analyzer)
        self._encode_panel.hdr_studio_requested.connect(self._open_hdr_studio)
        self._remux_panel.tool_output.connect(
            self._on_tool_output_requested, Qt.ConnectionType.QueuedConnection
        )
        self._remux_panel.extract_started.connect(self._on_remux_extract_started)
        self._remux_panel.audio_sync_started.connect(self._on_remux_audio_sync_started)
        self._remux_panel.audio_sync_finished.connect(self._on_remux_audio_sync_finished)
        self._remux_panel.subtitle_sync_started.connect(self._on_remux_audio_sync_started)
        self._remux_panel.subtitle_sync_finished.connect(self._on_remux_audio_sync_finished)
        # RemuxPanel → EncodePanel : pistes partagées + chemin de sortie commun
        self._remux_panel.video_tracks_changed.connect(self._encode_panel.set_video_tracks)
        self._dashboard.vulkan_ready.connect(self._encode_panel.set_vulkan_capability)
        self._wire_extensions()
        self._remux_panel.audio_tracks_changed.connect(self._encode_panel.set_audio_tracks)
        self._remux_panel.sources_reset.connect(self._encode_panel.reset)
        self._encode_panel.video_tracks_encoding_changed.connect(self._remux_panel.update_video_track_encoding)
        self._encode_panel.audio_track_meta_changed.connect(self._remux_panel.update_audio_track_meta)
        self._encode_panel.audio_track_encoding_changed.connect(self._remux_panel.update_audio_track_encoding)
        self._encode_panel.audio_track_add_requested.connect(self._remux_panel.add_audio_track_variant)
        self._encode_panel.audio_track_remove_requested.connect(self._remux_panel.remove_audio_track_variant)
        self._encode_panel.set_output_provider(self._remux_panel.current_output_path)
        self._encode_panel.set_file_title_provider(self._remux_panel.current_file_title)
        self._encode_panel.set_extra_attachments_provider(self._remux_panel.current_extra_attachments)
        self._encode_panel.set_tmdb_cover_provider(self._remux_panel.current_tmdb_cover)
        self._encode_panel.set_tag_overrides_provider(self._remux_panel.current_tag_overrides)
        self._encode_panel.set_chapters_provider(self._remux_panel.current_chapter_overrides)
        self._encode_panel.set_mux_backend_provider(self._remux_panel.current_mux_backend)
        self._remux_panel.mux_backend_changed.connect(
            lambda _backend: self._encode_panel.refresh_command_preview()
        )
        # État "prêt" → bouton Exécuter
        self._remux_panel.ready_changed.connect(self._on_ready_changed)
        self._encode_panel.ready_changed.connect(self._on_ready_changed)
        self._settings_panel.settings_saved.connect(self._on_settings_saved)
        self._settings_panel.restart_requested.connect(self._request_restart)

    def _wire_extensions(self) -> None:
        """Extensions : sonde → contrôleurs → badges, page Extensions, encodages ; flux des versions lu en tâche de fond."""
        rife, trt, fel, ocr = self._rife_controller, self._trt_controller, self._fel_controller, self._ocr_controller
        panel = self._extensions_panel
        for ctrl in (rife, trt, fel, ocr):
            ctrl.probe_requested.connect(self._dashboard.start_accel_detection)
            ctrl.log_message.connect(lambda level, message: self.log_requested.emit(level, message))
        rife.state_changed.connect(self._dashboard.set_rife_state)
        rife.state_changed.connect(panel.set_rife_state)
        fel.state_changed.connect(panel.set_fel_state)
        ocr.state_changed.connect(panel.set_ocr_state)
        fel.state_changed.connect(lambda _: self._encode_panel._sync_dovi_profile_options())
        rife.state_changed.connect(self._encode_panel.set_rife_state)
        rife.workflow_changed.connect(self._encode_panel.refresh_rife_tool)
        self._dashboard.rife_badge_clicked.connect(self.show_extensions_page)
        self._dashboard.trt_capability.connect(trt.set_capability)
        self._dashboard.trt_badge_clicked.connect(self._on_trt_badge_clicked)
        trt.state_changed.connect(self._dashboard.set_trt_state)
        trt.state_changed.connect(panel.set_trt_state)
        trt.state_changed.connect(self._on_trt_state_changed)
        trt.workflow_changed.connect(self._apply_trt_plugin_to_encode)
        panel.install_requested.connect(self._on_extension_install_requested)
        panel.update_requested.connect(
            lambda plugin_id: self._mutate_extension(plugin_id, self._extension_controller(plugin_id).update))
        panel.remove_requested.connect(self._on_extension_remove_requested)
        panel.trt_enabled_toggled.connect(trt.set_enabled)
        panel.auto_update_toggled.connect(trt.set_auto_update)
        for ctrl in (rife, trt, fel, ocr):
            ctrl.state_changed.connect(self._refresh_extensions_update_dot, Qt.ConnectionType.QueuedConnection)
        panel.auto_update_toggled.connect(self._refresh_extensions_update_dot)
        panel.set_rife_state(rife.state())
        panel.set_fel_state(fel.state())
        panel.set_ocr_state(ocr.state())
        panel.set_trt_state(trt.state())
        self._dashboard.set_rife_state(rife.state())
        self._refresh_extensions_update_dot()
        self._encode_panel.rife_install_requested.connect(lambda: self._mutate_extension(rife.spec.id, rife.install))
        self._encode_panel.trt_install_requested.connect(self._open_trt_install_dialog)
        self._encode_panel.extensions_page_requested.connect(self.show_extensions_page)
        self._apply_trt_plugin_to_encode()
        for ctrl in (rife, trt, fel, ocr):
            # Mise à jour automatique admise par la fenêtre : jamais pendant un traitement ou une autre modification.
            ctrl.set_update_gate(True)
            ctrl.auto_update_ready.connect(partial(self._defer_auto_update, ctrl), Qt.ConnectionType.QueuedConnection)
            ctrl.cleanup()
            ctrl.refresh_feed()
        self._sync_extension_actions()
        self._wire_nvencc_extension()

    def _wire_nvencc_extension(self) -> None:
        """NVEncC (extension externe) : carte de la page Extensions ; outil changé → configuration, encodeurs."""
        nvencc = self._nvencc_controller
        panel = self._extensions_panel
        nvencc.state_changed.connect(panel.set_nvencc_state)
        nvencc.state_changed.connect(self._refresh_extensions_update_dot, Qt.ConnectionType.QueuedConnection)
        nvencc.log_message.connect(lambda level, message: self.log_requested.emit(level, message))
        nvencc.tool_changed.connect(self._on_nvencc_tool_changed, Qt.ConnectionType.QueuedConnection)
        panel.set_nvencc_state(nvencc.state())
        nvencc.refresh(fetch_target=True)

    def _on_nvencc_tool_changed(self) -> None:
        """NVEncC installé ou supprimé : nouvelle résolution, détection des encodeurs, nouvel état de la carte."""
        self._config.refresh_nvencc_tool()
        self._encode_panel.refresh_nvencc_tool()
        self._dashboard.start_hw_detection()
        self._nvencc_controller.refresh()

    def _refresh_extensions_update_dot(self, *_args: object) -> None:
        """Point vert sur « Extensions » : une mise à jour attend une action de l'utilisateur."""
        pending = any(
            ctrl.manual_update_pending for ctrl in (
                self._rife_controller, self._trt_controller, self._fel_controller, self._ocr_controller,
                self._nvencc_controller,
            )
        )
        self._sidebar.set_page_update_available(self._PAGE_INDEX_BY_PANEL_KEY["extensions"], pending)

    def _extension_controller(self, plugin_id: str) -> PluginController | NvenccController:
        if plugin_id == NvenccController.plugin_id:
            return self._nvencc_controller
        return {ctrl.spec.id: ctrl for ctrl in (self._rife_controller, self._trt_controller, self._fel_controller,
                                                self._ocr_controller)}[plugin_id]

    # ------------------------------------------------------------------
    # Extensions : modifications admises seulement quand aucun outil n'est utilisé
    # ------------------------------------------------------------------

    def _tools_in_use(self) -> bool:
        """Traitement, aperçu d'encodage ou analyse HDR Studio en cours (outils et extensions utilisés)."""
        encode = getattr(self, "_encode_panel", None)
        hdr = getattr(self, "_hdr_panel", None)
        return bool(self._running or (encode is not None and encode.is_preview_running())
                    or (hdr is not None and hdr.tools_in_use()))

    def _extensions_idle(self) -> bool:
        """Vrai si aucune extension n'est en cours de modification (garde des traitements et analyses)."""
        admission = getattr(self, "_tool_admission", None)
        return admission is None or not admission.mutation_active()

    def _on_tools_usage_changed(self, *_args: object) -> None:
        self._tool_admission.usage_changed()

    def _sync_extension_actions(self) -> None:
        """Boutons de la page Extensions grisés pendant un usage des outils ou une autre modification."""
        admission = self._tool_admission
        if admission.tools_in_use():
            reason = translate_text("Indisponible pendant un traitement, un aperçu ou une analyse en cours.")
        elif admission.mutation_active():
            reason = translate_text("Une autre extension est en cours d'installation, de mise à jour ou de suppression.")
        else:
            reason = ""
        self._extensions_panel.set_actions_blocked(reason)

    def _extension_mutation_refused(self) -> bool:
        """Vrai (avec message) si une modification d'extension ne peut pas être admise maintenant."""
        admission = self._tool_admission
        if admission.tools_in_use():
            message = translate_text("Extension non modifiée : un traitement, un aperçu ou une analyse utilise les "
                                     "outils. Réessayez à sa fin.")
        elif admission.mutation_active():
            message = translate_text("Extension non modifiée : une autre extension est en cours d'installation, de "
                                     "mise à jour ou de suppression.")
        else:
            return False
        self.log_requested.emit("WARN", message)
        QMessageBox.information(self, translate_text("Extensions"), message)
        return True

    def _mutate_extension(self, plugin_id: str, start: Callable[[], bool],
                          confirm: Callable[[], bool] | None = None) -> bool:
        """Installe / met à jour / supprime une extension : admission vérifiée avant la question de confirmation
        et de nouveau après (un traitement a pu démarrer pendant la question)."""
        if self._extension_mutation_refused():
            return False
        if confirm is not None and not confirm():
            return False
        if self._extension_mutation_refused():
            return False
        return self._tool_admission.start_mutation(plugin_id, start)

    def _defer_auto_update(self, ctrl: PluginController) -> None:
        """Mise à jour automatique d'une extension : lancée dès qu'aucun outil ni aucune modification n'est actif."""
        self._tool_admission.defer(ctrl.spec.id, ctrl.update)

    def _on_extension_install_requested(self, plugin_id: str) -> None:
        if plugin_id == self._trt_controller.spec.id:
            self._open_trt_install_dialog()
        elif plugin_id == self._ocr_controller.spec.id:
            self._mutate_extension(plugin_id, self._ocr_controller.install, self._confirm_ocr_licenses)
        else:
            self._mutate_extension(plugin_id, self._extension_controller(plugin_id).install)

    def _confirm_ocr_licenses(self) -> bool:
        """Licences de mvo-ocr présentées avant l'installation (aucune à accepter : simple confirmation)."""
        from ui.panels.extensions_panel import ocr_licenses_html

        box = QMessageBox(QMessageBox.Icon.Question, translate_text("Reconnaissance du texte des sous-titres image (OCR)"),
                          translate_text("Installer l'extension OCR (≈ 100 Mo) ?"),
                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self)
        box.setTextFormat(Qt.TextFormat.RichText)
        box.setInformativeText(ocr_licenses_html(None))
        box.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        return box.exec() == QMessageBox.StandardButton.Yes

    @staticmethod
    def _confirm_question(parent: QWidget, title: str, text: str) -> Callable[[], bool]:
        return lambda: QMessageBox.question(parent, title, text) == QMessageBox.StandardButton.Yes

    def _on_extension_remove_requested(self, plugin_id: str) -> None:
        if plugin_id == NvenccController.plugin_id:
            self._mutate_extension(plugin_id, self._nvencc_controller.remove, self._confirm_question(
                self,
                translate_text("NVEncC (encodeur NVIDIA)"),
                translate_text(
                    "Supprimer NVEncC du dossier utilisateur ? Les encodeurs NVEncC ne seront plus proposés ; "
                    "il peut être réinstallé à tout moment depuis la page Extensions."
                ),
            ))
            return
        if plugin_id in (self._fel_controller.spec.id, self._ocr_controller.spec.id):
            self._mutate_extension(plugin_id, self._extension_controller(plugin_id).remove)
            return
        if plugin_id == self._trt_controller.spec.id:
            self._on_trt_remove_requested()
            return
        self._mutate_extension(plugin_id, self._rife_controller.remove, self._confirm_question(
            self,
            translate_text("Moteur vidéo MVO (débruitage, interpolation)"),
            translate_text(
                "Supprimer le moteur vidéo MVO ? Le débruitage MVO-R2 et l'interpolation ne seront plus proposés "
                "à l'encodage ; l'extension peut être réinstallée à tout moment."
            ),
        ))

    def _apply_trt_plugin_to_encode(self) -> None:
        self._encode_panel.set_trt_plugin(self._trt_controller.plugin_dir())

    def _on_trt_state_changed(self, state: object) -> None:
        self._encode_panel.set_trt_state(state)

    def _on_trt_badge_clicked(self) -> None:
        state = self._trt_controller.state()
        if state.installed is None and state.compatible and not state.busy:
            self._open_trt_install_dialog()
            return
        self.show_extensions_page()

    def show_extensions_page(self) -> None:
        """Ouvre la page Extensions (badges du tableau de bord, liens des fonctions)."""
        MainWindow._show_page(self, self._PAGE_INDEX_BY_PANEL_KEY["extensions"])

    def _open_trt_install_dialog(self) -> None:
        from ui.dialogs.plugin_install_dialog import PluginInstallDialog

        state = self._trt_controller.state()
        if state.busy or state.installed is not None:
            return
        device = str(getattr(state.capability, "device", "") or "")
        self._mutate_extension(
            self._trt_controller.spec.id, self._trt_controller.install,
            lambda: PluginInstallDialog(device, self).exec() == QDialog.DialogCode.Accepted,
        )

    def _on_trt_remove_requested(self) -> None:
        self._mutate_extension(self._trt_controller.spec.id, self._trt_controller.remove, self._confirm_question(
            self,
            translate_text("Accélération NVIDIA (TensorRT)"),
            translate_text(
                "Supprimer l'accélération NVIDIA (TensorRT) ? L'interpolation MVO-RIFE continuera sur le GPU "
                "(Vulkan) ; l'extension peut être réinstallée à tout moment."
            ),
        ))

    def _apply_locale(self) -> None:
        set_current_language(self._config.language)
        install_qt_translations()
        apply_translations(self)
        self._sidebar._refresh_support_button()
        # statut de la barre d'opération (texte dynamique, hors apply_translations) recalculé dans la langue
        self._request_operation_refresh()

    # ------------------------------------------------------------------
    # Bouton "Exécuter l'opération" — logique hybride remux / encode
    # ------------------------------------------------------------------

    def _request_operation_refresh(self, *_args) -> None:
        if hasattr(self, "_shutdown"):
            return
        if not self._operation_refresh_timer.isActive():
            self._operation_refresh_timer.start()

    def _operation_signature(self, owner: str) -> object:
        """Configuration effective, indépendante des sondes et de l'état occupé."""
        if owner == "hybrid":
            panel = self._hybrid_panel
            return (
                panel._settings_signature(),
                tuple((episode.master_file, tuple((source.path if source else None, path)
                       for source, path in episode.donor_files)) for episode in panel.matrix_episodes),
                tuple(sorted(panel.jobs.items())),
            )
        if owner == "hdr":
            return repr(self._hdr_panel._editor.readiness()[0])
        if owner == "merge_dovi":
            dovi_panel = self._dovi_panel
            section = dovi_panel._config_section
            return (dovi_panel._file_section.film1, dovi_panel._file_section.film2, section.dovi_profile,
                    section.metadata_adjustment, section.work_dir, section.output_dir)
        return (self._encode_panel.collect_config(), self._remux_panel.collect_config())

    def _remember_operation_result(self, owner: str, status: str, message: str) -> None:
        self._last_operation_result = (owner, status, message)
        # Les pistes et calibrations sont mutables : une copie permet de
        # distinguer une édition réelle d'une simple notification de readiness.
        self._last_operation_signature = copy.deepcopy(self._operation_signature(owner))
        if owner == "media":
            self._remux_panel.output_bar.refresh_state()   # fichier publié : signalé comme existant

    def _on_ready_changed(self, _ready: bool) -> None:
        self._request_operation_refresh()

    def _on_active_page_changed(self, page: int) -> None:
        self._sidebar.select_page(page)
        # Fichier de sortie : une seule barre, suivie par la page média affichée (Encodage ou Conteneur).
        if page == 2:
            self._encode_panel.host_output_bar(self._remux_panel.output_bar)
        elif page == 3:
            self._remux_panel.host_output_bar(self._remux_panel.output_bar)
        self._refresh_operation_bar()

    def _operation_states(self) -> list[OperationState]:
        encode = self._encode_panel.collect_config()
        encoding = encode is not None and not self._encode_panel.is_pure_copy(encode)
        remux = self._remux_panel.collect_config()
        config = encode if encoding else remux
        # Méthode « auto » de conversion de cadence en cours d'analyse : le traitement l'attend.
        analysing = self._remux_panel.cadence_resolution_pending()
        ready = config is not None and not analysing
        output = config.output if config is not None else None
        # Chemin visible dans la barre « Fichier de sortie » : la barre d'opération résume le traitement.
        media = OperationState(
            "media", 2 if encoding else 3,
            translate_text("Remux & Encode"),
            media_operation_summary(remux, encode if encoding else None) if config is not None
            else translate_text("Projet média partagé entre remux et encodage"),
            ready, translate_text("Analyse de la hauteur audio en cours (conversion de cadence).") if analysing
            else translate_text("Ajoutez une source et renseignez le fichier de sortie."),
            project=output.name if output else "",
        )
        return [media, self._hybrid_panel.operation_state(), self._dovi_panel.operation_state(),
                self._hdr_panel.operation_state()]

    def _refresh_operation_bar(self) -> None:
        if not hasattr(self, "_action_bar"):
            return
        operations = self._operation_states()
        active = {1: "merge_dovi", 2: "media", 3: "media", 4: "hybrid", 7: "hdr"}.get(self._stack.currentIndex())
        label = ""
        if self._running:
            active = {"encode": "media", "remux": "media", "extract": "media", "audio_sync": "media"}.get(self._op_mode, self._op_mode)
            label = translate_text({
                "hybrid": "Hybridation en cours…", "merge_dovi": "Fusion DoVi en cours…",
                "hdr": "Correction HDR en cours…",
                "encode": "Encodage en cours…", "remux": "Remuxage en cours…",
                "extract": "Extraction en cours…", "audio_sync": "Synchronisation en cours…",
            }.get(self._op_mode, "Opération en cours…"))
        current = next((op for op in operations if op.key == active and op.ready), None)
        project = (current.project or Path(current.summary.split(" ← ", 1)[0]).name) if current else ""
        result = self._last_operation_result
        if result is not None and not self._running:
            if self._operation_signature(result[0]) != self._last_operation_signature:
                self._last_operation_result = result = None
        if not self._running and result is not None:
            key, status, message = result
            if key == active:
                retry_label = translate_text({"hybrid": "Relancer l’hybridation", "merge_dovi": "Relancer la fusion", "hdr": "Relancer la correction",
                                            "media": "Relancer l’opération"}.get(key, "Relancer l’opération"))
                operations = [replace(op, summary=message, label=retry_label if status == "failed" else op.label) if op.key == key else op for op in operations]
        self._action_bar.set_operations(operations, active, label)
        if not self._running:
            self._prog_widget.setVisible(result is not None and result[0] == active and result[1] == "finished")
        # Les studios de recalage modaux possèdent leur propre annulation.
        if self._running and self._op_mode == "audio_sync" and self._signals is None:
            self._cancel_btn.hide()
        count = sum(op.ready for op in operations)
        self._ready_badge.setText(translate_text("Opération en cours") if self._running else
                                  translate_text("1 opération prête") if count == 1 else
                                  translate_text("{count} opérations prêtes", count=count))
        self._workspace_title.setText(translate_text("Espace de travail") + (f" · {project}" if project else ""))
        self._sidebar.set_ready_operations({op.page for op in operations if op.ready})

    def _launch_operation(self, key: str) -> None:
        if self._running:
            return
        operation = next((op for op in self._operation_states() if op.key == key), None)
        if operation is None or not operation.ready:
            self._refresh_operation_bar()
            return
        if not (key == "media" and self._stack.currentIndex() in (2, 3)):
            if not self._show_page(operation.page):
                self._refresh_operation_bar()
                return
            # Réglages éventuellement enregistrés depuis la popup : état relu avant de lancer.
            operation = next((op for op in self._operation_states() if op.key == key), None)
            if self._running or operation is None or not operation.ready:
                self._refresh_operation_bar()
                return
        self._last_operation_result = None
        self._expand_log_panel()
        if key == "hybrid":
            self._hybrid_panel.run()
        elif key == "merge_dovi":
            self._dovi_panel._on_run()
        elif key == "hdr":
            self._hdr_panel.run()
        else:
            self._run_media_operation()
        self._refresh_operation_bar()

    def _on_run(self) -> None:
        active = {1: "merge_dovi", 2: "media", 3: "media", 4: "hybrid", 7: "hdr"}.get(self._stack.currentIndex())
        if active is None:
            self._action_bar.open_menu()
        else:
            self._launch_operation(active)

    def _on_remux_extract_started(self, task_signals: object, metadata: object) -> None:
        if not isinstance(task_signals, TaskSignals):
            return
        if self._running:
            return

        data = metadata if isinstance(metadata, dict) else {}
        duration_raw = data.get("duration_s")
        self._op_extract_duration_s = (
            float(duration_raw)
            if isinstance(duration_raw, (int, float)) and duration_raw > 0
            else None
        )
        label = str(data.get("label") or translate_text("Extraction du sous-titre")).strip()
        output_name = str(data.get("output_name") or "").strip()
        if output_name:
            label = translate_text("{label} vers {name}", label=label, name=output_name)

        self._running = True
        self._op_start = time.monotonic()
        self._op_mode = "extract"
        self._signals = task_signals
        self._ffmpeg_version_logged = False
        self._op_encode_config = None
        self._eta_tracker_video.reset()
        self._op_stage_label = label
        self._reset_multi_encode_progress_tracking()

        self._run_btn.setEnabled(False)
        self._cancel_btn.setVisible(True)
        self._prog_bar.setRange(0, 100)
        self._prog_bar.setValue(0)
        self._prog_bar.setStyleSheet(self._progress_bar_stylesheet(_Colors.ACCENT))
        self._prog_lbl.setText(label)
        self._prog_widget.setVisible(True)
        self._status_lbl.setText(translate_text("Extraction en cours…"))
        self._start_prep_progress()

        task_signals.progress.connect(self._on_op_progress, Qt.ConnectionType.QueuedConnection)
        if hasattr(task_signals, "progress_pct"):
            task_signals.progress_pct.connect(self._on_op_progress_pct, Qt.ConnectionType.QueuedConnection)
        task_signals.connect_terminal(
            finished=lambda _: self._on_op_finished(success=True),
            failed=lambda msg, _exc: self._on_op_finished(success=False, error=msg),
            cancelled=self._on_op_cancelled,
        )

    def _on_remux_audio_sync_started(self, metadata: object) -> None:
        if self._running:
            return

        data = metadata if isinstance(metadata, dict) else {}
        label = str(data.get("label") or translate_text("Synchronisation audio")).strip()

        self._running = True
        self._op_start = time.monotonic()
        self._op_mode = "audio_sync"
        self._signals = None
        self._ffmpeg_version_logged = False
        self._op_encode_config = None
        self._eta_tracker_video.reset()
        self._op_stage_label = label
        self._reset_multi_encode_progress_tracking()

        self._run_btn.setEnabled(False)
        self._cancel_btn.setVisible(False)
        self._prog_bar.setRange(0, 100)
        self._prog_bar.setValue(0)
        self._prog_bar.setStyleSheet(self._progress_bar_stylesheet(_Colors.WARN))
        self._prog_lbl.setText(label)
        self._prog_widget.setVisible(True)
        self._status_lbl.setText(label)
        self._start_prep_progress()

    def _on_remux_audio_sync_finished(self, success: bool, _metadata: object) -> None:
        if self._op_mode != "audio_sync":
            return
        self._on_op_finished(success=bool(success))

    def _can_start_operation(self) -> bool:
        if self._running:
            return False
        admission = getattr(self, "_tool_admission", None)
        if admission is not None and admission.mutation_active():
            self._report_blocking_errors([
                translate_text("Une extension est en cours d'installation, de mise à jour ou de suppression : "
                               "attendez sa fin."),
            ])
            return False
        if self._encode_panel.is_preview_running():
            self._report_blocking_errors([
                translate_text("Une preview est en cours de génération : attendez sa fin ou annulez-la."),
            ])
            return False
        return True

    def _run_media_operation(self, requested: tuple[object, ...] | None = None) -> None:
        """Lance le traitement des panneaux ; ``requested`` : réglages du clic, si le lancement a attendu une détection."""
        if not self._can_start_operation():
            return
        self._ffmpeg_version_logged = False

        remux_cfg  = self._remux_panel.collect_config()
        encode_cfg = self._encode_panel.collect_config()
        launched = copy.deepcopy((remux_cfg, encode_cfg))   # pistes modifiables sur place
        if requested is not None and launched != requested:
            self.log_requested.emit("WARN", translate_text(
                "Traitement modifié pendant la détection du GPU : non lancé, relancer pour confirmer."))
            return

        # ── Décision du mode ────────────────────────────────────────────────
        # Encode si une source vidéo est sélectionnée ET (codec ≠ copy ou HDR actif)
        if encode_cfg is None:
            use_encode = False
        else:
            use_encode = not self._encode_panel.is_pure_copy(encode_cfg)

        if use_encode:
            assert encode_cfg is not None
            if not self._encode_panel.confirm_dovi_geometry_alignment_if_needed(self):
                return
            # Re-collecter la configuration si le recadrage a été appliqué dans l'interface
            encode_cfg = self._encode_panel.collect_config()
            assert encode_cfg is not None
            launched = (launched[0], copy.deepcopy(encode_cfg))
            # Enrichir l'encode config avec les sous-titres / chapitres du remux
            if remux_cfg is not None:
                encode_cfg = self._merge_remux_extras(encode_cfg, remux_cfg)
            if self._encode_panel.defer_until_vulkan_known(encode_cfg, lambda: self._run_media_operation(launched)):
                return
            errors = self._encode_panel.validate_config(encode_cfg)
            if errors:
                self._report_blocking_errors(errors)
                return
            existing = confirm_output(self, encode_cfg.output)
            if existing is None:
                return
            self._op_mode = "encode"
            self._op_encode_config = encode_cfg
            self.log_requested.emit("INFO", f"[MEDIA] Encodage → {encode_cfg.output.name}")
            try:
                signals = self._encode_panel.run_operation(encode_cfg, existing=existing)
            except OutputRefusedError:
                self._report_blocking_errors([destination_changed_message(encode_cfg.output)])
                return
            except EncodeError as exc:
                self._report_blocking_errors([str(exc)])
                return

        elif remux_cfg is not None:
            self._op_encode_config = None
            errors = self._remux_panel.validate_config(remux_cfg)
            if errors:
                self._report_blocking_errors(errors)
                return
            existing = confirm_output(self, remux_cfg.output)
            if existing is None:
                return
            self._op_mode = "remux"
            self.log_requested.emit("INFO", f"[MEDIA] Remuxage → {remux_cfg.output.name}")
            try:
                signals = self._remux_panel.run_operation(remux_cfg, existing=existing)
            except OutputRefusedError:
                self._report_blocking_errors([destination_changed_message(remux_cfg.output)])
                return
            except RemuxError as exc:
                self._report_blocking_errors([str(exc)])
                return

        else:
            self.log_requested.emit("WARN", "[MEDIA] Aucune opération configurée.")
            return

        # ── Connexion des signaux de progression ────────────────────────────
        self._running  = True
        self._op_start = time.monotonic()
        self._signals  = signals
        self._run_btn.setEnabled(False)
        self._cancel_btn.setVisible(True)
        self._cancel_btn.setEnabled(True)
        self._expand_log_panel()
        self._eta_tracker_video.reset()
        self._op_stage_label = ""
        self._reset_multi_encode_progress_tracking()
        if self._op_mode == "encode" and self._op_encode_config is not None:
            self._op_encode_progress = EncodeProgressTracker(
                duration_s=self._encode_panel.get_duration_s(),
                total_frames=self._encode_panel.get_total_frames(),
                targets=self._encode_panel.get_video_progress_targets(self._op_encode_config),
            )
        self._prep_progress_active = False
        if self._prep_progress_timer.isActive():
            self._prep_progress_timer.stop()
        self._prog_bar.setRange(0, 100)
        self._prog_bar.setValue(0)
        self._prog_bar.setStyleSheet(self._progress_bar_stylesheet(_Colors.ACCENT))
        self._prog_lbl.setText("")
        self._prog_widget.setVisible(True)
        label = translate_text("Encodage en cours…") if self._op_mode == "encode" else translate_text("Remuxage en cours…")
        self._status_lbl.setText(label)
        self._start_prep_progress()

        signals.progress.connect(self._on_op_progress, Qt.ConnectionType.QueuedConnection)
        if hasattr(signals, "progress_pct"):
            signals.progress_pct.connect(self._on_op_progress_pct, Qt.ConnectionType.QueuedConnection)
        signals.connect_terminal(
            finished=lambda _: self._on_op_finished(success=True),
            failed=lambda msg, _exc: self._on_op_finished(success=False, error=msg),
            cancelled=self._on_op_cancelled,
        )

    def _merge_remux_extras(
        self,
        encode_cfg: "EncodeConfig",
        remux_cfg: "RemuxConfig",
    ) -> "EncodeConfig":
        from core.workflows.encode.remux_bridge import merge_remux_into_encode_config

        return merge_remux_into_encode_config(encode_cfg, remux_cfg)

    def _reset_multi_encode_progress_tracking(self) -> None:
        if self._op_encode_multi_reselect_timer.isActive():
            self._op_encode_multi_reselect_timer.stop()
        self._op_encode_progress = EncodeProgressTracker()

    def _multi_encode_progress_parts(self, snapshot: ProgressSnapshot) -> list[str]:
        """Libellé de la piste / passe affichée (encodage multi-pistes)."""
        order = snapshot.track or 0
        total_tracks = snapshot.track_count or 0
        track_label = (
            translate_text("Piste vidéo {current}/{total}", current=order, total=total_tracks)
            if order > 0 and total_tracks > 1
            else translate_text("Piste vidéo")
        )
        parts = [track_label]
        if snapshot.pass_index is not None and (snapshot.pass_count or 1) > 1:
            parts.append(
                translate_text("passe {current}/{total}", current=snapshot.pass_index, total=snapshot.pass_count)
            )
        if snapshot.pct is not None:
            parts.append(f"{snapshot.pct}%")
        if snapshot.fps is not None and snapshot.fps > 0:
            parts.append(f"{float(snapshot.fps):.1f} fps")
        if snapshot.eta_s is not None:
            parts.append(f"ETA {_fmt_eta(snapshot.eta_s)}")
        return parts

    def _reevaluate_multi_encode_progress(self) -> None:
        tracker = self._op_encode_progress
        if not self._running or self._op_mode != "encode" or not tracker.states:
            return
        snapshot = tracker.multi_snapshot(time.monotonic())
        if snapshot is None:
            return
        if snapshot.pct is not None:
            self._stop_prep_progress()
            self._prog_bar.setValue(snapshot.pct)
        self._prog_lbl.setText(self._format_progress_label(*self._multi_encode_progress_parts(snapshot)))
        if len(tracker.states) > 1 and not self._op_encode_multi_reselect_timer.isActive():
            self._op_encode_multi_reselect_timer.start()

    def _handle_encode_internal_progress(self, line: str) -> bool:
        payload = _parse_encode_internal_progress(line)
        if payload is None:
            return False
        if str(payload.get("kind") or "") != "encode_ffmpeg":
            return False

        label = str(payload.get("label") or "").strip()
        if not label.startswith("ffmpeg-video-"):
            return True

        event = str(payload.get("event") or "").strip().lower()
        raw_line = str(payload.get("line") or "")
        tracker = self._op_encode_progress
        now = time.monotonic()
        tracker.state(label, now)

        if event == "done":
            tracker.internal_done(label, now)
            self._reevaluate_multi_encode_progress()
            return True

        if raw_line.startswith("$ "):
            self.log_requested.emit("INFO", f"[MEDIA] {raw_line}")
            return True

        tracker.internal_line(label, raw_line, now)
        self._reevaluate_multi_encode_progress()

        if _is_encode_progress_noise(raw_line) or _is_libvmaf_noise(raw_line):
            return True
        if _is_ffmpeg_info_noise(raw_line):
            return True
        if _is_encode_stage_message(raw_line):
            if _is_encode_indeterminate_stage(raw_line):
                self._start_prep_progress()
            else:
                self._stop_prep_progress()
            self._op_stage_label = raw_line.strip()
            self._prog_lbl.setText(raw_line)
            return True
        if self._is_debug_tool_line(raw_line):
            self._log_debug_only(raw_line, label=label)
            return True
        self.log_requested.emit("INFO", f"[MEDIA] {raw_line}")
        return True

    def _on_op_progress_pct(self, pct: int) -> None:
        self._stop_prep_progress()
        self._prog_bar.setRange(0, 100)
        self._prog_bar.setValue(max(0, min(100, int(pct))))
        if hasattr(self, "_format_progress_label"):
            parts = [f"{int(pct)}%"]
            self._prog_lbl.setText(self._format_progress_label(*parts))

    def _on_op_progress(self, line: str) -> None:
        """Gère la progression selon le mode (remux ou encode)."""
        self._capture_verbose_progress_line(line)
        bluray = bluray_progress_label(line)
        if bluray is not None:
            phase, pct = bluray
            self._stop_prep_progress()
            if pct is None:
                self._prog_bar.setRange(0, 0)
            else:
                self._prog_bar.setRange(0, 100)
                self._prog_bar.setValue(pct)
            label = translate_text("Blu-ray P7 — {phase}", phase=translate_text(phase))
            self._prog_lbl.setText(label if pct is None else f"{label}  ·  {pct}%")
            return
        native_label = native_mux_progress_label(line)
        if native_label is not None:
            self._stop_prep_progress()
            m = re.search(r"(\d+)%", line)
            if m:
                pct = int(m.group(1))
                self._prog_bar.setRange(0, 100)
                self._prog_bar.setValue(max(0, min(100, pct)))
            else:
                self._prog_bar.setRange(0, 0)
            self._prog_lbl.setText(native_label)
            return
        # Banner/listing ffmpeg : ne pas pourrir l'UI mais loguer la version
        # la 1re fois pour traçabilité standard. Le verbose file a déjà la
        # ligne complète via _capture_verbose_progress_line ci-dessus.
        if line.startswith("ffmpeg version "):
            if not self._ffmpeg_version_logged:
                self._ffmpeg_version_logged = True
                # Extraire "ffmpeg version 7.1.3" jusqu'au premier "Copyright".
                short = line.split(" Copyright", 1)[0].strip()
                self.log_requested.emit("INFO", f"[MEDIA] {short}")
            return
        if _is_ffmpeg_info_noise(line):
            return
        sync_stage = _parse_sync_rewrite_stage_progress(line)
        if sync_stage is not None:
            self._stop_prep_progress()
            self._op_stage_label = _sync_rewrite_stage_label(*sync_stage)
            self._prog_lbl.setText(self._op_stage_label)
            return
        if self._op_mode == "extract":
            if line.startswith("$ "):
                self._stop_prep_progress()
                self.log_requested.emit("INFO", f"[MEDIA] {line}")
                return
            elapsed_video = ffmpeg_progress_seconds(line)
            if elapsed_video is not None:
                dur = self._op_extract_duration_s or self._remux_panel.get_duration_s()
                if dur and dur > 0:
                    self._stop_prep_progress()
                    pct = min(99, int(elapsed_video / dur * 100))
                    self._prog_bar.setValue(pct)
                    self._eta_tracker_video.update(elapsed_video, time.monotonic())
                    eta_s = self._eta_tracker_video.eta(dur, elapsed_video)
                    eta_str = f"ETA {_fmt_eta(eta_s)}" if eta_s is not None else ""
                    self._prog_lbl.setText(self._format_progress_label(f"{pct}%", eta_str))
                else:
                    self._start_prep_progress()
                return
            if _is_encode_progress_noise(line):
                return
            self.log_requested.emit("INFO", f"[MEDIA] {line}")
            return
        if self._op_mode == "remux":
            if line.startswith("$ "):
                self._stop_prep_progress()
                self.log_requested.emit("INFO", f"[MEDIA] {line}")
                return
            elapsed_video = ffmpeg_progress_seconds(line)
            if elapsed_video is not None:
                self._stop_prep_progress()
                dur = self._remux_panel.get_duration_s()
                if dur and dur > 0:
                    pct = min(99, int(elapsed_video / dur * 100))
                    self._prog_bar.setValue(pct)
                    self._eta_tracker_video.update(elapsed_video, time.monotonic())
                    eta_s = self._eta_tracker_video.eta(dur, elapsed_video)
                    eta_str = f"ETA {_fmt_eta(eta_s)}" if eta_s is not None else ""
                    parts = [f"{pct}%", eta_str]
                    self._prog_lbl.setText(self._format_progress_label(*parts))
                return
            if _is_encode_progress_noise(line):
                return
            self.log_requested.emit("INFO", f"[MEDIA] {line}")
        else:
            if self._handle_encode_internal_progress(line):
                return
            if line.startswith(_PCT_SENTINEL):
                # Progression chiffrée des outils dovi_tool / hdr10plus_tool
                # (lecture pty). Bascule la barre globale en mode déterminé.
                try:
                    pct = int(line[len(_PCT_SENTINEL):].strip())
                except ValueError:
                    return
                self._stop_prep_progress()
                self._prog_bar.setRange(0, 100)
                self._prog_bar.setValue(max(0, min(100, pct)))
                if hasattr(self, "_format_progress_label"):
                    parts = [f"{pct}%"]
                    self._prog_lbl.setText(self._format_progress_label(*parts))
                return
            tracker = self._op_encode_progress
            if line.startswith("$ "):
                self._stop_prep_progress()
                self._tool_json_depth = 0  # bloc EditConfig éventuellement tronqué
                tracker.command_started()
                self.log_requested.emit("INFO", f"[MEDIA] {line}")
                return
            if _is_libvmaf_noise(line) and not _encode_uses_nvencc(getattr(self, "_op_encode_config", None)):
                return
            rife_progress_line = parse_rife_progress(line) is not None
            if self._is_debug_tool_line(line):
                self._log_debug_only(line)
                if not rife_progress_line:
                    return
            progress_event = (
                self._encode_panel.parse_progress_line(self._op_encode_config, line)
                if self._op_encode_config is not None
                else None
            )
            if progress_event is not None:
                snapshot = tracker.on_event(progress_event, time.monotonic())
                if snapshot.pct is not None:
                    self._stop_prep_progress()
                    self._prog_bar.setValue(snapshot.pct)
                fps_str = f"{snapshot.fps:.1f} fps" if snapshot.fps is not None and snapshot.fps > 0 else ""
                eta_str = f"ETA {_fmt_eta(snapshot.eta_s)}" if snapshot.eta_s is not None else ""
                if snapshot.pct_label or fps_str or eta_str:
                    self._prog_lbl.setText(self._format_progress_label(snapshot.pct_label, fps_str, eta_str))
                if progress_event.should_log:
                    self.log_requested.emit("INFO", f"[MEDIA] {progress_event.raw_line}")
                return
            outcome = tracker.on_line(line, time.monotonic())
            if outcome.handled:
                if outcome.elapsed_seen or outcome.snapshot is not None:
                    self._stop_prep_progress()
                if outcome.snapshot is not None:
                    snapshot = outcome.snapshot
                    self._prog_bar.setValue(snapshot.pct or 0)
                    fps_str = f"{snapshot.fps:.1f} fps" if snapshot.fps is not None and snapshot.fps > 0 else ""
                    eta_str = f"ETA {_fmt_eta(snapshot.eta_s)}" if snapshot.eta_s is not None else ""
                    self._prog_lbl.setText(self._format_progress_label(snapshot.pct_label, fps_str, eta_str))
                return
            if _is_encode_progress_noise(line):
                return
            if _is_encode_stage_message(line):
                tracker.stage_changed()
                if _is_encode_indeterminate_stage(line):
                    self._start_prep_progress()
                else:
                    self._stop_prep_progress()
                self._op_stage_label = line.strip()
                self._prog_lbl.setText(line)
            self.log_requested.emit("INFO", f"[MEDIA] {line}")

    def _expand_log_panel(self) -> None:
        """Déplie le panneau de logs (erreur à lire) sans attendre une action de l'utilisateur."""
        if self._log_panel.is_collapsed():
            self._log_panel.set_collapsed(False)
            self._on_log_collapsed(False)

    def _report_blocking_errors(self, errors: list[str]) -> None:
        """Erreurs empêchant le lancement : journal, logs dépliés et boîte récapitulative."""
        for error in errors:
            self.log_requested.emit("ERROR", f"[MEDIA] {error}")
        self._expand_log_panel()
        self._status_lbl.setText(translate_text("Configuration invalide."))
        shown = "\n".join(f"• {translate_text(error)}" for error in errors[:8])
        if len(errors) > 8:
            shown += "\n" + translate_text("… et {count} autre(s) (voir le journal).", count=len(errors) - 8)
        QMessageBox.warning(self, translate_text("Impossible de lancer l'opération"), shown)

    def _on_cancel_op(self) -> None:
        reply = QMessageBox.question(
            self,
            translate_text("Confirmer l'annulation"),
            translate_text("Annuler l'opération en cours ?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._cancel_btn.setEnabled(False)
        if self._op_mode == "hybrid":
            self._hybrid_panel.cancel()
        elif self._op_mode == "merge_dovi":
            self._dovi_panel._on_cancel()
        elif self._op_mode == "hdr":
            self._hdr_panel.cancel()
        elif self._signals is not None:
            self._signals.cancel()

    def _on_hybrid_op_state(self, state: str, label: str) -> None:
        self._on_studio_op_state("hybrid", state, label)

    def _on_dovi_op_state(self, state: str, label: str) -> None:
        self._on_studio_op_state("merge_dovi", state, label)

    def _on_studio_op_state(self, owner: str, state: str, label: str) -> None:
        if state == "started":
            self._op_mode = owner
            self._op_start = time.monotonic()
            self._op_encode_config = None
            self._signals = None
            self._running = True
            self._op_stage_label = label
            self._cancel_btn.setEnabled(True)
            self._prog_widget.show()
            self._prog_bar.setRange(0, 0)
            self._prog_lbl.setText(label)
            self._expand_log_panel()
        elif self._op_mode != owner:
            return
        elif state == "step":
            self._stop_prep_progress()
            self._op_stage_label = label
            self._prog_bar.setRange(0, 0)
            self._prog_lbl.setText(label)
            if owner == "hybrid":
                self._hybrid_episode_label = label
        else:
            self._stop_prep_progress()
            self._running = False
            self._prog_bar.setRange(0, 100)
            self._prog_bar.setValue(100 if state == "finished" else 0)
            self._prog_lbl.setText(label)
            self._status_lbl.setText(label)
            self._cancel_btn.setEnabled(True)
            self._cancel_btn.hide()
            self.log_requested.emit("OK" if state == "finished" else "WARN" if state == "cancelled" else "ERROR",
                                    f"[{ {'hybrid': 'HYBRID', 'hdr': 'HDR'}.get(owner, 'DOVI') }] {label}")
            if state == "failed":
                self._expand_log_panel()
            self._op_mode = ""
            self._remember_operation_result(owner, state, label)
        if owner == "merge_dovi":
            self._dovi_step_label = label
        self._refresh_operation_bar()

    def _on_dovi_progress(self, line: str) -> None:
        if self._op_mode != "merge_dovi":
            return
        if native_mux_progress_label(line) is not None:
            self._on_op_progress(line)
            self._prog_lbl.setText(self._format_progress_label(native_mux_progress_label(line) or ""))
        else:
            self._prog_lbl.setText(self._format_progress_label(line[:180]))

    def _on_hdr_progress_pct(self, pct: int) -> None:
        """Progression de la correction HDR : étape en cours (barre d'exécution) et pourcentage global."""
        if self._op_mode != "hdr":
            return
        self._stop_prep_progress()
        clamped = max(0, min(100, int(pct)))
        self._prog_bar.setRange(0, 100)
        self._prog_bar.setValue(clamped)
        step = getattr(self, "_op_stage_label", "") or ""
        self._prog_lbl.setText(f"{step}  ·  {clamped}%" if step else f"{clamped}%")

    def _on_hybrid_progress_pct(self, pct: int) -> None:
        if self._op_mode == "hybrid":
            self._on_op_progress_pct(pct)

    def _on_hybrid_progress(self, line: str) -> None:
        if self._op_mode != "hybrid":
            return
        self._capture_verbose_progress_line(line)
        label = native_mux_progress_label(line)
        if label is not None:
            self._stop_prep_progress()
            match = re.search(r"(\d+)%", label)
            if match:
                self._prog_bar.setRange(0, 100)
                self._prog_bar.setValue(int(match[1]))
            else:
                self._prog_bar.setRange(0, 0)
            self._prog_lbl.setText(self._format_progress_label(label))
        elif line.startswith(_PCT_SENTINEL):
            try:
                self._on_op_progress_pct(int(line[len(_PCT_SENTINEL):].strip()))
            except ValueError:
                pass
        else:
            stage = _parse_sync_rewrite_stage_progress(line)
            if stage is not None:
                self._prog_lbl.setText(self._format_progress_label(_sync_rewrite_stage_label(*stage)))

    def _on_dovi_op_progress_pct(self, pct: int) -> None:
        """
        Pourcentage chiffré reporté par dovi_tool / hdr10plus_tool pendant le
        workflow MergeDovi. Bascule la barre globale de la prep jaune
        indéterminée vers une progression chiffrée bleue.
        """
        if self._op_mode != "merge_dovi":
            return
        self._stop_prep_progress()
        self._prog_bar.setRange(0, 100)
        clamped = max(0, min(100, pct))
        self._prog_bar.setValue(clamped)
        step_label = getattr(self, "_dovi_step_label", "") or ""
        prefix = f"{step_label}  ·  " if step_label else ""
        self._prog_lbl.setText(f"{prefix}{clamped}%")

    def _on_op_cancelled(self) -> None:
        self._running = False
        self._signals = None
        self._op_encode_config = None
        self._op_extract_duration_s = None
        self._reset_multi_encode_progress_tracking()
        self._stop_prep_progress()
        self._run_btn.setEnabled(True)
        self._cancel_btn.setVisible(False)
        self._prog_widget.setVisible(False)
        self._prog_bar.setRange(0, 100)
        self._prog_lbl.setText("")
        self._status_lbl.setText(translate_text("Annulé."))
        self.log_requested.emit("WARN", "[MEDIA] Opération annulée.")
        self._cancel_btn.setEnabled(True)
        self._last_operation_result = None
        self._request_operation_refresh()

    def _on_op_finished(self, success: bool, error: str = "") -> None:
        self._running = False
        self._signals = None
        self._op_encode_config = None
        finished_mode = self._op_mode
        self._op_extract_duration_s = None
        self._reset_multi_encode_progress_tracking()
        self._stop_prep_progress()
        self._run_btn.setEnabled(True)
        self._cancel_btn.setVisible(False)
        self._cancel_btn.setEnabled(True)
        self._remember_operation_result("media", "finished" if success else "failed", translate_text("Terminé.") if success else error)
        self._prog_bar.setRange(0, 100)
        if success:
            self._prog_bar.setValue(100)
            self._prog_lbl.setText(translate_text("100%  ·  terminé"))
            self._status_lbl.setText(translate_text("Terminé."))
            self._status_lbl.setToolTip("")
            label = {
                "encode": "Encodage terminé",
                "extract": "Extraction terminée",
                "audio_sync": "Synchronisation audio terminée",
                "remux": "Remuxage terminé",
            }.get(finished_mode, "Opération terminée")
            self.log_requested.emit("OK", f"[MEDIA] {translate_text(label)}")
        else:
            self._prog_widget.setVisible(False)
            self._prog_lbl.setText("")
            first_line = next((line.strip() for line in str(error or "").splitlines() if line.strip()), "")
            if len(first_line) > 120:
                first_line = first_line[:117] + "…"
            self._status_lbl.setText(
                translate_text("Échec : {reason}", reason=first_line) if first_line else translate_text("Échec.")
            )
            self._status_lbl.setToolTip(str(error or ""))
            self._expand_log_panel()
            if error:
                self.log_requested.emit("ERROR", f"[MEDIA] {error}")
            self._prompt_failed_work_dir(first_line)

    def _on_failed_work_dir_retained(self, retained: object) -> None:
        """Encodage en échec, fichiers déjà produits : choix proposé à la fin de l'opération."""
        if not isinstance(retained, RetainedProcessWorkDir):
            return
        previous, self._failed_work_dir = self._failed_work_dir, retained
        if previous is not None:
            self._discard_failed_work_dir(previous)
        if not self._running:
            # Échec déjà affiché (notification arrivée après la fin).
            self._prompt_failed_work_dir("")

    def _prompt_failed_work_dir(self, reason: str) -> None:
        """Annonce l'échec ; dossier de travail conservé seulement si l'utilisateur le demande."""
        retained, self._failed_work_dir = self._failed_work_dir, None
        if retained is None:
            return
        if self._ask_keep_failed_work_dir(retained, reason):
            retained.keep()
            self.log_requested.emit("INFO", "[MEDIA] " + translate_text(
                "Fichiers temporaires conservés : {path} (proposés au nettoyage au prochain démarrage).",
                path=str(retained.path),
            ))
        else:
            self._discard_failed_work_dir(retained)

    def _ask_keep_failed_work_dir(self, retained: RetainedProcessWorkDir, reason: str) -> bool:
        """Popup d'échec : OK + case « Conserver les fichiers temporaires » (décochée)."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Critical)
        box.setWindowTitle(translate_text("Échec de l'encodage"))
        box.setText(translate_text("L'encodage a échoué."))
        details = translate_text(
            "Le dossier de travail contient déjà {size} de fichiers temporaires :\n{path}",
            size=format_bytes(retained.payload_bytes),
            path=str(retained.path),
        )
        box.setInformativeText(f"{reason}\n\n{details}" if reason else details)
        keep_box = QCheckBox(translate_text("Conserver les fichiers temporaires (récupération, analyse)"))
        box.setCheckBox(keep_box)
        box.setStandardButtons(QMessageBox.StandardButton.Ok)
        box.exec()
        return keep_box.isChecked()

    @staticmethod
    def _discard_failed_work_dir(retained: RetainedProcessWorkDir) -> None:
        """Suppression hors du fil de l'interface (fichiers intermédiaires volumineux)."""
        threading.Thread(target=retained.discard, name="muxiveo-failed-work-dir", daemon=True).start()

    def _on_settings_saved(self) -> None:
        previous_theme = DesignSystem.current_theme()
        previous_scale = DesignSystem.current_ui_scale()
        previous_file_logging_enabled = _config_file_logging_enabled(self._config)
        previous_file_logging_level = _config_file_logging_level(self._config)
        self._config.reload()
        self._sync_update_settings()
        new_theme = DesignSystem.set_theme(self._config.theme)
        new_scale = DesignSystem.set_ui_scale(self._config.ui_scale_percent)
        _ensure_verbose_file_logger(self)
        app = cast(QApplication | None, QApplication.instance())
        if app is not None:
            current_font = app.font()
            current_font.setPointSizeF(max(8.0, 10.0 * DesignSystem.scale_factor()))
            app.setFont(current_font)
        DesignSystem.apply_to_application(app)
        self._log_panel._max_lines = self._config.log_max_lines
        self._log_panel.set_startup_expanded(self._config.startup_logs_expanded)
        self._refresh_panels_runtime_settings()
        self._sidebar.set_compact(self._config.startup_menu_compact)
        self._apply_locale()
        if new_theme != previous_theme:
            self.log_requested.emit(
                "INFO",
                "Nouveau thème chargé. Un redémarrage de l'application est recommandé pour recolorer tous les panneaux ouverts.",
            )
        if new_scale != previous_scale:
            self.log_requested.emit(
                "INFO",
                translate_text(
                    "Nouvelle échelle d'interface chargée ({percent}%). Un redémarrage de l'application est recommandé pour homogénéiser tous les panneaux.",
                    percent=new_scale,
                ),
            )
            self._prompt_restart_for_scale_change(new_scale)
        new_file_logging_enabled = _config_file_logging_enabled(self._config)
        new_file_logging_level = _config_file_logging_level(self._config)
        if new_file_logging_enabled and not previous_file_logging_enabled:
            self.log_requested.emit(
                "INFO",
                translate_text(
                    "Logging fichier activé ({level}) : {path}",
                    level=translate_text("Verbose" if new_file_logging_level == "verbose" else "Standard"),
                    path=str(self._verbose_log_session_path()),
                ),
            )
        elif previous_file_logging_enabled and not new_file_logging_enabled:
            self.log_requested.emit("INFO", "Logging fichier désactivé.")
        elif new_file_logging_enabled and previous_file_logging_level != new_file_logging_level:
            self.log_requested.emit(
                "INFO",
                translate_text(
                    "Niveau de logging fichier : {level}",
                    level=translate_text("Verbose" if new_file_logging_level == "verbose" else "Standard"),
                ),
            )
        self.log_requested.emit("OK", "Configuration appliquée depuis config.ini.")

    def _refresh_panels_runtime_settings(self) -> None:
        """Réglages enregistrés appliqués aux workflows (outils, fils, options) ; pendant une opération,
        différés à sa fin : le traitement en cours garde les outils avec lesquels il a été validé ;
        jamais pendant l'arrêt de l'application."""
        if hasattr(self, "_shutdown"):
            return
        # Encodage : différé par le panneau lui-même (opération ou aperçu en cours).
        self._encode_panel.refresh_runtime_settings()
        if self._running:
            self._runtime_refresh_pending = True
            return
        self._runtime_refresh_pending = False
        self._remux_panel.refresh_runtime_settings()

    def _prompt_restart_for_scale_change(self, percent: int) -> None:
        settings_panel = getattr(self, "_settings_panel", None)
        if settings_panel is not None and settings_panel.is_leaving():
            # Enregistré depuis la question posée avant une autre action (navigation, fermeture,
            # mise à jour, setup) : cette action continue, la nouvelle échelle vaudra au prochain lancement.
            return
        reply = QMessageBox.question(
            self,
            translate_text("Redémarrage recommandé"),
            translate_text(
                "La nouvelle échelle d'interface ({percent}%) est chargée.\nRedémarrer l'application maintenant ?",
                percent=percent,
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        MainWindow._request_restart(self)

    def _request_restart(self) -> None:
        """Redémarrage (échelle, setup) : la nouvelle instance n'est lancée qu'une fois la fermeture
        de celle-ci acceptée (réglages non enregistrés, opération en cours), puis celle-ci se ferme."""
        if not MainWindow._closing_allowed(self):
            return
        if getattr(self, "_running", False) and not confirm_close_while_running(
            self, time.monotonic() - getattr(self, "_op_start", time.monotonic()),
        ):
            return

        restarted = self._config.restart_application()
        if not restarted:
            QMessageBox.warning(
                self,
                translate_text("Erreur"),
                translate_text("Impossible de redémarrer automatiquement l'application."),
            )
            return

        self._restart_confirmed = True      # fermeture déjà acceptée : closeEvent ne redemande pas
        app = cast(QApplication | None, QApplication.instance())
        if app is not None:
            app.quit()

    # ------------------------------------------------------------------
    # Collapse du panneau de logs
    # ------------------------------------------------------------------

    def _on_log_collapsed(self, collapsed: bool) -> None:
        total = self._vsplit.height()
        if collapsed:
            height = _scale(38)
            self._vsplit.setSizes([max(0, total - height), height])
        else:
            log_h = max(total // 5, _scale(150))
            self._vsplit.setSizes([total - log_h, log_h])

    def _on_log_startup_changed(self, expanded: bool) -> None:
        try:
            write_ini_settings({"ui": {"startup_logs_expanded": "true" if expanded else "false"}})
        except OSError as exc:
            self.log_error(translate_text("Impossible d'enregistrer les paramètres : {error}", error=str(exc)))
            return
        self._config.startup_logs_expanded = expanded
        self._log_panel.set_startup_expanded(expanded)
        self._settings_panel.refresh_field("ui", "startup_logs_expanded")

    # ------------------------------------------------------------------
    # Logging
    # ------------------------------------------------------------------

    def _verbose_log_part_path(self, index: int) -> Path:
        return _ensure_verbose_file_logger(self).part_path(index)

    def _verbose_log_session_path(self) -> Path:
        return _ensure_verbose_file_logger(self).session_path()

    def _prepare_verbose_log_target(self, incoming_bytes: int) -> Path:
        return _ensure_verbose_file_logger(self).prepare_target(incoming_bytes)

    def _append_verbose_log_file(self, message: str, level: LogLevel) -> None:
        _ensure_verbose_file_logger(self).append_application_message(message, level)

    def _append_verbose_tool_output(
        self,
        line: str,
        *,
        label: str | None = None,
    ) -> None:
        _ensure_verbose_file_logger(self).append_tool_output(line, label=label)

    def _is_debug_tool_line(self, line: str) -> bool:
        """Détail d'outil réservé au debug : bloc ``EditConfig {…}`` de dovi_tool, progression muxiveo-rife."""
        stripped = line.strip()
        if stripped.startswith("$ "):
            # Nouvelle commande : un bloc tronqué (outil interrompu) ne masque pas la suite.
            self._tool_json_depth = 0
            return False
        depth = getattr(self, "_tool_json_depth", 0)
        if depth == 0 and stripped == "EditConfig {":
            self._tool_json_depth = 1
            return True
        if depth > 0:
            delta = stripped.count("{") + stripped.count("[") - stripped.count("}") - stripped.count("]")
            self._tool_json_depth = max(0, depth + delta)
            return True
        return parse_rife_progress(line) is not None

    def _log_debug_only(self, line: str, *, label: str | None = None) -> None:
        """Écrit ``line`` dans le log fichier verbose uniquement (absente du journal standard)."""
        if not _config_file_logging_is_verbose(self._config):
            return
        encode_cfg = getattr(self, "_op_encode_config", None)
        encode_codec = str(getattr(getattr(encode_cfg, "video", None), "codec", "") or "").strip().lower()
        if label is None and encode_codec and backend_id_for_codec(encode_codec) == "nvencc":
            return  # déjà capturée par _capture_verbose_progress_line
        self._append_verbose_tool_output(line, label=label)

    def _capture_verbose_progress_line(self, line: str) -> None:
        if not _config_file_logging_is_verbose(self._config):
            return

        if native_mux_progress_label(line) is not None:
            self._append_verbose_tool_output(line, label="matroska-native")
            return

        payload = _parse_encode_internal_progress(line)
        if payload is not None and str(payload.get("kind") or "") == "encode_ffmpeg":
            label = str(payload.get("label") or "").strip() or None
            event = str(payload.get("event") or "").strip().lower()
            raw_line = str(payload.get("line") or "")
            if event == "done":
                self._append_verbose_tool_output("done", label=label)
                return
            if raw_line and not raw_line.startswith("$ "):
                if (_is_encode_progress_noise(raw_line) or _is_encode_stage_message(raw_line)
                        or _is_libvmaf_noise(raw_line)):
                    # Lignes absentes du journal : conservées dans le journal verbeux.
                    self._append_verbose_tool_output(raw_line, label=label)
            return

        if line.startswith("$ "):
            return

        if self._op_mode == "remux":
            if ffmpeg_progress_seconds(line) is not None or _is_encode_progress_noise(line):
                self._append_verbose_tool_output(line)
            return

        if _encode_uses_nvencc(getattr(self, "_op_encode_config", None)):
            if line and not line.startswith("$ ") and not line.startswith(_PCT_SENTINEL):
                self._append_verbose_tool_output(line)
            return

        if _is_libvmaf_noise(line):
            self._append_verbose_tool_output(line)
            return
        if ffmpeg_progress_seconds(line) is not None:
            self._append_verbose_tool_output(line)
            return
        if _FRAME_RE.search(line):
            total_frames = self._encode_panel.get_total_frames()
            if total_frames and total_frames > 0:
                self._append_verbose_tool_output(line)
                return
        if _is_encode_progress_noise(line):
            self._append_verbose_tool_output(line)

    def _emit_log_entry(self, message: str, level: LogLevel) -> None:
        self._append_verbose_log_file(message, level)
        self._log_panel.log(message, level)

    def _log_from_page(self, message: str, level: LogLevel) -> None:
        """Callback passé aux pages pour poster des logs."""
        self._emit_log_entry(message, level)

    def _on_log_requested(self, level: str, message: str) -> None:
        """Slot connecté au signal public log_requested(str, str)."""
        if message.startswith("[MEDIA]") and self._op_mode in {"encode", "remux", "extract"}:
            message = f"[{self._op_mode.upper()}]" + message[len("[MEDIA]"):]
        self._sync_prep_progress_from_log(message)
        if self._op_mode == "hybrid" and "STEP " in message:
            stage = _STEP_PROGRESS_RE.search(re.sub(r"^\[HYBRID\]\s*\[[^]]+\]\s*", "", message))
            if stage:
                self._stop_prep_progress()
                self._prog_bar.setRange(0, 0)
                episode = getattr(self, "_hybrid_episode_label", "")
                self._op_stage_label = f"{episode} · {stage[1]}" if episode else stage[1]
                self._prog_lbl.setText(self._op_stage_label)
        lv = parse_log_level(level)
        self._emit_log_entry(message, lv)

    def _on_tool_output_requested(self, label: str, line: str) -> None:
        if not _config_file_logging_is_verbose(self._config):
            return
        tool_label = str(label).strip() or None
        self._append_verbose_tool_output(line, label=tool_label)

    # Raccourcis directs
    def log_info(self, msg: str)  -> None: self._emit_log_entry(msg, LogLevel.INFO)
    def log_ok(self, msg: str)    -> None: self._emit_log_entry(msg, LogLevel.OK)
    def log_warn(self, msg: str)  -> None: self._emit_log_entry(msg, LogLevel.WARN)
    def log_error(self, msg: str) -> None: self._emit_log_entry(msg, LogLevel.ERROR)

    # ------------------------------------------------------------------
    # Géométrie
    # ------------------------------------------------------------------

    def _restore_geometry(self) -> None:
        if self._config.window_geometry:
            self.restoreGeometry(self._config.window_geometry)

    def closeEvent(self, event) -> None:
        if not hasattr(self, "_shutdown"):
            if not self._closing_allowed():
                event.ignore()
                return
            if self._running and not getattr(self, "_restart_confirmed", False) and not confirm_close_while_running(
                self, time.monotonic() - getattr(self, "_op_start", time.monotonic()),
            ):
                event.ignore()
                return
            self.setEnabled(False)
            self._update_request_id += 1
            if self._update_download_cancel is not None:
                self._update_download_cancel.set()
            self._shutdown = Shutdown(tasks=(self._signals,))
            for name in ("_rife_controller", "_trt_controller", "_fel_controller", "_ocr_controller",
                         "_nvencc_controller"):
                controller = getattr(self, name, None)
                if controller is not None:
                    controller.shutdown()
            for name in ("_prep_progress_timer", "_op_encode_multi_reselect_timer", "_operation_refresh_timer"):
                timer = getattr(self, name, None)
                if timer is not None:
                    timer.stop()
            self._shutdown_pages = [
                page for name in ("_dashboard", "_encode_panel", "_remux_panel",
                                  "_dovi_panel", "_hybrid_panel", "_hdr_panel", "_subtitle_panel",
                                  "_settings_panel")
                if (page := getattr(self, name, None)) is not None
            ]
        # Chaque panneau annule et rejoint ses propres workers. Un panneau qui
        # refuse encore sa fermeture est réessayé, sans bloquer la boucle Qt.
        self._shutdown_pages = [page for page in self._shutdown_pages if not page.close()]
        if defer_close(self, event, ready=self._shutdown.done.is_set() and not self._shutdown_pages):
            return
        self._config.save_geometry(bytes(self.saveGeometry().data()))
        self._config.save()

        verbose_logger = getattr(self, "_verbose_file_logger", None)
        if verbose_logger is not None:
            try:
                verbose_logger.close()
            except Exception:
                pass
        super().closeEvent(event)

    # ------------------------------------------------------------------
    # Post-init
    # ------------------------------------------------------------------

    def _schedule_update_check(self) -> None:
        """Planifie une vérification de mise à jour en arrière-plan à chaque lancement."""
        self._update_request_id = 0
        self._update_settings: tuple[str, bool] | None = None
        self._update_refresh_pending = False
        self._update_download_cancel: threading.Event | None = None
        self._update_popup_version = ""     # version déjà présentée par la popup pendant cette session
        self._sidebar.update_requested.connect(self._on_update_requested)
        self._update_available.connect(self._on_update_available, Qt.ConnectionType.QueuedConnection)
        self._update_check_failed.connect(self._on_update_check_failed, Qt.ConnectionType.QueuedConnection)
        self._sync_update_settings()
        self._report_previous_updates()

    def _report_previous_updates(self) -> None:
        """Compte rendu des mises à jour par échange de dossiers (processus détaché, application fermée)."""
        stale: list[Path] = []
        try:
            results = collect_update_results(discard=stale)
        except Exception as exc:  # noqa: BLE001 — le démarrage ne dépend jamais du ménage
            self.log_warn(translate_text("Suivi des mises à jour illisible : {reason}", reason=exc))
            return
        if stale:
            try:
                start_update_cleanup(stale)
            except OSError as exc:
                self.log_warn(translate_text("Nettoyage des anciennes mises à jour différé : {reason}", reason=exc))
        for result in results:
            version = str(result.get("version") or "?")
            if not result.get("ok"):
                message = translate_text("Mise à jour vers v{version} échouée : {reason}", version=version,
                                         reason=str(result.get("error") or "?"))
                self.log_error(message)
                QTimer.singleShot(0, self, lambda text=message: QMessageBox.warning(
                    self, translate_text("Mise à jour"), text))
                continue
            self.log_ok(translate_text("Mise à jour vers v{version} installée.", version=version))
            if backup := result.get("backup"):
                self.log_info(translate_text("Version précédente conservée dans {path}", path=backup))
            if kept := result.get("kept"):
                self.log_warn(translate_text(
                    "Fichiers modifiés remplacés par la nouvelle version (copie dans la version précédente) : {files}",
                    files=", ".join(str(item) for item in kept),
                ))
            if result.get("requirements_changed"):
                self.log_warn(translate_text(
                    "Les dépendances Python ont changé : relancez le setup (Paramètres → Relancer le setup)."
                ))
        if results:
            # Affichés dans le journal (et en fenêtre pour un échec) : seulement alors marqués signalés.
            mark_update_results_reported(results)

    def _sync_update_settings(self) -> None:
        """Invalide les réponses et le badge dès que les préférences changent."""
        channel = self._update_channel()
        enabled = bool(getattr(self._config, "check_updates", False))
        settings = (channel, enabled)
        if settings == self._update_settings:
            return
        self._update_settings = settings
        self._update_request_id += 1
        request_id = self._update_request_id
        self._update_refresh_pending = False
        self._update_info = None
        self._sidebar.set_update_available(None)
        if self._update_download_cancel is not None:
            self._update_download_cancel.set()
        if not enabled:
            return
        # Pas de cache : requête légère et bornée, sans impact sur le démarrage (thread daemon).
        QTimer.singleShot(3000, self, lambda: self._start_update_check(request_id, channel))

    def _is_current_update_request(self, request_id: int, channel: str) -> bool:
        return (
            request_id == self._update_request_id
            and channel == self._update_channel()
            and bool(getattr(self._config, "check_updates", False))
        )

    def _start_update_check(self, request_id: int, channel: str, prompt: bool = False) -> None:
        if not self._is_current_update_request(request_id, channel):
            return
        threading.Thread(
            target=self._run_update_check,
            args=(request_id, channel, prompt),
            name="muxiveo-update-check",
            daemon=True,
        ).start()

    def _run_update_check(self, request_id: int, channel: str, prompt: bool) -> None:
        """Thread worker : interroge GitHub puis notifie le thread UI par signal."""
        try:
            try:
                timeout = 2 * UPDATE_CHECK_TIMEOUT_S if prompt else UPDATE_CHECK_TIMEOUT_S
                info = query_latest_release(channel, timeout=timeout)
            except UpdateCheckError as exc:
                self._update_check_failed.emit(request_id, channel, str(exc), prompt)
                return
            self._update_available.emit(request_id, channel, info, prompt)
        except RuntimeError:  # fenêtre détruite entre-temps
            pass

    def _on_update_check_failed(self, request_id: int, channel: str, reason: str, prompt: bool) -> None:
        """Échec réseau : journalisé, sans horodatage (nouvel essai au prochain lancement)."""
        if not self._is_current_update_request(request_id, channel):
            return
        self.log_warn(translate_text("Vérification des mises à jour impossible : {reason}", reason=reason))
        if prompt:
            self._update_refresh_pending = False
            # Hors ligne, la page de la release déjà connue reste accessible.
            self._show_requested_update_dialog()

    def _update_channel(self) -> str:
        return normalize_update_channel(getattr(self._config, "update_channel", None))

    def _on_update_available(self, request_id: int, channel: str, info: UpdateInfo | None, prompt: bool) -> None:
        if not self._is_current_update_request(request_id, channel):
            return
        if prompt:
            self._update_refresh_pending = False
            # Hors ligne, la page de la release déjà connue reste accessible.
            if info is None:
                info = self._update_info
        if info is not None and not info.is_newer:
            info = None
        self._config.save_last_update_check(time.time(), info.version if info else "", channel)
        self._update_info = info
        self._sidebar.set_update_available(info)
        if info is None:
            return
        self.log_info(
            translate_text("Nouvelle version disponible : v{version} — {url}", version=info.version, url=info.url)
        )
        if prompt:
            self._show_requested_update_dialog()
        else:
            self._maybe_popup_update()

    def _show_requested_update_dialog(self, *, retry: bool = False) -> None:
        """Réponse d'une vérification demandée : jamais par-dessus un autre dialogue modal
        (question des paramètres…), affichée ensuite avec l'état connu à ce moment.

        Une seule demande en attente ; toute présentation de la fenêtre (badge, popup) la consomme.
        """
        if not retry:
            self._update_dialog_requested = True
        elif not getattr(self, "_update_dialog_requested", False):
            return
        if hasattr(self, "_shutdown"):
            return
        if QApplication.activeModalWidget() is not None:
            QTimer.singleShot(500, self, lambda: self._show_requested_update_dialog(retry=True))
            return
        if self._update_info is not None:
            self._show_update_dialog(self._update_info)
        self._update_dialog_requested = False

    def _show_sync_refusals(self, text: str) -> None:
        """Récapitulatif Hybrid des épisodes refusés pour synchro impossible : affiché une fois l'opération globale
        libérée, différé tant qu'un panneau travaille ou qu'un dialogue est ouvert."""
        if hasattr(self, "_shutdown") or not text:
            return
        if self._running or QApplication.activeModalWidget() is not None:
            QTimer.singleShot(1000, self, lambda value=text: self._show_sync_refusals(value))
            return
        QMessageBox.warning(self, translate_text("Épisodes non traités : synchro impossible"), text)

    def _maybe_popup_update(self) -> None:
        """Popup automatique, une fois par version et par session ; différée pendant une opération ou un dialogue,
        abandonnée dès le début de la fermeture."""
        info = self._update_info
        if (
            hasattr(self, "_shutdown") or info is None or info.version == self._update_popup_version
            or not getattr(self._config, "update_popup", True)
        ):
            return
        if self._running or QApplication.activeModalWidget() is not None:
            QTimer.singleShot(2000, self, self._maybe_popup_update)
            return
        self._show_update_dialog(info)

    def _on_update_requested(self) -> None:
        """Clic sur le badge de version : proposer l'installation ou ouvrir la release."""
        self._sync_update_settings()
        info = self._update_info
        if info is None or self._update_refresh_pending:
            return
        if not info.assets:
            # Info sans liste d'assets : la récupérer avant de proposer l'installation.
            self._update_refresh_pending = True
            self._start_update_check(self._update_request_id, self._update_channel(), prompt=True)
            return
        self._show_update_dialog(info)

    def _show_update_dialog(self, info: UpdateInfo) -> None:
        self._update_dialog_requested = False
        self._update_popup_version = info.version
        kind = detect_install_kind()
        remarks: list[str] = []
        if info.prerelease:
            remarks.append(translate_text("Pré-version de développement (canal unstable) : moins testée qu'une release stable."))
        can_install = can_self_update(info, kind)
        hint = "" if can_install else manual_update_hint()
        if hint:
            remarks.append(translate_text("Mise à jour manuelle : {command}", command=hint))
        popup_enabled = bool(getattr(self._config, "update_popup", True))
        dialog = UpdateDialog(
            info, current=f"v{APP_BUILD_VERSION}", remarks=remarks, can_install=can_install,
            install_unavailable="" if can_install else install_unavailable_reason(kind, hint, self_install_blocker(kind)),
            popup_enabled=popup_enabled, parent=self,
        )
        dialog.exec()
        choice, wanted = dialog.choice, dialog.popup_enabled
        dialog.deleteLater()
        if wanted != popup_enabled:
            self._set_update_popup(wanted)
        if choice == UpdateDialog.RELEASE:
            open_external(QUrl(info.url))
        elif choice == UpdateDialog.INSTALL:
            self._start_update_install(info, kind)

    def _set_update_popup(self, enabled: bool) -> None:
        """Préférence changée depuis la popup : enregistrée et reportée dans le panneau Paramètres."""
        try:
            self._config.save_update_popup(enabled)
        except OSError as exc:
            self.log_error(translate_text("Préférence de mise à jour non enregistrée : {reason}", reason=exc))
            return
        settings_panel = getattr(self, "_settings_panel", None)
        if settings_panel is not None:
            settings_panel.refresh_field("ui", "update_popup")
        self.log_info(
            translate_text("Popup de mise à jour réactivée.") if enabled
            else translate_text("Popup de mise à jour désactivée : réactivation dans Paramètres → Interface.")
        )

    def _start_update_install(self, info: UpdateInfo, kind: InstallKind) -> None:
        """Télécharge la mise à jour dans un thread, avec dialogue de progression annulable."""
        if self._update_download_cancel is not None:
            return
        if self._running:
            QMessageBox.warning(
                self,
                translate_text("Mise à jour"),
                translate_text("Une opération est en cours : attendez sa fin avant d'installer la mise à jour."),
            )
            return
        # L'installation engagée ferme l'application : réglages et répliques tranchés avant le téléchargement.
        if not self._closing_allowed():
            self.log_info(translate_text("Mise à jour annulée."))
            return
        dialog = QProgressDialog(
            translate_text("Téléchargement de Muxiveo v{version}…", version=info.version),
            translate_text("Annuler"),
            0,
            100,
            self,
        )
        dialog.setWindowTitle(translate_text("Mise à jour"))
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        cancel_event = threading.Event()
        self._update_download_cancel = cancel_event
        dialog.canceled.connect(cancel_event.set)

        bridge = _UpdateDownloadBridge(self)

        def _on_progress(received: int, total: int) -> None:
            if cancel_event.is_set():
                return
            if total > 0 and received >= total and kind in (InstallKind.SOURCE_ARCHIVE, InstallKind.MACOS_APP):
                # Extraction, contrôles et essai de la nouvelle version : durée inconnue.
                dialog.setLabelText(translate_text("Vérification de Muxiveo v{version}…", version=info.version))
                dialog.setRange(0, 0)
            elif total > 0:
                dialog.setValue(min(100, int(received * 100 / total)))
            else:
                dialog.setRange(0, 0)

        def _on_finished(result: object) -> None:
            cancelled = cancel_event.is_set()
            dialog.blockSignals(True)
            dialog.close()
            dialog.deleteLater()
            bridge.deleteLater()
            self._update_download_cancel = None
            self._on_update_downloaded(result, kind, cancelled)

        bridge.progress.connect(_on_progress, Qt.ConnectionType.QueuedConnection)
        bridge.finished.connect(_on_finished, Qt.ConnectionType.QueuedConnection)

        def _worker() -> None:
            try:
                result: object = download_update(
                    info, kind, progress=bridge.progress.emit, cancelled=cancel_event.is_set
                )
            except Exception as exc:  # remonté au thread UI
                result = exc
            try:
                bridge.finished.emit(result)
            except RuntimeError:  # fenêtre détruite entre-temps
                if isinstance(result, Path):
                    if result.is_dir():
                        shutil.rmtree(result, ignore_errors=True)
                    else:
                        result.unlink(missing_ok=True)

        threading.Thread(target=_worker, name="muxiveo-update-download", daemon=True).start()
        dialog.show()

    def _on_update_downloaded(self, result: object, kind: InstallKind, cancelled: bool) -> None:
        if cancelled or self._running:
            if isinstance(result, Path):
                def cleanup(path: Path) -> None:
                    # Aucun accès Qt ; un ménage lent ne retient ni la GUI ni sa fermeture.
                    try:
                        if path.is_dir():
                            shutil.rmtree(path)
                        else:
                            path.unlink(missing_ok=True)
                    except OSError:
                        pass  # dossier marqué repris par le ménage au prochain démarrage

                threading.Thread(target=cleanup, args=(result,), name="muxiveo-update-cancel", daemon=True).start()
            self.log_info(translate_text("Mise à jour annulée."))
            return
        if isinstance(result, BaseException):
            self.log_error(str(result))
            QMessageBox.warning(self, translate_text("Mise à jour"), str(result))
            return
        self._launch_update(kind, cast(Path, result))

    def _launch_update(self, kind: InstallKind, downloaded: Path) -> None:
        """Installation hors du thread UI : l'assistant d'échange met jusqu'à 15 s à être prêt."""
        if kind is InstallKind.WINDOWS_INSTALLER:
            # Le Shell et l'UAC utilisent le fil de la fenêtre propriétaire. L'échec ou le refus
            # d'élévation laisse cette fenêtre ouverte ; seul un lancement accepté ferme l'app.
            try:
                apply_update(kind, downloaded, owner_hwnd=int(self.winId()))
            except Exception as exc:
                self.log_error(str(exc))
                QMessageBox.warning(self, translate_text("Mise à jour"), str(exc))
                return
            app = cast(QApplication | None, QApplication.instance())
            if app is not None:
                app.quit()
            return
        dialog = QProgressDialog(translate_text("Lancement de la mise à jour…"), "", 0, 0, self)
        dialog.setWindowTitle(translate_text("Mise à jour"))
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setCancelButton(None)        # échange engagé : rien à annuler côté application
        dialog.setMinimumDuration(0)
        bridge = _UpdateDownloadBridge(self)

        def _on_finished(error: object) -> None:
            dialog.close()
            dialog.deleteLater()
            bridge.deleteLater()
            if isinstance(error, BaseException):
                self.log_error(str(error))
                QMessageBox.warning(self, translate_text("Mise à jour"), str(error))
                return
            app = cast(QApplication | None, QApplication.instance())
            if app is not None:
                app.quit()

        bridge.finished.connect(_on_finished, Qt.ConnectionType.QueuedConnection)

        def _worker() -> None:
            error: object = None
            try:
                apply_update(kind, downloaded)
            except Exception as exc:  # noqa: BLE001 — remonté au thread UI
                error = exc
            try:
                bridge.finished.emit(error)
            except RuntimeError:  # fenêtre détruite entre-temps
                pass

        threading.Thread(target=_worker, name="muxiveo-update-apply", daemon=True).start()
        dialog.show()

    def _post_init_log(self) -> None:
        self.log_info("Muxiveo démarré.")
        availability = self._config.all_tools_available()
        missing = [n for n, ok in availability.items() if not ok]
        if missing:
            self.log_warn(
                f"Outils manquants : {', '.join(missing)}"
            )
        else:
            self.log_ok("Tous les outils externes sont disponibles.")
        if _config_file_logging_enabled(self._config):
            logging_level = _config_file_logging_level(self._config)
            self.log_info(
                translate_text(
                    "Logging fichier activé ({level}) : {path}",
                    level=translate_text("Verbose" if logging_level == "verbose" else "Standard"),
                    path=str(self._verbose_log_session_path()),
                )
            )
        self.log_info(
            f"Dossier de travail : {self._config.work_dir}"
        )
        self.log_info(
            f"Dossier de sortie  : {self._config.output_dir}"
        )
