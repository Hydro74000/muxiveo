"""
ui/plugin_controller.py — état et opérations des extensions (interpolation mvo-rife, accélération NVIDIA mvo-rife-trt,
FEL, OCR mvo-ocr) et de l'extension externe NVEncC (rigaya/NVEnc, ``core/nvencc_install.py``).

Un contrôleur par extension, propriété de la fenêtre principale : la page Extensions, le tableau de bord et le
panneau Encodage lisent son état. Flux des versions publiées, téléchargement, installation, préparation des
moteurs et suppression tournent hors du thread de l'interface ; les résultats reviennent par signaux.
"""

from __future__ import annotations

import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from core import nvencc_install, plugins
from core.config import AppConfig, bundled_tools_dir
from core.i18n import translate_text
from core.workflows.encode.interpolation import TrtCapability


@dataclass(frozen=True)
class PluginState:
    """Instantané d'une extension pour l'interface."""

    installed: plugins.InstalledPlugin | None = None
    target: str = ""          # version proposée : la plus récente compatible du flux, sinon l'épinglée
    busy: str = ""            # "" | "install" | "update" | "remove" | "warmup"
    progress: int = -1        # pourcentage du téléchargement, -1 si inconnu
    message: str = ""         # dernier résultat (succès ou échec), affiché sous l'état

    @property
    def update_available(self) -> bool:
        return (
            self.installed is not None and bool(self.target)
            and plugins.version_key(self.installed.version) < plugins.version_key(self.target)
        )


@dataclass(frozen=True)
class RifeState(PluginState):
    """Extension d'interpolation : ``engine`` = moteur utilisé hors extension (embarqué, config.ini, PATH)."""

    supported: bool = True
    engine: str = ""

    @property
    def compatible(self) -> bool:
        return self.supported

    @property
    def visible(self) -> bool:
        return self.supported or self.installed is not None

    @property
    def ready(self) -> bool:
        """Interpolation utilisable : extension installée, ou moteur disponible hors extension."""
        return self.installed is not None or bool(self.engine)


@dataclass(frozen=True)
class TrtState(PluginState):
    """Accélération NVIDIA (TensorRT)."""

    capability: TrtCapability | None = None

    @property
    def compatible(self) -> bool:
        return bool(self.capability and self.capability.compatible)

    @property
    def visible(self) -> bool:
        """Extension visible seulement sur une machine compatible, ou si elle est déjà installée."""
        return self.compatible or self.installed is not None

    @property
    def ready(self) -> bool:
        return bool(self.installed and self.capability and self.capability.ready)


class PluginController(QObject):
    """Flux des versions, installation, mise à jour, suppression et état d'une extension."""

    state_changed = Signal(object)        # PluginState
    log_message = Signal(str, str)        # (niveau, message)
    probe_requested = Signal()            # nouvelle sonde du GPU (moteur ou extension changé)
    workflow_changed = Signal()           # outil ou dossier de l'extension à transmettre aux encodages
    mutation_finished = Signal()          # installation / mise à jour / suppression terminée (toute issue)
    auto_update_ready = Signal()          # mise à jour automatique à admettre par la fenêtre (fil Qt)

    spec: plugins.PluginSpec
    label = ""                            # nom affiché (traduit à l'affichage)

    def __init__(self, config: AppConfig, state: PluginState, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._config = config
        self._state = state
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=self.spec.id)
        self._cancel = threading.Event()
        self._auto_update_done = False
        self._auto_update_settled = False     # mise à jour automatique de ce lancement décidée (faite ou non)
        self._feed_known = False
        self._update_gated = False            # vrai : la fenêtre admet la mise à jour automatique (auto_update_ready)

    def set_update_gate(self, gated: bool) -> None:
        """Mise à jour automatique confiée à la fenêtre (``auto_update_ready``) au lieu d'être lancée ici :
        elle attend la fin des traitements qui utilisent les extensions."""
        self._update_gated = bool(gated)

    # ------------------------------------------------------------------ état

    def state(self) -> PluginState:
        return self._state

    def _set_state(self, **changes: object) -> None:
        self._state = replace(self._state, **changes)  # type: ignore[arg-type]
        self.state_changed.emit(self._state)

    def _installed(self) -> plugins.InstalledPlugin | None:
        return plugins.installed_plugin(self.spec)

    def refresh_feed(self) -> None:
        """Lit en arrière-plan le flux des versions publiées (version proposée, mise à jour automatique)."""
        self._executor.submit(self._feed_job)

    def _feed_job(self) -> None:
        target = plugins.target_version(self.spec, plugins.fetch_feed(self.spec))
        self._feed_known = True
        self._set_state(target=target, installed=self._installed())
        self._maybe_auto_update()

    def _auto_update_allowed(self) -> bool:
        return self._feed_known

    @property
    def manual_update_pending(self) -> bool:
        """Mise à jour proposée qu'il revient à l'utilisateur de lancer : ni en cours, ni laissée à la mise à
        jour automatique de ce lancement (encore à décider), ou celle-ci a échoué."""
        state = self._state
        if not state.update_available or state.busy:
            return False
        return self._auto_update_settled or not self._config.plugins_auto_update

    def _maybe_auto_update(self) -> None:
        if not self._auto_update_allowed():
            return
        if (
            not self._auto_update_done and self._state.update_available
            and self._config.plugins_auto_update and not self._state.busy
        ):
            self._auto_update_done = True
            self.log_message.emit("INFO", translate_text(
                "{label} : mise à jour automatique vers la version {version}.",
                label=translate_text(self.label), version=self._state.target,
            ))
            if self._update_gated:
                self.auto_update_ready.emit()
            else:
                self.update()
        # Après le lancement éventuel (état « occupé » déjà posé) : pas de point vert fugitif.
        self._auto_update_settled = True

    def set_auto_update(self, enabled: bool) -> None:
        self._config.plugins_auto_update = bool(enabled)
        self._config.save()

    # ------------------------------------------------------------ opérations

    def install(self) -> bool:
        """Lance l'installation ; faux si rien n'a démarré (opération déjà en cours, version inconnue)."""
        return self._start("install")

    def update(self) -> bool:
        return self._start("update")

    def cancel(self) -> None:
        self._cancel.set()

    def _start(self, op: str) -> bool:
        if self._state.busy:
            return False
        self._cancel.clear()
        self._set_state(busy=op, progress=0, message="")
        self._executor.submit(self._guarded_job, self._install_job, op)
        return True

    def _guarded_job(self, job, *args: object) -> None:
        """Tâche de mutation : « occupé » toujours levé et ``mutation_finished`` toujours émis, même sur une
        exception imprévue (suppression d'un fichier refusée, contrôle en échec)."""
        try:
            job(*args)
        except Exception as exc:  # noqa: BLE001 — l'état « occupé » doit toujours être levé
            self._finish(translate_text("{label} : échec ({reason}).", label=translate_text(self.label),
                                        reason=str(exc) or exc.__class__.__name__), level="ERROR")
        finally:
            if self._state.busy:
                self._set_state(busy="", progress=-1)
            self.mutation_finished.emit()

    def _progress(self, done: int, total: int) -> None:
        percent = int(done * 100 / total) if total > 0 else -1
        if percent != self._state.progress:
            self._set_state(progress=percent)

    def _install_job(self, op: str) -> None:
        label = translate_text(self.label)
        try:
            installed = plugins.install(
                self.spec, version=self._state.target or None, progress=self._progress, cancel=self._cancel,
            )
        except plugins.PluginCancelled:
            self._finish(translate_text("Installation annulée."), level="WARN")
            return
        except Exception as exc:  # noqa: BLE001 — l'état « occupé » doit toujours être levé
            self._finish(translate_text("{label} : échec ({reason}).", label=label, reason=str(exc)), level="ERROR")
            return
        self._set_state(installed=installed)
        self._changed(installed)
        self.workflow_changed.emit()
        failure = self._verify(installed)
        if failure:
            self._finish(failure, level="WARN")
            return
        done = "mise à jour" if op == "update" else "installée"
        self._finish(translate_text(
            "{label} {done} : version {version}.", label=label, done=translate_text(done), version=installed.version,
        ), level="OK")

    def _changed(self, installed: plugins.InstalledPlugin | None) -> None:
        """Après l'activation ou la suppression d'une version (thread de travail)."""

    def _verify(self, installed: plugins.InstalledPlugin) -> str:
        """Contrôle de bon fonctionnement après installation ; message d'avertissement, "" si correct."""
        return ""

    def remove(self) -> bool:
        """Lance la suppression ; faux si rien n'a démarré."""
        if self._state.busy:
            return False
        self._set_state(busy="remove", progress=-1, message="")
        self._executor.submit(self._guarded_job, self._remove_job)
        return True

    def _remove_job(self) -> None:
        label = translate_text(self.label)
        complete = plugins.remove(self.spec)
        self._set_state(installed=None)
        self._changed(None)
        self.workflow_changed.emit()
        if complete:
            self._finish(translate_text("{label} supprimée.", label=label), level="OK")
        else:
            self._finish(translate_text(
                "{label} désactivée ; fichiers encore utilisés retirés au prochain démarrage.", label=label,
            ), level="WARN")

    def _finish(self, message: str, level: str) -> None:
        self._set_state(busy="", progress=-1, message=message, installed=self._installed())
        self.log_message.emit(level, message)
        self.probe_requested.emit()

    def cleanup(self) -> None:
        """Nettoyage de démarrage : versions remplacées et téléchargements interrompus."""
        self._executor.submit(plugins.cleanup_orphans, self.spec)

    def shutdown(self) -> None:
        self._cancel.set()
        self._executor.shutdown(wait=False, cancel_futures=True)


class FelPluginController(PluginController):
    """Extension CPU FEL : même cycle de vie que les autres moteurs."""
    spec = plugins.FEL
    label = "Reconstruction Dolby Vision FEL"

    def __init__(self, config: AppConfig, parent: QObject | None = None) -> None:
        super().__init__(config, PluginState(installed=plugins.installed_plugin(self.spec),
                                            target=""), parent)

    def _start(self, op: str) -> bool:
        if not self._state.target:
            self._set_state(message=translate_text("Version publiée indisponible."))
            return False
        return super()._start(op)

    def _verify(self, installed: plugins.InstalledPlugin) -> str:
        from core.fel.engine import FelEngine, FelError
        try:
            FelEngine(plugins.main_file(self.spec, installed))
            return ""
        except FelError as exc:
            return str(exc)


class OcrPluginController(FelPluginController):
    """Reconnaissance du texte des sous-titres image (mvo-ocr) : même cycle de vie que le moteur FEL."""
    spec = plugins.OCR
    label = "Reconnaissance du texte des sous-titres image (OCR)"

    def _verify(self, installed: plugins.InstalledPlugin) -> str:
        from core.ocr.engine import OcrUnavailable
        from core.ocr.native import NativeOcrEngine
        try:
            NativeOcrEngine(plugins.main_file(self.spec, installed), installed.path).close()
            return ""
        except OcrUnavailable as exc:
            return exc.reason


class RifePluginController(PluginController):
    """Moteur vidéo MVO (mvo-rife) : moteur muxiveo-rife (débruitage, interpolation), modèles, préréglages."""

    spec = plugins.RIFE
    label = "Moteur vidéo MVO (débruitage, interpolation)"

    def __init__(self, config: AppConfig, parent: QObject | None = None) -> None:
        installed = plugins.installed_plugin(plugins.RIFE)
        super().__init__(config, RifeState(
            installed=installed, target=plugins.RIFE.min_version,
            supported=plugins.RIFE.supports(plugins.platform_tag()), engine=self._engine(config, installed),
        ), parent)

    def state(self) -> RifeState:
        return self._state  # type: ignore[return-value]

    @staticmethod
    def _engine(config: AppConfig, installed: plugins.InstalledPlugin | None) -> str:
        """Moteur hors extension (paquet hors ligne, config.ini, PATH), "" s'il n'y en a pas."""
        if installed is not None:
            return ""
        tool = str(getattr(config, "tool_muxiveo_rife", "") or "")
        return tool if tool and (shutil.which(tool) or Path(tool).is_file()) else ""

    def _changed(self, installed: plugins.InstalledPlugin | None) -> None:
        self._config.refresh_rife_tool()
        self._set_state(engine=self._engine(self._config, installed))


class TrtPluginController(PluginController):
    """Accélération NVIDIA (mvo-rife-trt) : compatibilité sondée par le tableau de bord, préchauffage."""

    spec = plugins.TRT
    label = "Accélération NVIDIA (TensorRT)"

    def __init__(self, config: AppConfig, parent: QObject | None = None) -> None:
        super().__init__(config, TrtState(installed=plugins.installed_plugin(plugins.TRT),
                                          target=plugins.TRT.min_version), parent)

    def state(self) -> TrtState:
        return self._state  # type: ignore[return-value]

    def plugin_dir(self) -> str:
        """Dossier de l'extension à passer à muxiveo-rife ("" : désactivée ou absente)."""
        installed = self._state.installed
        return str(installed.path) if installed and self._config.trt_enabled else ""

    def set_capability(self, capability: TrtCapability) -> None:
        """Compatibilité sondée par le tableau de bord ; déclenche une mise à jour automatique éventuelle."""
        self._set_state(capability=capability, installed=self._installed())
        self._maybe_auto_update()

    def _auto_update_allowed(self) -> bool:
        return self._feed_known and self.state().capability is not None

    def set_enabled(self, enabled: bool) -> None:
        self._config.trt_enabled = bool(enabled)
        self._config.save()
        self.workflow_changed.emit()

    def _verify(self, installed: plugins.InstalledPlugin) -> str:
        self._set_state(busy="warmup", progress=-1)
        rife = getattr(self._config, "tool_muxiveo_rife", None) or ""
        failures = plugins.warm_up(rife, installed, warn=lambda reason: self.log_message.emit("WARN", translate_text(
            "TensorRT : mouvements extrêmes laissés à Vulkan ({reason}).", reason=reason))) if rife else []
        if not failures:
            return ""
        return translate_text(
            "Accélération NVIDIA (TensorRT) installée, mais inutilisable sur cette machine ({reason}) : "
            "l'interpolation reste sur Vulkan.", reason="; ".join(failures[:2]),
        )


_NVENCC_METHOD_LABELS = {
    nvencc_install.METHOD_APT: "paquet système (apt, mot de passe administrateur demandé)",
    nvencc_install.METHOD_DNF: "paquet système (dnf, mot de passe administrateur demandé)",
    nvencc_install.METHOD_USER: "dossier utilisateur, sans droits administrateur",
    nvencc_install.METHOD_WINDOWS: "dossier utilisateur, sans droits administrateur",
}


def nvencc_method_label(method: str) -> str:
    """Libellé (à traduire) de la méthode d'installation de NVEncC."""
    return _NVENCC_METHOD_LABELS.get(method, method)


@dataclass(frozen=True)
class NvenccState:
    """Extension externe NVEncC : outil résolu, machine, dernière version publiée, opération en cours."""

    tool: nvencc_install.NvenccTool | None = None
    supported: bool = True           # Linux ou Windows x86-64
    nvidia: bool | None = None       # None : sonde pas encore faite
    method: str = ""                 # méthode d'installation prévue (core/nvencc_install.plan_method)
    target: str = ""                 # dernière version publiée (rigaya/NVEnc)
    busy: str = ""                   # "" | "install" | "update" | "remove"
    progress: int = -1
    message: str = ""

    @property
    def installed(self) -> nvencc_install.NvenccTool | None:
        return self.tool

    @property
    def managed(self) -> bool:
        """Installation faite par Muxiveo dans le dossier utilisateur : mise à jour et suppression possibles."""
        return self.tool is not None and self.tool.provenance == nvencc_install.PROVENANCE_USER

    @property
    def compatible(self) -> bool:
        return self.supported and bool(self.nvidia)

    @property
    def update_available(self) -> bool:
        return (
            self.managed and bool(self.target) and self.tool is not None and bool(self.tool.version)
            and plugins.version_key(self.tool.version) < plugins.version_key(self.target)
        )


class NvenccController(QObject):
    """NVEncC, extension externe : sonde (GPU NVIDIA, outil résolu, version publiée), installation, suppression.

    Jobs hors du thread de l'interface ; ``tool_changed`` demande à la fenêtre de résoudre à nouveau
    ``AppConfig.tool_nvencc`` (thread principal) puis d'appeler :meth:`refresh`.
    """

    state_changed = Signal(object)        # NvenccState
    log_message = Signal(str, str)        # (niveau, message)
    tool_changed = Signal()
    mutation_finished = Signal()          # installation / mise à jour / suppression terminée (toute issue)

    plugin_id = "nvencc"
    label = "NVEncC (encodeur NVIDIA)"

    def __init__(self, config: AppConfig, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._config = config
        self._state = NvenccState(supported=nvencc_install.supported_platform())
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="nvencc")
        self._cancel = threading.Event()

    def state(self) -> NvenccState:
        return self._state

    def _set_state(self, **changes: object) -> None:
        self._state = replace(self._state, **changes)  # type: ignore[arg-type]
        self.state_changed.emit(self._state)

    @property
    def manual_update_pending(self) -> bool:
        """Nouvelle version d'une installation faite par Muxiveo (jamais mise à jour automatiquement)."""
        return self._state.update_available and not self._state.busy

    def refresh(self, *, fetch_target: bool = False) -> None:
        """Sonde en arrière-plan l'outil résolu et le GPU ; ``fetch_target`` : dernière version publiée aussi."""
        tool = str(getattr(self._config, "tool_nvencc", "") or "")
        self._executor.submit(self._refresh_job, tool, fetch_target)

    def _refresh_job(self, tool: str, fetch_target: bool) -> None:
        supported = self._state.supported
        described = nvencc_install.describe(tool, bundled_tools_dir())
        self._set_state(
            tool=described,
            nvidia=nvencc_install.nvidia_present() if supported else False,
            method=nvencc_install.plan_method() if supported else "",
        )
        if fetch_target and supported:
            self._set_state(target=nvencc_install.latest_version())

    def install(self) -> bool:
        """Lance l'installation ; faux si rien n'a démarré (opération déjà en cours, version inconnue)."""
        return self._start("install")

    def update(self) -> bool:
        return self._start("update")

    def cancel(self) -> None:
        self._cancel.set()

    def _start(self, op: str) -> bool:
        if self._state.busy:
            return False
        self._cancel.clear()
        self._set_state(busy=op, progress=0, message="")
        self._executor.submit(self._guarded_job, self._install_job, op)
        return True

    def _guarded_job(self, job, *args: object) -> None:
        """Tâche de mutation : « occupé » toujours levé et ``mutation_finished`` toujours émis, même sur une
        exception imprévue (suppression d'un fichier refusée, contrôle en échec)."""
        try:
            job(*args)
        except Exception as exc:  # noqa: BLE001 — l'état « occupé » doit toujours être levé
            self._finish(translate_text("{label} : échec ({reason}).", label=translate_text(self.label),
                                        reason=str(exc) or exc.__class__.__name__), level="ERROR")
        finally:
            if self._state.busy:
                self._set_state(busy="", progress=-1)
            self.mutation_finished.emit()

    def _progress(self, done: int, total: int) -> None:
        percent = int(done * 100 / total) if total > 0 else -1
        if percent != self._state.progress:
            self._set_state(progress=percent)

    def _log(self, level: str, message: str) -> None:
        self.log_message.emit(level, message)

    def _install_job(self, op: str) -> None:
        label = translate_text(self.label)
        # Mise à jour : même méthode que l'installation existante (dossier utilisateur, Windows compris).
        method = nvencc_install.METHOD_USER if op == "update" and self._state.managed else None
        try:
            installed = nvencc_install.install(
                method, progress=self._progress, cancel=self._cancel, log=self._log, interactive=False,
            )
        except nvencc_install.NvenccCancelled:
            self._finish(translate_text("Installation annulée."), level="WARN")
            return
        except Exception as exc:  # noqa: BLE001 — l'état « occupé » doit toujours être levé
            self._finish(translate_text("{label} : échec ({reason}).", label=label, reason=str(exc)), level="ERROR")
            return
        done = "mise à jour" if op == "update" else "installée"
        self._finish(translate_text(
            "{label} {done} : {path}.", label=label, done=translate_text(done), path=str(installed),
        ), level="OK")

    def remove(self) -> bool:
        """Lance la suppression de la copie utilisateur ; faux si rien n'a démarré."""
        if self._state.busy or not self._state.managed:
            return False
        self._set_state(busy="remove", progress=-1, message="")
        self._executor.submit(self._guarded_job, self._remove_job)
        return True

    def _remove_job(self) -> None:
        label = translate_text(self.label)
        if nvencc_install.remove_user():
            self._finish(translate_text("{label} supprimée.", label=label), level="OK")
        else:
            self._finish(translate_text(
                "{label} : suppression impossible, fichiers encore utilisés (encodage en cours ?).", label=label,
            ), level="WARN")

    def _finish(self, message: str, level: str) -> None:
        self._set_state(busy="", progress=-1, message=message)
        self.log_message.emit(level, message)
        self.tool_changed.emit()

    def shutdown(self) -> None:
        self._cancel.set()
        self._executor.shutdown(wait=False, cancel_futures=True)
