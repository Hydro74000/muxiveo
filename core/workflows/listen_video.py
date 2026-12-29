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
from typing import NamedTuple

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
    FFmpeg, origine ``axis_s`` brute), origine des recherches ``-ss`` (départ du format), géométrie et transfert.
    ``late_seek`` : format sans index (TS), où ``-ss`` reprend à l'image clé suivante."""

    path: Path
    stream: int
    placement: ListenPlacement
    axis_s: float
    seek_origin_s: float
    width: int
    height: int
    sar: Fraction = Fraction(1)
    hdr: str = ""
    late_seek: bool = False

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


#: Recherche de l'image affichée au départ de l'extrait : au plus tant avant lui (s), lecture prolongée au-delà pour
#: les images réordonnées (images B) ; entrée prise juste avant elle.
_HOLD_SEARCH_S = 10.0
_REORDER_S = 2.0
_ENTRY_SLACK_S = 0.001
#: Format sans index : reculs suivants à la recherche de l'image clé (s), et marge prise avant elle.
_KEY_SEARCH_S = (40.0, 160.0)
_KEY_SLACK_S = 0.5


def excerpt_start(video: ListenVideo, start_ms: float, duration_ms: float) -> tuple[float, float] | None:
    """Départ de la vidéo dans la fenêtre : (horodatage brut de l'image demandée, s ; retard de ce départ sur
    l'extrait, ms). ``None`` : aucune image de la vidéo dans la fenêtre."""
    calibration = video.placement.calibration
    piece = next(((max(start_ms, low), index) for low, high, index in calibration.output_ranges()
                  if high > start_ms and low < start_ms + duration_ms), None)
    if piece is None:
        return None
    out_start, index = piece
    ratio = calibration.cadence_mismatch.time_stretch_ratio if calibration.cadence_mismatch else 1.0
    source_ms = (out_start - calibration.segments[index].shift_ms) / ratio  # axe de lecture de la vidéo
    return video.axis_s + source_ms / 1000, out_start - start_ms


class DisplayedFrame(NamedTuple):
    """Image affichée à un instant : horodatage brut, et celui de l'image clé d'où la décoder."""

    time_s: float
    key_s: float


def displayed_frame(path: Path, stream: int, raw_s: float, ffprobe: str, *, late_seek: bool = False,
                    cancel_cb: Callable[[], bool] | None = None) -> DisplayedFrame | None:
    """Image affichée à l'horodatage brut ``raw_s`` : dernière présentée au plus tard à cet instant (dans les
    :data:`_HOLD_SEARCH_S` qui précèdent ; paquets lus jusqu'à :data:`_REORDER_S` après lui, FFprobe s'arrêtant au
    premier paquet présenté au-delà de la borne, avant les images B qui le suivent dans l'ordre de décodage) ;
    ``None`` : aucune. Paquets sans instant de présentation (AVI) : images décodées. ``late_seek`` : image clé
    cherchée plus loin si besoin (:data:`_KEY_SEARCH_S`)."""
    def check_cancelled() -> None:
        if cancel_cb is not None and cancel_cb():
            raise TaskCancelledError()

    def read(kind: str, time_field: str, key_field: str, hold_s: float) -> list[tuple[float | None, bool]]:
        command = [ffprobe, "-v", "error", "-select_streams", str(stream), "-show_entries",
                   f"{kind}={time_field},{key_field}", "-read_intervals",
                   f"{max(0.0, raw_s - hold_s):.6f}%{raw_s + _REORDER_S:.6f}", "-of", "json", *ffprobe_input_args(path)]
        try:
            result = run_cancellable_capture(command, cancel_cb=cancel_cb, check_cancelled=check_cancelled, check=True,
                                             timeout=60, **subprocess_text_kwargs())
            found = [(item.get(time_field), str(item.get(key_field) or ""))
                     for item in json.loads(result.stdout).get(f"{kind}s") or [] if isinstance(item, dict)]
            return [(None if time in (None, "", "N/A") else float(time), key[:1] in ("K", "1")) for time, key in found]
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError) as exc:
            raise RemuxError(f"Vidéo illisible : {Path(path).name}") from exc

    def past(hold_s: float) -> list[tuple[float, bool]]:
        """Images présentées au plus tard à ``raw_s``."""
        images = read("packet", "pts_time", "flags", hold_s)
        if any(time is None for time, _key in images):
            images = read("frame", "best_effort_timestamp_time", "key_frame", hold_s)
        return [(time, key) for time, key in images if time is not None and time <= raw_s + 1e-6]

    images, hold_s = past(_HOLD_SEARCH_S), _HOLD_SEARCH_S
    if not images:
        return None
    shown_s = max(time for time, _key in images)
    for further_s in _KEY_SEARCH_S if late_seek else ():
        if any(key for _time, key in images) or raw_s <= hold_s:
            break
        images, hold_s = past(further_s), further_s
    return DisplayedFrame(shown_s, max((time for time, key in images if key), default=shown_s - hold_s))


def _entry(video: ListenVideo, entry_s: float, frame: DisplayedFrame | None,
           delay_s: float = 0.0) -> tuple[list[str], list[str]]:
    """Options d'entrée et filtres de tête pour commencer à l'horodatage brut ``entry_s``, retardé de ``delay_s``.

    Format sans index : lu depuis avant l'image clé précédente, puis coupé à l'instant demandé sur ses horodatages
    bruts (``-copyts`` : l'instant zéro choisi par FFmpeg dépend de sa version et du départ des autres flux) ; sans
    recherche au départ du fichier (``-ss 0`` y saute la première image clé)."""
    if not video.late_seek:
        delay = ["-itsoffset", f"{delay_s:.6f}"] if delay_s > 0 else []
        return [*delay, "-ss", f"{max(0.0, entry_s - video.seek_origin_s):.6f}"], []
    key_s = frame.key_s if frame is not None else entry_s - _HOLD_SEARCH_S
    seek_s = min(entry_s, key_s - _KEY_SLACK_S) - video.seek_origin_s
    return (["-copyts", *(["-ss", f"{seek_s:.6f}"] if seek_s > 0 else [])],
            [f"trim=start={entry_s:.6f}", f"setpts=PTS-{entry_s - delay_s:.6f}/TB"])


def video_excerpt_command(ffmpeg: str, video: ListenVideo, start_ms: float, duration_ms: float,
                          output: Path | str, *, audio: Path | str | None = None, tonemap: str = "",
                          frame: DisplayedFrame | None = None) -> list[str] | None:
    """Extrait vidéo de la sortie à partir de ``start_ms`` (axe de sortie), ``duration_ms`` de long : recherche
    d'entrée, taille réduite en pixels carrés, cadence d'origine (VFR conservée), aucune image avant le départ de la
    vidéo (décalage d'entrée), x264 ultrafast ; ``audio`` (WAV de l'écoute, même départ) muxé en copie. ``frame`` :
    image affichée au départ (:func:`displayed_frame`), gardée à zéro au lieu d'être écartée par la recherche (image
    longue d'une vidéo VFR). ``None`` : aucune image de la vidéo dans la fenêtre."""
    placed = excerpt_start(video, start_ms, duration_ms)
    if placed is None:
        return None
    raw_s, lead_ms = placed
    entry_s, hold_s = raw_s, 0.0
    if frame is not None and lead_ms <= 0 and raw_s - _HOLD_SEARCH_S <= frame.time_s < raw_s:
        entry_s = frame.time_s - _ENTRY_SLACK_S  # image affichée décodée, puis ramenée à zéro
        hold_s = raw_s - entry_s
    if entry_s < video.seek_origin_s:
        if raw_s < video.seek_origin_s:  # instant demandé avant l'origine : départ retardé d'autant
            lead_ms, hold_s = lead_ms + (video.seek_origin_s - raw_s) * 1000, 0.0
        else:  # image tenue depuis l'origine : entrée à l'origine, tenue recalculée depuis elle
            hold_s = raw_s - video.seek_origin_s
        entry_s = video.seek_origin_s
    width, height = video.excerpt_size()
    # Vidéo qui commence plus tard dans la sortie : première image à son instant exact (aucun arrondi aux images),
    # rien avant (noir à l'affichage).
    entry, head = _entry(video, entry_s, frame, max(0.0, lead_ms) / 1000)
    hold = f"setpts='max(0,PTS-{hold_s:.6f}/TB)'" if hold_s > 0 else ""
    filters = [item for item in (*head, hold, tonemap, f"scale={width}:{height}", "setsar=1", "format=yuv420p") if item]
    command = [ffmpeg, "-nostdin", "-v", "error", "-y", *entry, *analysis_input_args(video.path)]
    if audio is not None:
        command += ["-i", str(audio)]
    command += ["-map", f"0:{video.stream}"]
    if audio is not None:
        command += ["-map", "1:a:0", "-c:a", "copy"]
    # Base de temps fine : instants des images gardés (jamais arrondis au pas de la cadence).
    command += ["-vf", ",".join(filters), "-fps_mode", "passthrough", "-enc_time_base:v", "1:90000", "-c:v", "libx264",
                "-preset", "ultrafast", "-crf", "26", "-t", f"{duration_ms / 1000:.6f}", str(output)]
    return command


def video_still_command(ffmpeg: str, video: ListenVideo, frame: DisplayedFrame, output: Path | str, *,
                        tonemap: str = "") -> list[str]:
    """Image ``frame`` de la vidéo (:func:`displayed_frame`), en PNG à la taille de l'extrait."""
    entry, head = _entry(video, frame.time_s - _ENTRY_SLACK_S, frame)
    width, height = video.excerpt_size()
    filters = [item for item in (*head, tonemap, f"scale={width}:{height}", "setsar=1", "format=rgb24") if item]
    return [ffmpeg, "-nostdin", "-v", "error", "-y", *entry, *analysis_input_args(video.path),
            "-map", f"0:{video.stream}", "-vf", ",".join(filters), "-frames:v", "1", "-update", "1",
            "-f", "image2", str(output)]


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


__all__ = ["DisplayedFrame", "EXCERPT_MAX_WIDTH", "ListenVideo", "displayed_frame", "excerpt_start", "fitted", "overlay_rect",
           "probe_video_geometry", "video_excerpt_command", "video_still_command"]
