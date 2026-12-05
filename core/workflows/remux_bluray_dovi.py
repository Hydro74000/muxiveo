"""Vidéos Dolby Vision Blu-ray à double couche retenues : reconstituées en P7 avant le muxage final."""
from dataclasses import replace
from pathlib import Path
from typing import Callable

from core.bluray_dovi import BluRayDolbyVision, prepare_bluray_dolby_vision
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


def prepare_remux_bluray_dovi(
    config: RemuxConfig, work_dir: Path, *, ffmpeg: str, ffprobe: str, dovi_tool: str,
    run: Callable[[list[str], str], object], cancelled: Callable[[], bool], native: bool = False,
) -> RemuxConfig:
    """Configuration dont chaque vidéo P7 retenue lit sa piste reconstituée (une préparation par couple)."""
    sources = list(config.sources)
    offsets = dict(config.input_timestamp_offsets)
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
            path = prepare_bluray_dolby_vision(
                source_path, pair, work_dir / f"bluray-dovi-{len(prepared)}",
                ffmpeg=ffmpeg, ffprobe=ffprobe, dovi_tool=dovi_tool, run=run, cancelled=cancelled,
            )
            prepared[key] = path
            # FFmpeg ramène chaque entrée à son départ déclaré : origine de la piste vidéo seule
            # rétablie, pour que l'audio de la playlist reste aligné.
            if not native:
                from core.workflows.common.audio_timestamps import probe_timestamp_payload, timestamp_seconds

                payload = probe_timestamp_payload(path, ffprobe, cancel_cb=cancelled)
                container = payload.get("format")
                offsets[path] = timestamp_seconds(container.get("start_time") if isinstance(container, dict) else None)
        path = prepared[key]
        index = max(entry.file_index for entry in sources) + 1
        origin = f"{deterministic_source_identity(source_path)}:p7:{pair.base_pid}"
        sources.append(SourceInput(
            path, index, [replace(track, mkv_tid=0, bluray_dolby_vision=None)], origin_identity=origin,
        ))
        order[position] = (index, 0, track.entry_id)
    if not prepared:
        return config
    return replace(config, sources=sources, track_order=order, input_timestamp_offsets=offsets)
