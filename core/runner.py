"""
core/runner.py — Exécution d'outils externes et parallélisation.

Classes publiques :
    ToolChecker   — vérifie la disponibilité des outils via shutil.which
    TaskSignals   — signaux Qt émis par chaque tâche (QObject standalone)
    ToolRunner    — lance des commandes subprocess, séquentielles ou parallèles

Conventions :
    - Jamais shell=True
    - pathlib.Path pour tous les chemins
    - ThreadPoolExecutor pour les tâches I/O parallèles
    - Signaux Qt thread-safe : connexion via Qt.ConnectionType.QueuedConnection
      depuis les workers vers l'UI
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import IO, Callable, Iterator, Sequence

from PySide6.QtCore import QCoreApplication, QObject, Signal, Slot, Qt
from core.pipeline_command import (
    PipelineCommand,
    command_display,
    completed_crash_warning,
    crashed_after_completion,
    pipeline_root_failure,
)
from core.subprocess_utils import (
    decode_subprocess_output,
    format_returncode,
    kill_process_tree,
    subprocess_windows_no_window_kwargs,
)


# Outils dont la barre de progression n'est émise que si stdout est un TTY.
# Sur ces binaires on alloue un pty pour récupérer la progression en temps réel.
_PTY_PROGRESS_TOOLS: frozenset[str] = frozenset({"dovi_tool", "hdr10plus_tool"})

#: Ligne d'avancement de FFmpeg (``-stats``).
_FFMPEG_STATS_RE = re.compile(r"(?:frame|size)=.*\btime=")

#: Délai laissé aux étages amont pour finir d'eux-mêmes quand l'aval a échoué (leur propre erreur est la vraie cause).
_FAILED_PIPELINE_GRACE_S = 5.0

# Pourcentage à l'intérieur d'une ligne de progression (ex : "Extracting RPU... 73%")
_PERCENT_RE = re.compile(r"(\d{1,3})\s*%")
# Sentinel transmis via progress_cb quand aucun progress_pct_cb n'est câblé,
# pour que le UI alimente la barre globale chiffrée.
_PCT_SENTINEL = "__MRE_PCT__ "
# Séquences ANSI courantes (effacement de ligne, couleur) à supprimer pour
# garder un log lisible.
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# Lignes de bruit ffmpeg à dédoublonner : le décodeur HEVC émet ces messages
# par centaines pour chaque NAL unit DoVi/HDR10+ (NAL types 62/63 = SEI privés)
# alors que ce sont des unités attendues. On affiche un warning unique puis on
# masque les suivantes — y compris en mode verbose.
_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[hevc @ 0x[0-9a-f]+\]\s*Skipping NAL unit \d+"),
    re.compile(r"Last message repeated \d+ times"),
)


def _stream_lines(stream: IO[bytes]) -> Iterator[str]:
    """Lignes non vides d'un flux d'outil dès qu'elles arrivent, ``\r`` compris (avancement réécrit sur place)."""
    pending = b""
    read = getattr(stream, "read1", stream.read)
    while chunk := read(4096):
        *complete, pending = (pending + chunk.replace(b"\r", b"\n")).split(b"\n")
        yield from filter(None, (decode_subprocess_output(raw).rstrip() for raw in complete))
    if line := decode_subprocess_output(pending).rstrip():
        yield line


def _is_noise_line(line: str) -> bool:
    return any(p.search(line) for p in _NOISE_PATTERNS)


def _wrap_noise_filter(cb: Callable[[str], None]) -> Callable[[str], None]:
    """
    Enveloppe un progress_cb pour dédoublonner les lignes de bruit ffmpeg.

    À la première occurrence d'une ligne bruyante, on émet un warning compact
    indiquant que ces messages seront masqués. Les suivantes sont silencieusement
    supprimées.
    """
    state = {"warned": False, "skipped": 0}

    def wrapped(line: str) -> None:
        if _is_noise_line(line):
            if not state["warned"]:
                state["warned"] = True
                cb("⚠ ffmpeg: NAL units non standard détectés (DoVi/HDR10+ SEI) — messages suivants masqués")
            else:
                state["skipped"] += 1
            return
        cb(line)

    return wrapped


# ---------------------------------------------------------------------------
# ToolChecker
# ---------------------------------------------------------------------------

#: Outils requis par défaut pour le projet
DEFAULT_TOOLS: tuple[str, ...] = (
    "dovi_tool",
    "hdr10plus_tool",
    "ffmpeg",
    "mediainfo",
)


def _command_exists(command: str) -> bool:
    if shutil.which(command) is not None:
        return True
    return Path(command).is_file()


def _command_path(command: str) -> Path | None:
    found = shutil.which(command)
    if found:
        return Path(found)
    candidate = Path(command)
    return candidate if candidate.is_file() else None


class ToolChecker:
    """
    Vérifie la disponibilité des outils externes dans le PATH.

    Usage :
        checker = ToolChecker()
        checker.check_all()          # dict[str, bool]
        checker.missing()            # list[str]  — outils absents
        checker.available("ffmpeg")  # bool
        checker.require(["ffmpeg", "dovi_tool"])  # lève ToolNotFoundError si manquant
    """

    def __init__(self, tools: Sequence[str] = DEFAULT_TOOLS) -> None:
        self._tools: tuple[str, ...] = tuple(tools)

    # ------------------------------------------------------------------
    # API publique
    # ------------------------------------------------------------------

    def check_all(self) -> dict[str, bool]:
        """Retourne un dict {nom_outil: disponible} pour tous les outils."""
        return {tool: self.available(tool) for tool in self._tools}

    def available(self, tool: str) -> bool:
        """Retourne True si l'outil est trouvable dans le PATH ou par chemin."""
        return _command_exists(tool)

    def path_of(self, tool: str) -> Path | None:
        """Retourne le Path absolu de l'outil, ou None s'il est absent."""
        return _command_path(tool)

    def missing(self) -> list[str]:
        """Retourne la liste des outils absents du PATH."""
        return [t for t in self._tools if not self.available(t)]

    def require(self, tools: Sequence[str]) -> None:
        """
        Vérifie que tous les outils listés sont disponibles.

        Lève :
            ToolNotFoundError : si un ou plusieurs outils sont absents.
        """
        absent = [t for t in tools if not self.available(t)]
        if absent:
            raise ToolNotFoundError(absent)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class ToolNotFoundError(RuntimeError):
    """Un ou plusieurs outils requis sont absents du PATH."""

    def __init__(self, tools: list[str]) -> None:
        self.tools = tools
        super().__init__(
            f"Outil(s) introuvable(s) dans PATH : {', '.join(tools)}"
        )


class TaskCancelledError(BaseException):
    """L'opération a été annulée par l'utilisateur."""


class CommandError(RuntimeError):
    """Une commande externe s'est terminée avec un code de retour non nul."""

    def __init__(
        self,
        cmd: list[str],
        returncode: int,
        stderr: str,
    ) -> None:
        self.cmd = cmd
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(
            f"Commande échouée (code {format_returncode(returncode)}) : {' '.join(cmd)}\n{stderr}"
        )


# ---------------------------------------------------------------------------
# TaskSignals — signaux Qt pour une tâche individuelle
# ---------------------------------------------------------------------------

class _TerminalDispatcher(QObject):
    """Livre les callbacks différés dans le thread de l'application Qt."""

    ready = Signal()

    def __init__(self, callback: Callable[[], None], app: QCoreApplication) -> None:
        super().__init__()
        self._callback = callback
        self.moveToThread(app.thread())
        self.ready.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    @Slot()
    def _deliver(self) -> None:
        self._callback()


class TaskSignals(QObject):
    """
    Signaux Qt émis par une tâche ToolRunner.

    Signaux :
        progress(message: str)
            Émis à chaque ligne de sortie de la commande.

        finished(result: str)
            Émis quand la tâche se termine avec succès.

        failed(message: str, exception: Exception)
            Émis si la commande échoue ou lève une exception.

        cancelled()
            Émis si cancel() a été appelé et que la tâche s'est arrêtée.

    Annulation :
        signals.cancel()   — tue le(s) processus actif(s) immédiatement.
        signals.connect_terminal(...) — reçoit aussi une fin déjà émise
            (direct=True pour un relais depuis un thread sans boucle Qt).
        Connexion thread-safe recommandée :
            signals.progress.connect(slot, Qt.ConnectionType.QueuedConnection)
    """

    progress     = Signal(str)
    progress_pct = Signal(int)         # 0..100 — barre de progression chiffrée
    finished     = Signal(str)
    failed       = Signal(str, object) # (message_court, exception)
    cancelled    = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._cancel_event = threading.Event()
        self._active_procs: list[subprocess.Popen] = []
        self._procs_lock   = threading.Lock()
        self._retained_callbacks: list[Callable[..., object]] = []
        self._terminal_lock = threading.Lock()
        self._worker_futures: list[Future] = []
        self._linked_tasks: list[TaskSignals] = []
        self._terminal_result: tuple[str, tuple] | None = None
        self._terminal_subscribers: list[dict[str, Callable | None]] = []
        self._terminal_direct: deque[dict[str, Callable | None]] = deque()
        self._terminal_dispatching = False
        app = QCoreApplication.instance()
        self._terminal_dispatcher = (
            _TerminalDispatcher(self._deliver_terminal, app) if app is not None else None
        )
        # Capture synchrone, indépendante du thread ayant créé TaskSignals.
        self.finished.connect(self._record_finished, Qt.ConnectionType.DirectConnection)
        self.failed.connect(self._record_failed, Qt.ConnectionType.DirectConnection)
        self.cancelled.connect(self._record_cancelled, Qt.ConnectionType.DirectConnection)

    def connect_terminal(self, *, finished=None, failed=None, cancelled=None, direct: bool = False) -> None:
        """Livre la première fin une seule fois par abonnement, même passée.

        Par défaut, les callbacks sont différés dans le thread de l'application
        Qt, même si cet objet est créé dans un worker sans boucle d'événements.
        Sans application Qt à la création de l'objet, le mode direct est utilisé.

        ``direct=True`` : callbacks sérialisés dans le thread émetteur, ou dans
        le thread d'abonnement si la fin est déjà passée. Un abonnement pendant
        un callback direct attend son tour sans bloquer le thread appelant.
        Les callbacks directs (hooks, relais) passent dans l'ordre d'abonnement,
        avant la notification différée. Brancher les hooks avant de lancer la
        tâche ; les slots Qt ordinaires ne participent pas à cet ordonnancement.
        """
        callbacks = dict(finished=finished, failed=failed, cancelled=cancelled)
        direct = direct or self._terminal_dispatcher is None
        with self._terminal_lock:
            if direct:
                self._terminal_direct.append(callbacks)
            else:
                self._terminal_subscribers.append(callbacks)
            ready = self._terminal_result is not None and not self._terminal_dispatching
            if ready and direct:
                self._terminal_dispatching = True
        if ready:
            if direct:
                self._drain_terminal_direct()
            elif self._terminal_dispatcher is not None:
                self._terminal_dispatcher.ready.emit()

    @staticmethod
    def _invoke_terminal(callbacks: dict[str, Callable | None], result: tuple[str, tuple]) -> None:
        kind, args = result
        callback = callbacks[kind]
        if callback is not None:
            try:
                callback(*args)
            except Exception as exc:
                # Comme un slot Qt : signaler l'erreur, sans priver les autres
                # abonnés (notamment le GUI) de la notification de fin.
                sys.excepthook(type(exc), exc, exc.__traceback__)

    def _drain_terminal_direct(self) -> None:
        while True:
            with self._terminal_lock:
                if not self._terminal_direct:
                    self._terminal_dispatching = False
                    break
                callbacks = self._terminal_direct.popleft()
                result = self._terminal_result
            # Le drain ne démarre qu'après l'enregistrement d'une fin.
            if result is None:
                raise RuntimeError("drain terminal sans résultat enregistré")
            self._invoke_terminal(callbacks, result)
        if self._terminal_dispatcher is not None:
            self._terminal_dispatcher.ready.emit()

    def _record_terminal(self, kind: str, *args) -> None:
        with self._terminal_lock:
            if self._terminal_result is not None:
                return
            self._terminal_result = (kind, args)
            self._terminal_dispatching = True
        self._drain_terminal_direct()

    @Slot(str)
    def _record_finished(self, result: str) -> None:
        self._record_terminal("finished", result)

    @Slot(str, object)
    def _record_failed(self, message: str, exc: object) -> None:
        self._record_terminal("failed", message, exc)

    @Slot()
    def _record_cancelled(self) -> None:
        self._record_terminal("cancelled")

    def _deliver_terminal(self) -> None:
        with self._terminal_lock:
            result = self._terminal_result
            if result is None or self._terminal_dispatching:
                return
            subscribers, self._terminal_subscribers = self._terminal_subscribers, []
        for subscriber in subscribers:
            self._invoke_terminal(subscriber, result)

    def watch_future(self, future: Future) -> Future:
        """
        Filet de sécurité : une exception échappée de la tâche soumise émet
        ``failed`` si aucune fin n'a encore été enregistrée (sinon la boucle
        d'attente CLI/GUI resterait bloquée indéfiniment).
        """
        with self._terminal_lock:
            self._worker_futures.append(future)

        def _on_done(done: Future) -> None:
            with self._terminal_lock:
                try:
                    self._worker_futures.remove(done)
                except ValueError:
                    pass
            if done.cancelled():
                if self._terminal_result is None:
                    self.cancelled.emit()
                return
            exc = done.exception()
            if exc is not None and self._terminal_result is None:
                self.failed.emit(f"Erreur interne inattendue : {exc}", exc)

        future.add_done_callback(_on_done)
        return future

    def link_workers(self, other: "TaskSignals") -> None:
        """Rattache une tâche relayée : ``wait_for_workers`` attend aussi ses workers."""
        if other is self:
            return
        with self._terminal_lock:
            self._linked_tasks.append(other)

    def wait_for_workers(self, _seen: set[int] | None = None) -> None:
        """Attend aussi les finally après le signal terminal, hors du thread Qt.

        Boucle jusqu'à stabilité : un worker peut encore soumettre ou relayer
        une tâche pendant l'attente (préparation → encodage).
        """
        seen = set() if _seen is None else _seen
        if id(self) in seen:
            return
        seen.add(id(self))
        waited_links = 0
        while True:
            with self._terminal_lock:
                futures = [f for f in self._worker_futures if not f.done()]
                links = self._linked_tasks[waited_links:]
            if not futures and not links:
                return
            for future in futures:
                try:
                    future.exception()
                except CancelledError:
                    pass
            for task in links:
                task.wait_for_workers(seen)
            waited_links += len(links)

    def retain_callback(self, callback: Callable[..., object]) -> Callable[..., object]:
        """Conserve un slot Python tant que les signaux de tâche existent."""
        self._retained_callbacks.append(callback)
        return callback

    # ------------------------------------------------------------------
    # API publique
    # ------------------------------------------------------------------

    def cancel(self) -> None:
        """Annule l'opération : marque l'événement et tue les processus actifs."""
        self._cancel_event.set()
        with self._procs_lock:
            procs = list(self._active_procs)
        for proc in procs:
            kill_process_tree(proc, timeout=0.2)

    # ------------------------------------------------------------------
    # Usage interne par ToolRunner._run_cmd
    # ------------------------------------------------------------------

    def _register_proc(self, proc: subprocess.Popen) -> None:
        with self._procs_lock:
            self._active_procs.append(proc)
            cancelled = self._cancel_event.is_set()
        # cancel() peut avoir pris son instantané juste avant cet enregistrement.
        if cancelled:
            kill_process_tree(proc, timeout=0.2)

    def _unregister_proc(self, proc: subprocess.Popen) -> None:
        with self._procs_lock:
            try:
                self._active_procs.remove(proc)
            except ValueError:
                pass


# ---------------------------------------------------------------------------
# ToolRunner
# ---------------------------------------------------------------------------

class ToolRunner(QObject):
    """
    Lance des commandes externes, séquentiellement ou en parallèle.

    Chaque appel retourne un objet `TaskSignals`. La tâche peut déjà être
    terminée au retour : `connect_terminal` conserve sa notification de fin.

    Usage séquentiel :
        runner = ToolRunner()
        sig = runner.run(["ffmpeg", "-i", "in.mkv", "out.mkv"])
        sig.connect_terminal(finished=on_done, failed=on_error)

    Usage parallèle :
        tasks = [
            ["dovi_tool", "extract-rpu", "-i", "film2.mkv", "-o", "rpu.bin"],
            ["hdr10plus_tool", "extract", "-i", "film2.mkv", "-o", "meta.json"],
        ]
        sig = runner.run_parallel(tasks, label="extraction")
        sig.progress.connect(on_progress)
        sig.connect_terminal(finished=on_done)

    Notes :
        - Toutes les commandes sont lancées dans des threads secondaires.
        - L'objet ToolRunner lui-même vit dans le thread principal.
        - Les signaux traversent la frontière de threads via QueuedConnection.
        - max_workers contrôle le parallélisme du ThreadPoolExecutor.
    """

    def __init__(
        self,
        max_workers: int = 4,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._max_workers = max_workers

    # ------------------------------------------------------------------
    # Exécution séquentielle
    # ------------------------------------------------------------------

    def run(
        self,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        label: str = "",
        on_progress: Callable[[str], None] | None = None,
    ) -> TaskSignals:
        """
        Lance une commande dans un thread secondaire.

        Args :
            cmd         : commande sous forme de liste (jamais shell=True)
            cwd         : dossier de travail du sous-processus
            env         : variables d'environnement (None = héritage)
            label       : préfixe pour les messages de progression
            on_progress : callback optionnel appelé sur chaque ligne stdout

        Returns :
            TaskSignals — utiliser connect_terminal pour recevoir la fin.
        """
        signals = TaskSignals()
        executor = ThreadPoolExecutor(max_workers=1)

        def _task() -> None:
            try:
                def _progress(line: str) -> None:
                    signals.progress.emit(line)
                    if on_progress:
                        on_progress(line)

                output = self._run_cmd(
                    cmd,
                    cwd=cwd,
                    env=env,
                    label=label or cmd[0],
                    progress_cb=_progress,
                    progress_pct_cb=lambda pct: signals.progress_pct.emit(pct),
                    signals=signals,
                )
                signals.finished.emit(output)
            except TaskCancelledError:
                signals.cancelled.emit()
            except Exception as exc:
                signals.failed.emit(str(exc), exc)

        signals.watch_future(executor.submit(_task))
        # shutdown(wait=False) ferme l'executor au retour du _task ; le thread
        # est libéré proprement sans bloquer l'appelant.
        executor.shutdown(wait=False)
        return signals

    # ------------------------------------------------------------------
    # Exécution parallèle
    # ------------------------------------------------------------------

    def run_parallel(
        self,
        tasks: list[list[str]],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        label: str = "parallel",
    ) -> TaskSignals:
        """
        Lance plusieurs commandes en parallèle dans un ThreadPoolExecutor.

        Toutes les tâches sont indépendantes. Le signal `finished` est émis
        quand TOUTES les tâches ont réussi. Le signal `failed` est émis dès
        qu'une tâche échoue (les autres continuent jusqu'à leur fin naturelle).

        Args :
            tasks  : liste de commandes, chacune étant une liste de strings
            cwd    : dossier de travail commun
            env    : variables d'environnement communes
            label  : préfixe pour les messages de progression

        Returns :
            TaskSignals — utiliser connect_terminal pour recevoir la fin.
        """
        signals = TaskSignals()
        executor = ThreadPoolExecutor(max_workers=self._max_workers)

        def _parallel() -> None:
            t_start = time.monotonic()
            errors: list[str] = []
            outputs: list[str] = []

            # Cas liste vide : rien à exécuter, succès immédiat
            if not tasks:
                executor.shutdown(wait=False)
                signals.finished.emit("0 tâche(s) terminée(s) en 0.0s")
                return

            future_to_label: dict[Future[str], str] = {}
            for i, cmd in enumerate(tasks):
                task_label = f"{label}[{i}] {cmd[0]}"

                def _progress(line: str, lbl: str = task_label) -> None:
                    signals.progress.emit(f"[{lbl}] {line}")

                fut = executor.submit(
                    self._run_cmd,
                    cmd,
                    cwd=cwd,
                    env=env,
                    label=task_label,
                    progress_cb=_progress,
                    signals=signals,
                )
                future_to_label[fut] = task_label

            cancelled = False
            for future in as_completed(future_to_label):
                lbl = future_to_label[future]
                try:
                    out = future.result()
                    outputs.append(out)
                    signals.progress.emit(f"[{lbl}] terminé")
                except TaskCancelledError:
                    cancelled = True
                except Exception as exc:
                    errors.append(f"[{lbl}] {exc}")

            # Tous les futurs sont consommés : libère les threads workers.
            executor.shutdown(wait=True)
            elapsed = time.monotonic() - t_start

            if cancelled:
                signals.cancelled.emit()
            elif errors:
                msg = f"Échec de {len(errors)}/{len(tasks)} tâche(s) en {elapsed:.1f}s :\n" + "\n".join(errors)
                signals.failed.emit(msg, RuntimeError(msg))
            else:
                summary = f"{len(tasks)} tâche(s) terminée(s) en {elapsed:.1f}s"
                signals.finished.emit(summary)

        outer = ThreadPoolExecutor(max_workers=1)
        signals.watch_future(outer.submit(_parallel))
        outer.shutdown(wait=False)
        return signals

    # ------------------------------------------------------------------
    # Commande bas niveau
    # ------------------------------------------------------------------

    def _run_cmd(
        self,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        label: str = "",
        progress_cb: Callable[[str], None] | None = None,
        progress_pct_cb: Callable[[int], None] | None = None,
        signals: TaskSignals | None = None,
    ) -> str:
        """
        Lance une commande subprocess et retourne stdout+stderr combinés.

        Chaque ligne de sortie est transmise à progress_cb si fourni.
        Lève CommandError si le code de retour est non nul.
        Lève TaskCancelledError si signals.cancel() est appelé pendant l'exécution.

        Pour `dovi_tool` et `hdr10plus_tool` sous Linux/macOS, la commande est
        exécutée sous pty pour que les outils émettent leur barre de progression
        (sinon ils se mettent en mode silencieux quand stdout n'est pas un TTY).
        Les lignes contenant un pourcentage (`XX%`) sont alors dédoublonnées :
        seul le changement de pourcentage est transmis au callback.
        """
        from core.fel.direct import DirectFelCommand
        if isinstance(cmd, DirectFelCommand):
            from core.fel.engine import FelDecodeFailed
            # Relevée au passage : les messages de l'encodeur qui suivent peuvent sortir des dernières lignes gardées.
            failures: list[str] = []

            def watch(line: str) -> None:
                if "MVO_FEL_RECOVERABLE" in line and not failures:
                    failures.append(line.strip())
                if progress_cb is not None:
                    progress_cb(line)

            try:
                with cmd.execution() as resolved:
                    return self._run_cmd(resolved, cwd=cwd, env=env, label=label, progress_cb=watch,
                                         progress_pct_cb=progress_pct_cb, signals=signals)
            except CommandError as exc:
                if failures or "MVO_FEL_RECOVERABLE" in exc.stderr:
                    # Cause exacte inconnue du filtre direct : GPU considéré perdu, reprise par le transport NUT.
                    raise FelDecodeFailed(failures[0] if failures else exc.stderr, device_lost=True) from exc
                raise

        proc_env = {**os.environ, **(env or {})} if env else None

        if progress_cb:
            progress_cb("$ " + command_display(cmd))

        # Filtre les lignes de bruit (NAL unit skips, "Last message repeated N times").
        # Le premier match émet un warning unique, les suivants sont supprimés.
        progress_cb = _wrap_noise_filter(progress_cb) if progress_cb else None

        if isinstance(cmd, PipelineCommand) and (cmd.upstream or cmd.producer):
            return self._run_pipeline(
                cmd,
                cwd=cwd,
                env=proc_env,
                progress_cb=progress_cb,
                signals=signals,
            )

        binary = Path(cmd[0]).name
        use_pty = sys.platform != "win32" and binary in _PTY_PROGRESS_TOOLS

        if use_pty:
            return self._run_cmd_pty(
                cmd,
                cwd=cwd,
                env=proc_env,
                progress_cb=progress_cb,
                progress_pct_cb=progress_pct_cb,
                signals=signals,
            )

        # Commande d'un workflow (argv liste construit par l'application), jamais de shell.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        with subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            # Mode binaire : on gère \r et \r\n nous-mêmes
            cwd=str(cwd) if cwd else None,
            env=proc_env,
            # shell=True JAMAIS
            **subprocess_windows_no_window_kwargs(),
        ) as proc:
            if signals is not None:
                signals._register_proc(proc)
            try:
                lines = self._pump_output(proc, progress_cb=progress_cb, signals=signals)

                proc.wait()

                # Si le processus a été tué par cancel() et qu'on sort de la boucle
                # parce que stdout s'est fermé (b"" retourné) avant la vérification
                if signals is not None and signals._cancel_event.is_set():
                    kill_process_tree(proc, timeout=0.2)
                    raise TaskCancelledError()

                # Borne la sortie retournée : ffmpeg peut produire >100K lignes
                # de progress sur un encodage long. On garde les dernières.
                _MAX_OUTPUT_LINES = 10000
                if len(lines) > _MAX_OUTPUT_LINES:
                    lines = lines[-_MAX_OUTPUT_LINES:]
                output = "\n".join(lines)

                if proc.returncode != 0:
                    raise CommandError(
                        cmd=cmd,
                        returncode=proc.returncode,
                        stderr=output[-2000:],
                    )

                return output
            finally:
                if signals is not None:
                    signals._unregister_proc(proc)

    @staticmethod
    def _pump_output(
        proc: subprocess.Popen,
        *,
        progress_cb: Callable[[str], None] | None,
        signals: TaskSignals | None,
    ) -> list[str]:
        """Lit stdout de ``proc`` ligne à ligne (``\r`` compris) jusqu'à sa fermeture."""
        lines: list[str] = []
        assert proc.stdout is not None

        buf: bytes = b""
        while chunk := proc.stdout.read(256):
            # Annulation : le processus a été tué par cancel(), read() retourne b""
            # ou on le tue ici si le signal arrive entre deux lectures.
            if signals is not None and signals._cancel_event.is_set():
                kill_process_tree(proc, timeout=0.2)
                raise TaskCancelledError()
            chunk_bytes: bytes
            if isinstance(chunk, str):
                chunk_bytes = chunk.encode("utf-8", errors="replace")
            else:
                chunk_bytes = bytes(chunk)
            # Normalise \r\n et \r solitaire en \n pour un split uniforme
            buf += chunk_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            *complete, buf = buf.split(b"\n")
            for raw in complete:
                stripped = decode_subprocess_output(raw).rstrip()
                lines.append(stripped)
                if progress_cb and stripped:
                    progress_cb(stripped)

        # Vide le tampon résiduel (dernière ligne sans \n terminal)
        if buf.strip():
            stripped = decode_subprocess_output(buf.strip())
            lines.append(stripped)
            if progress_cb and stripped:
                progress_cb(stripped)
        return lines

    # ------------------------------------------------------------------
    # Pipeline de processus (ex. décodage | muxiveo-rife | encodeur)
    # ------------------------------------------------------------------

    def _run_pipeline(
        self,
        cmd: PipelineCommand,
        *,
        cwd: Path | None,
        env: dict[str, str] | None,
        progress_cb: Callable[[str], None] | None,
        signals: TaskSignals | None,
    ) -> str:
        """
        Exécute les étages d'un ``PipelineCommand`` reliés par des pipes.

        La sortie du dernier étage (progression de l'encodeur) est lue comme
        dans ``_run_cmd`` ; stderr des étages amont est relayé préfixé du nom
        de l'outil. Un étage amont en échec fait échouer la commande même si
        l'encodeur a terminé proprement (flux tronqué).
        """
        stages = cmd.stages()
        procs: list[subprocess.Popen] = []
        tails: list[deque[str]] = []
        # ligne finale « done … » de chaque étage amont, gardée hors de la file bornée
        finals: list[list[str]] = []
        readers: list[threading.Thread] = []
        producer = None

        def _relay(stream, label: str, tail: deque[str], final: list[str]) -> None:
            for line in _stream_lines(stream):
                if _FFMPEG_STATS_RE.match(line):
                    # Avancement de FFmpeg (`-stats`) : jamais dans le diagnostic d'un échec.
                    if progress_cb:
                        progress_cb(line)
                    continue
                tail.append(line)
                if line.startswith("done "):
                    final[:] = [line]
                if progress_cb:
                    progress_cb(f"[{label}] {line}")
            stream.close()

        try:
            prev_stdout = None
            for index, stage in enumerate(stages):
                last = index == len(stages) - 1
                popen_kwargs = subprocess_windows_no_window_kwargs(include_stdin=prev_stdout is None)
                if prev_stdout is not None:
                    popen_kwargs["stdin"] = prev_stdout
                elif index == 0 and cmd.producer is not None:
                    popen_kwargs["stdin"] = subprocess.PIPE
                # Commande d'un workflow (argv liste construit par l'application), jamais de shell.
                # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
                proc = subprocess.Popen(
                    stage,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT if last else subprocess.PIPE,
                    cwd=str(cwd) if cwd else None,
                    env=env,
                    **popen_kwargs,
                )
                # Le parent ne garde pas l'extrémité lecture : l'étage amont
                # reçoit EPIPE si l'aval s'arrête.
                if prev_stdout is not None:
                    prev_stdout.close()
                procs.append(proc)
                if signals is not None:
                    signals._register_proc(proc)
                if not last:
                    prev_stdout = proc.stdout
                    tail: deque[str] = deque(maxlen=40)
                    final: list[str] = []
                    tails.append(tail)
                    finals.append(final)
                    reader = threading.Thread(
                        target=_relay,
                        args=(proc.stderr, Path(stage[0]).stem, tail, final),
                        daemon=True,
                    )
                    reader.start()
                    readers.append(reader)

            if cmd.producer is not None:
                assert procs[0].stdin is not None
                producer = cmd.producer.start(
                    procs[0].stdin, signals._cancel_event if signals is not None else threading.Event(),
                )
            last_proc = procs[-1]
            lines = self._pump_output(last_proc, progress_cb=progress_cb, signals=signals)
            last_proc.wait()
            stopped: set[int] = set()
            failed = last_proc.returncode != 0
            for index in reversed(range(len(procs) - 1)):
                # Aval en échec : un étage amont bloqué sur sa lecture (partage réseau) ne verrait jamais le tube fermé.
                try:
                    procs[index].wait(timeout=_FAILED_PIPELINE_GRACE_S if failed else None)
                except subprocess.TimeoutExpired:
                    kill_process_tree(procs[index], timeout=0.2)
                    stopped.add(index)
                failed = failed or procs[index].returncode != 0
            for reader in readers:
                reader.join(timeout=5)

            if signals is not None and signals._cancel_event.is_set():
                raise TaskCancelledError()

            if producer is not None:
                from core.fel.engine import FelCancelled
                producer.finish()
                if isinstance(producer.error, FelCancelled):
                    raise TaskCancelledError()
                producer.check_error()

            output = "\n".join(lines[-10000:])
            # Cause première : un étage tué par un pipe fermé (aval arrêté) ou
            # l'encodeur privé de flux (amont arrêté) n'est qu'une conséquence.
            def _diagnostic(tail: deque[str], final: list[str]) -> str:
                # marqueur de fin repris s'il est sorti de la file (diagnostics écrits après lui)
                lines = list(tail)
                return "\n".join(final + lines if final and final[0] not in lines else lines)

            results = [
                *((stage, 0 if index in stopped else proc.returncode, _diagnostic(tail, final))
                  for index, (stage, proc, tail, final) in enumerate(zip(stages[:-1], procs[:-1], tails, finals))),
                (stages[-1], last_proc.returncode, output[-2000:]),
            ]
            root = pipeline_root_failure(results)
            if root is None and progress_cb:
                for index in crashed_after_completion(results):
                    progress_cb(completed_crash_warning(stages[index], procs[index].returncode))
            if root == len(stages) - 1:
                upstream_tail = "\n".join(line for tail in tails for line in tail)
                raise CommandError(
                    cmd=stages[-1],
                    returncode=last_proc.returncode,
                    stderr=(upstream_tail + "\n" + output[-2000:]).strip(),
                )
            if root is not None:
                raise CommandError(
                    cmd=stages[root],
                    returncode=procs[root].returncode,
                    stderr="\n".join(tails[root]),
                )
            return output
        finally:
            if producer is not None:
                producer.cancel()
            for proc in procs:
                if proc.poll() is None:
                    kill_process_tree(proc, timeout=0.2)
                if signals is not None:
                    signals._unregister_proc(proc)
            if producer is not None:
                producer.finish()

    # ------------------------------------------------------------------
    # Variante pty pour outils à barre de progression (dovi_tool, hdr10plus_tool)
    # ------------------------------------------------------------------

    def _run_cmd_pty(
        self,
        cmd: list[str],
        *,
        cwd: Path | None,
        env: dict[str, str] | None,
        progress_cb: Callable[[str], None] | None,
        progress_pct_cb: Callable[[int], None] | None,
        signals: TaskSignals | None,
    ) -> str:
        """
        Exécute la commande sous un pseudo-terminal pour récupérer la
        progression des outils qui ne l'émettent qu'en TTY (dovi_tool,
        hdr10plus_tool).

        Le buffer est splitté sur \r ET \n (les barres rafraîchissent via \r).
        Les lignes contenant un pourcentage ne sont PAS transmises au
        progress_cb (log) ; elles alimentent progress_pct_cb (barre chiffrée)
        uniquement au changement de valeur.
        """
        import fcntl
        import pty
        import struct
        import termios

        master_fd, slave_fd = pty.openpty()
        # Taille de terminal : `indicatif` (dovi_tool / hdr10plus_tool) refuse
        # d'afficher la barre si winsize est nulle.
        try:
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 120, 0, 0))
        except OSError:
            pass
        # `indicatif` désactive aussi la barre quand TERM=dumb (lancement via
        # .desktop / distrobox-export / .app Finder) ou TERM absent.
        proc_env = dict(env) if env is not None else os.environ.copy()
        if proc_env.get("TERM", "dumb") in ("", "dumb"):
            proc_env["TERM"] = "xterm-256color"
        # Commande d'un workflow (argv liste construit par l'application) sur PTY, jamais de shell.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        proc = subprocess.Popen(
            cmd,
            stdout=slave_fd,
            stderr=slave_fd,
            stdin=subprocess.DEVNULL,
            cwd=str(cwd) if cwd else None,
            env=proc_env,
            close_fds=True,
        )
        os.close(slave_fd)

        if signals is not None:
            signals._register_proc(proc)

        lines: list[str] = []
        last_pct: int = -1
        buffer = ""
        try:
            while True:
                if signals is not None and signals._cancel_event.is_set():
                    proc.kill()
                    raise TaskCancelledError()
                try:
                    data = os.read(master_fd, 1024)
                except OSError:
                    break
                if not data:
                    break

                buffer += data.decode("utf-8", errors="replace")
                if "\r" not in buffer and "\n" not in buffer:
                    continue

                parts = re.split(r"[\r\n]+", buffer)
                buffer = parts[-1]
                for raw in parts[:-1]:
                    line = _ANSI_RE.sub("", raw).strip()
                    if not line:
                        continue
                    lines.append(line)

                    m = _PERCENT_RE.search(line)
                    if m:
                        try:
                            pct = int(m.group(1))
                        except ValueError:
                            pct = -1
                        if 0 <= pct <= 100 and pct != last_pct:
                            last_pct = pct
                            if progress_pct_cb:
                                progress_pct_cb(pct)
                            elif progress_cb:
                                # Pas de canal pct dédié → sentinel reconnu par
                                # le UI pour piloter la barre globale chiffrée.
                                progress_cb(f"{_PCT_SENTINEL}{pct}")
                        # Lignes de progression : pas de log (évite la saturation)
                        continue
                    if progress_cb:
                        progress_cb(line)

            # Tampon résiduel (le pty se ferme rarement sans \n final)
            if buffer.strip():
                line = _ANSI_RE.sub("", buffer).strip()
                lines.append(line)
                if not _PERCENT_RE.search(line) and progress_cb:
                    progress_cb(line)

            proc.wait()

            if signals is not None and signals._cancel_event.is_set():
                raise TaskCancelledError()

            _MAX_OUTPUT_LINES = 10000
            if len(lines) > _MAX_OUTPUT_LINES:
                lines = lines[-_MAX_OUTPUT_LINES:]
            output = "\n".join(lines)

            if proc.returncode != 0:
                raise CommandError(
                    cmd=cmd,
                    returncode=proc.returncode,
                    stderr=output[-2000:],
                )
            return output
        finally:
            try:
                os.close(master_fd)
            except OSError:
                pass
            if signals is not None:
                signals._unregister_proc(proc)
