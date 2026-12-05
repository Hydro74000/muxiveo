"""Vidéos Dolby Vision Blu-ray à double couche retenues : reconstituées en P7 avant le muxage final."""
from dataclasses import replace
from pathlib import Path
from typing import Callable

from core.bluray_dovi import BluRayDolbyVision, layers_timeline, prepare_bluray_dolby_vision
from core.matroska.mux_plan import deterministic_source_identity
from core.matroska.reader import MatroskaReader
from core.workflows.remux_mapping import resolve_mapped_tracks
from core.workflows.remux_models import RemuxConfig, RemuxError, SourceInput


def bluray_dovi_video_positions(config: RemuxConfig) -> tuple[int, ...]:
    """Rangs, parmi les vidéos de sortie, des pistes Blu-ray reconstituées en P7."""
    if not any(track.bluray_dolby_vision for source in config.sources for track in source.tracks):
        return ()
    return tuple(
        track.out_type_index for track in resolve_mapped_tracks(config)
        if track.track.bluray_dolby_vision is not None and not track.track.bluray_base_only
    )


def validate_bluray_dovi_output(path: Path, video_positions: tuple[int, ...]) -> None:
    """Refus si une vidéo reconstituée ne porte pas le record Dolby Vision P7 (BL + EL + RPU)."""
    if not video_positions:
        return
    video = [track for track in MatroskaReader(path).tracks() if track.track_type == 1]
    for index in video_positions:
        records = (
            mapping.get("extra_data")
            for mapping in video[index].block_addition_mappings
            if mapping.get("type") == int.from_bytes(b"dvcC", "big")
        ) if index < len(video) else ()
        if not any(
            isinstance(record, bytes) and len(record) >= 5
            and record[2] >> 1 == 7 and record[3] & 7 == 7
            for record in records
        ):
            raise RemuxError(f"Signalisation Dolby Vision P7 absente de la piste vidéo #{index + 1}.")


#: Dossier des vidéos P7 dans les aperçus : créé au lancement seulement.
PLANNED_WORK_DIR = Path("<dossier de travail>")


def _with_prepared_videos(
    config: RemuxConfig, artifact: Callable[[Path, BluRayDolbyVision, int], Path],
) -> tuple[RemuxConfig, dict[tuple[Path, BluRayDolbyVision], Path]]:
    """Configuration dont chaque vidéo P7 retenue lit ``artifact(source, couple, rang)`` (un par couple)."""
    sources = list(config.sources)
    order = list(config.track_order)
    prepared: dict[tuple[Path, BluRayDolbyVision], Path] = {}
    for position, mapped in enumerate(resolve_mapped_tracks(config)):
        track = mapped.track
        if track.bluray_dolby_vision is None or track.bluray_base_only:
            continue
        pair = track.bluray_dolby_vision
        source_path = Path(mapped.source_path)
        key = (source_path, pair)
        if key not in prepared:
            prepared[key] = artifact(source_path, pair, len(prepared))
        index = max(entry.file_index for entry in sources) + 1
        origin = f"{deterministic_source_identity(source_path)}:p7:{pair.base_pid}"
        sources.append(SourceInput(
            prepared[key], index, [replace(track, mkv_tid=0, bluray_dolby_vision=None)], origin_identity=origin,
        ))
        order[position] = (index, 0, track.entry_id)
    if not prepared:
        return config, prepared
    return replace(config, sources=sources, track_order=order), prepared


def planned_remux_bluray_dovi(config: RemuxConfig) -> RemuxConfig:
    """Configuration du muxage final telle qu'après la préparation P7 (aperçus : rien n'est lu ni écrit)."""
    planned, _prepared = _with_prepared_videos(
        config, lambda _source, _pair, rank: PLANNED_WORK_DIR / f"bluray-dovi-{rank}" / "p7.mkv",
    )
    return planned


def prepare_remux_bluray_dovi(
    config: RemuxConfig, work_dir: Path, *, ffmpeg: str, ffprobe: str, dovi_tool: str,
    run: Callable[[list[str], str], object], cancelled: Callable[[], bool], native: bool = False,
) -> RemuxConfig:
    """Configuration dont chaque vidéo P7 retenue lit sa piste reconstituée (une préparation par couple).

    Vidéo placée sur la chronologie que FFmpeg donne aux autres pistes de la playlist (même origine :
    celle de ces pistes, :func:`layers_timeline`). Vidéo antérieure à toutes : ces pistes sont retardées
    d'autant, par ``-itsoffset`` sur la playlist (muxage FFmpeg) ou à sa canonicalisation (muxage natif).
    Muxage FFmpeg : départ de la vidéo rétabli par ``-itsoffset`` sur la P7, que FFmpeg ramène à zéro.
    """
    retained: dict[Path, list[int]] = {}
    for mapped in resolve_mapped_tracks(planned_remux_bluray_dovi(config)):
        retained.setdefault(Path(mapped.source_path), []).append(int(mapped.stream_index))
    offsets = dict(config.input_timestamp_offsets)
    canonical = dict(config.canonical_input_offsets)
    starts: dict[Path, float] = {}

    def artifact(source: Path, pair: BluRayDolbyVision, rank: int) -> Path:
        start, shift = layers_timeline(
            source, pair, ffprobe, retained_streams=retained.get(source, []), cancelled=cancelled,
        )
        path = prepare_bluray_dolby_vision(
            source, pair, work_dir / f"bluray-dovi-{rank}",
            ffmpeg=ffmpeg, ffprobe=ffprobe, dovi_tool=dovi_tool, run=run, cancelled=cancelled, start_s=start,
        )
        starts[path] = start
        if shift:
            target = canonical if native else offsets
            target[source] = target.get(source, 0.0) + shift
        return path

    prepared_config, prepared = _with_prepared_videos(config, artifact)
    if not prepared:
        return config
    if not native:
        offsets.update(starts)
    return replace(prepared_config, input_timestamp_offsets=offsets, canonical_input_offsets=canonical)
