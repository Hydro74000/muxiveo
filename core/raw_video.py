"""Cadence d'un flux vidéo élémentaire (HEVC / H.264 Annex B), qui n'a pas d'horodatage.

FFprobe annonce toujours 25 i/s en moyenne pour ces flux : la cadence réelle vient des en-têtes du flux, relevée
sur la durée de son premier paquet.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from core.subprocess_utils import run_detection, subprocess_text_kwargs


@dataclass(frozen=True)
class RawFrameRate:
    """Cadence exacte d'un flux brut ; ``declared`` faux : absente du flux, 25 i/s supposées par FFmpeg."""

    value: Fraction
    declared: bool

    def __str__(self) -> str:
        return f"{self.value.numerator}/{self.value.denominator}"


def raw_rate_args(rate: object) -> list[str]:
    """Options d'entrée FFmpeg d'un flux brut lu à ``rate`` i/s.

    ``-r`` date les images ; ``-framerate`` règle la cadence annoncée de la piste, que ``-r`` seul laisse à 25 i/s
    en copie avec FFmpeg 6.
    """
    return ["-framerate", str(rate), "-r", str(rate)]


def raw_frame_rate(source: Path, ffprobe: str = "ffprobe", *,
                   cancel_event: threading.Event | None = None) -> RawFrameRate | None:
    """Cadence de ``source`` d'après son premier paquet ; None si illisible."""
    try:
        result = run_detection(
            [ffprobe, "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
             "-show_entries", "packet=duration:stream=time_base,r_frame_rate", "-of", "json", str(source)],
            cancel_event=cancel_event, timeout=20, capture_output=True, check=False, **subprocess_text_kwargs())
        payload = json.loads(result.stdout or "{}")
        stream, ticks = payload["streams"][0], int(payload["packets"][0]["duration"])
        rate = 1 / (Fraction(stream["time_base"]) * ticks)
        announced = Fraction(str(stream.get("r_frame_rate") or "0").replace("/0", "/1"))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError, ZeroDivisionError):
        return None
    # Durée arrondie au tick (144 i/s) : cadence annoncée, ou sa moitié (H.264 l'annonce par champ). Sans cadence dans
    # le flux, FFprobe annonce l'inverse de la base de temps : rien ne concorde.
    exact = next((value for value in (announced, announced / 2)
                  if value and abs(value / rate - 1) <= Fraction(1, ticks)), None)
    return RawFrameRate(exact or rate, exact is not None)


def segment_frame_rate(annexb: bytes, ffprobe: str = "ffprobe", *,
                       cancel_event: threading.Event | None = None) -> Fraction | None:
    """Cadence déclarée par un extrait HEVC (jeux de paramètres et une image) ; None s'il n'en déclare pas."""
    with tempfile.TemporaryDirectory(prefix="raw_rate_") as folder:
        sample = Path(folder) / "sequence.hevc"
        sample.write_bytes(annexb)
        rate = raw_frame_rate(sample, ffprobe, cancel_event=cancel_event)
    return rate.value if rate is not None and rate.declared else None


__all__ = ["RawFrameRate", "raw_frame_rate", "raw_rate_args", "segment_frame_rate"]
