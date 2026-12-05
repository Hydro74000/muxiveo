"""
core/workflows/remux_timeline_sync.py — utilitaire de synchronisation timeline
pour le remux FFmpeg multi-source.

But:
    - isoler les flux audio/sous-titres "étrangers" (hors source vidéo primaire),
    - les normaliser en entrées mono-flux dédiées,
    - faciliter un mux final plus stable côté seeking (Plex/clients DASH/HLS).
"""

from __future__ import annotations

import math
import os
import mmap
import subprocess
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol, Sequence

from core.runner import TaskCancelledError
from core.subprocess_utils import (
    kill_process_tree, run_probe, subprocess_text_kwargs, subprocess_windows_no_window_kwargs,
    watch_process_cancellation,
)
from core.bluray import append_ffmpeg_input_args
from core.workflows.common.ffmpeg_runtime import cli_path as _cli_path
from core.workflows.common.ffmpeg_runtime import matroska_output_args
from core.workflows.remux_models import RemuxError, SourceInput


#: Codecs absents des tables NUT : FFmpeg 9 refuse leur en-tête (« No codec tag »), Matroska les porte.
_NUT_UNSUPPORTED_CODECS = frozenset({"truehd", "mlp"})


def _live_container(mapped: object) -> str:
    """Conteneur du tuyau temps réel : NUT (historique, PCM gros-boutiste compris), Matroska pour TrueHD / MLP."""
    track = getattr(mapped, "track", None)
    codec = str(getattr(track, "orig_codec", "") or getattr(track, "codec", "") or "").strip().lower()
    return "matroska" if codec in _NUT_UNSUPPORTED_CODECS else "nut"


def _input_args(path: Path | str) -> list[str]:
    """Entrée FFmpeg d'une source : playlist Blu-ray par ``-playlist N -i bluray:``, sinon ``-i``."""
    args: list[str] = []
    append_ffmpeg_input_args(args, path, cli_path=_cli_path)
    return args


#: Constante isolée pour aiguillage Windows. Les tests doivent monkeypatcher
#: ``core.workflows.remux_timeline_sync._IS_WINDOWS`` plutôt que ``os.name`` :
#: modifier ``os.name`` fuit globalement et fait planter ``pathlib.Path()``
#: (dispatch ``WindowsPath`` sur Linux en Python ≤ 3.12).
_IS_WINDOWS: bool = os.name == "nt"


def _make_safe_close_fd(fd: int) -> Callable[[], None]:
    """Crée une callback fermant un FD POSIX, sans capturer 'self'."""
    def _close() -> None:
        try:
            os.close(fd)
        except (OSError, ValueError):
            pass
    return _close


class _TrackLike(Protocol):
    @property
    def track_type(self) -> str:
        ...


class MappedTrackLike(Protocol):
    @property
    def source_file_index(self) -> int:
        ...

    @property
    def stream_index(self) -> int:
        ...

    @property
    def track(self) -> _TrackLike:
        ...


@dataclass(frozen=True)
class SyncPreparedInput:
    key: tuple[int, int, str]  # (source_file_index, stream_index, track_type)
    path: Path | str
    input_idx: int
    container_format: str = "matroska"  # "nut" (FIFO POSIX, sauf TrueHD/MLP) ; pipe nommé, fichier : Matroska
    #: Origine que FFmpeg retirera du fichier au muxage final (sous-titre extrait seul : premier événement
    #: tardif d'un PGS), rétablie par ``-itsoffset`` ; 0 si FFmpeg n'en retire aucune.
    input_offset_s: float = 0.0


@dataclass
class LiveSyncSession:
    inputs: list[SyncPreparedInput]
    processes: list[subprocess.Popen]
    fifo_paths: list[Path] = field(default_factory=list)
    named_pipe_paths: list[str] = field(default_factory=list)
    _cleanup_callbacks: list[Callable[[], None]] = field(default_factory=list)
    _threads: list[threading.Thread] = field(default_factory=list)
    _closed: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True

        for callback in self._cleanup_callbacks:
            try:
                callback()
            except Exception:
                pass
        for proc in self.processes:
            try:
                kill_process_tree(proc, timeout=0.2)
            except Exception:
                pass
        for thread in self._threads:
            try:
                thread.join(timeout=0.2)
            except Exception:
                pass
        for fifo in self.fifo_paths:
            try:
                fifo.unlink(missing_ok=True)
            except Exception:
                pass


class LiveSyncNotSupportedError(RemuxError):
    """Le mode live FIFO n'est pas disponible sur la plateforme courante."""


@dataclass(frozen=True)
class TimelineSyncPrepareResult:
    prepared_inputs: list[SyncPreparedInput]
    live_session: LiveSyncSession | None = None


class TimelineSyncFallbackHelper:
    """
    Orchestration partagée du sync timeline :
      1) live FIFO / named pipe
      2) fallback fichier temporaire dans le dossier de travail
    """

    def __init__(
        self,
        *,
        syncer: "FfmpegTimelineSync",
        work_dir: Path,
        ram_dir: Path | None = None,
        log_cb: Callable[[str], None] | None = None,
    ) -> None:
        self._syncer = syncer
        self._work_dir = work_dir
        # ram_dir est conservé pour compatibilité ; le fallback utilise le workspace.
        self._log = log_cb or (lambda _: None)

    @staticmethod
    def default_ram_dir() -> Path | None:
        """Le fallback de pistes complètes n'utilise plus automatiquement tmpfs."""
        return None

    def prepare(
        self,
        *,
        mapped_tracks: Sequence[MappedTrackLike],
        sources: Sequence[SourceInput],
        base_input_idx: int,
        allow_live: bool = True,
        cancel_cb: Callable[[], bool] | None = None,
    ) -> TimelineSyncPrepareResult:
        """
        Stratégie hybride :
        - Audio étranger  → live FIFO (NUT, Matroska pour TrueHD/MLP).
        - Subtitle étranger → toujours fallback fichier.
        Les deux groupes sont combinés en respectant l'ordre d'apparition dans mapped_tracks.
        """
        # Identifier les pistes étrangères (hors source vidéo primaire)
        source_by_index = {src.file_index: src for src in sources}
        foreign_keys: set[tuple[int, int, str]] = set(
            FfmpegTimelineSync._collect_foreign_targets(
                mapped_tracks=mapped_tracks,
                source_by_index=source_by_index,
                cancel_cb=cancel_cb,
            )
        )

        # Quand on ne peut pas identifier de pistes étrangères (pas de vidéo primaire,
        # ou sources vides) → déléguer tout au syncer sans filtrer par type.
        if not foreign_keys:
            return self._prepare_unified(
                mapped_tracks=mapped_tracks,
                sources=sources,
                base_input_idx=base_input_idx,
                allow_live=allow_live,
                cancel_cb=cancel_cb,
            )

        audio_tracks = [
            mt for mt in mapped_tracks
            if mt.track.track_type == "audio"
            and (mt.source_file_index, mt.stream_index, mt.track.track_type) in foreign_keys
        ]
        subtitle_tracks = [
            mt for mt in mapped_tracks
            if mt.track.track_type == "subtitle"
            and (mt.source_file_index, mt.stream_index, mt.track.track_type) in foreign_keys
        ]

        live_session: LiveSyncSession | None = None
        live_prepared: list[SyncPreparedInput] = []

        # Audio étranger : live FIFO si autorisé
        if allow_live:
            try:
                live_session = self._syncer.start_live_demux_session(
                    mapped_tracks=audio_tracks,
                    sources=sources,
                    tmp_dir=self._work_dir,
                    base_input_idx=base_input_idx,
                    cancel_cb=cancel_cb,
                )
                live_prepared = live_session.inputs
            except TaskCancelledError:
                raise
            except Exception as exc:
                self._log(f"Sync live audio indisponible ({exc}); fallback fichier dans le dossier de travail.")

        # Subtitle étranger : toujours fallback fichier
        # Audio étranger aussi en fallback si le live a échoué
        fallback_tracks: list[MappedTrackLike] = (
            ([] if live_prepared else list(audio_tracks)) + list(subtitle_tracks)
        )
        file_prepared: list[SyncPreparedInput] = []
        if fallback_tracks:
            file_prepared = self._prepare_fallback(
                mapped_tracks=fallback_tracks,
                sources=sources,
                base_input_idx=base_input_idx + len(live_prepared),
                cancel_cb=cancel_cb,
            )

        prepared = live_prepared + file_prepared
        return TimelineSyncPrepareResult(prepared_inputs=prepared, live_session=live_session)

    def _prepare_unified(
        self,
        *,
        mapped_tracks: Sequence[MappedTrackLike],
        sources: Sequence[SourceInput],
        base_input_idx: int,
        allow_live: bool,
        cancel_cb: Callable[[], bool] | None,
    ) -> TimelineSyncPrepareResult:
        """Délégation sans filtrage par type — utilisé quand sources est vide."""
        live_session: LiveSyncSession | None = None
        prepared: list[SyncPreparedInput] = []
        if allow_live:
            try:
                live_session = self._syncer.start_live_demux_session(
                    mapped_tracks=mapped_tracks,
                    sources=sources,
                    tmp_dir=self._work_dir,
                    base_input_idx=base_input_idx,
                    cancel_cb=cancel_cb,
                )
                prepared = live_session.inputs
            except TaskCancelledError:
                raise
            except Exception as exc:
                self._log(f"Sync live indisponible ({exc}); fallback fichier dans le dossier de travail.")
        if not prepared:
            prepared = self._prepare_fallback(
                mapped_tracks=mapped_tracks,
                sources=sources,
                base_input_idx=base_input_idx,
                cancel_cb=cancel_cb,
            )
        return TimelineSyncPrepareResult(prepared_inputs=prepared, live_session=live_session)

    def _prepare_fallback(
        self,
        *,
        mapped_tracks: Sequence[MappedTrackLike],
        sources: Sequence[SourceInput],
        base_input_idx: int,
        cancel_cb: Callable[[], bool] | None = None,
    ) -> list[SyncPreparedInput]:
        # Les pistes peuvent représenter des Go. Un mmap ne borne pas la RAM,
        # surtout sur tmpfs ; écrire directement dans le workspace choisi.
        prepared = self._syncer.prepare_from_mapped_tracks(
            mapped_tracks=mapped_tracks,
            sources=sources,
            tmp_dir=self._work_dir,
            base_input_idx=base_input_idx,
            cancel_cb=cancel_cb,
        )
        self._log("Sync fallback fichier utilisé (dossier de travail).")
        return prepared


class FfmpegTimelineSync:
    """
    Prépare des entrées normalisées pour les flux multi-source à risque.
    """

    def __init__(
        self,
        *,
        ffmpeg_bin: str,
        ffmpeg_thread_args: Sequence[str] | None = None,
        log_cb: Callable[[str], None] | None = None,
        ffprobe_bin: str | None = None,
    ) -> None:
        self._ffmpeg = ffmpeg_bin
        self._thread_args = list(ffmpeg_thread_args or [])
        self._log = log_cb or (lambda _: None)
        ffmpeg_path = Path(ffmpeg_bin)
        # Voisin de FFmpeg, nommé ffprobe (ffprobe.exe sous Windows) ; un suffixe de version (ffmpeg-7.1) n'en
        # est pas une extension.
        extension = ".exe" if ffmpeg_path.suffix.lower() == ".exe" else ""
        self._ffprobe = ffprobe_bin or (str(ffmpeg_path.with_name("ffprobe" + extension))
                                        if ffmpeg_path.parent != Path(".") else "ffprobe")

    def _removed_origin(self, path: Path | str) -> float:
        """``start_time`` que FFmpeg retirera de ce fichier en entrée (0 si aucun ou illisible).

        Un sous-titre extrait seul garde sa place dans le fichier ; selon le codec, FFmpeg le ramène pourtant
        à zéro à la relecture (PGS : premier événement tardif retiré).
        """
        try:
            result = run_probe([self._ffprobe, "-v", "error", "-show_entries", "format=start_time", "-of", "csv=p=0",
                                _cli_path(Path(path))], timeout=30)
            value = float(str(result.stdout or "").strip())
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return 0.0
        return value if math.isfinite(value) and value > 0 else 0.0

    def prepare_from_mapped_tracks(
        self,
        *,
        mapped_tracks: Sequence[MappedTrackLike],
        sources: Sequence[SourceInput],
        tmp_dir: Path,
        base_input_idx: int,
        cancel_cb: Callable[[], bool] | None = None,
    ) -> list[SyncPreparedInput]:
        source_by_index = {src.file_index: src for src in sources}
        ordered_keys = self._collect_foreign_targets(
            mapped_tracks=mapped_tracks,
            source_by_index=source_by_index,
            cancel_cb=cancel_cb,
        )
        dedup: dict[tuple[int, int, str], Path] = {}

        for key in ordered_keys:
            src_file_index, stream_index, track_type = key
            src = source_by_index[src_file_index]
            ext = ".mka" if track_type == "audio" else ".mks"
            out_name = f"sync_f{src_file_index}_s{stream_index}_{track_type}{ext}"
            out_path = self._unique_path(tmp_dir, out_name)
            self._extract_stream(source=src.path, stream_index=stream_index, destination=out_path)
            dedup[key] = out_path

        prepared: list[SyncPreparedInput] = []
        for i, key in enumerate(ordered_keys):
            prepared.append(
                SyncPreparedInput(
                    key=key,
                    path=dedup[key],
                    input_idx=base_input_idx + i,
                    input_offset_s=self._removed_origin(dedup[key]) if key[2] == "subtitle" else 0.0,
                )
            )

        if prepared:
            self._log(
                "Timeline sync (multi-source):"
                f"{len(prepared)} flux normalisé(s) avant remux final."
            )

        return prepared

    def prepare_from_mapped_tracks_mmap(
        self,
        *,
        mapped_tracks: Sequence[MappedTrackLike],
        sources: Sequence[SourceInput],
        tmp_dir: Path,
        base_input_idx: int,
        cancel_cb: Callable[[], bool] | None = None,
    ) -> list[SyncPreparedInput]:
        """
        Fallback Windows: normalisation via bridge memory-mapped file.
        On reste en mode intermédiaire disque, mais l'écriture se fait via mmap.
        """
        source_by_index = {src.file_index: src for src in sources}
        ordered_keys = self._collect_foreign_targets(
            mapped_tracks=mapped_tracks,
            source_by_index=source_by_index,
            cancel_cb=cancel_cb,
        )
        outputs: dict[tuple[int, int, str], Path] = {}

        for key in ordered_keys:
            if cancel_cb is not None and cancel_cb():
                raise TaskCancelledError()
            src_file_index, stream_index, track_type = key
            src = source_by_index[src_file_index]
            ext = ".mka" if track_type == "audio" else ".mks"
            out_name = f"sync_mmap_f{src_file_index}_s{stream_index}_{track_type}{ext}"
            out_path = self._unique_path(tmp_dir, out_name)
            self._extract_stream_via_mmap(
                source=src.path,
                stream_index=stream_index,
                destination=out_path,
                cancel_cb=cancel_cb,
            )
            outputs[key] = out_path

        prepared: list[SyncPreparedInput] = []
        for i, key in enumerate(ordered_keys):
            prepared.append(
                SyncPreparedInput(
                    key=key,
                    path=outputs[key],
                    input_idx=base_input_idx + i,
                    input_offset_s=self._removed_origin(outputs[key]) if key[2] == "subtitle" else 0.0,
                )
            )

        if prepared:
            self._log(
                "Timeline sync fallback (memory-mapped): "
                f"{len(prepared)} flux normalisé(s) avant remux final."
            )

        return prepared

    def start_live_demux_session(
        self,
        *,
        mapped_tracks: Sequence[MappedTrackLike],
        sources: Sequence[SourceInput],
        tmp_dir: Path,
        base_input_idx: int,
        cancel_cb: Callable[[], bool] | None = None,
    ) -> LiveSyncSession:
        if _IS_WINDOWS:
            return self._start_windows_named_pipe_session(
                mapped_tracks=mapped_tracks,
                sources=sources,
                tmp_dir=tmp_dir,
                base_input_idx=base_input_idx,
                cancel_cb=cancel_cb,
            )
        if not hasattr(os, "mkfifo"):
            raise LiveSyncNotSupportedError(
                "Le mode sync live nécessite mkfifo (non disponible sur cette plateforme)."
            )
        return self._start_posix_fifo_session(
            mapped_tracks=mapped_tracks,
            sources=sources,
            tmp_dir=tmp_dir,
            base_input_idx=base_input_idx,
            cancel_cb=cancel_cb,
        )

    def _start_posix_fifo_session(
        self,
        *,
        mapped_tracks: Sequence[MappedTrackLike],
        sources: Sequence[SourceInput],
        tmp_dir: Path,
        base_input_idx: int,
        cancel_cb: Callable[[], bool] | None = None,
    ) -> LiveSyncSession:

        source_by_index = {src.file_index: src for src in sources}
        ordered_keys = self._collect_foreign_targets(
            mapped_tracks=mapped_tracks,
            source_by_index=source_by_index,
            cancel_cb=cancel_cb,
        )
        if not ordered_keys:
            return LiveSyncSession(inputs=[], processes=[], fifo_paths=[])
        mapped_by_key = {(mt.source_file_index, mt.stream_index, mt.track.track_type): mt for mt in mapped_tracks}

        inputs: list[SyncPreparedInput] = []
        processes: list[subprocess.Popen] = []
        fifo_paths: list[Path] = []
        keepalive_fds: list[int] = []
        try:
            for i, key in enumerate(ordered_keys):
                if cancel_cb is not None and cancel_cb():
                    raise TaskCancelledError()

                src_file_index, stream_index, track_type = key
                src = source_by_index.get(src_file_index)
                if src is None:
                    raise RemuxError(
                        "Source introuvable pour sync live timeline : "
                        f"file_index={src_file_index}"
                    )

                suffix = ".mka" if track_type == "audio" else ".mks"
                fifo_name = f"sync_live_f{src_file_index}_s{stream_index}_{track_type}{suffix}"
                fifo_path = self._unique_path(tmp_dir, fifo_name)
                try:
                    os.mkfifo(fifo_path, 0o600)
                except OSError as exc:
                    raise LiveSyncNotSupportedError(
                        f"Création FIFO impossible sur cette plateforme/FS: {exc}"
                    ) from exc
                fifo_paths.append(fifo_path)
                try:
                    # Reader keepalive non-bloquant: évite qu'un writer live reste
                    # bloqué sur open() en attente du reader ffmpeg final.
                    keepalive_fd = os.open(fifo_path, os.O_RDONLY | os.O_NONBLOCK)
                except OSError as exc:
                    raise LiveSyncNotSupportedError(
                        f"Ouverture keepalive FIFO impossible: {exc}"
                    ) from exc
                keepalive_fds.append(keepalive_fd)

                container = _live_container(mapped_by_key.get(key))
                cmd = [
                    self._ffmpeg,
                    "-hide_banner",
                    "-y",
                    "-loglevel", "error",
                    "-nostdin",
                    *_input_args(src.path),
                    "-map", f"0:{stream_index}",
                    *self._thread_args,
                    "-c", "copy",
                    *self._timeline_rebase_args(track_type),
                    *(matroska_output_args(self._ffmpeg) if container == "matroska" else []),
                    "-f", container,  # écrit sans retour en arrière, requis pour une FIFO
                    _cli_path(fifo_path),
                ]
                self._log("$ " + " ".join(str(c) for c in cmd))
                # Commande FFmpeg construite ici (argv), sans shell.
                # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                processes.append(proc)
                inputs.append(SyncPreparedInput(
                    key=key,
                    path=fifo_path,
                    input_idx=base_input_idx + i,
                    container_format=container,
                ))
        except BaseException:
            LiveSyncSession(
                inputs=inputs,
                processes=processes,
                fifo_paths=fifo_paths,
                _cleanup_callbacks=[_make_safe_close_fd(fd) for fd in keepalive_fds],
            ).close()
            raise

        self._log(
            "Timeline sync live (multi-source):"
            f"{len(inputs)} FIFO(s) actives pour le remux final."
        )
        return LiveSyncSession(
            inputs=inputs,
            processes=processes,
            fifo_paths=fifo_paths,
            _cleanup_callbacks=[_make_safe_close_fd(fd) for fd in keepalive_fds],
        )

    def _start_windows_named_pipe_session(
        self,
        *,
        mapped_tracks: Sequence[MappedTrackLike],
        sources: Sequence[SourceInput],
        tmp_dir: Path,
        base_input_idx: int,
        cancel_cb: Callable[[], bool] | None = None,
    ) -> LiveSyncSession:
        from core.windows_named_pipe import WindowsNamedPipe

        source_by_index = {src.file_index: src for src in sources}
        ordered_keys = self._collect_foreign_targets(
            mapped_tracks=mapped_tracks,
            source_by_index=source_by_index,
            cancel_cb=cancel_cb,
        )
        if not ordered_keys:
            return LiveSyncSession(inputs=[], processes=[], named_pipe_paths=[])

        inputs: list[SyncPreparedInput] = []
        processes: list[subprocess.Popen] = []
        threads: list[threading.Thread] = []
        pipe_wrappers: list[WindowsNamedPipe] = []
        pipe_paths: list[str] = []

        try:
            for i, key in enumerate(ordered_keys):
                if cancel_cb is not None and cancel_cb():
                    raise TaskCancelledError()

                src_file_index, stream_index, track_type = key
                src = source_by_index.get(src_file_index)
                if src is None:
                    raise RemuxError(
                        "Source introuvable pour sync live timeline : "
                        f"file_index={src_file_index}"
                    )

                # Exemple final: \\.\pipe\Muxiveo_sync_<uuid>
                pipe_name = rf"\\.\pipe\Muxiveo_sync_{uuid.uuid4().hex}"
                pipe_obj = WindowsNamedPipe(pipe_name)
                pipe_wrappers.append(pipe_obj)
                pipe_paths.append(pipe_name)

                cmd = [
                    self._ffmpeg,
                    "-hide_banner",
                    "-loglevel", "error",
                    *_input_args(src.path),
                    "-map", f"0:{stream_index}",
                    *self._thread_args,
                    "-c", "copy",
                    *self._timeline_rebase_args(track_type),
                    *matroska_output_args(self._ffmpeg),
                    "-f", "matroska",
                    "pipe:1",
                ]
                self._log("$ " + " ".join(str(c) for c in cmd))
                # Commande FFmpeg construite ici (argv), sans shell.
                # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                    **subprocess_windows_no_window_kwargs(),
                )
                processes.append(proc)

                if proc.stdout is None:
                    raise RuntimeError("ffmpeg pipe:1 sans stdout")
                thread = threading.Thread(
                    target=pipe_obj.pump,
                    args=(proc.stdout,),
                    daemon=True,
                    name=f"muxiveo-pipe-{i}",
                )
                thread.start()
                threads.append(thread)

                inputs.append(SyncPreparedInput(
                    key=key,
                    path=pipe_name,
                    input_idx=base_input_idx + i,
                ))

        except BaseException:
            session = LiveSyncSession(
                inputs=inputs,
                processes=processes,
                named_pipe_paths=pipe_paths,
                _threads=threads,
                _cleanup_callbacks=[pipe.cancel for pipe in pipe_wrappers],
            )
            session.close()
            raise

        self._log(
            "Timeline sync live (multi-source):"
            f"{len(inputs)} named pipe(s) actives pour le remux final."
        )
        return LiveSyncSession(
            inputs=inputs,
            processes=processes,
            named_pipe_paths=pipe_paths,
            _threads=threads,
            _cleanup_callbacks=[pipe.cancel for pipe in pipe_wrappers],
        )

    @staticmethod
    def _collect_foreign_targets(
        *,
        mapped_tracks: Sequence[MappedTrackLike],
        source_by_index: dict[int, SourceInput],
        cancel_cb: Callable[[], bool] | None = None,
    ) -> list[tuple[int, int, str]]:
        primary_video = next((mt for mt in mapped_tracks if mt.track.track_type == "video"), None)
        if primary_video is None:
            return []

        seen: set[tuple[int, int, str]] = set()
        ordered: list[tuple[int, int, str]] = []

        for mt in mapped_tracks:
            if mt.track.track_type not in {"audio", "subtitle"}:
                continue
            if mt.source_file_index == primary_video.source_file_index:
                continue

            if cancel_cb is not None and cancel_cb():
                raise TaskCancelledError()

            key = (mt.source_file_index, mt.stream_index, mt.track.track_type)
            if key in seen:
                continue
            if mt.source_file_index not in source_by_index:
                raise RemuxError(
                    "Source introuvable pour normalisation timeline : "
                    f"file_index={mt.source_file_index}"
                )
            seen.add(key)
            ordered.append(key)

        return ordered

    @staticmethod
    def _unique_path(base_dir: Path, filename: str) -> Path:
        candidate = base_dir / filename
        if not candidate.exists():
            return candidate
        stem = candidate.stem
        suffix = candidate.suffix
        i = 1
        while True:
            alt = base_dir / f"{stem}_{i}{suffix}"
            if not alt.exists():
                return alt
            i += 1

    @staticmethod
    def _timeline_rebase_args(track_type: str) -> list[str]:
        """
        Audio étranger : conserve le rebase historique à 0.
        Sous-titres étrangers : conserve la timeline d'origine.
        """
        if track_type == "audio":
            return ["-start_at_zero", "-avoid_negative_ts", "make_zero"]
        return []

    @staticmethod
    def _track_type_from_sync_destination(destination: Path) -> str:
        if destination.suffix.lower() == ".mks":
            return "subtitle"
        return "audio"

    def _extract_stream(self, *, source: Path, stream_index: int, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        track_type = self._track_type_from_sync_destination(destination)
        cmd = [
            self._ffmpeg,
            "-hide_banner", "-y",
            *_input_args(source),
            "-map", f"0:{stream_index}",
            *self._thread_args,
            "-c", "copy",
            *self._timeline_rebase_args(track_type),
            *matroska_output_args(self._ffmpeg),
            # Aucun muxeur FFmpeg n'est associé à l'extension .mks : conteneur explicite.
            "-f", "matroska",
            _cli_path(destination),
        ]
        self._log("$ " + " ".join(str(c) for c in cmd))
        # Commande FFmpeg construite ici (argv), sans shell.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        result = subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            timeout=1200,
            **subprocess_text_kwargs(),
        )
        if result.returncode != 0 or not destination.exists() or destination.stat().st_size == 0:
            stderr = (result.stderr or "").strip()
            raise RemuxError(
                "Normalisation timeline échouée "
                f"(source={source.name}, stream={stream_index}): {stderr}"
            )

    def _extract_stream_via_mmap(
        self,
        *,
        source: Path,
        stream_index: int,
        destination: Path,
        cancel_cb: Callable[[], bool] | None = None,
    ) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        track_type = self._track_type_from_sync_destination(destination)
        cmd = [
            self._ffmpeg,
            "-hide_banner", "-loglevel", "error",
            *_input_args(source),
            "-map", f"0:{stream_index}",
            *self._thread_args,
            "-c", "copy",
            *self._timeline_rebase_args(track_type),
            *matroska_output_args(self._ffmpeg),
            "-f", "matroska",
            "pipe:1",
        ]
        self._log("$ " + " ".join(str(c) for c in cmd))

        # Commande FFmpeg construite ici (argv), sans shell.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            **subprocess_windows_no_window_kwargs(),
        )

        # Drain stderr en parallèle : sinon ffmpeg bloque dès que le tampon
        # OS de stderr (~64KB) est plein quand stdout est lourdement consommé.
        stderr_chunks: list[bytes] = []
        proc_stderr = proc.stderr

        def _drain_stderr() -> None:
            stderr = proc_stderr
            if stderr is None:
                return
            try:
                for chunk in iter(lambda: stderr.read(8192), b""):
                    stderr_chunks.append(chunk)
            except Exception:
                pass
            finally:
                stderr.close()

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        initial_size = 8 * 1024 * 1024
        max_chunk = 64 * 1024
        written = 0

        try:
            with watch_process_cancellation(proc, cancel_cb):
                with open(destination, "w+b") as fh:
                    fh.truncate(initial_size)
                    mm = mmap.mmap(fh.fileno(), initial_size, access=mmap.ACCESS_WRITE)
                    allocated = initial_size
                    try:
                        stdout = proc.stdout
                        if stdout is None:
                            raise RemuxError("Flux stdout indisponible pour l'extraction mmap.")
                        while True:
                            if cancel_cb is not None and cancel_cb():
                                raise TaskCancelledError()
                            chunk = stdout.read(max_chunk)
                            if not chunk:
                                break
                            needed = written + len(chunk)
                            if needed > allocated:
                                new_size = allocated
                                while new_size < needed:
                                    new_size *= 2
                                mm.close()
                                fh.truncate(new_size)
                                mm = mmap.mmap(fh.fileno(), new_size, access=mmap.ACCESS_WRITE)
                                allocated = new_size
                            mm[written:written + len(chunk)] = chunk
                            written += len(chunk)
                        mm.flush()
                    finally:
                        mm.close()
                    fh.truncate(written)
                # EOF n'est pas la fin du processus : laisser FFmpeg se terminer.
                proc.wait(timeout=1200)
                if cancel_cb is not None and cancel_cb():
                    raise TaskCancelledError()
        except BaseException:
            kill_process_tree(proc, timeout=0.2)
            raise
        finally:
            stderr_thread.join()
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

        stderr = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
        if proc.returncode != 0 or written == 0 or not destination.exists():
            raise RemuxError(
                "Normalisation timeline mmap échouée "
                f"(source={source.name}, stream={stream_index}): {stderr}"
            )
