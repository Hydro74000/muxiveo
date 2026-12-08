"""Lecture unique : un FFmpeg lecteur (``bluray:``) livre les octets de la playlist, Muxiveo les relaie à la passe.

Le lecteur écrit les octets bruts du clip tels que libbluray les présente (``-f data``) ; Muxiveo les découpe en
fenêtres d'unités alignées, les transmet à l'entrée standard de la passe et alimente, sur les mêmes octets, le
relevé indépendant. Les journaux des deux processus sont filtrés au fil de l'eau (mémoire bornée).
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
import io
import queue
import re
import subprocess
import sys
import threading
from typing import Any, Callable, Iterator

from core.bluray_p7.clip import EligibleClip
from core.bluray_p7.survey import WINDOW, StreamSurvey
from core.subprocess_utils import kill_process_tree, subprocess_windows_no_window_kwargs

#: Taille des paquets du lecteur ``-f data`` (octets) : découpe seulement, sans effet sur les octets livrés.
READER_PACKET_BYTES = 64 * 1024
#: Exemples gardés par clé (le décompte, lui, est exact : verdict calculé sur tout le journal).
_EXAMPLES = 3
#: Préfixe FFmpeg ``[contexte @ 0xadresse] [niveau] message`` (``-loglevel level+…``).
_PREFIX = re.compile(r"^\[(?P<context>[^\]@]+?) @ (?P<address>0x[0-9a-fA-F]+)\] \[(?P<level>\w+)\] (?P<message>.*)$")
#: Correction temporelle du démultiplexeur (décalage de toute l'entrée) : refus, quel que soit le flux.
_CORRECTION = re.compile(r"timestamp discontinuity", re.IGNORECASE)
#: Estimation de cadence du sondage, sans correction : ignorée.
_IGNORED = re.compile(r"DTS discontinuity in stream", re.IGNORECASE)
_CONTINUITY = re.compile(r"Continuity check failed for pid (\d+) expected (\d+) got (\d+)", re.IGNORECASE)
_TRANSPORT = re.compile(r"(TEI flag|transport error|corrupt (decoded )?frame|Invalid data found)", re.IGNORECASE)
#: « PES packet size mismatch » ne nomme pas son flux : le paquet rendu aussitôt par le même démultiplexeur porte
#: « Packet corrupt (stream = N » ; une seconde taille incohérente avant lui reste non attribuée.
_SIZE_MISMATCH = re.compile(r"PES packet size mismatch", re.IGNORECASE)
_CORRUPT = re.compile(r"Packet corrupt \(stream = (\d+)", re.IGNORECASE)
_MUXER = re.compile(r"(Non-monotonic DTS|non monotonically increasing dts|Application provided invalid|"
                    r"dropping|Discarding|Too many packets buffered|Timestamps are unset|"
                    r"did not produce proper pts|Failed to parse PGS)", re.IGNORECASE)
_UNSET = re.compile(r"Timestamps are unset in a packet for stream (\d+)", re.IGNORECASE)
_OUTPUT_STREAM = re.compile(r"(?:output stream|stream) #?(\d+):(\d+)", re.IGNORECASE)
#: Description de l'entrée MPEG-TS (seul format qui affiche ses identifiants) : ``Stream #0:2[0x1100]: Audio: dts``.
_INPUT_STREAM = re.compile(r"Stream #0:(\d+)\[0x([0-9a-f]+)\](?:\([^)]*\))?(?:, \d+, \d+/\d+)?: \w+: (\w+)")
#: Contexte d'un flux de sortie de fftools (``vost#0:1/copy``, ``aost#…``, ``sost#…``) : sortie et flux nommés.
_OUTPUT_CONTEXT = re.compile(r"^[avsdt]?ost#(\d+):(\d+)")
#: Tri préalable (texte en minuscules) : toute ligne retenue par un motif ci-dessus contient l'un de ces mots ; les
#: autres (l'essentiel du journal ``debug`` : centaines de milliers de lignes par film) ne coûtent qu'une recherche
#: de sous-chaînes, vingt fois moins qu'une expression régulière.
_KEYWORDS = (
    "continuity", "stream #0:", "[error]", "[fatal]", "pes packet size mismatch", "corrupt", "tei flag",
    "transport error", "invalid data found", "monoton", "application provided invalid", "dropping", "discarding",
    "too many packets buffered", "timestamps are unset", "did not produce proper pts", "failed to parse pgs",
)


def _relevant(line: str) -> bool:
    lowered = line.lower()
    for keyword in _KEYWORDS:
        if keyword in lowered:
            return True
    return False


@dataclass
class Diagnostics:
    """Journal filtré d'un processus : décompte exact par catégorie et par clé, quelques exemples par clé.

    Clés : ``correction`` → ``None`` ; ``continuity`` → (PID, attendu, reçu) ; ``transport`` → index démultiplexé
    ou ``None`` (non attribué) ;
    ``muxer`` → (muxeur, adresse, flux du muxeur ou ``None``, nature) ou (-1, sortie, flux, nature) quand le journal
    nomme ``sortie:flux`` ; ``error`` → ``None``. Aucun quota ne masque une ligne : chaque catégorie est comptée.
    """

    counts: dict[tuple[str, object], int] = field(default_factory=dict)
    examples: dict[tuple[str, object], list[str]] = field(default_factory=dict)
    lines: int = 0
    tail: deque[str] = field(default_factory=lambda: deque(maxlen=40))
    #: Flux de l'entrée tels que le processus les numérote : index → (PID, codec).
    input_streams: dict[int, tuple[int, str]] = field(default_factory=dict)
    _pending: dict[str, str] = field(default_factory=dict)

    def _add(self, category: str, key: object, line: str) -> None:
        slot = (category, key)
        self.counts[slot] = self.counts.get(slot, 0) + 1
        kept = self.examples.setdefault(slot, [])
        if len(kept) < _EXAMPLES:
            kept.append(line)

    def consume(self, line: str) -> None:
        self.lines += 1
        self.tail.append(line)
        if not _relevant(line):
            return
        match = _PREFIX.match(line)
        context, address, message = ((match.group("context"), match.group("address"), match.group("message"))
                                     if match else ("", "", line))
        if _IGNORED.search(message):
            return
        if found := _INPUT_STREAM.search(message):
            self.input_streams.setdefault(int(found.group(1)), (int(found.group(2), 16), found.group(3)))
        elif "[error]" in line or "[fatal]" in line:
            self._add("error", None, line)
        elif _CORRECTION.search(message):
            self._add("correction", None, line)
        elif found := _CONTINUITY.search(message):
            self._add("continuity", (int(found.group(1)), int(found.group(2)), int(found.group(3))), line)
        elif _SIZE_MISMATCH.search(message):
            previous = self._pending.pop(address, None)
            if previous is not None:
                self._add("transport", None, previous)
            self._pending[address] = line
        elif found := _CORRUPT.search(message):
            index = int(found.group(1))
            pending = self._pending.pop(address, None)
            if pending is not None:
                self._add("transport", index, pending)
            self._add("transport", index, line)
        elif _TRANSPORT.search(message):
            self._add("transport", None, line)
        elif _MUXER.search(message):
            nature = _MUXER.search(message)
            kind = nature.group(1).lower() if nature else ""
            named = _OUTPUT_STREAM.search(message) or _OUTPUT_CONTEXT.match(context)
            unset = _UNSET.search(message)
            muxer = context.rsplit("/", 1)[-1]
            if named:
                key: object = (-1, int(named.group(1)), int(named.group(2)), kind)
            else:
                key = (muxer, address, int(unset.group(1)) if unset else None, kind)
            self._add("muxer", key, line)

    def finish(self) -> None:
        """Taille incohérente jamais suivie de son paquet : flux inconnu, retenue comme perte non attribuée."""
        for line in self._pending.values():
            self._add("transport", None, line)
        self._pending.clear()

    def entries(self, category: str) -> list[tuple[object, int, list[str]]]:
        """(clé, décompte, exemples) de ``category``, dans l'ordre d'apparition."""
        return [(key, count, self.examples[(kind, key)]) for (kind, key), count in self.counts.items()
                if kind == category]

    def first(self, category: str) -> str | None:
        found = self.entries(category)
        return found[0][2][0] if found else None


def start_process(command: list[str], *, stdin: Any = subprocess.DEVNULL, stdout: Any = subprocess.DEVNULL,
                  bufsize: int = -1) -> subprocess.Popen:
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
        proc = subprocess.Popen(command, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, bufsize=bufsize,
                                **kwargs)  # nosec B603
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


def drain_stderr(proc: subprocess.Popen, diagnostics: Diagnostics) -> threading.Thread:
    """Fil qui vide ``stderr`` ligne à ligne dans ``diagnostics`` (un pipe plein bloquerait le processus).

    Pipe brut (``bufsize=0`` de la passe) : lu à travers un tampon, sinon ``readline`` lit octet par octet (journal
    ``debug`` de plusieurs centaines de Mo sur un film : autant d'appels système, au détriment du relais)."""
    stream = proc.stderr
    assert stream is not None
    if isinstance(stream, io.RawIOBase):
        stream = io.BufferedReader(stream, 1 << 16)

    def run() -> None:
        for raw in iter(stream.readline, b""):
            diagnostics.consume(raw.decode("utf-8", "replace").rstrip())

    thread = threading.Thread(target=run, name="bluray-stderr", daemon=True)
    thread.start()
    return thread


def close_process(proc: subprocess.Popen) -> None:
    """Processus terminé : pipes fermés et job Windows libéré."""
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass
    job = getattr(proc, "_muxiveo_job", None)
    if job is not None:
        try:
            job.close()
        except OSError:
            pass
        setattr(proc, "_muxiveo_job", None)


@contextmanager
def cancel_event(cancelled: Callable[[], bool] | None) -> Iterator[threading.Event | None]:
    """Événement levé dès que ``cancelled`` répond vrai (sondes à événement d'annulation), fil arrêté à la sortie."""
    if cancelled is None:
        yield None
        return
    event, done = threading.Event(), threading.Event()

    def poll() -> None:
        while not done.wait(0.1):
            if cancelled():
                event.set()
                return

    thread = threading.Thread(target=poll, name="bluray-cancel-poll", daemon=True)
    thread.start()
    try:
        yield event
    finally:
        done.set()
        thread.join()


def reader_command(ffmpeg: str, clip: EligibleClip) -> list[str]:
    """Octets bruts de la playlist tels que libbluray les livre (filtre aux bornes compris).

    Paquets de 64 Kio (``-raw_packet_size`` ; 1 Kio par défaut) : mêmes octets, un tiers de temps de calcul en moins
    pour le lecteur."""
    return [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "level+warning", "-playlist", str(clip.playlist_id),
        "-f", "data", "-raw_packet_size", str(READER_PACKET_BYTES), "-i", f"bluray:{clip.disc_root}", "-map", "0",
        "-c", "copy", "-f", "data", "pipe:1",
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
    #: Passe sortie avant la fin des octets (pipe rompu) : lecteur arrêté, lecture incomplète.
    pass_left_early: bool = False


#: Capacité demandée aux pipes lecteur → relais → passe (Linux ; plafond système ``fs/pipe-max-size``, 1 Mio par
#: défaut). Avec 64 Kio, chaque écriture vers la passe rend la main au système puis attend le GIL, tenu par le relevé :
#: ces reprises répétées ralentissaient la lecture d'un quart.
PIPE_BYTES = 1 << 20


def _widen_pipe(stream: Any) -> None:
    """Agrandit le pipe (Linux) ; ailleurs, ou refus du système, capacité par défaut conservée."""
    if sys.platform == "win32":
        return
    import fcntl

    setsize = getattr(fcntl, "F_SETPIPE_SZ", None)  # Linux seulement
    if setsize is None:
        return
    try:
        fcntl.fcntl(stream.fileno(), setsize, PIPE_BYTES)
    except (OSError, ValueError):
        pass


def _write_all(stream: Any, data: bytes | bytearray) -> None:
    """Écriture complète sur un pipe non tamponné (une écriture brute peut être partielle)."""
    view = memoryview(data)
    while view:
        written = stream.write(view)
        if written is None:
            raise BrokenPipeError("pipe de la passe fermé")
        view = view[written:]


def relay(
    reader_cmd: list[str], pass_cmd: list[str], survey: StreamSurvey, *,
    cancelled: Callable[[], bool] | None = None, on_progress: Callable[[int], None] | None = None,
) -> RelayResult:
    """Lit une seule fois les octets du lecteur, les transmet à la passe et au relevé (fenêtres alignées).

    Le relevé tourne dans son propre fil, nourri par une file bornée. Annulation et erreur du relevé arrêtent les deux
    processus, y compris pendant une lecture, une écriture ou l'attente de leur fin : la surveillance reste active
    jusqu'à la fin des deux.
    """
    reader_diag, pass_diag = Diagnostics(), Diagnostics()
    reader = start_process(reader_cmd, stdout=subprocess.PIPE)
    try:
        # Entrée non tamponnée : un octet compté comme livré a été reçu par le pipe de la passe.
        passe = start_process(pass_cmd, stdin=subprocess.PIPE, bufsize=0)
    except BaseException:
        kill_process_tree(reader)
        reader.wait()
        close_process(reader)
        raise
    assert reader.stdout is not None and passe.stdin is not None
    _widen_pipe(reader.stdout)
    _widen_pipe(passe.stdin)
    drains = [drain_stderr(reader, reader_diag), drain_stderr(passe, pass_diag)]
    windows: queue.Queue[bytearray | None] = queue.Queue(maxsize=8)
    failure: list[BaseException] = []
    stop = threading.Event()

    def halt() -> None:
        stop.set()
        survey.abandon()  # hachage en attente écarté, soumission bloquée réveillée
        kill_process_tree(reader, timeout=0.2)
        kill_process_tree(passe, timeout=0.2)

    def consume() -> None:
        try:
            while (window := windows.get()) is not None:
                if not stop.is_set():
                    survey.feed(window)
        except BaseException as exc:  # noqa: BLE001 — transmis au fil principal
            failure.append(exc)
            halt()
            while windows.get() is not None:
                pass

    scanner = threading.Thread(target=consume, name="bluray-survey", daemon=True)
    scanner.start()
    finished = threading.Event()
    feeding = threading.Event()
    feeding.set()
    early = threading.Event()

    def watch() -> None:
        # Un lecteur bloqué (disque lent, libbluray muet), une passe bloquée ou une attente de fin n'empêchent
        # jamais l'annulation ; une passe sortie pendant qu'on l'alimente arrête le lecteur.
        while not finished.wait(0.1):
            if cancelled is not None and cancelled():
                halt()
            elif survey.failed.is_set():  # empreinte impossible : inutile de lire plus loin
                halt()
            elif feeding.is_set() and passe.poll() is not None and not early.is_set():
                early.set()
                kill_process_tree(reader, timeout=0.2)

    watcher = threading.Thread(target=watch, name="bluray-relay-watch", daemon=True)
    watcher.start()
    source: Any = reader.stdout  # BufferedReader : ``readinto`` sans tampon intermédiaire pour les grandes lectures
    delivered = 0
    left_early = False
    close_failure: BaseException | None = None
    try:
        while not stop.is_set():
            # Chaque fenêtre est lue directement dans son propre tampon (aucune copie intermédiaire) ; le relevé la
            # garde telle quelle, elle n'est plus jamais modifiée.
            window = bytearray(WINDOW)
            view = memoryview(window)
            filled = 0
            while filled < WINDOW and (count := source.readinto(view[filled:])):
                filled += count
            view.release()
            if stop.is_set():
                break
            if filled == WINDOW:
                _write_all(passe.stdin, window)
                windows.put(window)
                delivered += WINDOW
                if on_progress is not None:
                    on_progress(delivered)
                continue
            if filled and not stop.is_set():
                # Fin du clip : une queue hors paquet entier est transmise telle quelle (le compte d'octets la refuse).
                del window[filled:]
                _write_all(passe.stdin, window)
                windows.put(window[:filled - filled % 192])
                delivered += filled
            break
    except BrokenPipeError:
        # Passe sortie avant la fin : le lecteur, dont plus personne ne vide la sortie, est arrêté.
        left_early = True
        kill_process_tree(reader, timeout=0.2)
    except BaseException:
        halt()
        raise
    finally:
        feeding.clear()
        windows.put(None)
        try:
            passe.stdin.close()
        except OSError:
            left_early = True
        reader_code = reader.wait()
        pass_code = passe.wait()
        scanner.join()
        for thread in drains:
            thread.join()
        reader_diag.finish()
        pass_diag.finish()
        close_process(reader)
        close_process(passe)
        try:
            survey.close()  # surveillance encore active : une annulation écarte le hachage restant
        except BaseException as exc:  # noqa: BLE001 — rendue après l'erreur d'origine du relevé
            close_failure = exc
        finally:
            finished.set()
            watcher.join()
    if failure:
        raise failure[0]
    if close_failure is not None:
        raise close_failure
    if cancelled is not None and cancelled():
        raise RelayCancelled()
    return RelayResult(delivered, reader_code, pass_code, reader_diag, pass_diag, left_early or early.is_set())
