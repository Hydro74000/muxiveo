"""Régularité réelle de la cadence d'un flux vidéo, quand les en-têtes se contredisent.

Un pipe y4m ne porte aucun horodatage : une cadence variable ou un trou y décalerait la fin du film.
"""

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path
from typing import Any

from core.bluray import ffprobe_input_args
from core.frame_count import stream_duration_s, stream_fps
from core.subprocess_utils import run_detection, subprocess_text_kwargs

#: Paquets lus par fenêtre ; les derniers sont écartés (images B voisines au-delà de la fenêtre).
_WINDOW_PACKETS = 120
_REORDERED_PACKETS = 20
#: Écart toléré entre compte d'images et durée : un extrait coupé perd les dernières images B.
_MISSING_S = 0.25


def _number(value: object) -> float:
    try:
        return float(Fraction(str(value or "0")))
    except (ValueError, ZeroDivisionError):
        return 0.0


def _tags(stream: Mapping[str, Any]) -> dict[str, Any]:
    return {str(key).upper().split("-", 1)[0]: value for key, value in (stream.get("tags") or {}).items()}


def _statistics_are_stale(stream: Mapping[str, Any]) -> bool:
    """Statistiques Matroska d'un autre fichier, ou durée réécrite sans elles (FFmpeg y compte le départ de la piste) :
    octets et débit ne redonnent pas la durée du flux."""
    tags, duration = _tags(stream), stream_duration_s(dict(stream))
    size, rate = _number(tags.get("NUMBER_OF_BYTES")), _number(tags.get("BPS"))
    if not (size and rate and duration):
        return False
    return abs(size * 8 / rate - duration) > 0.1


def frame_count_is_measured(source: Path, stream: Mapping[str, Any]) -> bool:
    """Matroska sans statistiques valables : MediaInfo déduit le compte de la durée, il ne prouve rien."""
    if source.suffix.lower() not in {".mkv", ".webm", ".mk3d"}:
        return True
    return "NUMBER_OF_FRAMES" in _tags(stream) and not _statistics_are_stale(stream)


def frames_are_missing(stream: Mapping[str, Any], frame_count: int | None) -> bool:
    """Moins d'images que la durée du flux n'en demande à sa cadence : trou ou cadence variable."""
    duration, rate = stream_duration_s(dict(stream)), stream_fps(dict(stream))
    if not (frame_count and duration and rate):
        return False
    return duration - frame_count / rate > _MISSING_S


def sampled_cadence_is_regular(
    ffprobe_bin: str, source: Path, stream: Mapping[str, Any], *, duration_s: float = 0.0,
    cancel_event: threading.Event | None = None,
) -> bool | None:
    """Horodatages réels (sans décodage) : tous jusqu'à une minute, trois passages au-delà ; ``None`` si illisibles."""
    rate = stream_fps(dict(stream))
    if not rate:
        return None
    whole = 0 < duration_s <= 60
    window_size = 0 if whole else _WINDOW_PACKETS
    starts = [0.0, duration_s / 3, duration_s * 2 / 3] if duration_s > 60 else [0.0]
    intervals = ",".join(f"{start:.3f}%+#{_WINDOW_PACKETS}" if start else f"%+#{_WINDOW_PACKETS}" for start in starts)
    command = [ffprobe_bin, "-v", "error", "-select_streams", str(stream.get("index", "v:0")),
               *(() if whole else ("-read_intervals", intervals)),
               "-show_entries", "packet=pts_time", "-of", "json", *ffprobe_input_args(source)]
    try:
        result = run_detection(command, cancel_event=cancel_event, timeout=30, capture_output=True, check=False,
                               **subprocess_text_kwargs())
        packets = json.loads(result.stdout or "{}").get("packets") or []
        times = [float(packet["pts_time"]) for packet in packets]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None
    checked = 0
    for begin in range(0, len(times), window_size or len(times) or 1):
        window = sorted(times[begin:begin + (window_size or len(times))])
        window = window[:-_REORDERED_PACKETS] if len(window) == window_size else window
        steps = [(after - before) * rate for before, after in zip(window, window[1:])]
        if any(abs(step - 1.0) > 0.25 for step in steps):
            return False
        checked += len(steps)
    return checked > 0 or None
