"""HEVC brut copié par un encodage : écrit d'abord en MKV daté (``remux_raw_video.write_dated_mkv``), lu ensuite.

Sans horodatage, ses images B ne peuvent pas être copiées par FFmpeg, ni recevoir un HDR10+ généré. Toutes les
références au flux lisent le MKV préparé ; un flux sans images B reste copié directement.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from pathlib import Path

from core.file_types import RAW_HEVC_SUFFIXES
from core.workflows.encode.hdr10plus_output import generates_hdr10plus
from core.workflows.encode.models import EncodeConfig, VideoEncodeSettings


def raw_copies(config: EncodeConfig, reordered: Callable[[Path], bool]) -> list[Path]:
    """Flux HEVC bruts à préparer : copiés avec des images B (``reordered``) ou avec un HDR10+ généré."""
    videos = config.video_tracks or ([config.video] if config.video is not None else [])
    found = dict.fromkeys(
        source for video in videos
        if video.codec == "copy" and (source := Path(video.source_path or config.source)).suffix.lower() in RAW_HEVC_SUFFIXES
        and (generates_hdr10plus(video) or reordered(source)))
    return list(found)


def prepared_path(source: Path, rank: int, work_dir: Path) -> Path:
    # Nom abrégé : 40 caractères tiennent en 160 octets, sous la limite des systèmes de fichiers (255).
    return work_dir / f"raw_{rank}_{source.stem[:40]}.mkv"


def substitute(config: EncodeConfig, prepared: dict[Path, Path]) -> EncodeConfig:
    """Configuration qui lit chaque flux brut dans son MKV ; il ne donne toujours ni chapitres ni balises."""
    if not prepared:
        return config

    def moved(path: Path | None) -> Path | None:
        return prepared.get(Path(path or config.source), path)

    def video(settings: VideoEncodeSettings) -> VideoEncodeSettings:
        path = moved(settings.source_path)
        return settings if path == settings.source_path else dataclasses.replace(settings, source_path=path, stream_index=0)

    tracks = [video(settings) for settings in config.video_tracks]
    return dataclasses.replace(
        config,
        source=prepared.get(Path(config.source), config.source),
        video=tracks[0] if tracks else video(config.video) if config.video is not None else None,
        video_tracks=tracks,
        track_time_offsets=[dataclasses.replace(offset, source_path=prepared[Path(offset.source_path)], stream_index=0)
                            if Path(offset.source_path) in prepared else offset for offset in config.track_time_offsets],
        tag_sources=[path for path in config.tag_sources if Path(path) not in prepared],
    )


__all__ = ["prepared_path", "raw_copies", "substitute"]
