"""Fichiers écrits par un encodage, étape par étape, d'après sa configuration (prévision d'espace disque).

Tailles tirées des débits demandés et des statistiques des flux sources ; la prévision ne lit ni n'écrit rien.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from core.bluray import is_bluray_playlist, title_for_playlist
from core.file_types import RAW_VIDEO_SUFFIXES
from core.fel.hdr10plus import deferred_light_levels, hdr10plus_recomputed
from core.workflows.common.native_stream_inputs import is_streamable_source
from core.workflows.encode.catalog import resolve_rate_control
from core.workflows.encode.hdr10plus_output import generates_hdr10plus, outputs_dynamic_hdr
from core.workflows.encode.models import EncodeConfig, QualityMode, VideoEncodeSettings
from core.workflows.encode.mux_backend import (
    PIPELINE_FFMPEG_DIRECT, PIPELINE_METADATA_INJECT, PIPELINE_MULTI_VIDEO, PIPELINE_NVENCC_DIRECT,
)
from core.workflows.encode.planning.size_budget import (
    SizeBudgetProbes, compute_size_budget, sized_videos, stream_bitrate_bps, stream_duration_s,
)
from core.workflows.encode.runtime.storage_guard import TrackStorage, storage_phases
from core.workflows.merge_dovi_storage import StoragePhase

_MATROSKA_SUFFIXES = {".mkv", ".webm", ".mka", ".mks", ".mk3d"}
#: Débit supposé d'une piste audio copiée sans débit connu (TrueHD, DTS-HD MA).
_UNKNOWN_AUDIO_BPS = 5_000_000
_CONTAINER_RATIO = 100  # 1 %


def file_bytes(path: Path) -> int:
    """Taille d'une source ; clips du titre pour une playlist Blu-ray."""
    if is_bluray_playlist(path):
        title = title_for_playlist(path)
        return title.size_bytes if title is not None else 0
    try:
        return int(Path(path).stat().st_size)
    except OSError:
        return 0


def stream_bytes(stream: dict[str, object], path: Path, duration_s: float) -> int:
    """Taille d'un flux : statistiques Matroska, sinon débit × durée, sinon fichier entier (borne haute)."""
    whole = file_bytes(path)
    raw_tags = stream.get("tags")
    tags = raw_tags if isinstance(raw_tags, dict) else {}
    for name in ("NUMBER_OF_BYTES", "NUMBER_OF_BYTES-eng"):
        try:
            size = int(str(tags.get(name)))
        except ValueError:
            continue
        if 0 < size <= whole:
            return size
    size = int(stream_bitrate_bps(stream) * stream_duration_s(stream, duration_s) / 8)
    return min(size, whole) if size > 0 else whole


def plan_storage(
    config: EncodeConfig,
    *,
    probes: SizeBudgetProbes,
    pipeline: str,
    native: bool,
    needs_static_hdr_injection: Callable[[VideoEncodeSettings], bool],
    parallel: int = 1,
    raw_copies: Sequence[Path] = (),
) -> tuple[tuple[StoragePhase, ...], bool]:
    """Étapes du job et leurs octets ; second résultat : vrai si une taille de sortie n'est qu'estimée.
    ``raw_copies`` : flux bruts d'abord écrits en MKV daté, gardé jusqu'à la fin."""
    videos = probes.video_tracks(config)
    budget = compute_size_budget(config, probes)
    duration = budget.duration_s
    shares = {id(video): bps for video, bps in budget.video_shares_bps}
    sized = bool(sized_videos(videos))
    # Mode taille : total fixé, quel que soit le partage, sauf les postes que le budget n'a pas pu déduire.
    estimated = bool(budget.unknown)
    tracks: list[TrackStorage] = []
    encoded_total = shared_total = undeducted = prepared = kept = assembly = 0
    for number, video in enumerate(videos, start=1):
        source, index = probes.video_source(config, video), probes.video_stream(video)
        stream = probes.stream_info(source, index)
        source_size = stream_bytes(stream, source, duration)
        copy = str(video.codec or "copy").strip().lower() == "copy"
        spec = None if copy else resolve_rate_control(video.codec, video.rate_control, video.quality_mode)
        # Sans durée (HEVC brut), un débit ne donne pas de taille : celle de la source, comme en qualité constante.
        track_s = stream_duration_s(stream, config.duration_s or 0.0)
        if copy:
            encoded = source_size
        elif track_s <= 0:
            encoded, estimated = source_size, True
        elif video.quality_mode == QualityMode.SIZE:
            encoded = int(max(0.0, shares.get(id(video), 0.0)) * track_s / 8)
        elif spec is not None and spec.bitrate and video.bitrate_kbps > 0:
            encoded = int(video.bitrate_kbps * 1000 * track_s / 8)
        else:
            encoded, estimated = source_size, True
        encoded_total += encoded
        # Postes déjà comptés par le budget : tout sauf les pistes qu'il répartit et celles dont il ignore le débit.
        shared_total += encoded if id(video) in shares or f"vidéo #{number}" in budget.unknown else 0
        undeducted += encoded if f"vidéo #{number}" in budget.unknown else 0

        injected = False
        if pipeline == PIPELINE_NVENCC_DIRECT:
            route, injected = "video", hdr10plus_recomputed(video) or deferred_light_levels(video)
        elif copy and not generates_hdr10plus(video):
            injected = pipeline == PIPELINE_METADATA_INJECT
            route = "normalize" if injected else "direct"
        elif pipeline == PIPELINE_METADATA_INJECT or (pipeline == PIPELINE_MULTI_VIDEO and (
                outputs_dynamic_hdr(video) or deferred_light_levels(video) or needs_static_hdr_injection(video))):
            route, injected = "video", True
        else:
            route = "video" if native or pipeline != PIPELINE_FFMPEG_DIRECT else "direct"
        if copy and route == "direct" and native and _recopied(source):
            assembly += source_size
        tracks.append(TrackStorage(
            encoded=encoded, source=source_size, route=route, rewritten=injected and not native,
        ))
        if is_bluray_playlist(source) and (video.copy_dv or video.bake_dovi_fel or generates_hdr10plus(video)):
            # Passe (BL et pistes, EL) puis P7 assemblée, seule gardée ensuite.
            clip = file_bytes(source)
            prepared, kept = max(prepared, 2 * clip), max(kept, clip)

    dated = sum(file_bytes(source) for source in raw_copies)
    prepared, kept = max(prepared, kept + dated) if dated else prepared, kept + dated
    unknown_audio = sum(1 for name in budget.unknown if name.startswith("audio"))
    reserved = int((budget.reserved_bps + unknown_audio * _UNKNOWN_AUDIO_BPS) * duration / 8)
    output = (budget.target_size_mb * 1024 * 1024 + undeducted
              + int(unknown_audio * _UNKNOWN_AUDIO_BPS * duration / 8) if sized else reserved + shared_total)
    if not (config.duration_s or 0) > 0 and not sized:
        # Durée du job inconnue : les débits du budget ne donnent aucune taille.
        output = encoded_total + sum(
            stream_bytes(probes.stream_info(path := Path(audio.source_path or config.source), audio.stream_index), path, 0)
            for audio in config.audio_tracks)
        estimated = True
    output = max(output, encoded_total)
    output += output // _CONTAINER_RATIO
    others = max(0, output - encoded_total)
    if native and (any(_recopied(path) for path in _container_sources(config))
                   or any(audio.codec != "copy" for audio in config.audio_tracks)
                   or config.track_time_offsets or config.subtitle_conversions or config.subtitle_edits):
        # Sources recopiées en Matroska, audio encodé et pistes réécrites, avant l'assemblage.
        assembly += others
    if native and _recopied(Path(config.source)) and not config.audio_tracks and not config.subtitle_tracks:
        # Aucune piste légère à copier : la vidéo peut porter chapitres et balises.
        assembly += file_bytes(Path(config.source))
    return storage_phases(tracks, output_bytes=output, prepared_bytes=prepared, kept_bytes=kept,
                          assembly_bytes=assembly, parallel=parallel), estimated


def _recopied(source: Path) -> bool:
    """Source recopiée dans un Matroska par l'assemblage natif (ni Matroska, ni flux brut, ni lisible en flux)."""
    suffix = Path(source).suffix.lower()
    return suffix not in _MATROSKA_SUFFIXES and suffix not in RAW_VIDEO_SUFFIXES and not is_streamable_source(source)


def _container_sources(config: EncodeConfig) -> set[Path]:
    return {Path(config.source), *(Path(path) for path in config.tag_sources),
            *(Path(audio.source_path) for audio in config.audio_tracks if audio.source_path),
            *(Path(path) for path, _index in config.subtitle_tracks)}


__all__ = ["file_bytes", "plan_storage", "stream_bytes"]
