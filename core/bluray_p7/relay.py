"""Lecture unique : un FFmpeg lecteur (``bluray:``) livre les octets de la playlist, Muxiveo les relaie à la passe.

Le lecteur écrit les octets bruts du clip tels que libbluray les présente (``-f data``) ; Muxiveo les découpe en
fenêtres d'unités alignées, les transmet à l'entrée standard de la passe et alimente, sur les mêmes octets, le
relevé indépendant. Les journaux des deux processus sont filtrés au fil de l'eau (mémoire bornée).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import queue
import re
import subprocess
import sys
import threading
from typing import Any, BinaryIO, Callable

from core.bluray_p7.clip import EligibleClip
from core.bluray_p7.survey import WINDOW, StreamSurvey
from core.subprocess_utils import kill_process_tree, subprocess_windows_no_window_kwargs

#: Lignes « debug » du démultiplexeur gardées par motif (le reste est compté puis oublié).
_MAX_KEPT = 200
#: Correction temporelle du démultiplexeur (avertissement d'une piste démarrée, correction inter-flux) : refus.
_CORRECTION = re.compile(r"timestamp discontinuity", re.IGNORECASE)
_STREAM_ID = re.compile(r"stream id=(\d+)", re.IGNORECASE)
#: Estimation de cadence du sondage, sans correction : ignorée.
_IGNORED = re.compile(r"DTS discontinuity in stream", re.IGNORECASE)
_CONTINUITY = re.compile(r"Continuity check failed for pid (\d+)", re.IGNORECASE)
#: « PES packet size mismatch » ne nomme pas son flux : il marque le paquet, que « Packet corrupt » nomme ensuite.
_SIZE_MISMATCH = re.compile(r"PES packet size mismatch", re.IGNORECASE)
_CORRUPT = re.compile(r"Packet corrupt \(stream = (\d+)", re.IGNORECASE)
_TRANSPORT = re.compile(r"(transport error|corrupt (decoded )?frame|Invalid data found)", re.IGNORECASE)
_MUXER = re.compile(r"(Non-monotonic DTS|non monotonically increasing dts|Application provided invalid|"
                    r"dropping|Discarding|Too many packets buffered|Timestamps are unset|"
                    r"did not produce proper pts)", re.IGNORECASE)
#: « Timestamps are unset in a packet for stream N » : flux N du muxeur qui l'émet (fichier non nommé).
_UNSET = re.compile(r"Timestamps are unset in a packet for stream (\d+)", re.IGNORECASE)
_OUTPUT_STREAM = re.compile(r"(?:output stream|stream) (\d+):(\d+)", re.IGNORECASE)


@dataclass
class Diagnostics:
    """Journal filtré d'un processus, chaque ligne rattachée à son flux quand le journal le nomme.

    ``corrections`` : (PID ou ``None`` pour une correction inter-flux, ligne) ; ``continuity`` : (PID, ligne) ;
    ``transport`` : (index démultiplexé ou ``None``, ligne) ; ``muxer`` : ((sortie, flux) ou ``None``, ligne).
    """

    corrections: list[tuple[int | None, str]] = field(default_factory=list)
    continuity: list[tuple[int, str]] = field(default_factory=list)
    transport: list[tuple[int | None, str]] = field(default_factory=list)
    muxer: list[tuple[tuple[int, int] | None, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    lines: int = 0
    tail: deque[str] = field(default_factory=lambda: deque(maxlen=40))
    _mismatch: list[str] = field(default_factory=list)

    def consume(self, line: str) -> None:
        self.lines += 1
        self.tail.append(line)
        if _IGNORED.search(line):
            return
        if _CORRECTION.search(line):
            match = _STREAM_ID.search(line)
            _keep(self.corrections, (int(match.group(1)) if match else None, line))
        elif match := _CONTINUITY.search(line):
            _keep(self.continuity, (int(match.group(1)), line))
        elif _SIZE_MISMATCH.search(line):
            self._mismatch.append(line)
        elif match := _CORRUPT.search(line):
            index = int(match.group(1))
            for pending in self._mismatch:
                _keep(self.transport, (index, pending))
            self._mismatch.clear()
            _keep(self.transport, (index, line))
        elif _TRANSPORT.search(line):
            _keep(self.transport, (None, line))
        elif _MUXER.search(line):
            match = _OUTPUT_STREAM.search(line)
            unset = _UNSET.search(line)
            if match:
                target: tuple[int, int] | None = (int(match.group(1)), int(match.group(2)))
            elif unset:
                target = (-1, int(unset.group(1)))
            else:
                target = None
            _keep(self.muxer, (target, line))
        elif "[error]" in line or "[fatal]" in line:
            _keep(self.errors, line)

    def finish(self) -> None:
        """Taille de PES incohérente jamais rattachée à un paquet : flux inconnu, retenue comme perte."""
        for pending in self._mismatch:
            _keep(self.transport, (None, pending))
        self._mismatch.clear()


def _keep(target: list, entry: object) -> None:
    if len(target) < _MAX_KEPT:
        target.append(entry)


def start_process(command: list[str], *, stdin: Any = subprocess.DEVNULL, stdout: Any = subprocess.DEVNULL
                  ) -> subprocess.Popen:
    """Processus dans son propre groupe (POSIX) ou job (Windows) : arbre tué d'un coup."""
    kwargs: dict[str, Any] = dict(subprocess_windows_no_window_kwargs(include_stdin=False))
    job = None
    if sys.platform == "win32":
        from core.windows_process_job import WindowsProcessJob

        job = WindowsProcessJob()
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | 0x4  # CREATE_SUSPENDED
    else:
        kwargs["start_new_session"] = True
    try:
        # Commande construite par Muxiveo (argv), sans interprétation shell.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        proc = subprocess.Popen(command, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, **kwargs)  # nosec B603
    except BaseException:
        if job is not None:
            job.close()
        raise
    if job is not None:
        try:
            job.attach_and_resume(int(getattr(proc, "_handle")), proc.pid)
            setattr(proc, "_muxiveo_job", job)
        except BaseException:
            proc.kill()
            proc.wait()
            job.close()
            raise
    else:
        proc._muxiveo_process_group = proc.pid  # type: ignore[attr-defined]
    return proc


def _drain(stream: BinaryIO, diagnostics: Diagnostics) -> None:
    for raw in iter(stream.readline, b""):
        diagnostics.consume(raw.decode("utf-8", "replace").rstrip())


def reader_command(ffmpeg: str, clip: EligibleClip) -> list[str]:
    """Octets bruts de la playlist tels que libbluray les livre (filtre aux bornes compris)."""
    return [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "level+warning", "-playlist", str(clip.playlist_id),
        "-f", "data", "-i", f"bluray:{clip.disc_root}", "-map", "0", "-c", "copy", "-f", "data", "pipe:1",
    ]


class RelayCancelled(Exception):
    """Lecture unique interrompue à la demande de l'utilisateur."""


@dataclass
class RelayResult:
    delivered_bytes: int
    reader_code: int
    pass_code: int
    reader: Diagnostics
    passe: Diagnostics


def relay(
    reader_cmd: list[str], pass_cmd: list[str], survey: StreamSurvey, *,
    cancelled: Callable[[], bool] | None = None, on_progress: Callable[[int], None] | None = None,
) -> RelayResult:
    """Lit une seule fois les octets du lecteur, les transmet à la passe et au relevé (fenêtres alignées).

    Le relevé tourne dans son propre fil, nourri par une file bornée ; toute erreur arrête les deux processus.
    """
    reader_diag, pass_diag = Diagnostics(), Diagnostics()
    reader = start_process(reader_cmd, stdout=subprocess.PIPE)
    try:
        passe = start_process(pass_cmd, stdin=subprocess.PIPE)
    except BaseException:
        kill_process_tree(reader)
        reader.wait()
        raise
    assert reader.stdout is not None and reader.stderr is not None
    assert passe.stdin is not None and passe.stderr is not None
    drains = [threading.Thread(target=_drain, args=(proc.stderr, diag), daemon=True)
              for proc, diag in ((reader, reader_diag), (passe, pass_diag))]
    for thread in drains:
        thread.start()
    windows: queue.Queue[bytes | None] = queue.Queue(maxsize=8)
    failure: list[BaseException] = []

    def consume() -> None:
        try:
            while (window := windows.get()) is not None:
                survey.feed(window)
        except BaseException as exc:  # noqa: BLE001 — transmis au fil principal
            failure.append(exc)
            while windows.get() is not None:
                pass

    scanner = threading.Thread(target=consume, name="bluray-survey", daemon=True)
    scanner.start()
    stop_watch = threading.Event()

    def watch() -> None:
        # Un lecteur bloqué (disque lent, libbluray muet) n'empêche jamais l'annulation.
        while not stop_watch.wait(0.1):
            if cancelled is not None and cancelled():
                kill_process_tree(reader, timeout=0.2)
                kill_process_tree(passe, timeout=0.2)
                return

    watcher = threading.Thread(target=watch, name="bluray-relay-cancel", daemon=True)
    watcher.start()
    delivered = 0
    pending = bytearray()
    interrupted = False
    try:
        while True:
            if cancelled is not None and cancelled():
                interrupted = True
                break
            if failure:
                break
            chunk = reader.stdout.read1(4 * 1024 * 1024) if hasattr(reader.stdout, "read1") else \
                reader.stdout.read(4 * 1024 * 1024)
            if not chunk:
                break
            pending += chunk
            while len(pending) >= WINDOW:
                window = bytes(pending[:WINDOW])
                del pending[:WINDOW]
                passe.stdin.write(window)
                windows.put(window)
                delivered += len(window)
                if on_progress is not None:
                    on_progress(delivered)
        if pending and not interrupted and not failure:
            # Fin du clip : une queue hors paquet entier est transmise telle quelle (le compte d'octets la refuse).
            window = bytes(pending)
            passe.stdin.write(window)
            windows.put(window[:len(window) - len(window) % 192])
            delivered += len(window)
    except BrokenPipeError:
        pass  # passe arrêtée : son code et son journal disent pourquoi
    except BaseException:
        interrupted = True
        raise
    finally:
        stop_watch.set()
        watcher.join()
        if cancelled is not None and cancelled():
            interrupted = True
        windows.put(None)
        scanner.join()
        if interrupted or failure:
            kill_process_tree(reader)
            kill_process_tree(passe)
        try:
            passe.stdin.close()
        except OSError:
            pass
        reader_code = reader.wait()
        pass_code = passe.wait()
        for thread in drains:
            thread.join()
        reader_diag.finish()
        pass_diag.finish()
        reader.stdout.close()
        survey.close()
    if failure:
        raise failure[0]
    if interrupted:
        raise RelayCancelled()
    return RelayResult(delivered, reader_code, pass_code, reader_diag, pass_diag)
