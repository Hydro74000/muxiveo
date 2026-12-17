"""Aperçu vidéo des sous-titres image pendant l'écoute du Synchro Studio, sans Qt : vidéo de la sortie prévue placée
comme le muxage la placera, extrait réduit (tone mapping si HDR) muxé avec l'audio de l'écoute, géométrie de
l'incrustation (plan des sous-titres → image affichée)."""
from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from core.bluray import analysis_input_args, ffprobe_input_args
from core.runner import TaskCancelledError
from core.subprocess_utils import run_cancellable_capture, subprocess_text_kwargs
from core.workflows.hdr_preview import hdr_kind
from core.workflows.listen_placement import ListenPlacement
from core.workflows.remux_models import RemuxError

#: Largeur maximale de l'extrait (px, pixels carrés).
EXCERPT_MAX_WIDTH = 960

Rect = tuple[float, float, float, float]


@dataclass(frozen=True)
class ListenVideo:
    """Vidéo de la sortie prévue : flux lu, place dans la sortie (``placement`` : axe de la vidéo lue seule par
    FFmpeg, origine ``axis_s`` brute), origine des recherches ``-ss`` (départ du format), géométrie et transfert."""

    path: Path
    stream: int
    placement: ListenPlacement
    axis_s: float
    seek_origin_s: float
    width: int
    height: int
    sar: Fraction = Fraction(1)
    hdr: str = ""

    @property
    def display_size(self) -> tuple[int, int]:
        """Taille affichée (pixels carrés)."""
        return max(1, round(self.width * self.sar)), max(1, self.height)

    def excerpt_size(self, max_width: int = EXCERPT_MAX_WIDTH) -> tuple[int, int]:
        """Taille de l'extrait : taille affichée réduite à ``max_width`` de large, dimensions paires."""
        width, height = self.display_size
        scale = min(1.0, max_width / width)
        return max(2, round(width * scale / 2) * 2), max(2, round(height * scale / 2) * 2)


def probe_video_geometry(path: Path, stream: int, ffprobe: str, *,
                         cancel_cb: Callable[[], bool] | None = None) -> tuple[int, int, Fraction, str]:
    """Largeur, hauteur, SAR et transfert HDR (``pq`` / ``hlg`` / ``""``) du flux ``stream`` (index absolu)."""
    def check_cancelled() -> None:
        if cancel_cb is not None and cancel_cb():
            raise TaskCancelledError()

    command = [ffprobe, "-v", "error", "-show_entries",
               "stream=index,codec_type,width,height,sample_aspect_ratio,color_transfer", "-of", "json",
               *ffprobe_input_args(path)]
    try:
        result = run_cancellable_capture(command, cancel_cb=cancel_cb, check_cancelled=check_cancelled, check=True,
                                         timeout=30, **subprocess_text_kwargs())
        streams = json.loads(result.stdout).get("streams") or []
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError) as exc:
        raise RemuxError(f"Vidéo illisible : {Path(path).name}") from exc
    entry = next((item for item in streams if isinstance(item, dict) and str(item.get("index")) == str(stream)), None)
    if entry is None or not str(entry.get("width") or "").isdigit() or not str(entry.get("height") or "").isdigit():
        raise RemuxError(f"Vidéo illisible : flux {stream} de {Path(path).name}.")
    try:
        sar = Fraction(str(entry.get("sample_aspect_ratio") or "1:1").replace(":", "/"))
    except (ValueError, ZeroDivisionError):
        sar = Fraction(1)
    return int(entry["width"]), int(entry["height"]), sar if sar > 0 else Fraction(1), hdr_kind(
        entry.get("color_transfer"))


def video_excerpt_command(ffmpeg: str, video: ListenVideo, start_ms: float, duration_ms: float,
                          output: Path | str, *, audio: Path | str | None = None,
                          tonemap: str = "") -> list[str] | None:
    """Extrait vidéo de la sortie à partir de ``start_ms`` (axe de sortie), ``duration_ms`` de long : recherche
    d'entrée, taille réduite en pixels carrés, cadence d'origine (VFR conservée), aucune image avant le départ de la
    vidéo (décalage d'entrée), x264 ultrafast ; ``audio`` (WAV de l'écoute, même départ) muxé en copie. ``None`` : aucune image de la
    vidéo dans la fenêtre."""
    calibration = video.placement.calibration
    piece = next(((max(start_ms, low), index) for low, high, index in calibration.output_ranges()
                  if high > start_ms and low < start_ms + duration_ms), None)
    if piece is None:
        return None
    out_start, index = piece
    ratio = calibration.cadence_mismatch.time_stretch_ratio if calibration.cadence_mismatch else 1.0
    source_ms = (out_start - calibration.segments[index].shift_ms) / ratio  # axe de lecture de la vidéo
    lead_ms = out_start - start_ms
    seek_s = video.axis_s + source_ms / 1000 - video.seek_origin_s  # horodatage brut → origine des recherches
    if seek_s < 0:
        lead_ms, seek_s = lead_ms - seek_s * 1000, 0.0
    width, height = video.excerpt_size()
    filters = [item for item in (tonemap, f"scale={width}:{height}", "setsar=1", "format=yuv420p") if item]
    command = [ffmpeg, "-nostdin", "-v", "error", "-y"]
    if lead_ms > 0:
        # Vidéo qui commence plus tard dans la sortie : première image à son instant exact (aucun arrondi aux images),
        # rien avant (noir à l'affichage).
        command += ["-itsoffset", f"{lead_ms / 1000:.6f}"]
    command += ["-ss", f"{seek_s:.6f}", *analysis_input_args(video.path)]
    if audio is not None:
        command += ["-i", str(audio)]
    command += ["-map", f"0:{video.stream}"]
    if audio is not None:
        command += ["-map", "1:a:0", "-c:a", "copy"]
    # Base de temps fine : instants des images gardés (jamais arrondis au pas de la cadence).
    command += ["-vf", ",".join(filters), "-fps_mode", "passthrough", "-enc_time_base:v", "1:90000", "-c:v", "libx264",
                "-preset", "ultrafast", "-crf", "26", "-t", f"{duration_ms / 1000:.6f}", str(output)]
    return command


def fitted(frame: tuple[float, float], area: tuple[float, float]) -> Rect:
    """Image ``frame`` (largeur, hauteur) ajustée au centre de ``area`` sans déformation (bandes noires) :
    (x, y, largeur, hauteur)."""
    scale = min(area[0] / max(1e-9, frame[0]), area[1] / max(1e-9, frame[1]))
    width, height = frame[0] * scale, frame[1] * scale
    return (area[0] - width) / 2, (area[1] - height) / 2, width, height


def overlay_rect(box: tuple[float, float, float, float], plane: tuple[int, int], shown: Rect) -> Rect:
    """Image de sous-titre ``box`` (x, y, largeur, hauteur dans le plan ``plane``) placée sur l'image affichée
    ``shown`` : le plan couvre toute l'image (PGS 1080p sur une vidéo UHD : ×2 ; VobSub en pixels de stockage d'une
    vidéo anamorphosée)."""
    scale_x, scale_y = shown[2] / max(1, plane[0]), shown[3] / max(1, plane[1])
    return shown[0] + box[0] * scale_x, shown[1] + box[1] * scale_y, box[2] * scale_x, box[3] * scale_y


__all__ = ["EXCERPT_MAX_WIDTH", "ListenVideo", "fitted", "overlay_rect", "probe_video_geometry",
           "video_excerpt_command"]
