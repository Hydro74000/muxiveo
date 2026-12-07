"""Forme d'onde d'une piste audio sur une plage (données d'un client graphique du Synchro Studio)."""

from __future__ import annotations

import threading
from pathlib import Path

import numpy as np

from core.bluray import analysis_input_args, analysis_probe_args, analysis_title
from core.subprocess_utils import ProbeCancelledError, run_cancellable_capture, subprocess_windows_no_window_kwargs

#: Fréquence de décodage (Hz) : assez pour des pics à la milliseconde, sans décoder la pleine résolution.
DECODE_RATE = 8000


class WaveformError(RuntimeError):
    """Décodage impossible."""


def stream_map(stream: str | int) -> str:
    """Flux FFmpeg : index ffprobe (« 3 ») ou spécificateur (« 0:a:1 », « a:1 »)."""
    text = str(stream).strip()
    if text.isdigit():
        return f"0:{text}"
    return text if text.startswith("0:") else f"0:{text}"


def _playlist_origin_shift(ffprobe: str, path: Path, stream: str | int, seek_s: float,
                           cancel: threading.Event | None, check_cancelled) -> float:
    """Playlist Blu-ray : décalage rendant au décodage de la piste seule l'origine de la playlist
    (``audio_sync_scan.origin_shift_s``)."""
    import json

    from core.workflows.audio_sync_scan import origin_shift_s

    result = run_cancellable_capture(
        [ffprobe, "-v", "error", "-select_streams", stream_map(stream).removeprefix("0:"), "-show_entries",
         "stream=start_time:format=start_time", "-of", "json", *analysis_probe_args(path)],
        cancel_cb=cancel.is_set if cancel is not None else None, check_cancelled=check_cancelled, timeout=60.0,
        **subprocess_windows_no_window_kwargs())
    try:
        payload = json.loads((result.stdout or b"{}").decode("utf-8", errors="replace"))
        stream_start = float(payload["streams"][0]["start_time"])
        format_start = float(payload["format"]["start_time"])
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise WaveformError("Départ de la piste illisible sur la playlist Blu-ray.") from exc
    return origin_shift_s(stream_start, format_start, seek_s)


def track_peaks(ffmpeg: str, path: Path, stream: str | int, *, start_s: float, duration_s: float,
                resolution_ms: int = 10, cancel: threading.Event | None = None,
                ffprobe: str = "ffprobe") -> np.ndarray:
    """Pic d'amplitude (mono, 0–1) de chaque tranche de ``resolution_ms`` sur [start, start + durée], sur la
    chronologie de lecture (départ tardif comblé de silence, comme l'analyse)."""
    from core.workflows.audio_sync import SYNC_AUDIO_ORIGIN_FILTER

    seek_s = round(max(0.0, start_s), 3)
    try:
        source = analysis_input_args(path)  # playlist Blu-ray : ``bluray:`` (un seul PlayItem)
        playlist = analysis_title(path) is not None
    except ValueError as exc:
        raise WaveformError(str(exc)) from exc

    def check_cancelled() -> None:
        if cancel is not None and cancel.is_set():
            raise ProbeCancelledError("Forme d'onde annulée.")

    shift = _playlist_origin_shift(ffprobe, path, stream, seek_s, cancel, check_cancelled) if playlist else 0.0
    command = [ffmpeg, "-nostdin", "-v", "error", "-ss", f"{seek_s:.3f}", "-t", f"{duration_s:.3f}",
               *(["-itsoffset", f"{shift:.6f}"] if shift > 0 else []), *source, "-map", stream_map(stream),
               "-af", SYNC_AUDIO_ORIGIN_FILTER, "-ac", "1", "-ar", str(DECODE_RATE), "-f", "f32le", "pipe:1"]

    result = run_cancellable_capture(command, cancel_cb=cancel.is_set if cancel is not None else None,
                                     check_cancelled=check_cancelled, timeout=max(60.0, duration_s * 2),
                                     **subprocess_windows_no_window_kwargs())
    if result.returncode:
        raise WaveformError((result.stderr or b"").decode("utf-8", errors="replace").strip()[-400:])
    samples = np.abs(np.frombuffer(result.stdout, dtype="<f4"))
    bucket = max(1, DECODE_RATE * int(resolution_ms) // 1000)
    count = -(-samples.size // bucket)
    padded = np.zeros(count * bucket, dtype=np.float32)
    padded[:samples.size] = samples
    return np.minimum(padded.reshape(count, bucket).max(axis=1), 1.0) if count else np.zeros(0, dtype=np.float32)
