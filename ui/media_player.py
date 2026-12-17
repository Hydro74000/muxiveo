"""
ui/media_player.py — Lecture audio : Qt Multimedia sans écriture sur la console, sinon ffplay.

Le moteur FFmpeg de Qt Multimedia laisse libav écrire sur stderr (description
de chaque fichier ouvert, avertissements) et annonce sa version au chargement :
ces lignes atterrissent dans le terminal qui a lancé l'application. Les erreurs
de lecture restent signalées par ``QMediaPlayer.errorOccurred``.
"""

from __future__ import annotations

import ctypes
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import IO, TYPE_CHECKING, cast

from PySide6.QtCore import QElapsedTimer, QLoggingCategory, QObject, QTimer, QUrl, Signal

from core.i18n import translate_text
from core.subprocess_utils import subprocess_windows_no_window_kwargs

if TYPE_CHECKING:
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

# AV_LOG_QUIET (libavutil/log.h).
_AV_LOG_QUIET = -8
# Emplacements de libavutil dans les paquets PySide6 (Linux, macOS, Windows).
_PYSIDE_LIBAVUTIL_PATTERNS = ("Qt/lib/libavutil.so.*", "Qt/lib/libavutil.*.dylib", "avutil-*.dll")


def create_media_player(parent: QObject) -> tuple[QMediaPlayer, QAudioOutput]:
    """Crée un lecteur audio dont le moteur FFmpeg n'écrit rien sur la console."""
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

    # Avant le chargement du plugin ; QT_LOGGING_RULES garde la priorité.
    QLoggingCategory.setFilterRules("qt.multimedia.*.info=false\nqt.multimedia.*.warning=false")
    player = QMediaPlayer(parent)
    audio_output = QAudioOutput(parent)
    player.setAudioOutput(audio_output)
    _silence_libav()
    return player, audio_output


class ExcerptPlayer(QObject):
    """Extrait audio lu par Qt Multimedia ; sans lui, par ffplay (audio seul, position donnée par l'horloge depuis le
    lancement : ``approximate``)."""

    #: Position de lecture (ms depuis le début de l'extrait), toutes les 40 ms.
    position_changed = Signal(float)
    finished = Signal()
    failed = Signal(str)

    _TICK_MS = 40

    def __init__(self, parent: QObject, ffmpeg: str) -> None:
        super().__init__(parent)
        self._ffmpeg = ffmpeg
        self._player: QMediaPlayer | None = None
        self._output: QAudioOutput | None = None
        self._process: subprocess.Popen | None = None
        self._stderr: IO[bytes] | None = None
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setInterval(self._TICK_MS)
        self._timer.timeout.connect(self._tick)

    @property
    def approximate(self) -> bool:
        """Lecture externe en cours : instant estimé."""
        return self._process is not None

    def play(self, path: Path, video_sink: QObject | None = None) -> None:
        """Lit ``path`` ; ``video_sink`` (``QVideoSink``) reçoit les images d'un extrait vidéo (ffplay : son seul)."""
        self.stop()
        try:
            if self._player is None:
                self._player, self._output = create_media_player(self)
                self._player.mediaStatusChanged.connect(self._on_status)
                self._player.errorOccurred.connect(self._on_error)
        except (ImportError, RuntimeError):
            self._play_outside(path)
            return
        if not self._player.isAvailable():  # Qt Multimedia livré sans moteur de lecture
            self._play_outside(path)
            return
        self._player.setVideoOutput(cast(QObject, video_sink))  # None : aucune sortie vidéo
        self._player.setSource(QUrl.fromLocalFile(str(path)))
        self._player.play()
        self._timer.start()

    def _play_outside(self, path: Path) -> None:
        ffmpeg = shutil.which(self._ffmpeg)
        beside = Path(ffmpeg).with_name("ffplay" + Path(ffmpeg).suffix) if ffmpeg else None
        program = str(beside) if beside is not None and beside.is_file() else shutil.which("ffplay")
        if program is None:
            self.failed.emit(translate_text("Lecture impossible : ni Qt Multimedia ni ffplay."))
            return
        try:
            # Erreurs gardées hors de la console : motif d'un arrêt en échec.
            self._stderr = tempfile.TemporaryFile()
            # nosemgrep
            self._process = subprocess.Popen(  # nosec B603
                [program, "-nodisp", "-autoexit", "-loglevel", "error", str(path)],
                stdout=subprocess.DEVNULL, stderr=self._stderr, **subprocess_windows_no_window_kwargs(),
            )
        except OSError as exc:
            self._close_stderr()
            self.failed.emit(str(exc))
            return
        self._clock.start()
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()
        if self._player is not None:
            self._player.stop()
        process, self._process = self._process, None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        self._close_stderr()

    def _close_stderr(self) -> str:
        """Fin des erreurs de ffplay (dernières lignes), fichier fermé."""
        stream, self._stderr = self._stderr, None
        if stream is None:
            return ""
        try:
            stream.seek(0)
            lines = stream.read().decode("utf-8", errors="replace").strip().splitlines()
        except OSError:
            lines = []
        finally:
            stream.close()
        return " ".join(line.strip() for line in lines[-3:])

    def release(self) -> None:
        """Arrêt définitif, fichier lu libéré."""
        self.stop()
        if self._player is not None:
            self._player.setSource(QUrl())

    def _tick(self) -> None:
        if self._process is None:
            if self._player is not None:
                self.position_changed.emit(float(self._player.position()))
        elif self._process.poll() is None:
            self.position_changed.emit(float(self._clock.elapsed()))
        else:
            self._timer.stop()
            code, self._process = self._process.returncode, None
            message = self._close_stderr()
            if code:
                self.failed.emit(message or translate_text("ffplay s'est arrêté (code {code}).", code=code))
            else:
                self.finished.emit()

    def _on_status(self, status: object) -> None:
        from PySide6.QtMultimedia import QMediaPlayer

        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._timer.stop()
            self.finished.emit()

    def _on_error(self, _error: object, message: str) -> None:
        if message:
            self.stop()
            self.failed.emit(message)


def _silence_libav() -> None:
    """Coupe le journal de la libavutil chargée par le plugin FFmpeg de Qt."""
    for path in _libavutil_candidates():
        try:
            ctypes.CDLL(str(path)).av_log_set_level(_AV_LOG_QUIET)
        except (OSError, AttributeError):
            continue
        return


def _libavutil_candidates() -> list[Path]:
    """libavutil réellement chargée (Linux), sinon celle livrée avec PySide6."""
    found: list[Path] = []
    if sys.platform.startswith("linux"):
        try:
            maps = Path("/proc/self/maps").read_text(encoding="utf-8", errors="replace")
        except OSError:
            maps = ""
        for line in maps.splitlines():
            name = line.rsplit(None, 1)[-1] if line.strip() else ""
            if "/libavutil.so" in name and Path(name) not in found:
                found.append(Path(name))
    try:
        import PySide6

        root = Path(PySide6.__file__).parent
    except (ImportError, TypeError):
        return found
    for pattern in _PYSIDE_LIBAVUTIL_PATTERNS:
        found.extend(path for path in sorted(root.glob(pattern)) if path not in found)
    return found
