"""
core/plugins.py — Extensions facultatives téléchargées à la demande (dépôt muxiveo-plugins).

Registre (``EXTENSIONS``) :

- ``mvo-rife`` : interpolation d'images (moteur muxiveo-rife, modèles, poids du sélecteur, préréglages) ;
  Linux et Windows x86-64, macOS arm64 ;
- ``mvo-rife-trt`` : accélération NVIDIA (TensorRT for RTX) de l'inférence RIFE de muxiveo-rife, proposée
  uniquement sur les GPU NVIDIA compatibles (Linux et Windows x86-64).

Version installée : la plus récente compatible annoncée par le flux de l'extension (release
``extensions-feed``, ``<extension>.json`` : contrat de mvo-rife, interface de mvo-rife-trt), jamais en dessous
de la version épinglée par Muxiveo (``MVO_*_VERSION``), qui sert aussi de repli quand le flux est injoignable.

Emplacements, jamais dans le paquet de l'application (AppImage en lecture seule, MSIX, Program Files) :

- Linux : ``$XDG_DATA_HOME/muxiveo/plugins/<extension>/<version>/`` ;
  moteurs TensorRT : ``$XDG_CACHE_HOME/muxiveo/trt-engines/`` ;
- Windows : ``%LOCALAPPDATA%\\Muxiveo\\plugins\\…`` et ``%LOCALAPPDATA%\\Muxiveo\\cache\\trt-engines\\`` ;
- macOS : ``~/Library/Application Support/Muxiveo/plugins/…``.

Installation : archive vérifiée (SHA-256 publié par GitHub), extraction dans un dossier temporaire, contrôle du
manifeste (extension, contrat ou interface, plate-forme, SHA-256 de chaque fichier), déplacement, puis bascule
atomique du pointeur ``current.json`` ; l'ancienne version est supprimée ensuite (ou au prochain nettoyage si
elle est encore utilisée).
"""

from __future__ import annotations

import json
import math
from contextlib import contextmanager
import os
import platform as _platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from core.atomic_io import atomic_write_text
from core.file_lock import FileLock, lock_is_free
from core.github_release import ReleaseAsset, fetch_release_by_repo, file_sha256, select_asset, verify_download
from core.subprocess_utils import ProbeCancelledError, run_probe
from core.version import (
    APP_USER_AGENT,
    MUXIVEO_PLUGINS_REPOSITORY,
    MVO_RIFE_CONTRACT,
    MVO_RIFE_TRT_VERSION,
    MVO_RIFE_VERSION,
    MVO_FEL_VERSION,
    MVO_OCR_VERSION,
)

TRT_PLUGIN_ID = "mvo-rife-trt"
# Interface C attendue par muxiveo-rife (mvo-rife/src/trt_plugin_abi.h du dépôt muxiveo-plugins).
TRT_PLUGIN_ABI = 1
TRT_LIBRARIES = {"linux-x86_64": "libmvo_rife_trt.so", "windows-x86_64": "mvo_rife_trt.dll"}
TRT_LICENSE_URL = "https://docs.nvidia.com/deeplearning/tensorrt-rtx/latest/reference/sla.html"
RIFE_PLUGIN_ID = "mvo-rife"
FEL_PLUGIN_ID = "mvo-fel"
FEL_PLUGIN_ABI = 1
FEL_LIBRARIES = {
    "linux-x86_64": "libmvo_fel.so",
    "windows-x86_64": "mvo_fel.dll",
    "macos-arm64": "libmvo_fel.dylib",
}
OCR_PLUGIN_ID = "mvo-ocr"
OCR_PLUGIN_ABI = 1
OCR_LIBRARIES = {
    "linux-x86_64": "libmvo_ocr.so",
    "windows-x86_64": "mvo_ocr.dll",
    "macos-arm64": "libmvo_ocr.dylib",
}
# Licences de mvo-ocr (aucune à accepter) : résumé affiché avant l'installation, détail dans ses notices.
OCR_LICENSES = "MIT (extension), Apache-2.0 (modèles PP-OCR, Tesseract), BSD (ncnn, Leptonica)"
OCR_NOTICES = "NOTICES.md"
OCR_NOTICES_URL = f"https://github.com/{MUXIVEO_PLUGINS_REPOSITORY}/blob/main/mvo-ocr/{OCR_NOTICES}"
RIFE_EXECUTABLES = {
    "linux-x86_64": "muxiveo-rife",
    "windows-x86_64": "muxiveo-rife.exe",
    "macos-arm64": "muxiveo-rife",
}
# Release fixe du flux des extensions (un ``<extension>.json`` par extension, écrit par sa CI).
FEED_TAG = "extensions-feed"
FEED_SCHEMA = 1
_FEED_MAX_BYTES = 1 << 20
_VERSION_RE = re.compile(r"^\d+(\.\d+){1,3}$")

_POINTER = "current.json"
_DOWNLOAD_CHUNK = 1 << 20

ProgressFn = Callable[[int, int], None]


class PluginError(RuntimeError):
    """Installation, mise à jour ou suppression impossible (message destiné à l'utilisateur)."""


class PluginCancelled(PluginError):
    """Opération annulée par l'utilisateur."""


@dataclass(frozen=True)
class InstalledPlugin:
    """Extension installée et vérifiée (structure, interface, plate-forme)."""

    version: str
    path: Path
    manifest: dict

    @property
    def size_bytes(self) -> int:
        return sum(p.stat().st_size for p in self.path.rglob("*") if p.is_file())


def platform_tag(sys_platform: str | None = None, machine: str | None = None) -> str | None:
    """Plate-forme des extensions (``linux-x86_64``, ``windows-x86_64``, ``macos-arm64``), ``None`` sinon."""
    sys_platform = sys.platform if sys_platform is None else sys_platform
    machine = (_platform.machine() if machine is None else machine).lower()
    if sys_platform == "darwin":
        return "macos-arm64" if machine in {"arm64", "aarch64"} else None
    if machine not in {"x86_64", "amd64"}:
        return None
    if sys_platform.startswith("linux"):
        return "linux-x86_64"
    if sys_platform == "win32":
        return "windows-x86_64"
    return None


def _local_base(env: Mapping[str, str], sys_platform: str, cache: bool) -> Path:
    if sys_platform == "win32":
        local = env.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        base = Path(local) / "Muxiveo"
        return base / "cache" if cache else base
    if sys_platform == "darwin":
        return Path.home() / "Library" / ("Caches" if cache else "Application Support") / "Muxiveo"
    xdg = env.get("XDG_CACHE_HOME" if cache else "XDG_DATA_HOME")
    default = Path.home() / (".cache" if cache else ".local/share")
    return (Path(xdg) if xdg else default) / "muxiveo"


def plugins_root(env: Mapping[str, str] | None = None, sys_platform: str | None = None) -> Path:
    """Dossier des extensions (dossier utilisateur, hors du paquet de l'application)."""
    return _local_base(os.environ if env is None else env, sys.platform if sys_platform is None else sys_platform, False) / "plugins"


def trt_engine_cache_dir(env: Mapping[str, str] | None = None, sys_platform: str | None = None) -> Path:
    """Cache des moteurs TensorRT (reconstructibles), passé à muxiveo-rife par ``--trt-cache``."""
    return _local_base(os.environ if env is None else env, sys.platform if sys_platform is None else sys_platform, True) / "trt-engines"


def version_key(version: str) -> tuple[int, ...]:
    """Clé de comparaison d'une version ``X.Y.Z`` (composantes manquantes à zéro)."""
    parts = tuple(int(p) for p in str(version).split(".") if p.isdigit())
    return parts + (0,) * (4 - len(parts))


def _check_rife(manifest: Mapping) -> str | None:
    contract = manifest.get("contract")
    if contract != MVO_RIFE_CONTRACT:
        return f"contrat {contract} non pris en charge (version {MVO_RIFE_CONTRACT} attendue)"
    return None


def _check_trt(manifest: Mapping) -> str | None:
    abi = manifest.get("abi")
    if abi != TRT_PLUGIN_ABI:
        return f"interface {abi} incompatible (version {TRT_PLUGIN_ABI} attendue)"
    return None


@dataclass(frozen=True)
class PluginSpec:
    """Extension connue de Muxiveo : version épinglée, fichier principal par plate-forme, compatibilité."""

    id: str
    min_version: str                                # plancher et repli (flux injoignable)
    files: Mapping[str, str]                        # plate-forme → exécutable ou bibliothèque principale
    check: Callable[[Mapping], str | None]          # raison d'incompatibilité d'un manifeste (ou d'une entrée du flux)
    cache_dir: Callable[[], Path] | None = None     # cache reconstructible vidé au changement de version
    pinned_release: bool = True                    # repli vers une version déjà publiée

    def tag(self, version: str) -> str:
        return f"{self.id}-v{version}"

    def supports(self, platform: str | None) -> bool:
        return platform is not None and platform in self.files


RIFE = PluginSpec(RIFE_PLUGIN_ID, MVO_RIFE_VERSION, RIFE_EXECUTABLES, _check_rife)
# Cache lu au moment de l'appel (tests : emplacement isolé par tests/conftest.py).
TRT = PluginSpec(TRT_PLUGIN_ID, MVO_RIFE_TRT_VERSION, TRT_LIBRARIES, _check_trt, lambda: trt_engine_cache_dir())
FEL = PluginSpec(FEL_PLUGIN_ID, MVO_FEL_VERSION, FEL_LIBRARIES,
                 lambda manifest: None if manifest.get("abi") == FEL_PLUGIN_ABI else "Interface FEL incompatible",
                 pinned_release=False)
OCR = PluginSpec(OCR_PLUGIN_ID, MVO_OCR_VERSION, OCR_LIBRARIES,
                 lambda manifest: None if manifest.get("abi") == OCR_PLUGIN_ABI else "Interface OCR incompatible",
                 pinned_release=False)
EXTENSIONS: dict[str, PluginSpec] = {spec.id: spec for spec in (RIFE, TRT, FEL, OCR)}


def _plugin_dir(spec: PluginSpec, root: Path | None) -> Path:
    return (root or plugins_root()) / spec.id


def _validate(spec: PluginSpec, path: Path, platform: str) -> dict:
    """Manifeste d'une extension extraite ; lève PluginError si elle est incomplète ou incompatible."""
    try:
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PluginError(f"manifeste illisible ({exc})") from exc
    if not isinstance(manifest, dict) or manifest.get("name") != spec.id:
        raise PluginError("archive d'une autre extension")
    reason = spec.check(manifest)
    if reason:
        raise PluginError(reason)
    if manifest.get("platform") != platform:
        raise PluginError(f"plate-forme {manifest.get('platform')} au lieu de {platform}")
    if not spec.supports(platform) or not (path / spec.files[platform]).is_file():
        raise PluginError("fichier principal de l'extension absent")
    return manifest


def installed_plugin(spec: PluginSpec, root: Path | None = None, platform: str | None = None) -> InstalledPlugin | None:
    """Extension active (pointeur ``current.json``), ``None`` si absente ou inutilisable."""
    platform = platform or platform_tag()
    if platform is None:
        return None
    base = _plugin_dir(spec, root)
    try:
        pointer = json.loads((base / _POINTER).read_text(encoding="utf-8"))
        version = str(pointer["version"])
        path = base / str(pointer["dir"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if path.parent != base or not path.is_dir():
        return None
    try:
        manifest = _validate(spec, path, platform)
    except PluginError:
        return None
    return InstalledPlugin(version, path, manifest)


def installed_problem(spec: PluginSpec, root: Path | None = None, platform: str | None = None) -> str:
    """Motif du refus d'une version installée inutilisable (interface incompatible, fichiers manquants…), « » si
    aucune version n'est installée ou si elle est utilisable : :func:`installed_plugin` la refuse sans le dire."""
    platform = platform or platform_tag()
    base = _plugin_dir(spec, root)
    try:
        pointer = json.loads((base / _POINTER).read_text(encoding="utf-8"))
        str(pointer["version"])  # mêmes clés exigées que :func:`installed_plugin`
        path = base / str(pointer["dir"])
    except FileNotFoundError:
        return ""
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"pointeur de version illisible ({exc})"
    if platform is None:
        return "plate-forme non prise en charge"
    if path.parent != base or not path.is_dir():
        return "version installée introuvable"
    try:
        _validate(spec, path, platform)
    except PluginError as exc:
        return str(exc)
    return ""


def main_file(spec: PluginSpec, plugin: InstalledPlugin, platform: str | None = None) -> Path:
    """Exécutable ou bibliothèque principale d'une extension installée."""
    platform = platform or platform_tag() or ""
    return plugin.path / spec.files[platform]


def rife_executable(root: Path | None = None) -> Path | None:
    """muxiveo-rife de l'extension mvo-rife installée, ``None`` sans extension."""
    plugin = installed_plugin(RIFE, root)
    return main_file(RIFE, plugin) if plugin is not None else None


# ---------------------------------------------------------------------------
# Flux des versions publiées
# ---------------------------------------------------------------------------


def feed_url(spec: PluginSpec) -> str:
    return f"https://github.com/{MUXIVEO_PLUGINS_REPOSITORY}/releases/download/{FEED_TAG}/{spec.id}.json"


def parse_feed(spec: PluginSpec, data: object) -> list[dict] | None:
    """Entrées valides du flux d'une extension (version, tag, plates-formes), ``None`` si le flux est invalide."""
    if not isinstance(data, dict) or data.get("schema") != FEED_SCHEMA or data.get("name") != spec.id:
        return None
    releases = data.get("releases")
    if not isinstance(releases, list):
        return None
    entries: list[dict] = []
    for entry in releases:
        if not isinstance(entry, dict):
            continue
        version = str(entry.get("version") or "")
        platforms = entry.get("platforms")
        if (not _VERSION_RE.match(version) or entry.get("tag") != spec.tag(version)
                or not isinstance(platforms, list)):
            continue
        entries.append(entry)
    return entries


def fetch_feed(spec: PluginSpec, timeout: float = 10.0) -> list[dict] | None:
    """Versions publiées de l'extension (flux ``<extension>.json``) ; ``None`` si injoignable ou invalide."""
    req = urllib.request.Request(feed_url(spec), headers={"User-Agent": APP_USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 — URL github.com constante
            raw = resp.read(_FEED_MAX_BYTES + 1)
    except (OSError, ValueError):
        return None
    if len(raw) > _FEED_MAX_BYTES:
        return None
    try:
        return parse_feed(spec, json.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, ValueError):
        return None


def target_version(spec: PluginSpec, feed: list[dict] | None, platform: str | None = None) -> str:
    """Version à installer : la plus récente compatible du flux pour cette plate-forme, sinon la version épinglée."""
    platform = platform or platform_tag()
    best = spec.min_version if spec.pinned_release else ""
    for entry in feed or []:
        version = str(entry["version"])
        if (version_key(version) < version_key(spec.min_version)
                or (best and version_key(version) <= version_key(best)) or spec.check(entry)):
            continue
        if any(isinstance(p, dict) and p.get("platform") == platform for p in entry["platforms"]):
            best = version
    return best


def update_available(spec: PluginSpec, target: str | None = None, root: Path | None = None) -> bool:
    """Vrai si l'extension installée est antérieure à la version cible (épinglée par défaut)."""
    plugin = installed_plugin(spec, root)
    if not target and not spec.pinned_release:
        return False
    return plugin is not None and version_key(plugin.version) < version_key(target or spec.min_version)


def release_asset(spec: PluginSpec, version: str | None = None, platform: str | None = None,
                  timeout: float = 30.0) -> ReleaseAsset:
    """Archive d'une version pour cette plate-forme (SHA-256 publié par GitHub obligatoire)."""
    platform = platform or platform_tag()
    version = version or spec.min_version
    if not spec.supports(platform):
        raise PluginError("plate-forme non prise en charge")
    tag = spec.tag(version)
    try:
        release = fetch_release_by_repo(MUXIVEO_PLUGINS_REPOSITORY, tag, user_agent=APP_USER_AGENT, timeout=timeout)
        return select_asset(release, MUXIVEO_PLUGINS_REPOSITORY, f"{spec.id}-{version}-{platform}.")
    except (OSError, ValueError, RuntimeError) as exc:
        raise PluginError(f"release {tag} introuvable ({exc})") from exc


def asset_size(asset: ReleaseAsset, timeout: float = 15.0) -> int:
    """Taille de l'archive en octets (0 si inconnue)."""
    req = urllib.request.Request(asset.url, method="HEAD", headers={"User-Agent": APP_USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 — URL github.com vérifiée
            return int(resp.headers.get("Content-Length") or 0)
    except (OSError, ValueError):
        return 0


def _download(asset: ReleaseAsset, dest: Path, progress: ProgressFn | None, cancel: threading.Event | None) -> None:
    req = urllib.request.Request(asset.url, headers={"User-Agent": APP_USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, dest.open("wb") as out:  # nosec B310 — URL vérifiée
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while True:
                if cancel is not None and cancel.is_set():
                    raise PluginCancelled("installation annulée")
                chunk = resp.read(_DOWNLOAD_CHUNK)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    except PluginError:
        raise
    except OSError as exc:
        raise PluginError(f"téléchargement interrompu ({exc})") from exc
    try:
        verify_download(asset, dest)
    except RuntimeError as exc:
        raise PluginError(str(exc)) from exc


def _safe_member(staging: Path, name: str) -> Path:
    target = (staging / name).resolve()
    if staging.resolve() not in target.parents and target != staging.resolve():
        raise PluginError(f"chemin d'archive refusé : {name}")
    return target


def _extract(archive: Path, staging: Path, is_zip: bool) -> None:
    """Extraction contrôlée : chemins confinés au dossier, fichiers et dossiers seulement."""
    try:
        _extract_members(archive, staging, is_zip)
    except (tarfile.TarError, zipfile.BadZipFile, OSError, EOFError) as exc:
        raise PluginError(f"archive illisible ({exc})") from exc


def _extract_members(archive: Path, staging: Path, is_zip: bool) -> None:
    if is_zip:
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                _safe_member(staging, info.filename)
            z.extractall(staging)
        return
    with tarfile.open(archive, "r:gz") as t:
        members = t.getmembers()
        for m in members:
            _safe_member(staging, m.name)
            if not (m.isfile() or m.isdir()):
                raise PluginError(f"élément d'archive refusé : {m.name}")
        # Membres déjà contrôlés ci-dessus ; filtre « data » en plus quand Python le fournit (3.11.4+).
        if hasattr(tarfile, "data_filter"):
            t.extractall(staging, members=members, filter="data")
        else:
            t.extractall(staging, members=members)  # nosec B202 — membres validés (chemins, types)


def _verify_files(path: Path, manifest: dict) -> None:
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise PluginError("manifeste sans liste de fichiers")
    for rel, digest in files.items():
        target = path / rel
        if not target.is_file() or file_sha256(target) != str(digest).lower():
            raise PluginError(f"fichier altéré ou absent : {rel}")


def _remove_tree(path: Path) -> bool:
    try:
        shutil.rmtree(path)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False  # bibliothèque encore chargée (Windows) : retirée au prochain nettoyage


#: Verrous d'installation, hors des dossiers supprimables : ``<racine des extensions>/.locks/<id>.lock``.
_LOCKS_DIR = ".locks"
#: Attente maximale du verrou d'une installation ou d'un retrait (un autre processus modifie l'extension).
_LOCK_WAIT_S = 30.0


@contextmanager
def _modifying(spec: PluginSpec, root: Path | None, *, wait: float | None):
    """Verrou d'installation de l'extension (racine jamais supprimée), détenu pendant toute la modification.

    ``wait`` : attente bornée (installation, retrait ; dépassement → :class:`PluginError`) ; ``None`` : essai non
    bloquant (nettoyage : verrou pris ailleurs → ``False``, rien n'est touché)."""
    folder = (root or plugins_root()) / _LOCKS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    lock = FileLock(folder / f"{spec.id}.lock")
    acquired = lock.try_acquire()
    if not acquired and wait is not None:
        deadline = time.monotonic() + wait
        while not acquired and time.monotonic() < deadline:
            time.sleep(0.1)
            acquired = lock.try_acquire()
        if not acquired:
            raise PluginError("Extension en cours de modification par un autre processus ; réessayez ensuite")
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


class PluginLease:
    """Maintient les fichiers d'une version d'extension tant qu'elle sert (bibliothèque FEL chargée, moteur
    muxiveo-rife ou accélération TensorRT d'un encodage, sonde) : jamais retirée par le nettoyage ni par
    ``remove`` pendant ce temps."""

    def __init__(self, version_dir: Path) -> None:
        self.lock = FileLock(version_dir / f".lease-{uuid.uuid4().hex}")
        gate = FileLock(version_dir.parent / ".usage.lock")
        if not gate.try_acquire():
            raise PluginError("Extension en cours de modification ; réessayez au prochain lancement")
        try:
            if not version_dir.is_dir() or not self.lock.try_acquire():
                raise PluginError("Version de l'extension indisponible")
        finally:
            gate.release()

    def release(self) -> None:
        self.lock.release(unlink=True)


def lease_for(path: Path | str | None, root: Path | None = None) -> PluginLease | None:
    """Bail de la version d'extension qui contient ``path`` (exécutable, dossier), ``None`` hors des extensions
    installées dans le dossier utilisateur (binaire du système, paquet tout compris). Version en cours de
    modification ou retirée : :class:`PluginError`."""
    if not path:
        return None
    try:
        base = (root or plugins_root()).resolve()
        resolved = Path(path).expanduser().resolve()
        relative = resolved.relative_to(base)
    except (OSError, ValueError):
        return None
    parts = relative.parts
    if len(parts) < 2 or parts[0] == _LOCKS_DIR:
        return None
    version_dir = base / parts[0] / parts[1]
    if not (version_dir / "manifest.json").is_file():
        return None
    return PluginLease(version_dir)


def leases_for(*paths: Path | str | None, root: Path | None = None) -> list[PluginLease]:
    """Baux de toutes les versions utilisées par un traitement (moteur, accélération) ; échec : aucun gardé."""
    leases: list[PluginLease] = []
    try:
        for path in paths:
            lease = lease_for(path, root)
            if lease is not None:
                leases.append(lease)
    except BaseException:
        for lease in leases:
            lease.release()
        raise
    return leases


def _remove_version(path: Path) -> bool:
    """Retire une version d'extension, sauf si un bail la maintient (retrait reporté au nettoyage suivant)."""
    gate = FileLock(path.parent / ".usage.lock")
    if not gate.try_acquire():
        return False
    try:
        if any(not lock_is_free(lease) for lease in path.glob(".lease-*")):
            return False
        return _remove_tree(path)
    finally:
        gate.release()


def _cache_of(spec: PluginSpec, cache_dir: Path | None) -> Path | None:
    if cache_dir is not None:
        return cache_dir
    return spec.cache_dir() if spec.cache_dir is not None else None


def _check_cancelled(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise PluginCancelled("installation annulée")


def install(
    spec: PluginSpec,
    root: Path | None = None,
    *,
    version: str | None = None,
    progress: ProgressFn | None = None,
    cancel: threading.Event | None = None,
    asset: ReleaseAsset | None = None,
    cache_dir: Path | None = None,
) -> InstalledPlugin:
    """Télécharge, vérifie et active une version (épinglée par défaut) ; l'ancienne reste active en cas d'échec.

    Changement de version : le cache reconstructible de l'extension est vidé (TensorRT : modèles ONNX
    éventuellement différents sous le même nom ; le préchauffage le reconstruit).
    """
    platform = platform_tag()
    if not spec.supports(platform):
        raise PluginError("plate-forme non prise en charge")
    assert platform is not None
    with _modifying(spec, root, wait=_LOCK_WAIT_S):  # téléchargement, activation et nettoyage sous le verrou
        return _install_locked(spec, root, platform, version=version, progress=progress, cancel=cancel,
                               asset=asset, cache_dir=cache_dir)


def _install_locked(spec: PluginSpec, root: Path | None, platform: str, *, version: str | None,
                    progress: ProgressFn | None, cancel: threading.Event | None, asset: ReleaseAsset | None,
                    cache_dir: Path | None) -> InstalledPlugin:
    version = version or spec.min_version
    previous = installed_plugin(spec, root, platform)
    base = _plugin_dir(spec, root)
    base.mkdir(parents=True, exist_ok=True)
    asset = asset or release_asset(spec, version, platform)
    token = uuid.uuid4().hex[:12]
    archive = base / f".download-{token}.part"
    staging = base / f".staging-{token}"
    try:
        _download(asset, archive, progress, cancel)
        staging.mkdir()
        _extract(archive, staging, asset.name.endswith(".zip"))
        _check_cancelled(cancel)
        entries = [p for p in staging.iterdir()]
        if len(entries) != 1 or not entries[0].is_dir():
            raise PluginError("structure d'archive inattendue")
        manifest = _validate(spec, entries[0], platform)
        if str(manifest.get("version")) != version:
            raise PluginError(f"version {manifest.get('version')} au lieu de {version}")
        _verify_files(entries[0], manifest)
        _check_cancelled(cancel)  # dernière occasion : ensuite la version est activée
        target = base / f"{version}-{token}"
        entries[0].rename(target)
        atomic_write_text(base / _POINTER, json.dumps(
            {"version": version, "dir": target.name, "installed_at": int(time.time())}, indent=2,
        ) + "\n")
    finally:
        archive.unlink(missing_ok=True)
        _remove_tree(staging)
    cache = _cache_of(spec, cache_dir)
    if (previous is None or previous.version != version) and cache is not None:
        _remove_tree(cache)
    _cleanup_locked(spec, root)
    plugin = installed_plugin(spec, root, platform)
    if plugin is None:
        raise PluginError("extension installée mais illisible")
    return plugin


def remove(spec: PluginSpec, root: Path | None = None, cache_dir: Path | None = None) -> bool:
    """Supprime l'extension (et son cache) sous le verrou d'installation ; faux si une version encore utilisée
    (bail) ou des fichiers verrouillés restent : retrait reporté au nettoyage suivant."""
    with _modifying(spec, root, wait=_LOCK_WAIT_S):
        base = _plugin_dir(spec, root)
        (base / _POINTER).unlink(missing_ok=True)
        complete = True
        if base.is_dir():
            for entry in base.iterdir():
                if entry.is_dir():
                    complete = _remove_version(entry) and complete
                elif entry.name.startswith(".download-"):
                    entry.unlink(missing_ok=True)
            if complete:
                complete = _remove_tree(base)
        cache = _cache_of(spec, cache_dir)
        if cache is not None:
            _remove_tree(cache)
        return complete


def _probe_y4m(shift: int = 0) -> bytes:
    """Deux images 64x64 différentes (y4m 4:2:0 8 bits) : une inférence RIFE, sans coupe ni image figée. ``shift`` :
    même motif lisse déplacé d'autant de pixels, soit un mouvement extrême à cette largeur."""
    w = h = 64
    size = w * h * 3 // 2
    chroma = bytes([128]) * (size - w * h)
    if shift:
        first, second = (bytes(int(128 + 55 * math.sin((x + dx) / 5.3) + 55 * math.sin((x + dx) / 11 + y / 4.1))
                               for y in range(h) for x in range(w)) + chroma for dx in (0, shift))
    else:
        first = bytes(size)
        second = bytes((i * 37) % 256 for i in range(w * h)) + chroma
    return f"YUV4MPEG2 W{w} H{h} F25:1 Ip A1:1 C420jpeg\n".encode() + b"FRAME\n" + first + b"FRAME\n" + second


def warm_up(rife_bin: str, plugin: InstalledPlugin, cache_dir: Path | None = None,
            log: Callable[[str], None] | None = None, timeout: float = 300.0,
            cancel: threading.Event | None = None, warn: Callable[[str], None] | None = None) -> list[str]:
    """Prépare (et met en cache) le moteur TensorRT de chaque modèle fourni ; retourne les échecs.

    Sert aussi de test de bon fonctionnement juste après l'installation. Les modèles dont muxiveo-rife n'a
    pas la version ncnn (repli Vulkan) sont ignorés. ``cancel`` : préparation en cours tuée, puis
    :class:`PluginCancelled`. ``warn`` : raison pour laquelle les seuls mouvements extrêmes ne sont pas accélérés.
    """
    cache_dir = cache_dir or trt_engine_cache_dir()
    models_dir = Path(shutil.which(rife_bin) or rife_bin).resolve().parent / "rife-models"
    failures: list[str] = []
    # Moteur et accélération loués pendant tout le préchauffage : jamais retirés par un nettoyage concurrent.
    leases = leases_for(shutil.which(rife_bin) or rife_bin, plugin.path)
    try:
        return _warm_up_leased(rife_bin, plugin, cache_dir, models_dir, failures, log, timeout, cancel, warn)
    finally:
        for lease in leases:
            lease.release()


def _warm_up_leased(rife_bin: str, plugin: InstalledPlugin, cache_dir: Path, models_dir: Path, failures: list[str],
                    log: Callable[[str], None] | None, timeout: float,
                    cancel: threading.Event | None, warn: Callable[[str], None] | None) -> list[str]:
    with tempfile.TemporaryDirectory(prefix="muxiveo-trt-") as tmp:
        source = Path(tmp) / "probe.y4m"
        source.write_bytes(_probe_y4m())
        moving = Path(tmp) / "moving.y4m"
        moving.write_bytes(_probe_y4m(shift=8))
        for name in _warm_up_models(rife_bin, plugin, models_dir, cancel):
            uhd = name.endswith("-uhd")
            base = name[: -len("-uhd")] if uhd else name
            # Chemin absolu : un nom seul désignerait d'abord un dossier du répertoire courant.
            cmd = [str(rife_bin), "-i", str(source), "-o", os.devnull, "-m", str(models_dir / base), "--factor", "2",
                   "--matrix", "bt709", "--scene-threshold", "0", "--backend", "tensorrt",
                   "--trt-plugin", str(plugin.path), "--trt-cache", str(cache_dir)]
            # Modèle à fin séparée : sa variante « -uhd » sert les images entières des grands mouvements, moteur hybride.
            large = uhd and name in (plugin.manifest.get("flow_models") or [])
            if uhd:
                cmd += ["--uhd", "--engine", "hybrid", "--nvof", "off"] if large else ["--uhd"]
            if large:
                cmd[2] = str(moving)
            if log:
                log(name)
            try:
                # Binaire muxiveo-rife configuré, arguments construits ici, sans shell ; tué à l'annulation.
                result = run_probe(cmd, timeout=timeout, cancel_event=cancel)
            except ProbeCancelledError as exc:
                raise PluginCancelled("préparation du moteur annulée") from exc
            except (OSError, subprocess.SubprocessError) as exc:
                failures.append(f"{name} : {exc}")
                continue
            if result.returncode != 0:
                detail = next((line for line in (result.stderr or "").splitlines() if line.startswith("error:")), "")
                failures.append(f"{name} : {detail or f'code {result.returncode}'}")
            elif large and _MAIN_ON_TRT_RE.search(result.stderr or ""):
                # Seule la passe des mouvements extrêmes peut rester sur Vulkan : l'accélération est utilisable.
                if warn and (reason := _large_motion_problem(result.stderr or "")):
                    warn(reason)
            elif switched := _VULKAN_INFERENCES_RE.search(result.stderr or ""):
                # Bascule en cours de route : le moteur termine en Vulkan avec un code de sortie nul.
                failures.append(f"{name} : bascule sur Vulkan ({switched[0]})")
    return failures


# Bilan par réseau de muxiveo-rife ≥ 1.16.0 : au moins une inférence faite par Vulkan malgré ``--backend tensorrt``.
_VULKAN_INFERENCES_RE = re.compile(r"\d+ inférence\(s\) TensorRT, [1-9]\d* Vulkan")
_MAIN_ON_TRT_RE = re.compile(r"réseau principal : [1-9]\d* inférence\(s\) TensorRT, 0 Vulkan")

# Passe des images entières ou réseau dédié aux mouvements extrêmes : graphe refusé par l'extension ou réseau non
# chargé (démarrage), bascule (bilan).
_LARGE_MOTION_PROBLEM_RES = (
    re.compile(r"(?:grands mouvements|mouvements extrêmes) : [^|\n]*(?:\(Vulkan : |indisponible \()([^|\n]*)\)"),
    re.compile(r"réseau des (?:grands mouvements|mouvements extrêmes) : (\d+ inférence\(s\) TensorRT, [1-9]\d* Vulkan)"),
)


def _large_motion_problem(stderr: str) -> str:
    """Raison pour laquelle la passe des mouvements extrêmes n'est pas faite par TensorRT ("" sinon)."""
    return next((found[1] for pattern in _LARGE_MOTION_PROBLEM_RES if (found := pattern.search(stderr))), "")


def _warm_up_models(rife_bin: str, plugin: InstalledPlugin, models_dir: Path,
                    cancel: threading.Event | None) -> list[str]:
    """Modèles de l'extension à préparer : ceux que ce moteur sait lire (fichiers livrés, couches connues).

    ``flow_models`` (extension ≥ 1.4.0) : graphes rendant le flux et le masque, terminés par une couche du moteur.
    """
    from core.workflows.encode.interpolation import rife_unknown_layers

    names = [str(m) for key in ("models", "flow_models") for m in plugin.manifest.get(key) or []]
    names = [name for name in names if (models_dir / name.removesuffix("-uhd") / "flownet.param").is_file()]
    try:
        return [name for name in names if not rife_unknown_layers(rife_bin, name.removesuffix("-uhd"), cancel)]
    except ProbeCancelledError as exc:
        raise PluginCancelled("préparation du moteur annulée") from exc


def cleanup_orphans(spec: PluginSpec, root: Path | None = None) -> None:
    """Retire les versions remplacées et les restes de téléchargements interrompus, seulement si aucun autre
    processus ne modifie l'extension (verrou d'installation pris : rien n'est touché) ; versions louées gardées."""
    with _modifying(spec, root, wait=None) as acquired:
        if acquired:
            _cleanup_locked(spec, root)


def _cleanup_locked(spec: PluginSpec, root: Path | None) -> None:
    base = _plugin_dir(spec, root)
    if not base.is_dir():
        return
    current = installed_plugin(spec, root)
    for entry in base.iterdir():
        if entry.name == _POINTER or (current is not None and entry == current.path):
            continue
        if entry.is_dir():
            _remove_version(entry)  # ``.staging-*`` compris (sans bail) ; version louée gardée
        elif entry.name.startswith(".download-"):
            entry.unlink(missing_ok=True)


__all__ = [
    "EXTENSIONS",
    "FEED_TAG",
    "InstalledPlugin",
    "OCR",
    "OCR_LICENSES",
    "OCR_NOTICES_URL",
    "OCR_PLUGIN_ID",
    "PluginCancelled",
    "PluginError",
    "PluginSpec",
    "RIFE",
    "RIFE_PLUGIN_ID",
    "TRT",
    "TRT_LICENSE_URL",
    "TRT_PLUGIN_ID",
    "asset_size",
    "cleanup_orphans",
    "feed_url",
    "fetch_feed",
    "install",
    "installed_plugin",
    "installed_problem",
    "lease_for",
    "leases_for",
    "main_file",
    "parse_feed",
    "platform_tag",
    "plugins_root",
    "release_asset",
    "remove",
    "rife_executable",
    "target_version",
    "trt_engine_cache_dir",
    "update_available",
    "version_key",
    "warm_up",
]
