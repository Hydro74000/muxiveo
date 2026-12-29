from __future__ import annotations

from collections.abc import Collection, Mapping
from pathlib import Path
from typing import TypeVar

from core.subtitles.cue_edits import CueEdits
from core.workflows.encode.models import EncodeConfig, EncodeError
from core.workflows.common.track_types import TrackTimeOffset
from core.workflows.common.sync_rewrite import normalized_sync_rewrite_mode
from core.workflows.encode.runtime_helpers import EncodeOffsetInputSpec
from core.workflows.sync_calibration import SyncCalibration, resolve_track_sync

from .plan_models import MapKey, TrackMapping

_T = TypeVar("_T")


def offset_seconds(offset_ms: int) -> str:
    return f"{abs(int(offset_ms)) / 1000.0:.3f}"


def _resolved_track_sync(raw: TrackTimeOffset, track_type: str) -> tuple[int, SyncCalibration | None]:
    """Valide le payload avant de le réduire : un document invalide ne devient jamais un simple offset."""
    calibration = None
    if raw.calibration is not None and track_type in {"audio", "subtitle"}:
        try:
            calibration = SyncCalibration.from_dict(raw.calibration)
        except ValueError as exc:
            raise EncodeError(f"Calibration de synchronisation invalide (source={raw.source_path}, "
                              f"piste={raw.stream_index}).") from exc
    return resolve_track_sync(calibration, int(raw.offset_ms), track_type)


def track_time_offset_lookup(config: EncodeConfig) -> dict[tuple[str, Path, int], int]:
    lookup: dict[tuple[str, Path, int], int] = {}
    for raw in config.track_time_offsets:
        if not isinstance(raw, TrackTimeOffset):
            continue
        track_type = str(raw.track_type or "").strip().lower()
        if track_type not in {"video", "audio", "subtitle"}:
            continue
        offset, _calibration = _resolved_track_sync(raw, track_type)
        lookup[(track_type, Path(raw.source_path), int(raw.stream_index))] = offset
    return lookup


def track_time_offset_mode_lookup(config: EncodeConfig) -> dict[tuple[str, Path, int], str]:
    lookup: dict[tuple[str, Path, int], str] = {}
    for raw in config.track_time_offsets:
        if not isinstance(raw, TrackTimeOffset):
            continue
        track_type = str(raw.track_type or "").strip().lower()
        if track_type not in {"video", "audio", "subtitle"}:
            continue
        mode = normalized_sync_rewrite_mode(str(getattr(raw, "sync_rewrite_mode", "") or ""))
        if mode:
            lookup[(track_type, Path(raw.source_path), int(raw.stream_index))] = mode
    return lookup


def track_time_offset_calibration_lookup(config: EncodeConfig) -> dict[tuple[str, Path, int], dict]:
    """Calibrations multi-segments/cadence par piste (audio/sous-titres)."""
    lookup: dict[tuple[str, Path, int], dict] = {}
    for raw in config.track_time_offsets:
        if not isinstance(raw, TrackTimeOffset):
            continue
        track_type = str(raw.track_type or "").strip().lower()
        if track_type in {"audio", "subtitle"}:
            _offset, projected = _resolved_track_sync(raw, track_type)
            if projected is not None:
                lookup[(track_type, Path(raw.source_path), int(raw.stream_index))] = projected.to_dict()
    return lookup


def _subtitle_line_lookup(config: EncodeConfig, by_line: Mapping[str, _T], missing: str) -> dict[
        tuple[str, Path, int], _T]:
    """Réglage de ligne (identifiant) rendu par (``subtitle``, source, index) d'après ``subtitle_tracks`` et
    ``subtitle_entry_ids``, alignées par toutes les transformations (chemins absolus, alias, artefact P7) ; réglage sans
    ligne : ``EncodeError`` (jamais une copie de la piste sans lui)."""
    lookup: dict[tuple[str, Path, int], _T] = {}
    found: set[str] = set()
    for (path, index), entry in zip(config.subtitle_tracks, config.subtitle_entry_ids):
        if entry in by_line:
            lookup[("subtitle", Path(path), int(index))] = by_line[entry]
            found.add(entry)
    if found != set(by_line):
        raise EncodeError(missing)
    return lookup


def subtitle_conversion_lookup(
    config: EncodeConfig,
) -> dict[tuple[str, Path, int], tuple[str, str, tuple[tuple[str, str], ...]]]:
    """Conversions OCR (conversion, langue, corrections) par piste de sortie."""
    return _subtitle_line_lookup(config, config.subtitle_conversions,
                                 "Conversion OCR d'un sous-titre absent de la sortie : piste introuvable.")


def subtitle_edits_lookup(config: EncodeConfig) -> dict[tuple[str, Path, int], CueEdits]:
    """Retouches des répliques par piste de sortie."""
    return _subtitle_line_lookup(config, {entry: edits for entry, edits in config.subtitle_edits.items() if edits},
                                 "Retouches d'un sous-titre absent de la sortie : piste introuvable.")


def unmade_subtitle_rewrite(
    conversions: Collection[tuple[str, Path, int]], edits: Collection[tuple[str, Path, int]],
    made: Collection[tuple[Path, int]],
) -> str:
    """Première conversion OCR ou retouche non écrite, en clair ; vide si tout est fait."""
    for _kind, path, index in conversions:
        if (path, index) not in made:
            return (f"Conversion OCR non réalisée pour un sous-titre image (#{index} de {Path(path).name}) : "
                    "jamais copié en image.")
    for _kind, path, index in edits:
        if (path, index) not in made:
            return f"Retouches du sous-titre #{index} de {Path(path).name} non écrites : jamais copié sans elles."
    return ""


def track_offset_ms(
    lookup: dict[tuple[str, Path, int], int],
    *,
    track_type: str,
    source_path: Path,
    stream_index: int,
    allow_single_video_source_fallback: bool = True,
) -> int:
    key = (str(track_type).strip().lower(), Path(source_path), int(stream_index))
    if key in lookup:
        return int(lookup[key])
    if allow_single_video_source_fallback and key[0] == "video":
        matches = [
            int(value)
            for (candidate_type, candidate_source, _candidate_stream), value in lookup.items()
            if candidate_type == "video" and candidate_source == key[1]
        ]
        if len(matches) == 1:
            return matches[0]
    return 0


def build_offset_specs(
    config: EncodeConfig,
    *,
    track_mappings: list[TrackMapping],
    offset_lookup: dict[tuple[str, Path, int], int] | None = None,
) -> list[EncodeOffsetInputSpec]:
    lookup = offset_lookup if offset_lookup is not None else track_time_offset_lookup(config)
    specs: list[EncodeOffsetInputSpec] = []
    for map_key, input_path, input_stream_index in track_mappings:
        source_path, source_stream_index, track_type = map_key
        offset_ms = track_offset_ms(
            lookup,
            track_type=track_type,
            source_path=source_path,
            stream_index=source_stream_index,
        )
        if offset_ms == 0:
            continue
        if track_type == "video" and offset_ms < 0:
            raise EncodeError(
                "Décalage vidéo négatif interdit : "
                f"source={source_path}, stream={source_stream_index}, offset={offset_ms} ms"
            )
        specs.append(
            EncodeOffsetInputSpec(
                map_key=(Path(source_path), int(source_stream_index), str(track_type)),
                input_path=input_path,
                input_stream_index=int(input_stream_index),
                offset_ms=int(offset_ms),
            )
        )
    return specs


def video_map_arg(
    default_map: tuple[int, int],
    *,
    offset_remap: dict[MapKey, tuple[int, int]],
    map_key: MapKey,
) -> str:
    remapped = offset_remap.get(map_key)
    if remapped is None:
        stream_index = int(default_map[1])
        if stream_index == 0:
            return f"{int(default_map[0])}:v:0"
        return f"{int(default_map[0])}:{stream_index}"
    return f"{int(remapped[0])}:{int(remapped[1])}"
