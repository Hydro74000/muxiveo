"""HEVC brut retenu par un remux : écrit d'abord en MKV daté, lu ensuite par les deux backends.

Copié tel quel, FFmpeg lui donnerait 25 i/s quelle que soit sa cadence et refuserait ses images B. La source est
remplacée par ce MKV : mêmes lignes et réglages, même identité (UID de sortie).
"""

from __future__ import annotations

import os
import shutil
import threading
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Callable

from core.dovi_profile_detector import DoviProfileDetector
from core.file_types import RAW_ANNEXB_SUFFIXES, RAW_HEVC_SUFFIXES
from core.i18n import translate_text
from core.matroska.editors.dovi import (
    DolbyVisionConfigRecord, minimum_dovi_level, sanitize_dovi_level, with_track_dovi_record,
)
from core.matroska.hevc.poc import PocError
from core.matroska.hevc.raw_stream import raw_hevc_timestamps, write_raw_hevc_mkv
from core.matroska.mux_plan import deterministic_source_identity
from core.matroska.reader import MatroskaReader, MatroskaTrack
from core.raw_video import RawFrameRate, raw_frame_rate, raw_rate_args, segment_frame_rate
from core.workflows.common.ffmpeg_runtime import matroska_output_args
from core.workflows.remux_models import RemuxConfig, RemuxError, SourceInput
from core.workflows.remux_plan import participating_source_indexes, selected_tracks_by_source

#: Dossier de travail cité par les aperçus.
PLANNED_WORK_DIR = Path("<dossier de travail>")
_SPACE_MARGIN = 64 * 1024 * 1024


def raw_hevc_sources(config: RemuxConfig) -> list[SourceInput]:
    """Sources HEVC brutes dont la vidéo est retenue."""
    selected = selected_tracks_by_source(config)
    return [source for source in config.sources
            if source.path.suffix.lower() in RAW_HEVC_SUFFIXES and selected.get(source.file_index)]


def _header_only_sources(config: RemuxConfig) -> list[SourceInput]:
    """Flux bruts lus sans qu'aucune piste n'en soit retenue (première source du projet) : leur en-tête suffit."""
    selected, participating = selected_tracks_by_source(config), participating_source_indexes(config)
    return [source for source in config.sources if source.path.suffix.lower() in RAW_ANNEXB_SUFFIXES
            and source.file_index in participating and not selected.get(source.file_index)]


def _with_margin(size: int) -> int:
    return size + size // 50 + _SPACE_MARGIN


def _same_volume(first: Path, second: Path) -> bool:
    try:
        return os.stat(first).st_dev == os.stat(second).st_dev
    except OSError:
        return True


def _prepared_path(source: SourceInput, work_dir: Path) -> Path:
    return work_dir / f"raw_{source.file_index}.mkv"


def _substituted(config: RemuxConfig, prepared: dict[int, Path], identities: dict[int, str]) -> RemuxConfig:
    if not prepared:
        return config
    return replace(config, sources=[
        replace(source, path=prepared[source.file_index], has_chapters=False, copy_tags=False,
                origin_identity=identities.get(source.file_index, source.origin_identity))
        if source.file_index in prepared else source for source in config.sources])


def planned_raw_hevc(config: RemuxConfig) -> RemuxConfig:
    """Configuration du muxage telle qu'après :func:`prepare_raw_hevc` (aperçus : rien n'est lu ni écrit)."""
    return _substituted(config, {
        source.file_index: _prepared_path(source, PLANNED_WORK_DIR)
        for source in (*raw_hevc_sources(config), *_header_only_sources(config))}, {})


def _signalled(source: Path, track: MatroskaTrack, rate: Fraction, detector: DoviProfileDetector,
               cancel: threading.Event) -> MatroskaTrack:
    """``track`` avec la signalisation Dolby Vision lue dans les RPU du flux, que rien d'autre ne porte."""
    transfer = {16: "smpte2084", 18: "arib-std-b67", 1: "bt709"}.get(
        int((track.video or {}).get("transfer_characteristics") or 0), "")
    found = detector.detect_from_rpu(source, transfer, cancel_event=cancel)
    compat_id = {5: 0, 7: 6}.get(found.profile or 0, found.bl_signal_compat_id)
    if found.profile is None or compat_id is None:
        return track
    video, fps = track.video or {}, float(rate)
    level = sanitize_dovi_level(
        minimum_dovi_level(int(video.get("pixel_width") or 0), int(video.get("pixel_height") or 0), fps), fps=fps)
    record = DolbyVisionConfigRecord(profile=found.profile, level=level, rpu_present=True, bl_present=True,
                                     el_present=found.profile == 7, bl_signal_compat_id=compat_id)
    return replace(track, raw_entry=with_track_dovi_record(track.raw_entry, record))


def raw_hevc_header_command(source: Path, output: Path, rate: RawFrameRate | int, ffmpeg: str) -> list[str]:
    """MKV de la première image : en-tête de piste (dimensions, couleurs, hvcC) écrit par FFmpeg."""
    return [ffmpeg, "-y", "-nostdin", "-hide_banner", "-loglevel", "error", *raw_rate_args(rate), "-i", str(source),
            "-map", "0:v:0", "-c", "copy", "-bsf:v", "setts=ts=N*DURATION", "-frames:v", "1",
            "-fflags", "+bitexact", *matroska_output_args(ffmpeg, output), str(output)]


def write_dated_mkv(
    source: Path, target: Path, *, ffmpeg: str, ffprobe: str, dovi_tool: str, run: Callable[[list[str], str], object],
    cancel: threading.Event, log: Callable[[str, str], None], progress: Callable[[int], None],
) -> None:
    """Écrit le HEVC brut ``source`` en MKV daté (``raw_hevc_timestamps``), Dolby Vision signalé ; ``progress`` : %."""
    name, size = source.name, source.stat().st_size
    rate = raw_frame_rate(source, ffprobe, cancel_event=cancel)
    if rate is None:
        raise RemuxError(translate_text("Flux vidéo brut illisible : {name}", name=name))
    if not rate.declared:
        log("WARN", translate_text(
            "{name} n'indique aucune cadence : 25 images/s supposées. Vérifiez la durée et la synchronisation de "
            "la sortie.", name=name))
    log("INFO", translate_text("{name} : flux sans horodatage, images datées à {rate} images/s.",
                               name=name, rate=f"{float(rate.value):.3f}".rstrip("0").rstrip(".")))
    header = target.with_suffix(".header.mkv")
    shown = [-1]

    def step(half: int) -> Callable[[int], None]:
        def report(read: int) -> None:
            percent = min(99, 50 * read // max(1, size) + 50 * half)
            if percent != shown[0]:
                shown[0] = percent
                progress(percent)
        return report

    try:
        run(raw_hevc_header_command(source, header, rate, ffmpeg),
            translate_text("Flux vidéo brut illisible : {name}", name=name))
        detector = DoviProfileDetector(ffmpeg_bin=ffmpeg, dovi_tool_bin=dovi_tool)
        track = _signalled(source, MatroskaReader(header).tracks()[0], rate.value, detector, cancel)
        timestamps = raw_hevc_timestamps(
            source, rate.value, rate_of=lambda head: segment_frame_rate(head, ffprobe, cancel_event=cancel),
            cancelled=cancel.is_set, progress=step(0))
        write_raw_hevc_mkv(source, target, track, timestamps, cancelled=cancel.is_set, progress=step(1))
    except PocError as exc:
        raise RemuxError(translate_text("Flux vidéo brut illisible : {name}", name=name) + f" ({exc})") from exc
    finally:
        header.unlink(missing_ok=True)


def prepare_raw_hevc(
    config: RemuxConfig, work_dir: Path, *, ffmpeg: str, ffprobe: str, dovi_tool: str,
    run: Callable[[list[str], str], object], cancel: threading.Event,
    log: Callable[[str, str], None], progress: Callable[[str], None],
) -> RemuxConfig:
    """``config`` dont chaque HEVC brut retenu est remplacé par son MKV daté ; inchangée s'il n'y en a pas."""
    prepared: dict[int, Path] = {}
    identities: dict[int, str] = {}
    sources = raw_hevc_sources(config)
    if sources:
        # MKV préparés, tous gardés jusqu'à la fin du muxage ; la sortie s'y ajoute sur le même volume.
        sizes = sum(_with_margin(source.path.stat().st_size) for source in sources)
        shared = _same_volume(work_dir, config.output.parent)
        needed = sizes * (2 if shared else 1)
        if shutil.disk_usage(work_dir).free < needed:
            raise RemuxError(translate_text(
                "Espace insuffisant dans le dossier de travail pour préparer {name} ({size} Gio requis).",
                name=", ".join(source.path.name for source in sources), size=f"{needed / 1024 ** 3:.1f}"))
        if not shared and shutil.disk_usage(config.output.parent).free < sizes:
            raise RemuxError(translate_text(
                "Espace insuffisant à côté de la sortie : {needed} Go nécessaires.", needed=round(sizes / 1e9, 1)))
    for source in sources:
        target = _prepared_path(source, work_dir)

        def report(percent: int, name: str = source.path.name) -> None:
            progress(translate_text("Préparation de {name} : {percent} %", name=name, percent=percent))

        write_dated_mkv(source.path, target, ffmpeg=ffmpeg, ffprobe=ffprobe, dovi_tool=dovi_tool, run=run,
                        cancel=cancel, log=log, progress=report)
        prepared[source.file_index] = target
        identities[source.file_index] = source.origin_identity or deterministic_source_identity(source.path)
    for source in _header_only_sources(config):
        target = _prepared_path(source, work_dir)
        run(raw_hevc_header_command(source.path, target, 25, ffmpeg),
            translate_text("Flux vidéo brut illisible : {name}", name=source.path.name))
        prepared[source.file_index] = target
        identities[source.file_index] = source.origin_identity or deterministic_source_identity(source.path)
    return _substituted(config, prepared, identities)


def failure_message(config: RemuxConfig, error: Exception) -> str:
    """Message d'un muxage en échec ; H.264 brut à images B : FFmpeg n'en connaît pas l'ordre d'affichage."""
    raw = next((source.path.name for source in config.sources
                if source.path.suffix.lower() in RAW_ANNEXB_SUFFIXES - RAW_HEVC_SUFFIXES), None)
    if raw is None or "unknown timestamp" not in str(error):
        return str(error)
    return translate_text(
        "{name} est un flux H.264 brut à images B, sans horodatage : il ne peut pas être copié tel quel. Placez-le "
        "d'abord dans un MKV ou un MP4, ou réencodez-le dans le panneau Encodage.", name=raw)


__all__ = ["PLANNED_WORK_DIR", "failure_message", "planned_raw_hevc", "prepare_raw_hevc", "raw_hevc_header_command", "raw_hevc_sources",
           "write_dated_mkv"]
