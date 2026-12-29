"""
core/config.py — Configuration centralisée de l'application.

Priorité de résolution :
    1. config.ini  (fichier statique à côté de main.py)
    2. Fichier de configuration persistant (QSettings)
    3. Valeur par défaut
"""

from __future__ import annotations

import configparser
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any
from types import ModuleType

from PySide6.QtCore import QSettings, QStandardPaths

from core import ini_syntax, plugins
from core.atomic_io import atomic_rewrite_text
from core.lang_tags import Rfc5646LanguageTags
from core.nvencc_install import user_binary as nvencc_user_binary
from core.subprocess_utils import subprocess_text_kwargs
from core.ui_language import system_ui_language
from core.update_check import DEFAULT_UPDATE_CHANNEL, normalize_update_channel
from core.version import (
    APP_CONFIG_DIR_NAME,
    APP_ENV_PREFIX,
    APP_TEMP_WORK_DIR_NAME,
)
from core.workflows.common.ffmpeg_runtime import (
    default_ffmpeg_thread_count as _default_ffmpeg_thread_count,
    normalize_ffmpeg_thread_count as _normalize_ffmpeg_thread_count,
    normalize_max_parallel_video_encodes as _normalize_max_parallel_video_encodes,
    normalize_x265_frame_threads as _normalize_x265_frame_threads,
)
from core.workdir import (
    active_process_dirs,
    cleanable_work_dir_entries,
    clear_work_dir as clear_work_dir_contents,
    ensure_work_dir as ensure_work_dir_path,
    prepare_process_work_dir,
)
from core.tool_versions import ToolVersionReport, tool_version_report


# ---------------------------------------------------------------------------
# Chemin du fichier config.ini
# ---------------------------------------------------------------------------

# Linux/macOS : config.ini dans le dossier XDG user (~/.config/muxiveo).
# Windows frozen : config.ini dans %APPDATA%\\muxiveo.
# Windows dev : config.ini à la racine du projet.
def _windows_config_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / APP_CONFIG_DIR_NAME
    return Path.home() / "AppData" / "Roaming" / APP_CONFIG_DIR_NAME


def _resolve_ini_path() -> Path:
    """
    Résout le chemin de config.ini selon la plateforme et le contexte :
    - Linux / macOS  → ~/.config/muxiveo/config.ini  (XDG, dev ET frozen)
    - Windows frozen → %APPDATA%\\muxiveo\\config.ini
    - Windows dev    → racine du projet (parent de core/)

    Sur Linux/macOS, on utilise toujours le chemin XDG — y compris en mode
    développement — car setup.py y écrit les chemins absolus des outils détectés.
    """
    explicit_config_home = os.environ.get("MUXIVEO_CONFIG_HOME")
    if explicit_config_home:
        return Path(explicit_config_home).expanduser() / "config.ini"
    if sys.platform != "win32":
        xdg = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        return xdg / APP_CONFIG_DIR_NAME / "config.ini"
    # Windows
    if getattr(sys, "frozen", False):
        return _windows_config_dir() / "config.ini"
    return Path(__file__).parent.parent / "config.ini"

_INI_PATH = _resolve_ini_path()
_MISSING = object()
#: Marqueur QSettings : migration unique de l'ancien défaut FFmpeg du backend de muxage vers Auto.
_MUX_BACKEND_AUTO_MIGRATION_KEY = "matroska/mux_backend_default_auto"

# Fichier QSettings Windows, distinct de config.ini. QSettings (format INI de
# Qt) interprète « \ » comme caractère d'échappement : pointé sur config.ini
# (chemins bruts « C:\Users\… » écrits par setup.py), le moindre setValue()
# réécrivait tout le fichier avec des chemins détruits (« C:sers… ») et sans
# ses commentaires. config.ini reste réservé aux écrivains Python.
_WINDOWS_SETTINGS_FILENAME = f"{APP_CONFIG_DIR_NAME}.conf"


def _windows_settings_path() -> Path:
    if os.environ.get("MUXIVEO_CONFIG_HOME") or getattr(sys, "frozen", False):
        return _INI_PATH.parent / _WINDOWS_SETTINGS_FILENAME
    return _windows_config_dir() / _WINDOWS_SETTINGS_FILENAME


# « C:sers… » : lettre de lecteur sans séparateur = chemin détruit par QSettings.
_CORRUPTED_WINDOWS_PATH_RE = re.compile(r"^[A-Za-z]:[^\\/]")


def _repair_corrupted_windows_ini_paths(path: Path) -> list[str]:
    """
    Retire de [tools]/[paths] les valeurs corrompues par l'ancien partage
    QSettings/config.ini (l'autodétection les régénère). Retourne les clés retirées.
    """
    if not _is_windows() or not path.exists():
        return []
    text = path.read_text(encoding="utf-8-sig")
    lines = ini_syntax.ini_lines(text)
    legacy = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#",))
    legacy.read_string(text)
    # Ces clés étaient écrites uniquement par QSettings, jamais par setup.py
    # ni par le panneau des paramètres. Elles identifient l'ancien fichier partagé.
    shared_with_qsettings = any(
        legacy.has_option("ui", key)
        for key in ("geometry", "last_update_check", "last_update_version", "last_update_channel")
    )
    section = ""
    kept: list[str] = []
    removed: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip().lower()
        elif section in {"tools", "paths"} and "=" in stripped and not stripped.startswith(("#", ";")):
            key, value = (part.strip() for part in stripped.split("=", 1))
            # Même traitement des commentaires que _load_ini(). La ligne brute
            # reste inchangée si le chemin est conservé (y compris son commentaire).
            value = legacy.get(section, key, fallback=value).strip()
            if _CORRUPTED_WINDOWS_PATH_RE.match(value) and not Path(value).exists():
                removed.append(f"{section}.{key}")
                continue
            if (
                shared_with_qsettings and section == "tools"
                and key.lower() in _WINDOWS_TOOL_FILENAMES
                and PureWindowsPath(value).is_absolute() and not Path(value).exists()
            ):
                # Les échappements reconnus (\t, \n…) conservent parfois le
                # premier séparateur : C:\tools\dovi_tool.exe devient
                # C:\toolsovi_tool.exe. Ne retirer ce chemin ambigu que si
                # l'autodétection dispose effectivement d'un autre exécutable.
                default = _WINDOWS_TOOL_FILENAMES[key.lower()][0]
                replacement = _detect_windows_tool_path(key.lower(), default)
                if Path(replacement).is_file():
                    removed.append(f"{section}.{key}")
                    continue
        kept.append(line)
    if removed:
        _write_ini_text(path, kept)
    return removed

_WINDOWS_TOOL_FILENAMES: dict[str, tuple[str, ...]] = {
    "ffmpeg": ("ffmpeg.exe",),
    "ffprobe": ("ffprobe.exe",),
    "mediainfo": ("MediaInfo.exe", "mediainfo.exe"),
    "dovi_tool": ("dovi_tool.exe",),
    "hdr10plus_tool": ("hdr10plus_tool.exe",),
    "nvencc": ("NVEncC64.exe", "NVEncC.exe"),
    "muxiveo_rife": ("muxiveo-rife.exe",),
}

_WINDOWS_WINGET_PATTERNS: dict[str, tuple[str, ...]] = {
    "ffmpeg": ("Gyan.FFmpeg*",),
    "ffprobe": ("Gyan.FFmpeg*",),
    "mediainfo": ("MediaArea.MediaInfo_*",),
}

_DEFAULT_AUDIO_BITRATE_PER_CHANNEL_KBPS = 96

AUDIO_BITRATE_STEPS: list[int] = [
    32, 40, 48, 56, 64, 80, 96, 112,
    128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640,
]

# Clé historique → clés qui la remplacent : retirée seulement quand une écriture les fournit
# toutes (sinon une écriture partielle de la section perdrait le réglage sans le migrer).
_REMOVED_INI_KEYS: dict[str, dict[str, frozenset[str]]] = {
    "audio_encoding": {
        "default_bitrate_per_channel_kbps": frozenset(),
        "bitrate_step_per_channel_kbps": frozenset(),
    },
    "ui": {
        "verbose_file_logging": frozenset({"enable_file_logging", "file_logging_level"}),
    },
    # Options retirées, lues par aucun workflow.
    "tools": {"eac3to": frozenset()},
    "hdr": {"dovi_profile": frozenset(), "dovi_compat_id": frozenset(), "display_peak_nits": frozenset()},
    "encoding": {"ram_buffer_enabled": frozenset()},
}

# Réglages de l'interface (QSettings) des options retirées : effacés à l'enregistrement.
_REMOVED_SETTINGS_KEYS: tuple[str, ...] = (
    "tools/eac3to", "hdr/dovi_profile", "hdr/dovi_compat_id", "encoding/ram_buffer_enabled",
)


def _load_ini() -> configparser.ConfigParser:
    """Charge config.ini s'il existe, retourne un parser vide sinon."""
    parser = configparser.ConfigParser(
        inline_comment_prefixes=("#",),
        default_section="DEFAULT",
    )
    if _INI_PATH.exists():
        _sanitize_windows_ini_file(_INI_PATH)
        parser.read(_INI_PATH, encoding="utf-8-sig")
    return parser


def _command_exists(command: str | os.PathLike[str] | None) -> bool:
    """True si la commande configurée est résoluble ou pointe vers un fichier."""
    if command in (None, ""):
        return False
    assert command is not None
    value = os.fspath(command)
    if shutil.which(value) is not None:
        return True
    return Path(value).is_file()


def _command_path(command: str | os.PathLike[str] | None) -> Path | None:
    """Retourne le chemin résolu d'une commande, y compris si elle est absolue."""
    if command in (None, ""):
        return None
    assert command is not None
    value = os.fspath(command)
    found = shutil.which(value)
    if found:
        return Path(found)
    candidate = Path(value)
    return candidate if candidate.is_file() else None


def _is_windows() -> bool:
    return sys.platform == "win32"


def _normalize_ui_scale_percent(value: int | None) -> int:
    """Clamp UI scale percentage to a safe interactive range."""
    if value is None:
        return 100
    return max(50, min(200, int(value)))


def _appimage_tools_dir() -> Path | None:
    """
    Dans un AppImage all-inclusive, retourne le chemin absolu de usr/bin/tools/.
    $APPDIR est exporté par AppRun avant le lancement de l'exécutable.
    Retourne None si on ne tourne pas dans un AppImage allinc.
    """
    appdir = os.environ.get("APPDIR")
    if not appdir:
        return None
    tools = Path(appdir) / "usr" / "bin" / "tools"
    return tools if tools.is_dir() else None


def _bundled_tools_dir() -> Path | None:
    """
    Dans une distribution all-inclusive (AppImage Linux ou bundle Windows avec marqueur _ALLINC),
    retourne le chemin absolu du dossier contenant les outils externes embarqués.
    Retourne None si l'application ne tourne pas en mode allinc.
    """
    appimage = _appimage_tools_dir()
    if appimage is not None:
        return appimage

    if _is_windows() and getattr(sys, "frozen", False):
        base_dir = Path(sys.executable).parent
        if (base_dir / "_ALLINC").exists():
            tools = base_dir / "tools"
            if tools.is_dir():
                return tools

    return None


def bundled_tools_dir() -> Path | None:
    """Dossier des outils embarqués d'une distribution all-inclusive, ``None`` sinon."""
    return _bundled_tools_dir()


def _dedupe_paths(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    unique: list[Path] = []
    for path in paths:
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def _section_bounds(lines: list[str], section: str) -> tuple[int, int]:
    return ini_syntax.section_bounds(lines, section)


def _normalize_windows_backslashes(value: str) -> str:
    """Collapse repeated Windows path separators while preserving UNC prefixes."""
    text = str(value)
    if not _is_windows() or "\\" not in text:
        return text

    leading = len(text) - len(text.lstrip("\\"))
    body = text[leading:]
    body = re.sub(r"\\{2,}", r"\\", body)

    if leading >= 2:
        prefix = "\\\\"
    elif leading == 1:
        prefix = "\\"
    else:
        prefix = ""
    return prefix + body


def _normalize_ini_value(section: str, value: str) -> str:
    if _is_windows() and section.lower() in {"paths", "tools"}:
        return _normalize_windows_backslashes(value)
    return value


def _sanitize_windows_ini_lines(lines: list[str]) -> list[str]:
    if not _is_windows():
        return lines

    for option in ini_syntax.scan(lines)[1]:
        if option.section not in {"paths", "tools"} or option.multiline:
            continue
        normalized = _normalize_ini_value(option.section, option.value)
        if normalized != option.value:
            line = lines[option.start]
            lines[option.start] = f"{line[:len(line) - len(line.lstrip())]}{option.key} = {normalized}"
    return lines


def _sanitize_windows_ini_file(path: Path) -> None:
    if not _is_windows() or not path.exists():
        return

    original = path.read_text(encoding="utf-8-sig")
    lines = ini_syntax.ini_lines(original)
    sanitized_lines = _sanitize_windows_ini_lines(lines.copy())
    sanitized = "\n".join(sanitized_lines).rstrip() + "\n"
    if sanitized != original:
        _write_ini_text(path, sanitized_lines)


def rerun_application_setup() -> None:
    """
    Relance la logique de setup depuis l'application déjà ouverte.

    Réutilise le même flux que le premier lancement pour réinstaller les
    dépendances/outils externes et re-générer config.ini si besoin.
    """
    import setup as setup_mod  # noqa: PLC0415

    os_name = platform.system()
    prefix = setup_mod._default_prefix()
    dry_run = False
    force = False

    if os_name == "Linux":
        distro = setup_mod.detect_linux_distro()
        if distro == "debian":
            setup_mod.install_apt(dry_run, force=force)
        elif distro == "fedora":
            setup_mod.install_dnf(dry_run, force=force)
        setup_mod.install_github_tools(prefix, dry_run, force=force)
        setup_mod.check_tools_presence()
    elif os_name == "Darwin":
        setup_mod.install_brew(dry_run, force=force)
        setup_mod.install_github_tools(prefix, dry_run, force=force)
        setup_mod.check_tools_presence()
    elif os_name == "Windows":
        setup_mod.ensure_windows_required_tools(prefix, dry_run=dry_run, force=force)
        setup_mod.offer_windows_controlled_folder_access_setup(prefix, dry_run, force=force)

    setup_mod.initialize_config_ini_language(dry_run, force=force, ini_path=_INI_PATH)

    if not getattr(sys, "frozen", False):
        setup_mod.install_python_packages(dry_run, force=force)


def restart_application() -> bool:
    """
    Redémarre l'application courante.

    Préfère le helper du launcher s'il est disponible pour conserver le
    comportement frozen/dev déjà existant.
    """
    launcher_mod: ModuleType | None
    try:
        import launcher as imported_launcher  # noqa: PLC0415
        launcher_mod = imported_launcher
    except Exception:
        launcher_mod = None

    restart_fn = getattr(launcher_mod, "_restart_current_app", None) if launcher_mod else None
    if callable(restart_fn):
        try:
            return bool(restart_fn())
        except Exception:
            return False

    try:
        # start_new_session détache le nouveau process du tty/groupe parent :
        # évite que sa fermeture entraîne le process courant ou l'inverse.
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform != "win32":
            popen_kwargs["start_new_session"] = True
        if getattr(sys, "frozen", False):
            # Relance de l'application elle-même (interpréteur ou exécutable figé), sans shell.
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
            subprocess.Popen([sys.executable], **popen_kwargs)
        else:
            launcher_path = Path(__file__).parent.parent / "launcher.py"
            # Relance de l'application elle-même (interpréteur ou exécutable figé), sans shell.
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
            subprocess.Popen([sys.executable, str(launcher_path)], **popen_kwargs)
        return True
    except Exception:
        return False


def _upsert_ini_section(
    lines: list[str],
    section: str,
    values: dict[str, str],
    *,
    replace_blank_only: bool = False,
) -> list[str]:
    if _section_bounds(lines, section)[0] == -1:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[{section}]")

    for key, value in values.items():
        normalized = _normalize_ini_value(section, value)
        reason = ini_syntax.unwritable_reason(normalized)
        if reason is not None:
            raise ConfigIniWriteRefused(f"{section}.{key} : valeur impossible à écrire dans config.ini ({reason}).")
        option = ini_syntax.find_option(lines, section, key)
        if option is None:
            lines.insert(_section_bounds(lines, section)[1], ini_syntax.option_line(lines, section, key, normalized))
            continue
        if not replace_blank_only or (not option.value and not option.multiline):
            # Valeur remplacée avec ses lignes de continuation (sinon orphelines), même indentation.
            lines[option.start:option.end] = [ini_syntax.option_line(lines, section, key, normalized, option)]

    return _sanitize_windows_ini_lines(lines)


def _remove_ini_keys(lines: list[str], removed: dict[str, set[str]]) -> list[str]:
    updated = lines
    for section, keys in removed.items():
        updated = ini_syntax.remove_options(updated, section, keys)
    return _sanitize_windows_ini_lines(updated)



class ConfigIniWriteRefused(OSError):
    """Réécriture de config.ini refusée : le chargeur ne pourrait plus lire le résultat."""


def _write_ini_text(path: Path, lines: list[str]) -> None:
    """Écrit ``config.ini`` atomiquement (jamais lu à moitié par un autre processus), droits existants conservés.

    Un fichier que le chargeur lisait n'est jamais remplacé par un contenu qu'il refuserait.
    """
    text = "\n".join(lines).rstrip() + "\n"
    try:
        original: str | None = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        original = None
    except (OSError, UnicodeDecodeError):
        original = ""       # illisible : rien à préserver
    reason = ini_syntax.rewrite_refusal(original, text) if original != "" else None
    if reason is not None:
        raise ConfigIniWriteRefused(f"config.ini non réécrit : {reason} ({path}).")
    atomic_rewrite_text(path, text)


def _update_ini_tools_section(path: Path, tool_values: dict[str, str]) -> None:
    """Ajoute les chemins détectés dans [tools] sans écraser une valeur explicite.

    Un chemin que config.ini relirait autrement (« # » d'un nom de dossier) n'est pas écrit :
    il reste utilisé pour la session, l'autodétection le retrouve au lancement suivant.
    """
    tool_values = {key: value for key, value in tool_values.items() if ini_syntax.unwritable_reason(value) is None}
    if not tool_values:
        return

    text = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    lines = ini_syntax.ini_lines(text)
    lines = _upsert_ini_section(lines, "tools", tool_values, replace_blank_only=True)
    _write_ini_text(path, _purge_removed_keys(lines, {"tools": tool_values}))


def _purge_removed_keys(lines: list[str], section_values: dict[str, dict[str, str]]) -> list[str]:
    """Retire les clés historiques des sections écrites (``_REMOVED_INI_KEYS``), une clé remplacée
    seulement quand toutes ses remplaçantes sont écrites."""
    removed_keys: dict[str, set[str]] = {}
    for section, values in section_values.items():
        written = {key.lower() for key in values}
        obsolete = {key for key, replacements in _REMOVED_INI_KEYS.get(section, {}).items() if replacements <= written}
        if obsolete:
            removed_keys[section] = obsolete
    return _remove_ini_keys(lines, removed_keys) if removed_keys else lines


def config_syntax_message(exc: Exception) -> str:
    """Erreur de lecture de config.ini rendue sans son contenu (qui peut contenir un secret coupé) : nature et
    numéros de ligne (syntaxe) ou position de l'octet (encodage) seulement."""
    if isinstance(exc, UnicodeDecodeError):
        return f"config.ini illisible : {type(exc).__name__} (octet {exc.start}, encodage {exc.encoding})."
    lineno = getattr(exc, "lineno", None)
    lines = sorted({line for line, _text in getattr(exc, "errors", ())} | ({lineno} if isinstance(lineno, int)
                                                                         else set()))
    where = f" (ligne {', '.join(map(str, lines))})" if lines else ""
    return f"config.ini illisible : {type(exc).__name__}{where}."


def write_ini_settings(section_values: dict[str, dict[str, str]]) -> None:
    """Écrit des valeurs explicites dans config.ini en conservant les commentaires."""
    text = _INI_PATH.read_text(encoding="utf-8-sig") if _INI_PATH.exists() else ""
    lines = ini_syntax.ini_lines(text)

    for section, values in section_values.items():
        lines = _upsert_ini_section(lines, section, values)
    _write_ini_text(_INI_PATH, _purge_removed_keys(lines, section_values))


def remove_ini_settings(section_keys: dict[str, set[str]]) -> None:
    """Retire des clés de config.ini (commentaires conservés) : le réglage revient à QSettings, sinon au défaut."""
    if not _INI_PATH.exists():
        return
    lines = ini_syntax.ini_lines(_INI_PATH.read_text(encoding="utf-8-sig"))
    lines = _remove_ini_keys(lines, {section: {key.lower() for key in keys} for section, keys in section_keys.items()})
    _write_ini_text(_INI_PATH, lines)


def _purge_obsolete_ini_keys(path: Path) -> None:
    """Options retirées sans remplaçante (``_REMOVED_INI_KEYS``) : lignes retirées de config.ini à
    l'enregistrement, fichier réécrit seulement s'il en contient."""
    obsolete = {
        section: {key for key, replacements in entries.items() if not replacements}
        for section, entries in _REMOVED_INI_KEYS.items()
    }
    try:
        # Lecture du chargeur (stricte : doublons refusés) ; un fichier qu'il refuse n'est jamais réécrit.
        parser = configparser.ConfigParser(inline_comment_prefixes=("#",), default_section="DEFAULT")
        parser.read_string(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return
    except (OSError, UnicodeDecodeError, configparser.Error):
        return      # illisible : signalé au chargement, jamais réécrit ici
    present = {
        section: {key for key in keys if parser.has_option(section, key)}
        for section, keys in obsolete.items() if parser.has_section(section)
    }
    present = {section: keys for section, keys in present.items() if keys}
    if not present:
        return
    lines = ini_syntax.ini_lines(path.read_text(encoding="utf-8-sig"))
    _write_ini_text(path, _remove_ini_keys(lines, present))


def config_ini_path() -> Path:
    """Fichier config.ini des surcharges explicites."""
    return _INI_PATH


def _windows_user_tools_dir() -> Path:
    """
    Dossier d'installation des outils binaires côté utilisateur
    (%LOCALAPPDATA%\\Muxiveo\\tools). Utilisé quand l'exécutable
    est installé en lecture seule (MSIX, Program Files).
    """
    local_appdata = os.environ.get("LOCALAPPDATA")
    base = Path(local_appdata) if local_appdata else Path.home() / "AppData" / "Local"
    return base / "Muxiveo" / "tools"


def _windows_repo_tool_dirs() -> list[Path]:
    base_dirs = [_INI_PATH.parent]
    if getattr(sys, "frozen", False):
        base_dirs.append(Path(sys.executable).parent)
    else:
        base_dirs.append(Path(__file__).parent.parent)

    dirs: list[Path] = []
    for base_dir in _dedupe_paths(base_dirs):
        dirs.extend([base_dir / "tools", base_dir / "tools" / "bin"])

    user_tools = _windows_user_tools_dir()
    dirs.extend([user_tools, user_tools / "bin"])
    return _dedupe_paths(dirs)


def _windows_program_files_dirs() -> list[Path]:
    dirs: list[Path] = []
    for env_name, default in (
        ("ProgramFiles", r"C:\Program Files"),
        ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
    ):
        raw = os.environ.get(env_name, default)
        if raw:
            dirs.append(Path(raw))
    return _dedupe_paths(dirs)


def _windows_winget_root() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "Microsoft" / "WinGet" / "Packages"
    return Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Packages"


def _windows_default_tool_candidates(tool_name: str) -> list[Path]:
    exe_names = _WINDOWS_TOOL_FILENAMES.get(tool_name, (f"{tool_name}.exe",))
    candidates: list[Path] = []

    for directory in _windows_repo_tool_dirs():
        for exe_name in exe_names:
            candidates.append(directory / exe_name)

    for base_dir in _windows_program_files_dirs():
        if tool_name in ("ffmpeg", "ffprobe"):
            for folder in ("ffmpeg", "FFmpeg"):
                for exe_name in exe_names:
                    candidates.append(base_dir / folder / "bin" / exe_name)
        elif tool_name == "mediainfo":
            for folder in ("MediaInfo", "MediaInfo CLI", "MediaInfoCLI"):
                for exe_name in exe_names:
                    candidates.append(base_dir / folder / exe_name)

    winget_root = _windows_winget_root()
    if winget_root.exists():
        for pattern in _WINDOWS_WINGET_PATTERNS.get(tool_name, ()): 
            for package_dir in winget_root.glob(pattern):
                for exe_name in exe_names:
                    candidates.append(package_dir / exe_name)
                    candidates.extend(path for path in package_dir.rglob(exe_name))

    return _dedupe_paths(candidates)


def _detect_windows_tool_path(tool_name: str, current_value: str) -> str:
    current_value = (current_value or "").strip()
    if not _is_windows():
        return current_value

    current_path = Path(current_value)
    if current_value and current_path.is_file():
        return str(current_path)

    resolved = shutil.which(current_value) if current_value else None
    if resolved:
        return resolved

    for candidate in _windows_default_tool_candidates(tool_name):
        if candidate.is_file():
            return str(candidate)

    return current_value


def _non_windows_tool_candidates(tool_name: str) -> list[Path]:
    repo_root = Path(__file__).parent.parent
    candidates = [
        repo_root / "tools" / tool_name,
        repo_root / "tools" / "bin" / tool_name,
        Path.home() / ".local" / "bin" / tool_name,
        Path("/usr/local/bin") / tool_name,
        Path("/usr/bin") / tool_name,
    ]
    if sys.platform == "darwin":
        candidates.extend(
            [
                Path("/opt/homebrew/bin") / tool_name,
                Path("/opt/local/bin") / tool_name,
            ]
        )
    return _dedupe_paths(candidates)


@dataclass(frozen=True)
class ToolVersionInfo:
    """Version détectée d'un outil externe."""

    text: str | None = None
    major: int | None = None


class ToolVersionRegistry:
    """
    Registre lazy des versions d'outils externes.

    Les versions sont résolues à la demande via `<tool> --version` puis
    mémorisées en cache.
    """

    def __init__(self, commands: dict[str, str]) -> None:
        self._commands = commands
        self._cache: dict[str, ToolVersionInfo] = {}

    @staticmethod
    def _extract_major(version_text: str) -> int | None:
        # Exemples ciblés:
        # - "sometool v98.0 ('Codename')"    ← format vX.Y
        # - "ffmpeg version 8.1 ..."          ← format version X.Y
        # - "MediaInfo Command line, MediaInfoLib - v24.12"
        patterns = (
            r"\bv(\d+)\.",
            r"\bversion\s+(\d+)\.",
            r"\b(\d+)\.(\d+)",
        )
        for pattern in patterns:
            m = re.search(pattern, version_text, flags=re.IGNORECASE)
            if m:
                try:
                    return int(m.group(1))
                except ValueError:
                    return None
        return None

    def _probe(self, command: str) -> ToolVersionInfo:
        try:
            # Outil configuré, argv fixe, sans shell.
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
            result = subprocess.run(
                [command, "--version"],
                capture_output=True,
                check=False,
                timeout=5,
                **subprocess_text_kwargs(),
            )
        except Exception:
            return ToolVersionInfo()

        text = (result.stdout or "").strip() or (result.stderr or "").strip()
        if not text:
            return ToolVersionInfo()

        first_line = text.splitlines()[0].strip()
        return ToolVersionInfo(
            text=first_line or None,
            major=self._extract_major(first_line),
        )

    def get(self, name: str) -> ToolVersionInfo:
        if name in self._cache:
            return self._cache[name]
        command = self._commands.get(name, name)
        info = self._probe(command)
        self._cache[name] = info
        return info

    def major(self, name: str) -> int | None:
        return self.get(name).major

    def text(self, name: str) -> str | None:
        return self.get(name).text

    def snapshot(self) -> dict[str, ToolVersionInfo]:
        return {name: self.get(name) for name in self._commands}


# ---------------------------------------------------------------------------
# Chemins applicatifs
# ---------------------------------------------------------------------------

def _app_data_dir() -> Path:
    """Retourne le dossier de données persistantes de l'application."""
    raw = QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.AppDataLocation
    )
    if raw:
        root = Path(raw)
    elif sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        root = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    p = root / APP_CONFIG_DIR_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


def _legacy_default_work_dir() -> Path:
    """Ancien défaut (≤ 4.2.0) : dossier temporaire système."""
    return Path(tempfile.gettempdir()) / APP_TEMP_WORK_DIR_NAME


def _default_work_dir() -> Path:
    """Work dir par défaut, toujours sur disque.

    Linux : /tmp est souvent un tmpfs (RAM) — Fedora, Arch, Debian 13 — trop
    petit pour des flux UHD intermédiaires de plusieurs dizaines de Go ; le
    cache utilisateur XDG est utilisé à la place.
    """
    if sys.platform.startswith("linux"):
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        return cache / APP_CONFIG_DIR_NAME / "work"
    return _legacy_default_work_dir()


def _is_default_work_dir(path: Path) -> bool:
    """Vrai pour un chemin par défaut de l'application (actuel ou ancien)."""
    return path in {_default_work_dir(), _legacy_default_work_dir()}


def _default_output_dir() -> Path:
    raw = QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.MoviesLocation
    )
    return Path(raw) if raw else Path.home() / "Videos"


def _default_verbose_log_dir() -> Path:
    return _app_data_dir() / "logs"


def _default_language_code() -> str:
    """Langue UI système si prise en charge par locales.json, sinon anglais."""
    return system_ui_language()


def _normalize_language_code(code: str | None) -> str:
    if not code:
        return _default_language_code()
    raw = code.strip()
    if not raw:
        return _default_language_code()
    if len(raw) == 3:
        ietf = Rfc5646LanguageTags.from_iso639_2(raw)
        if ietf:
            canonical = Rfc5646LanguageTags.to_iso639_2(ietf) or raw.lower()
            return canonical.lower()
    converted = Rfc5646LanguageTags.from_locale_name(raw)
    return converted or _default_language_code()


UI_STARTUP_PANEL_CHOICES: tuple[tuple[str, str], ...] = (
    ("dashboard", "Tableau de bord"),
    ("container", "Conteneur"),
    ("encoding", "Encodage"),
    ("hybrid", "Hybridation"),
    ("hdr", "HDR Studio"),
    ("subtitles", "Sous-titres Studio"),
    ("dovi", "DoVi / HDR10+"),
    ("extensions", "Extensions"),
    ("settings", "Paramètres"),
)

def normalize_display_peak_nits(value: int | None) -> int:
    """Pic de l'écran borné à une plage plausible (100 à 10 000 nits), 1000 par défaut."""
    if value is None or value <= 0:
        return 1000
    return max(100, min(10000, int(value)))


def _normalize_startup_panel(value: str | None) -> str:
    if not value:
        return "dashboard"
    raw = value.strip().lower()
    aliases = {
        "dashboard": "dashboard",
        "tableau_de_bord": "dashboard",
        "tableau de bord": "dashboard",
        "home": "dashboard",
        "container": "container",
        "conteneur": "container",
        "encoding": "encoding",
        "encodage": "encoding",
        "hybrid": "hybrid",
        "hybridation": "hybrid",
        "hdr": "hdr",
        "hdr studio": "hdr",
        "subtitles": "subtitles",
        "sous-titres studio": "subtitles",
        "dovi": "dovi",
        "dovi / hdr10+": "dovi",
        "settings": "settings",
        "parametres": "settings",
        "paramètres": "settings",
        "extensions": "extensions",
        "plugins": "extensions",
    }
    return aliases.get(raw, "dashboard")


def _normalize_file_logging_level(value: str | None) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"standard", "verbose"}:
        return raw
    return "standard"



INI_FIELD_GROUPS: tuple[dict[str, Any], ...] = (
    {
        "section": "paths",
        "title": "Chemins",
        "fields": (
            {
                "key": "work_dir",
                "attr": "work_dir",
                "kind": "directory",
                "label": "Dossier de travail",
                "description": "Répertoire des fichiers intermédiaires utilisés par les workflows.",
            },
            {
                "key": "output_dir",
                "attr": "output_dir",
                "kind": "directory",
                "label": "Dossier de sortie",
                "description": "Répertoire par défaut des fichiers produits.",
            },
            {
                "key": "release_group_tag_enabled",
                "attr": "release_group_tag_enabled",
                "kind": "bool",
                "label": "Ajouter automatiquement un tag de Release Group aux noms de fichier",
                "description": "Ajoute « -<tag> » au nom de fichier de sortie proposé (ex. « ReleaseGROUP » → « Film-ReleaseGROUP.mkv »).",
            },
            {
                "key": "release_group_tag",
                "attr": "release_group_tag",
                "kind": "text",
                "label": "Tag de Release Group",
                "description": "Texte ajouté après un tiret à la fin du nom de fichier proposé. Vide = « NoGroup ».",
            },
        ),
    },
    {
        "section": "tools",
        "title": "Outils externes",
        "fields": (
            {"key": "ffmpeg", "attr": "tool_ffmpeg", "kind": "tool", "label": "FFmpeg", "description": "Binaire FFmpeg utilisé pour l'encodage et certaines inspections."},
            {"key": "ffprobe", "attr": "tool_ffprobe", "kind": "tool", "label": "FFprobe", "description": "Binaire FFprobe utilisé pour l'analyse des médias."},
            {"key": "mediainfo", "attr": "tool_mediainfo", "kind": "tool", "label": "MediaInfo", "description": "Binaire MediaInfo utilisé pour enrichir l'inspection."},
            {"key": "dovi_tool", "attr": "tool_dovi_tool", "kind": "tool", "label": "dovi_tool", "description": "Outil Dolby Vision utilisé pour les workflows DoVi."},
            {"key": "hdr10plus_tool", "attr": "tool_hdr10plus", "kind": "tool", "label": "hdr10plus_tool", "description": "Outil HDR10+ utilisé pour les workflows HDR."},
            {"key": "nvencc", "attr": "tool_nvencc", "kind": "tool", "label": "NVEncC", "description": "Wrapper NVIDIA NVENC standalone (rigaya) — encodage avancé. Détecté uniquement si un GPU NVIDIA est présent."},
            {"key": "muxiveo_rife", "attr": "tool_muxiveo_rife", "kind": "tool", "label": "muxiveo-rife", "description": "Moteur vidéo MVO (débruitage MVO-R2, interpolation MVO-RIFE) : chemin utilisé seulement sans l'extension (page Extensions), prioritaire."},
        ),
    },
    {
        "section": "ffmpeg",
        "title": "FFmpeg",
        "fields": (
            {
                "key": "threads",
                "attr": "ffmpeg_threads",
                "kind": "int",
                "label": "Nombre de threads FFmpeg",
                "description": "Threads de calcul passés à FFmpeg (-threads) : décodage, filtres, et encodeurs qui s'en servent comme nombre de cœurs (x264, SVT-AV1…). Sans effet sur x265, qui a son propre réglage ci-dessous. 0 laisse FFmpeg choisir ; défaut : cœurs logiques × 0,75.",
            },
            {
                "key": "x265_frame_threads",
                "attr": "x265_frame_threads",
                "kind": "int",
                "min": 0,
                "max": 16,
                "label": "Images en parallèle x265 (frame-threads)",
                "description": "Nombre d'images que x265 encode en même temps (16 au plus), pas un nombre de cœurs : x265 occupe toujours tous les cœurs logiques, chaque image étant elle-même découpée en lignes traitées en parallèle (WPP). Plus d'images en parallèle n'accélère pas forcément, augmente la RAM (≈ +1,4 Go en 4K à 16) et réduit un peu l'efficacité de compression. 0 = choix automatique de x265 (recommandé : 6 en 4K sur 32 threads). Pour limiter les cœurs de x265 : paramètre pools=N dans les paramètres x265 de la piste.",
            },
        ),
    },
    {
        "section": "encoding",
        "title": "Encodage",
        "fields": (
            {"key": "ram_buffer_threshold_pct", "attr": "ram_buffer_threshold_pct", "kind": "int", "label": "Réserve de RAM libre (%)", "description": "Part de la RAM totale qui doit rester libre pour lancer un encodage vidéo de plus en parallèle (pipeline multi-pistes). 0 = aucune réserve."},
            {"key": "max_parallel_video_encodes", "attr": "max_parallel_video_encodes", "kind": "int", "label": "Encodages vidéo parallèles max", "description": "Nombre maximal de pistes vidéo encodées simultanément dans le pipeline multi-pistes. 1 = séquentiel (défaut)."},
        ),
    },
    {
        "section": "matroska",
        "title": "Muxage Matroska",
        "fields": (
            {"key": "mux_backend", "attr": "matroska_mux_backend", "kind": "choice", "label": "Backend de muxage", "description": "Assembleur final Matroska des workflows remux et encodage. Auto par défaut : muxeur natif pour toute sortie .mkv que le plan permet (entrelacement exact, échelle de temps 1 ms), FFmpeg sinon, repli journalisé ; Natif n'autorise aucun repli ; FFmpeg garde le muxage FFmpeg.", "options": (("auto", "Auto"), ("native", "Natif Matroska"), ("ffmpeg", "FFmpeg"))},
            {"key": "regenerate_statistics", "attr": "matroska_regenerate_statistics", "kind": "bool", "label": "Régénérer les statistiques de pistes (BPS, frames, octets)", "description": "Calcule et écrit les balises statistiques Matroska (BPS, DURATION, NUMBER_OF_FRAMES, NUMBER_OF_BYTES) par piste pour MediaInfo. Activé par défaut."},
        ),
    },
    {
        "section": "sync",
        "title": "Synchronisation",
        "fields": (
            {
                "key": "rewrite_enabled",
                "attr": "sync_rewrite_enabled",
                "kind": "bool",
                "label": "Réécrire physiquement les décalages audio/sous-titres",
                "description": "Option expérimentale. Si activée, certains décalages peuvent être matérialisés par réécriture des timestamps sous-titres ou réencodage audio simple. Désactivée par défaut.",
            },
            {
                "key": "advanced_audio_rewrite_enabled",
                "attr": "sync_advanced_audio_rewrite_enabled",
                "kind": "bool",
                "label": "Activer la sync réelle audio avancée",
                "description": "Autorise les stratégies audio avancées pour les formats non simples lorsque la réécriture physique est activée.",
                "tooltip": "Active des stratégies expérimentales pour TrueHD/MLP, DTS/DTS-HD/DTS:X, EAC3+JOC/Atmos, PCM/LPCM, formats lossless et formats lossy. Selon le codec, la piste peut être recopiée par blocs, réencodée, convertie en lossless/lossy, ou rester en sync offset si l'opération n'est pas sûre. Les pistes objet Atmos/DTS:X ne sont pas réencodées.",
            },
            {
                "key": "cadence_auto_apply",
                "attr": "sync_cadence_auto_apply",
                "kind": "bool",
                "label": "Appliquer automatiquement la conversion PAL ↔ Cinéma",
                "description": "Convertit automatiquement la vitesse audio/sous-titres lorsqu'un décalage de cadence (PAL 25 FPS ↔ Cinéma 23.976/24 FPS) est détecté.",
            },
            {
                "key": "cadence_audio_method",
                "attr": "sync_cadence_audio_method",
                "kind": "choice",
                "label": "Méthode de conversion de cadence audio",
                "description": "Algorithme appliqué pour modifier la cadence audio. 'auto' discrimine acoustiquement le pitch et la hauteur spectrale (recommandé) ; 'atempo' préserve la tonalité existante ; 'asetrate' applique la variation de vitesse naturelle (puriste PAL).",
                "options": (("auto", "Détection automatique du pitch (auto - recommandé)"), ("atempo", "Préservation de la tonalité (atempo)"), ("asetrate", "Variation de vitesse naturelle (asetrate - puriste PAL)")),
            },
            {
                "key": "quick_audio_check",
                "attr": "sync_quick_audio_check",
                "kind": "bool",
                "label": "Vérification rapide de la synchronisation audio",
                "description": "Si les six mesures ponctuelles donnent le même décalage avec une confiance d'au moins 0,90, l'analyse continue des pistes est ignorée ; un décalage variable ou une confiance plus faible la déclenchent automatiquement. Un écart qui se compense entre deux mesures (scène déplacée, ajout puis retrait de même durée) n'est vu que par l'analyse approfondie (Synchro Studio, ou clic droit sur une piste non synchronisée). Activée par défaut.",
            },
        ),
    },
    {
        "section": "ui",
        "title": "Interface",
        "fields": (
            {"key": "language", "attr": "language", "kind": "language", "label": "Langue de l'interface", "description": "Langue utilisée pour l'UI et les messages internes."},
            {"key": "log_max_lines", "attr": "log_max_lines", "kind": "int", "label": "Nombre max de lignes de log", "description": "Nombre maximum de lignes conservées dans le panneau de log."},
            {"key": "theme", "attr": "theme", "kind": "choice", "label": "Thème", "description": "Thème principal pour l'interface. Le changement de thème nécessite de redémarrer l'application.", "options": (("dark", "Sombre"), ("light", "Clair"))},
            {"key": "ui_scale_percent", "attr": "ui_scale_percent", "kind": "int", "label": "Échelle de l'interface (%)", "description": "Facteur d'échelle appliqué à l'interface. Le changement est appliqué immédiatement autant que possible, mais un redémarrage peut être recommandé pour uniformiser tout l'affichage.", "min": 50, "max": 200},
            {"key": "startup_panel", "attr": "startup_panel", "kind": "choice", "label": "Panneau à afficher au démarrage", "description": "Panneau chargé en premier au lancement de l'application.", "options": UI_STARTUP_PANEL_CHOICES},
            {"key": "startup_menu_compact", "attr": "startup_menu_compact", "kind": "bool", "label": "Démarrer avec le menu en mode Compact", "description": "Si activé, le menu latéral est réduit en mode icônes au lancement."},
            {"key": "startup_logs_expanded", "attr": "startup_logs_expanded", "kind": "bool", "label": "Ouvrir les logs au démarrage de l'application", "description": "Si activé, le panneau de logs est déplié au lancement."},
            {"key": "check_updates", "attr": "check_updates", "kind": "bool", "label": "Vérifier les mises à jour au démarrage", "description": "Interroge GitHub à chaque démarrage et signale une nouvelle version dans le menu latéral."},
            {"key": "update_popup", "attr": "update_popup", "kind": "bool", "label": "Afficher une popup quand une mise à jour est disponible", "description": "Au démarrage, une fenêtre présente la nouvelle version, ses notes de version (repliées) et propose de l'installer. Sinon, la nouvelle version est seulement signalée en bas du menu latéral. Également désactivable depuis la popup (« Ne plus afficher de popup de mise à jour »)."},
            {"key": "update_channel", "attr": "update_channel", "kind": "choice", "label": "Canal de mise à jour", "description": "Stable : releases publiées depuis main. Unstable : pré-versions de développement (devel-cli), plus récentes mais moins testées.", "options": (("stable", "Stable"), ("unstable", "Unstable"))},
            {"key": "enable_file_logging", "attr": "enable_file_logging", "kind": "bool", "label": "Activer le logging fichier", "description": "Si activé, les logs applicatifs sont aussi écrits dans un fichier texte sous app_data/logs/."},
            {"key": "file_logging_level", "attr": "file_logging_level", "kind": "choice", "label": "Niveau de logging fichier", "description": "Standard écrit le flux visible dans la fenêtre. Verbose ajoute les sorties techniques détaillées des outils.", "options": (("standard", "Standard"), ("verbose", "Verbose"))},
            {"key": "verbose_log_dir", "attr": "verbose_log_dir", "kind": "directory", "label": "Dossier des logs fichier", "description": "Dossier où écrire les logs fichier. Prérempli par défaut avec le chemin complet actuel."},
        ),
    },
    {
        "section": "audio_encoding",
        "title": "Encodage audio",
        "fields": (
            {
                "key": "aac_bitrate_per_channel_kbps",
                "attr": "aac_bitrate_per_channel_kbps",
                "kind": "stepped_slider",
                "steps": AUDIO_BITRATE_STEPS,
                "label": "Débit AAC par canal (kbps)",
                "description": f"Débit par canal utilisé pour le calcul du débit AAC par défaut. Débit total = cette valeur × nombre de canaux. Défaut : {_DEFAULT_AUDIO_BITRATE_PER_CHANNEL_KBPS} kbps.",
            },
            {
                "key": "eac3_bitrate_per_channel_kbps",
                "attr": "eac3_bitrate_per_channel_kbps",
                "kind": "stepped_slider",
                "steps": AUDIO_BITRATE_STEPS,
                "label": "Débit EAC-3 par canal (kbps)",
                "description": f"Débit par canal utilisé pour le calcul du débit EAC-3 par défaut. Débit total = cette valeur × nombre de canaux. Défaut : {_DEFAULT_AUDIO_BITRATE_PER_CHANNEL_KBPS} kbps.",
            },
        ),
    },
    {
        "section": "metadata",
        "title": "Métadonnées",
        "fields": (
            {"key": "tmdb_api_key", "attr": "tmdb_api_key", "kind": "text", "label": "Clé API TMDB", "description": "Clé API TMDB v3 (gratuite sur https://www.themoviedb.org/settings/api)."},
            {"key": "tmdb_bearer_token", "attr": "tmdb_bearer_token", "kind": "text", "label": "Token Bearer TMDB", "description": f"Token v4 TMDB optionnel. Utilisé si la clé API est vide. Peut aussi être défini via {APP_ENV_PREFIX}_TMDB_BEARER_TOKEN."},
            {"key": "generate_nfo", "attr": "generate_nfo", "kind": "bool", "label": "Générer un fichier .nfo après remux/encodage", "description": "Crée automatiquement un fichier .nfo après chaque workflow réussi. Les chemins sont réduits aux noms de fichiers, sauf demande explicite de les conserver."},
        ),
    },
)


DEFAULT_RELEASE_GROUP_TAG = "NoGroup"
_RELEASE_GROUP_FORBIDDEN_CHARS = frozenset('/\\:*?"<>|')


def _normalize_release_group_tag(value: object) -> str:
    """Nettoie le tag de Release Group : espaces et tirets de tête retirés, caractères interdits supprimés."""
    raw = "".join(ch for ch in str(value or "") if ch not in _RELEASE_GROUP_FORBIDDEN_CHARS and ch.isprintable())
    return raw.strip().lstrip("-").strip()


def iter_ini_fields() -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    for group in INI_FIELD_GROUPS:
        fields.extend(group["fields"])
    return fields


# ---------------------------------------------------------------------------
# AppConfig
# ---------------------------------------------------------------------------

class AppConfig:
    """
    Configuration centralisée de l'application.

    Les propriétés sont persistées via INI :
    - Windows : QSettings dans un fichier dédié (muxiveo.conf), jamais config.ini
    - Linux/macOS : QSettings user-scope INI
    config.ini a priorité sur les valeurs sauvegardées, elles-mêmes
    prioritaires sur les défauts.

    Une clé présente mais vide dans config.ini revient explicitement au défaut
    documenté au lieu de retomber sur une ancienne valeur QSettings.
    """

    _SETTINGS_ORG = APP_CONFIG_DIR_NAME
    _SETTINGS_APP = APP_CONFIG_DIR_NAME

    def __init__(self) -> None:
        if _is_windows():
            _INI_PATH.parent.mkdir(parents=True, exist_ok=True)
            _repair_corrupted_windows_ini_paths(_INI_PATH)
            settings_path = _windows_settings_path()
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            self._settings = QSettings(str(settings_path), QSettings.Format.IniFormat)
        else:
            self._settings = QSettings(
                QSettings.Format.IniFormat,
                QSettings.Scope.UserScope,
                self._SETTINGS_ORG,
                self._SETTINGS_APP,
            )
        self._ini = _load_ini()
        self._detected_ini_tools: dict[str, str] = {}
        self._tool_versions = ToolVersionRegistry({})
        self._load()
        self._persist_detected_windows_tools()

    def _persist_detected_windows_tools(self) -> None:
        if _is_windows() and self._detected_ini_tools:
            try:
                _update_ini_tools_section(_INI_PATH, self._detected_ini_tools)
            except OSError:
                return      # persistance facultative : chemins détectés gardés pour la session
            self._ini = _load_ini()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _ini_lookup(self, section: str, key: str) -> str | object:
        if self._ini.has_option(section, key):
            return self._ini.get(section, key).strip()
        return _MISSING

    def _resolve_text(self, section: str, key: str, settings_key: str, default: str) -> str:
        ini_value = self._ini_lookup(section, key)
        if ini_value is not _MISSING:
            return default if ini_value == "" else str(ini_value)
        value = self._settings.value(settings_key, default)
        return str(value if value not in (None, "") else default)

    def _resolve_path(self, section: str, key: str, settings_key: str, default: Path) -> Path:
        return Path(self._resolve_text(section, key, settings_key, str(default)))

    def _resolve_int(self, section: str, key: str, settings_key: str, default: int) -> int:
        def _parse_int(raw: object) -> int | None:
            try:
                return int(str(raw).strip())
            except (TypeError, ValueError):
                return None

        ini_value = self._ini_lookup(section, key)
        if ini_value is not _MISSING:
            if ini_value == "":
                return default
            parsed_ini = _parse_int(ini_value)
            return parsed_ini if parsed_ini is not None else default
        value = self._settings.value(settings_key, default)
        if value in (None, ""):
            return default
        if isinstance(value, int):
            return value
        parsed_settings = _parse_int(value)
        return parsed_settings if parsed_settings is not None else default

    def _resolve_bool(self, section: str, key: str, settings_key: str, default: bool) -> bool:
        def _as_bool(raw: str) -> bool:
            return raw.strip().lower() not in ("0", "false", "no", "off")

        ini_value = self._ini_lookup(section, key)
        if ini_value is not _MISSING:
            return default if ini_value == "" else _as_bool(str(ini_value))

        default_text = "true" if default else "false"
        value = self._settings.value(settings_key, default_text)
        return _as_bool(str(value if value not in (None, "") else default_text))

    def _resolve_tool_value(self, ini_key: str, settings_key: str, default: str) -> str:
        """
        Résout la valeur d'un outil externe.

        Priorité :
          1. Distribution allinc (AppImage Linux ou bundle Windows) — outils embarqués dans tools/
          2. config.ini       — valeur explicite dans [tools]
          3. Linux / macOS    — nom brut (ex: "ffmpeg") appelé directement via PATH
             Windows          — autodetect (Program Files, WinGet, QSettings)
        """
        # Priorité 1 : Distribution all-inclusive (AppImage Linux ou bundle Windows)
        tools_dir = _bundled_tools_dir()
        if tools_dir is not None:
            if _is_windows():
                for exe_name in _WINDOWS_TOOL_FILENAMES.get(ini_key, (f"{ini_key}.exe",)):
                    candidate = tools_dir / exe_name
                    if candidate.is_file():
                        return str(candidate)
            else:
                for name in dict.fromkeys((ini_key, Path(default).name)):
                    candidate = tools_dir / name
                    if candidate.is_file():
                        return str(candidate)

        # Priorité 2 : config.ini
        ini_value = self._ini_lookup("tools", ini_key)
        if ini_value is not _MISSING and ini_value != "":
            return str(ini_value)

        # Priorité 3a : valeur persistée par l'UI.
        raw = self._settings.value(settings_key, None)
        if raw not in (None, ""):
            current_value = str(raw)
            if current_value != default or _command_path(current_value) is not None:
                return current_value

        # Priorité 3b : Linux / macOS — appel direct, résolution par le PATH à l'exécution
        if not _is_windows():
            resolved = shutil.which(default)
            if resolved:
                return resolved
            for name in dict.fromkeys((ini_key, Path(default).name)):
                for candidate in _non_windows_tool_candidates(name):
                    if candidate.is_file():
                        return str(candidate)
            return default

        # Priorité 3c : Windows — autodetect étendu + persistance dans QSettings
        current_value = default
        resolved = _detect_windows_tool_path(ini_key, current_value)
        if Path(resolved).is_file():
            self._detected_ini_tools.setdefault(ini_key, resolved)
        return resolved

    def _resolve_rife_tool(self) -> str:
        """
        muxiveo-rife (interpolation) : extension mvo-rife installée dans le dossier utilisateur en priorité ;
        sinon, transitoire, binaire embarqué (paquets hors ligne), config.ini ou PATH.
        """
        extension = plugins.rife_executable()
        if extension is not None:
            return str(extension)
        return self._resolve_tool_value(
            "muxiveo_rife",
            "tools/muxiveo_rife",
            "muxiveo-rife.exe" if _is_windows() else "muxiveo-rife",
        )

    def _resolve_nvencc_tool(self) -> str:
        """NVEncC : embarqué, config.ini, QSettings, système ; en dernier l'installation utilisateur faite par
        Muxiveo (page Extensions, premier lancement de l'AllInc NoVidia, ``core/nvencc_install.py``)."""
        if _is_windows():
            resolved = self._resolve_tool_value("nvencc", "tools/nvencc", "NVEncC64.exe")
        else:
            # Essai PascalCase d'abord (.deb), puis minuscules (.rpm).
            resolved = self._resolve_tool_value("nvencc", "tools/nvencc", "NVEncC")
            if shutil.which(resolved) is None and not Path(resolved).is_file():
                fallback = shutil.which("nvencc")
                if fallback:
                    resolved = fallback
        if _command_path(resolved) is None:
            installed = nvencc_user_binary()
            if installed is not None:
                return str(installed)
        return resolved

    def refresh_nvencc_tool(self) -> str:
        """Nouvelle résolution de NVEncC après installation ou suppression (page Extensions)."""
        self.tool_nvencc = self._resolve_nvencc_tool()
        self.refresh_tool_versions()
        return self.tool_nvencc

    def refresh_rife_tool(self) -> str:
        """Nouvelle résolution de muxiveo-rife après installation ou suppression de l'extension mvo-rife."""
        self.tool_muxiveo_rife = self._resolve_rife_tool()
        self.refresh_tool_versions()
        return self.tool_muxiveo_rife

    # ------------------------------------------------------------------
    # Chargement
    # ------------------------------------------------------------------

    def _load(self) -> None:
        bundled = _bundled_tools_dir()
        if bundled is not None:
            bundled_str = str(bundled)
            current_path = os.environ.get("PATH", "")
            if bundled_str not in current_path.split(os.pathsep):
                os.environ["PATH"] = f"{bundled_str}{os.pathsep}{current_path}"

        self.work_dir = self._resolve_path("paths", "work_dir", "paths/work_dir", _default_work_dir())
        if (
            self.work_dir == _legacy_default_work_dir()
            and self.work_dir != _default_work_dir()
            and self._ini_lookup("paths", "work_dir") is _MISSING
        ):
            # Valeur QSettings égale à l'ancien défaut (/tmp, souvent en RAM) :
            # migrée vers le nouveau défaut sur disque. Un choix explicite dans
            # config.ini est respecté.
            self.work_dir = _default_work_dir()
        self.output_dir = self._resolve_path("paths", "output_dir", "paths/output_dir", _default_output_dir())
        self.release_group_tag_enabled = self._resolve_bool(
            "paths", "release_group_tag_enabled", "paths/release_group_tag_enabled", False
        )
        self.release_group_tag = _normalize_release_group_tag(
            self._resolve_text("paths", "release_group_tag", "paths/release_group_tag", "")
        )
        self.config_dir = _INI_PATH.parent
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.profiles_dir = self.config_dir / "profiles"
        self.profiles_dir.mkdir(parents=True, exist_ok=True)
        self.app_data_dir = _app_data_dir()

        self.tool_ffmpeg = self._resolve_tool_value("ffmpeg", "tools/ffmpeg", "ffmpeg")
        self.tool_ffprobe = self._resolve_tool_value("ffprobe", "tools/ffprobe", "ffprobe")
        self.tool_mediainfo = self._resolve_tool_value("mediainfo", "tools/mediainfo", "mediainfo")
        self.tool_dovi_tool = self._resolve_tool_value("dovi_tool", "tools/dovi_tool", "dovi_tool")
        self.tool_hdr10plus = self._resolve_tool_value("hdr10plus_tool", "tools/hdr10plus_tool", "hdr10plus_tool")
        # NVEncC: nom du binaire varie selon plateforme et packaging :
        #   • Windows : NVEncC64.exe (rigaya release .7z)
        #   • Linux .deb (Debian/Ubuntu) : NVEncC (PascalCase, /usr/bin/NVEncC)
        #   • Linux .rpm (Fedora/RHEL) : nvencc (minuscules, /usr/bin/nvencc)
        # Pas de support macOS — sera résolu en None silencieusement si introuvable.
        self.tool_nvencc = self._resolve_nvencc_tool()
        self.tool_muxiveo_rife = self._resolve_rife_tool()
        self._tool_versions = ToolVersionRegistry(self.tool_commands())

        self.ffmpeg_threads = _normalize_ffmpeg_thread_count(
            self._resolve_int("ffmpeg", "threads", "ffmpeg/threads", _default_ffmpeg_thread_count())
        )
        self.x265_frame_threads = _normalize_x265_frame_threads(
            self._resolve_int("ffmpeg", "x265_frame_threads", "ffmpeg/x265_frame_threads", 0)
        )
        # Pic de l'écran simulé : choisi dans HDR Studio (onglet Luminance), retenu par l'interface
        # seulement ; une ancienne clé [hdr] de config.ini est ignorée (elle masquait le choix du studio).
        try:
            stored_peak: int | None = int(str(self._settings.value("hdr/display_peak_nits", 1000)).strip())
        except (TypeError, ValueError):
            stored_peak = None
        self.display_peak_nits = normalize_display_peak_nits(stored_peak)

        self.ram_buffer_threshold_pct = self._resolve_int("encoding", "ram_buffer_threshold_pct", "encoding/ram_buffer_threshold_pct", 15)
        self.max_parallel_video_encodes = _normalize_max_parallel_video_encodes(
            self._resolve_int("encoding", "max_parallel_video_encodes", "encoding/max_parallel_video_encodes", 1)
        )

        self.aac_bitrate_per_channel_kbps = self._resolve_int(
            "audio_encoding", "aac_bitrate_per_channel_kbps",
            "audio_encoding/aac_bitrate_per_channel_kbps",
            _DEFAULT_AUDIO_BITRATE_PER_CHANNEL_KBPS,
        )
        self.eac3_bitrate_per_channel_kbps = self._resolve_int(
            "audio_encoding", "eac3_bitrate_per_channel_kbps",
            "audio_encoding/eac3_bitrate_per_channel_kbps",
            _DEFAULT_AUDIO_BITRATE_PER_CHANNEL_KBPS,
        )
        self.sync_rewrite_enabled = self._resolve_bool(
            "sync", "rewrite_enabled", "sync/rewrite_enabled", False
        )
        self.sync_advanced_audio_rewrite_enabled = self._resolve_bool(
            "sync",
            "advanced_audio_rewrite_enabled",
            "sync/advanced_audio_rewrite_enabled",
            False,
        )
        self.sync_cadence_auto_apply = self._resolve_bool(
            "sync",
            "cadence_auto_apply",
            "sync/cadence_auto_apply",
            True,
        )
        self.sync_cadence_audio_method = self._resolve_text(
            "sync",
            "cadence_audio_method",
            "sync/cadence_audio_method",
            "auto",
        )
        self.sync_quick_audio_check = self._resolve_bool(
            "sync", "quick_audio_check", "sync/quick_audio_check", True
        )
        # [matroska] mux_backend — réglage global unique pilotant le muxage
        # final des workflows remux ET encode. Priorité : choix explicite du
        # job/panel/CLI > ce réglage > auto. Migration : l'ancien
        # [remux] mux_backend n'est honoré que s'il est explicitement présent
        # (config.ini ou QSettings) ; absent ou invalide → auto (avec
        # avertissement pour une valeur invalide).
        self.load_warnings: list[str] = []
        #: Migrations calculées au chargement, sans écriture : persistées et
        #: journalisées par :meth:`persist_load_migrations` (démarrage GUI / CLI).
        self.load_notices: list[str] = []
        self._pending_settings_writes: dict[str, object] = {}

        def _setting_text(key: str) -> str:
            value = self._settings.value(key, None)
            return "" if value in (None, "") else str(value).strip().lower()

        saved_backend = _setting_text("matroska/mux_backend")
        legacy_saved_backend = _setting_text("remux/mux_backend")
        if _setting_text(_MUX_BACKEND_AUTO_MIGRATION_KEY) not in {"1", "true", "yes"}:
            # Défaut FFmpeg → Auto (2026-11) : ``save()`` écrivait toujours le
            # backend, une valeur « ffmpeg » enregistrée avant ce marqueur est donc
            # l'ancien défaut, pas un choix. La valeur enregistrée est migrée
            # quelle que soit la surcharge de config.ini (qui reste prioritaire) ;
            # un choix FFmpeg fait après la migration est respecté (marqueur).
            if saved_backend == "ffmpeg":
                saved_backend = "auto"
                self._pending_settings_writes["matroska/mux_backend"] = "auto"
            elif not saved_backend and legacy_saved_backend == "ffmpeg":
                # Ancienne clé migrée en place : une surcharge [remux] de config.ini
                # garde sa priorité (une nouvelle clé [matroska] la masquerait).
                legacy_saved_backend = "auto"
                self._pending_settings_writes["remux/mux_backend"] = "auto"
            self._pending_settings_writes[_MUX_BACKEND_AUTO_MIGRATION_KEY] = True
        ini_backend = self._ini_lookup("matroska", "mux_backend")
        if ini_backend is not _MISSING:
            # Clé présente (même vide → défaut Auto) : jamais l'ancienne clé [remux].
            raw_mux_backend = str(ini_backend).lower()
        elif saved_backend:
            raw_mux_backend = saved_backend
        else:
            legacy_ini = self._ini_lookup("remux", "mux_backend")
            if legacy_ini is not _MISSING and str(legacy_ini) != "":
                raw_mux_backend = str(legacy_ini).lower()
            else:
                raw_mux_backend = legacy_saved_backend
        migrated_key = next(
            (key for key in ("matroska/mux_backend", "remux/mux_backend") if key in self._pending_settings_writes),
            None,
        )
        legacy_ini_backend = self._ini_lookup("remux", "mux_backend")
        if (
            migrated_key is not None
            and ini_backend is _MISSING
            and (migrated_key == "matroska/mux_backend" or legacy_ini_backend in (_MISSING, ""))
            and raw_mux_backend == "auto"
        ):
            self.load_notices.append(
                "Backend de muxage : ancien défaut FFmpeg remplacé par Auto (assemblage Matroska natif "
                "pour toute sortie .mkv) ; FFmpeg reste disponible dans les Paramètres."
            )
        if raw_mux_backend in {"auto", "native", "ffmpeg"}:
            self.matroska_mux_backend = raw_mux_backend
        else:
            if raw_mux_backend:
                self.load_warnings.append(
                    f"[matroska] mux_backend invalide ({raw_mux_backend!r}) : retour au défaut 'auto'."
                )
            self.matroska_mux_backend = "auto"
        self.matroska_regenerate_statistics = self._resolve_bool(
            "matroska",
            "regenerate_statistics",
            "matroska/regenerate_statistics",
            True,
        )

        self.language = _normalize_language_code(
            self._resolve_text("ui", "language", "ui/language", _default_language_code())
        )
        self.log_max_lines = self._resolve_int("ui", "log_max_lines", "ui/log_max_lines", 2000)
        legacy_verbose_file_logging = self._resolve_bool(
            "ui", "verbose_file_logging", "ui/verbose_file_logging", False
        )
        enable_file_logging_ini = self._ini_lookup("ui", "enable_file_logging")
        if enable_file_logging_ini is _MISSING and self._ini_lookup("ui", "verbose_file_logging") is not _MISSING:
            self.enable_file_logging = legacy_verbose_file_logging
        else:
            self.enable_file_logging = self._resolve_bool(
                "ui", "enable_file_logging", "ui/enable_file_logging", legacy_verbose_file_logging
            )
        file_logging_level_ini = self._ini_lookup("ui", "file_logging_level")
        default_file_logging_level = "verbose" if legacy_verbose_file_logging else "standard"
        if file_logging_level_ini is _MISSING and self._ini_lookup("ui", "verbose_file_logging") is not _MISSING:
            self.file_logging_level = default_file_logging_level
        else:
            self.file_logging_level = _normalize_file_logging_level(
                self._resolve_text(
                    "ui",
                    "file_logging_level",
                    "ui/file_logging_level",
                    default_file_logging_level,
                )
            )
        # Compat: ancien nom conservé pour les usages résiduels internes/tests.
        self.verbose_file_logging = self.enable_file_logging
        self.verbose_log_dir = self._resolve_path(
            "ui", "verbose_log_dir", "ui/verbose_log_dir", _default_verbose_log_dir()
        )
        self.theme = self._resolve_text("ui", "theme", "ui/theme", "dark")
        self.ui_scale_percent = _normalize_ui_scale_percent(
            self._resolve_int("ui", "ui_scale_percent", "ui/ui_scale_percent", 100)
        )
        self.startup_panel = _normalize_startup_panel(
            self._resolve_text("ui", "startup_panel", "ui/startup_panel", "dashboard")
        )
        self.startup_menu_compact = self._resolve_bool(
            "ui", "startup_menu_compact", "ui/startup_menu_compact", False
        )
        self.startup_logs_expanded = self._resolve_bool(
            "ui",
            "startup_logs_expanded",
            "ui/startup_logs_expanded",
            False,
        )
        self.check_updates = self._resolve_bool("ui", "check_updates", "ui/check_updates", True)
        self.update_popup = self._resolve_bool("ui", "update_popup", "ui/update_popup", True)
        self.update_channel = normalize_update_channel(
            self._resolve_text("ui", "update_channel", "ui/update_channel", DEFAULT_UPDATE_CHANNEL)
        )
        try:
            self.last_update_check = float(str(self._settings.value("ui/last_update_check", 0) or 0))
        except (TypeError, ValueError):
            self.last_update_check = 0.0
        self.last_update_version = str(self._settings.value("ui/last_update_version", "") or "")
        self.last_update_channel = str(self._settings.value("ui/last_update_channel", "") or "")
        geometry_value = self._settings.value("ui/geometry", None)
        self.window_geometry: bytes | None = geometry_value if isinstance(geometry_value, bytes) else None

        self.tmdb_api_key = self._resolve_text("metadata", "tmdb_api_key", "metadata/tmdb_api_key", "")
        self.tmdb_bearer_token = self._resolve_text(
            "metadata",
            "tmdb_bearer_token",
            "metadata/tmdb_bearer_token",
            "",
        )
        self.generate_nfo = self._resolve_bool("metadata", "generate_nfo", "metadata/generate_nfo", True)
        # Extensions (core/plugins.py) : accélération NVIDIA TensorRT de MVO-RIFE.
        self.trt_enabled = self._resolve_bool("plugins", "tensorrt_enabled", "plugins/tensorrt_enabled", True)
        self.plugins_auto_update = self._resolve_bool("plugins", "auto_update", "plugins/auto_update", True)
        # OCR des sous-titres image (extension mvo-ocr) : appariement par le texte reconnu.
        self.ocr_enabled = self._resolve_bool("plugins", "ocr_enabled", "plugins/ocr_enabled", True)
        self.trt_hint_shown = str(self._settings.value("plugins/tensorrt_hint_shown", "false") or "").lower() == "true"

    def value_source(self, section: str, key: str) -> tuple[str, str | None, str | None]:
        """Provenance d'un réglage : ``("ini" | "settings" | "default", valeur config.ini, valeur QSettings)``.

        Une clé présente mais vide dans config.ini revient explicitement au défaut (provenance « ini »).
        """
        ini = self._ini_lookup(section, key)
        ini_value = None if ini is _MISSING else str(ini)
        settings_key = f"{section}/{key}"
        settings_value = None
        if self._settings is not None and self._settings.contains(settings_key):
            raw = self._settings.value(settings_key)
            settings_value = None if raw is None else str(raw)
        if ini_value is not None:
            return "ini", ini_value, settings_value
        return ("settings" if settings_value not in (None, "") else "default"), None, settings_value

    def forget_setting(self, section: str, key: str) -> None:
        """Retire le réglage QSettings ``section/key`` (le défaut s'applique sans surcharge config.ini)."""
        if self._settings is not None:
            self._settings.remove(f"{section}/{key}")
            self._settings.sync()

    def settings_file(self) -> Path | None:
        """Fichier QSettings (réglages de l'interface)."""
        return Path(self._settings.fileName()) if self._settings is not None else None

    def reload(self) -> None:
        self._ini = _load_ini()
        self._detected_ini_tools = {}
        self._load()
        self._persist_detected_windows_tools()

    # ------------------------------------------------------------------
    # Sauvegarde
    # ------------------------------------------------------------------

    def persist_load_migrations(self) -> list[str]:
        """Écrit une fois les migrations du chargement ; renvoie les messages à journaliser.

        Appelée au démarrage de l'interface et du CLI, qui journalisent le
        résultat. Une lecture de la configuration (aide du CLI, instantané de
        service, Paramètres) n'écrit jamais rien d'elle-même.
        """
        if not self._pending_settings_writes:
            return []
        try:
            for key, value in self._pending_settings_writes.items():
                self._settings.setValue(key, value)
        except Exception:  # persistance facultative : migration rejouée au prochain démarrage
            return []
        self._pending_settings_writes = {}
        notices, self.load_notices = self.load_notices, []
        return notices

    def save(self) -> None:
        """Persiste la configuration dans QSettings pour les fallbacks runtime."""
        s = self._settings

        for key in _REMOVED_SETTINGS_KEYS:
            s.remove(key)
        s.setValue("paths/work_dir", str(self.work_dir))
        s.setValue("paths/output_dir", str(self.output_dir))
        s.setValue("paths/release_group_tag_enabled", "true" if self.release_group_tag_enabled else "false")
        s.setValue("paths/release_group_tag", self.release_group_tag)

        s.setValue("tools/ffmpeg", self.tool_ffmpeg)
        s.setValue("tools/ffprobe", self.tool_ffprobe)
        s.setValue("tools/mediainfo", self.tool_mediainfo)
        s.setValue("tools/dovi_tool", self.tool_dovi_tool)
        s.setValue("tools/hdr10plus_tool", self.tool_hdr10plus)

        s.setValue("ffmpeg/threads", self.ffmpeg_threads)
        s.setValue("ffmpeg/x265_frame_threads", self.x265_frame_threads)

        s.setValue("hdr/display_peak_nits", self.display_peak_nits)

        s.setValue("encoding/ram_buffer_threshold_pct", self.ram_buffer_threshold_pct)
        s.setValue("encoding/max_parallel_video_encodes", self.max_parallel_video_encodes)

        s.setValue("audio_encoding/aac_bitrate_per_channel_kbps", self.aac_bitrate_per_channel_kbps)
        s.setValue("audio_encoding/eac3_bitrate_per_channel_kbps", self.eac3_bitrate_per_channel_kbps)
        s.setValue("sync/rewrite_enabled", "true" if self.sync_rewrite_enabled else "false")
        s.setValue(
            "sync/advanced_audio_rewrite_enabled",
            "true" if self.sync_advanced_audio_rewrite_enabled else "false",
        )
        s.setValue(
            "sync/cadence_auto_apply",
            "true" if self.sync_cadence_auto_apply else "false",
        )
        s.setValue("sync/cadence_audio_method", self.sync_cadence_audio_method)
        s.setValue("sync/quick_audio_check", "true" if self.sync_quick_audio_check else "false")
        s.setValue("matroska/mux_backend", self.matroska_mux_backend)
        s.setValue(_MUX_BACKEND_AUTO_MIGRATION_KEY, True)
        # Valeur effective et marqueur écrits : une migration en attente n'a plus d'objet.
        self._pending_settings_writes = {}
        s.setValue(
            "matroska/regenerate_statistics",
            "true" if self.matroska_regenerate_statistics else "false",
        )

        s.setValue("ui/language", self.language)
        s.setValue("ui/log_max_lines", self.log_max_lines)
        s.setValue(
            "ui/enable_file_logging",
            "true" if self.enable_file_logging else "false",
        )
        s.setValue("ui/file_logging_level", self.file_logging_level)
        s.setValue("ui/verbose_log_dir", str(self.verbose_log_dir))
        s.setValue("ui/theme", self.theme)
        s.setValue("ui/ui_scale_percent", self.ui_scale_percent)
        s.setValue("ui/startup_panel", self.startup_panel)
        s.setValue(
            "ui/startup_menu_compact",
            "true" if self.startup_menu_compact else "false",
        )
        s.setValue(
            "ui/startup_logs_expanded",
            "true" if self.startup_logs_expanded else "false",
        )
        s.setValue("ui/check_updates", "true" if self.check_updates else "false")
        s.setValue("ui/update_popup", "true" if self.update_popup else "false")
        s.setValue("ui/update_channel", self.update_channel)

        s.setValue("metadata/tmdb_api_key", self.tmdb_api_key)
        s.setValue("metadata/tmdb_bearer_token", self.tmdb_bearer_token)
        s.setValue("metadata/generate_nfo", "true" if self.generate_nfo else "false")
        s.setValue("plugins/tensorrt_enabled", "true" if self.trt_enabled else "false")
        s.setValue("plugins/auto_update", "true" if self.plugins_auto_update else "false")
        s.setValue("plugins/ocr_enabled", "true" if self.ocr_enabled else "false")
        s.setValue("plugins/tensorrt_hint_shown", "true" if self.trt_hint_shown else "false")
        s.sync()
        _sanitize_windows_ini_file(_INI_PATH)
        try:
            _purge_obsolete_ini_keys(_INI_PATH)
        except OSError:
            pass        # entretien : config.ini non inscriptible, réglages de l'interface déjà enregistrés

    def remember_display_peak(self, nits: int) -> None:
        """Pic de l'écran choisi dans HDR Studio : retenu aussitôt (un rechargement ne le perd pas)."""
        self.display_peak_nits = normalize_display_peak_nits(int(nits))
        self._settings.setValue("hdr/display_peak_nits", self.display_peak_nits)

    def save_to_ini(self) -> None:
        write_ini_settings(self.to_ini_sections())

    def save_update_popup(self, enabled: bool) -> None:
        """Popup de mise à jour activée ou non depuis la popup : config.ini (prioritaire) puis QSettings."""
        self.update_popup = bool(enabled)
        write_ini_settings({"ui": {"update_popup": "true" if self.update_popup else "false"}})
        self.save()

    def save_last_update_check(self, timestamp: float, latest_version: str = "", channel: str = "") -> None:
        """Mémorise l'horodatage, la version trouvée et le canal de la dernière vérification."""
        self.last_update_check = timestamp
        self.last_update_version = latest_version
        self.last_update_channel = channel
        self._settings.setValue("ui/last_update_check", timestamp)
        self._settings.setValue("ui/last_update_version", latest_version)
        self._settings.setValue("ui/last_update_channel", channel)
        self._settings.sync()
        _sanitize_windows_ini_file(_INI_PATH)

    def save_geometry(self, geometry: bytes) -> None:
        self._settings.setValue("ui/geometry", geometry)
        self._settings.sync()
        _sanitize_windows_ini_file(_INI_PATH)

    # ------------------------------------------------------------------
    # Utilitaires
    # ------------------------------------------------------------------

    def tool_commands(self) -> dict[str, str]:
        """Retourne la map normalisée {tool_name: commande configurée}."""
        return {
            "ffmpeg": self.tool_ffmpeg,
            "ffprobe": self.tool_ffprobe,
            "mediainfo": self.tool_mediainfo,
            "dovi_tool": self.tool_dovi_tool,
            "hdr10plus_tool": self.tool_hdr10plus,
            "muxiveo-rife": getattr(self, "tool_muxiveo_rife", "muxiveo-rife"),
        }

    def refresh_tool_versions(self) -> None:
        """Réinitialise le registre de versions des outils."""
        self._tool_versions = ToolVersionRegistry(self.tool_commands())

    def rerun_setup(self) -> None:
        """Relance setup.py et recharge ensuite la configuration."""
        rerun_application_setup()
        self.reload()

    def restart_application(self) -> bool:
        """Redémarre l'application courante."""
        return restart_application()

    def tool_version_info(self, name: str) -> ToolVersionInfo:
        """Retourne les infos de version d'un outil."""
        return self._tool_versions.get(name)

    def tool_version_text(self, name: str) -> str | None:
        """Retourne la première ligne de version d'un outil."""
        return self._tool_versions.text(name)

    def tool_major_version(self, name: str) -> int | None:
        """Retourne la version majeure d'un outil."""
        return self._tool_versions.major(name)

    def tool_path(self, name: str) -> Path | None:
        attr = f"tool_{name.replace('-', '_')}"
        value: str = getattr(self, attr, name)
        return _command_path(value)

    def all_tools_available(self) -> dict[str, bool]:
        return {name: _command_exists(cmd) for name, cmd in self.tool_commands().items()}

    def tool_version_report(self, name: str, *, probe: bool = True) -> ToolVersionReport:
        """Version et provenance d'un outil (manifeste des outils embarqués, sinon sonde ``--version``).

        ``probe=False`` : aucun processus (interface au démarrage) ; un outil système
        garde alors une version inconnue.
        """
        return tool_version_report(name, self.tool_commands().get(name), probe=probe)

    def tool_version_reports(self, *, probe: bool = True) -> dict[str, ToolVersionReport]:
        """:meth:`tool_version_report` de chaque outil configuré."""
        return {name: self.tool_version_report(name, probe=probe) for name in self.tool_commands()}

    def ensure_work_dir(self) -> Path:
        """Crée le work_dir ; un chemin par défaut de l'application est marqué Muxiveo."""
        return ensure_work_dir_path(self.work_dir, adopt=_is_default_work_dir(self.work_dir))

    def work_dir_entries(self) -> list[Path]:
        """Entrées que le nettoyage supprimerait (exactement celles à montrer)."""
        return cleanable_work_dir_entries(self.ensure_work_dir())

    def work_dir_has_leftovers(self) -> bool:
        """True si le work_dir contient des éléments Muxiveo non nettoyés."""
        return bool(self.work_dir_entries())

    def work_dir_active_jobs(self) -> list[Path]:
        """Dossiers de jobs en cours (autre instance, CLI) : jamais nettoyés."""
        return active_process_dirs(self.ensure_work_dir())

    def clear_work_dir(self) -> Path:
        """Supprime les entrées nettoyables du work_dir (jamais la racine)."""
        root = self.ensure_work_dir()
        clear_work_dir_contents(root)
        return root

    def prepare_process_work_dir(
        self,
        output_path: Path,
        *,
        process_name: str | None = None,
    ) -> Path:
        """
        Crée un dossier process neuf sous work_dir.

        Le nom est dérivé du fichier de sortie, suffixé d'un identifiant
        aléatoire ; aucun dossier existant n'est réutilisé ni vidé.
        """
        return prepare_process_work_dir(
            self.ensure_work_dir(),
            output_path=output_path,
            process_name=process_name,
            fallback_name="job",
        )

    def ensure_output_dir(self) -> Path:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        return self.output_dir

    def release_group_suffix(self) -> str:
        """Suffixe « -<tag> » à ajouter aux noms de fichier proposés, vide si désactivé (tag vide → NoGroup)."""
        if not self.release_group_tag_enabled:
            return ""
        return f"-{_normalize_release_group_tag(self.release_group_tag) or DEFAULT_RELEASE_GROUP_TAG}"

    def default_output_path(self, source: Path) -> Path:
        """Chemin de sortie proposé pour ``source`` : dossier de sortie + stem + tag de Release Group."""
        stem = Path(source).stem
        suffix = self.release_group_suffix()
        if suffix and stem.lower().endswith(suffix.lower()):
            suffix = ""
        return self.output_dir / f"{stem}{suffix}.mkv"

    def to_ini_sections(self) -> dict[str, dict[str, str]]:
        section_values: dict[str, dict[str, str]] = {}
        for group in INI_FIELD_GROUPS:
            section = group["section"]
            section_values[section] = {}
            for field in group["fields"]:
                value = getattr(self, field["attr"])
                if isinstance(value, Path):
                    rendered = str(value)
                elif isinstance(value, bool):
                    rendered = "true" if value else "false"
                else:
                    rendered = str(value)
                section_values[section][field["key"]] = rendered
        return section_values

    def to_dict(self) -> dict[str, Any]:
        return {
            "paths": {
                "work_dir": str(self.work_dir),
                "output_dir": str(self.output_dir),
                "release_group_tag_enabled": self.release_group_tag_enabled,
                "release_group_tag": self.release_group_tag,
                "config_dir": str(self.config_dir),
                "profiles_dir": str(self.profiles_dir),
                "app_data": str(self.app_data_dir),
            },
            "tools": {
                "ffmpeg": self.tool_ffmpeg,
                "ffprobe": self.tool_ffprobe,
                "mediainfo": self.tool_mediainfo,
                "dovi_tool": self.tool_dovi_tool,
                "hdr10plus_tool": self.tool_hdr10plus,
                "muxiveo_rife": getattr(self, "tool_muxiveo_rife", ""),
            },
            "tool_versions": {
                name: {
                    "text": info.text,
                    "major": info.major,
                }
                for name, info in self._tool_versions.snapshot().items()
            },
            "ffmpeg": {
                "threads": self.ffmpeg_threads,
                "x265_frame_threads": self.x265_frame_threads,
            },
            "hdr": {
                "display_peak_nits": self.display_peak_nits,
            },
            "encoding": {
                "ram_buffer_threshold_pct": self.ram_buffer_threshold_pct,
                "max_parallel_video_encodes": self.max_parallel_video_encodes,
            },
            "sync": {
                "rewrite_enabled": self.sync_rewrite_enabled,
                "advanced_audio_rewrite_enabled": self.sync_advanced_audio_rewrite_enabled,
                "cadence_auto_apply": self.sync_cadence_auto_apply,
                "cadence_audio_method": self.sync_cadence_audio_method,
                "quick_audio_check": self.sync_quick_audio_check,
            },
            "matroska": {
                "mux_backend": self.matroska_mux_backend,
                "regenerate_statistics": self.matroska_regenerate_statistics,
            },
            "ui": {
                "language": self.language,
                "log_max_lines": self.log_max_lines,
                "enable_file_logging": self.enable_file_logging,
                "file_logging_level": self.file_logging_level,
                "verbose_log_dir": str(self.verbose_log_dir),
                "theme": self.theme,
                "ui_scale_percent": self.ui_scale_percent,
                "startup_panel": self.startup_panel,
                "startup_menu_compact": self.startup_menu_compact,
                "startup_logs_expanded": self.startup_logs_expanded,
                "check_updates": self.check_updates,
                "update_popup": self.update_popup,
                "update_channel": self.update_channel,
            },
            "metadata": {
                "tmdb_api_key": self.tmdb_api_key,
                "tmdb_bearer_token": self.tmdb_bearer_token,
                "generate_nfo": self.generate_nfo,
            },
            "plugins": {
                "tensorrt_enabled": self.trt_enabled,
                "auto_update": self.plugins_auto_update,
                "ocr_enabled": self.ocr_enabled,
            },
        }

    def __repr__(self) -> str:
        return f"AppConfig({json.dumps(self.to_dict(), indent=2)})"
