"""Encodage d'une playlist Blu-ray Dolby Vision P7 lue une seule fois (lot A3).

La préparation (``core.bluray_p7``) produit ``p7.mkv`` : P7 (BL + EL + RPU), BL brute si une vidéo « base seule » de
la même playlist est retenue (D6), puis l'audio et les sous-titres que l'encodage lit dans la playlist, tous sur la
chronologie de lecture de la playlist. La configuration d'encodage est ensuite substituée : chaque référence à la
playlist (vidéos, audio, sous-titres, décalages, source principale) lit l'artefact ; plus aucune lecture ``bluray:``
après la passe, plus de compensation du départ des couches.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path

from core.bluray_dovi import BluRayDolbyVision
from core.workflows.encode.models import EncodeConfig, VideoEncodeSettings
from core.workflows.remux_bluray_dovi import PlaylistKey, playlist_key

#: Dossier fictif des artefacts prévus (aperçus, validation : rien n'est lu ni écrit).
PLANNED_ROOT = Path("<P7>")


@dataclass(frozen=True)
class EncodePlaylistPlan:
    """Préparation d'une playlist : couple, flux audio / sous-titres retenus (index démultiplexés), BL brute."""

    source: Path
    pair: BluRayDolbyVision
    retained: tuple[int, ...]
    raw_base: bool


@dataclass(frozen=True)
class EncodePlaylistArtifact:
    """Artefact d'une playlist et rang de chaque flux retenu dans ``p7.mkv``."""

    path: Path
    ranks: dict[int, int]
    raw_base_rank: int | None
    el_type: str | None = None
    #: Avance de l'artefact sur la lecture de la playlist (ms).
    advance_ms: int = 0


def _videos(config: EncodeConfig) -> list[VideoEncodeSettings]:
    return list(config.video_tracks) or ([config.video] if config.video is not None else [])


def _source(config: EncodeConfig, path: Path | None) -> Path:
    return Path(path or config.source)


def plan_playlists(config: EncodeConfig, pairs: dict[PlaylistKey, tuple[Path, BluRayDolbyVision]]
                   ) -> list[EncodePlaylistPlan]:
    """Playlists à préparer (``pairs`` : couples retenus par titre lu), d'après les pistes que l'encodage y lit :
    audio, sous-titres en liste explicite, vidéo « base seule » du même couple (BL brute, D6)."""
    plans = []
    for key, (source, pair) in pairs.items():
        retained = {int(audio.stream_index) for audio in config.audio_tracks
                    if playlist_key(_source(config, audio.source_path)) == key}
        retained |= {int(index) for path, index in config.subtitle_tracks if playlist_key(path) == key}
        raw_base = any(video.bluray_base_only and int(video.stream_index or 0) == pair.base_index
                       and playlist_key(_source(config, video.source_path)) == key for video in _videos(config))
        plans.append(EncodePlaylistPlan(source, pair, tuple(sorted(retained)), raw_base))
    return plans


def planned_artifact(plan: EncodePlaylistPlan, rank: int) -> EncodePlaylistArtifact:
    """Artefact prévu (même numérotation qu'à l'exécution : P7, BL brute, puis flux retenus dans l'ordre)."""
    first = 2 if plan.raw_base else 1
    return EncodePlaylistArtifact(PLANNED_ROOT / f"bluray-dovi-{rank}" / "p7.mkv",
                                  {index: first + position for position, index in enumerate(plan.retained)},
                                  1 if plan.raw_base else None)


def substitute(config: EncodeConfig,
               artifacts: dict[PlaylistKey, tuple[EncodePlaylistPlan, EncodePlaylistArtifact]]) -> EncodeConfig:
    """Configuration qui lit chaque playlist préparée dans son artefact. Les références sont explicites avant
    l'appel (source de chaque piste audio, liste des sous-titres)."""
    if not artifacts:
        return config

    def lookup(path: Path | None) -> tuple[EncodePlaylistPlan, EncodePlaylistArtifact] | None:
        return artifacts.get(playlist_key(_source(config, path)))

    def video(settings: VideoEncodeSettings) -> VideoEncodeSettings:
        found = lookup(settings.source_path)
        if found is None:
            return settings
        plan, artifact = found
        if int(settings.stream_index or 0) != plan.pair.base_index:
            # EL physique ou autre vidéo du titre préparé : la P7 contient déjà l'EL (D6), aucune relecture du disque.
            raise ValueError(f"Vidéo supplémentaire de {plan.source.name} retenue avec la P7 : non prise en charge ; "
                             "retirez-la ou choisissez « Remux HDR10, base seule ».")
        if settings.bluray_base_only:
            if artifact.raw_base_rank is None:
                raise ValueError(f"BL brute de {plan.source.name} absente de l'artefact Dolby Vision.")
            return dataclasses.replace(settings, source_path=artifact.path, stream_index=artifact.raw_base_rank)
        el_type = artifact.el_type or plan.pair.el_type
        return dataclasses.replace(
            settings, source_path=artifact.path, stream_index=0,
            dovi_source_profile=f"p7_{el_type.lower()}" if el_type else settings.dovi_source_profile,
            # Artefact Matroska ordinaire : ses paquets portent le départ de chaque piste, les règles génériques
            # (départ d'un flux dans sa source) le restaurent après une étape vidéo seule.
            bluray_dovi_el_type=el_type, bluray_dovi_start_offset_s=None,
        )

    def stream(path: Path, index: int) -> tuple[Path, int]:
        found = lookup(path)
        if found is None:
            return Path(path), int(index)
        _plan, artifact = found
        if int(index) not in artifact.ranks:
            raise ValueError(f"Piste {index} de {Path(path).name} absente de l'artefact Dolby Vision.")
        return artifact.path, artifact.ranks[int(index)]

    videos = [video(settings) for settings in _videos(config)]
    # Délai vidéo d'une ligne désignée (P7 ou BL brute du même flux de la playlist) : sur sa piste seule.
    video_lines = {settings.track_entry_id: (Path(settings.source_path or config.source), int(settings.stream_index))
                   for settings in videos if settings.track_entry_id}
    audio_tracks = []
    for audio in config.audio_tracks:
        # LPCM de la playlist lu en FLAC dans l'artefact (D8) : copie = FLAC sans perte.
        path, index = stream(_source(config, audio.source_path), audio.stream_index)
        audio_tracks.append(dataclasses.replace(audio, source_path=path, stream_index=index))
    subtitles = [stream(path, index) for path, index in config.subtitle_tracks]
    edits = dict(config.subtitle_edits)  # instants de la playlist ramenés à la chronologie de l'artefact
    for (path, _index), entry in zip(config.subtitle_tracks, config.subtitle_entry_ids):
        found = lookup(path)
        if found is not None and entry in edits:
            edits[entry] = edits[entry].translated(found[1].advance_ms)
    offsets = []
    for offset in config.track_time_offsets:
        found = lookup(offset.source_path)
        if found is None:
            offsets.append(offset)
            continue
        plan, artifact = found
        if offset.track_type.strip().lower() == "video":
            line = video_lines.get(offset.track_entry_id or "")
            if line is not None and line[0] == artifact.path:
                offsets.append(dataclasses.replace(offset, source_path=line[0], stream_index=line[1]))
                continue
            if int(offset.stream_index) == plan.pair.base_index:
                offsets.append(dataclasses.replace(offset, source_path=artifact.path, stream_index=0))
                if artifact.raw_base_rank is not None:
                    offsets.append(dataclasses.replace(offset, source_path=artifact.path,
                                                       stream_index=artifact.raw_base_rank))
            continue
        if int(offset.stream_index) in artifact.ranks:
            offsets.append(dataclasses.replace(offset, source_path=artifact.path,
                                               stream_index=artifact.ranks[int(offset.stream_index)]))
    main = lookup(config.source)
    replaced = dataclasses.replace(
        config,
        source=main[1].path if main is not None else config.source,
        video=videos[0] if videos else config.video,
        video_tracks=videos if config.video_tracks else [],
        audio_tracks=audio_tracks,
        subtitle_tracks=subtitles,
        subtitle_edits=edits,
        track_time_offsets=offsets,
        tag_sources=[path for path in config.tag_sources if lookup(path) is None],
        attachment_streams=[(path, index) for path, index in config.attachment_streams if lookup(path) is None],
        playlist_timeline_sources=[*config.playlist_timeline_sources,
                                   *(str(artifact.path) for _plan, artifact in artifacts.values())],
    )
    return replaced


def planned_substitution(config: EncodeConfig, converted: list[VideoEncodeSettings]) -> EncodeConfig:
    """Configuration prévue (aperçus, validation, choix du muxage) : playlists des vidéos ``converted`` lues dans
    leur artefact prévu, mêmes rangs qu'à l'exécution ; rien n'est lu."""
    pairs: dict[PlaylistKey, tuple[Path, BluRayDolbyVision]] = {}
    for settings in converted:
        source = _source(config, settings.source_path)
        pairs.setdefault(playlist_key(source), (source, BluRayDolbyVision(
            int(settings.stream_index or 0), -1, 0, 0, settings.bluray_dovi_el_type, 0, 0, "")))
    explicit = dataclasses.replace(config, audio_tracks=[
        dataclasses.replace(audio, source_path=_source(config, audio.source_path)) for audio in config.audio_tracks])
    plans = plan_playlists(explicit, pairs)
    return substitute(explicit, {playlist_key(plan.source): (plan, planned_artifact(plan, rank))
                                 for rank, plan in enumerate(plans)})


def explicit_references(config: EncodeConfig, subtitles: list[tuple[Path, int]]) -> EncodeConfig:
    """Références rendues explicites avant substitution : source de chaque piste audio, liste des sous-titres
    (copie générique résolue, même ordre, mêmes métadonnées de sortie), identifiant de chaque ligne. Un délai sans
    identifiant est rattaché à la seule ligne de son chemin d'origine : deux chemins du même titre (``PLAYLIST`` et
    ``BACKUP``) deviennent le même flux de l'artefact, leurs délais restent à leur ligne."""
    videos = [dataclasses.replace(video, track_entry_id=video.track_entry_id or f"ligne-video-{rank}")
              for rank, video in enumerate(_videos(config))]
    audio = [dataclasses.replace(track, source_path=_source(config, track.source_path),
                                 track_entry_id=track.track_entry_id or f"ligne-audio-{rank}")
             for rank, track in enumerate(config.audio_tracks)]
    known = list(config.subtitle_entry_ids) if len(config.subtitle_entry_ids) == len(subtitles) else []
    subtitle_ids = [(known[rank] if known and known[rank] else f"ligne-subtitle-{rank}")
                    for rank in range(len(subtitles))]
    lines: dict[tuple[str, Path, int], list[str]] = {}
    for video in videos:
        lines.setdefault(("video", _source(config, video.source_path), int(video.stream_index or 0)),
                         []).append(str(video.track_entry_id))
    for track in audio:
        lines.setdefault(("audio", Path(track.source_path or config.source), int(track.stream_index)),
                         []).append(str(track.track_entry_id))
    for (path, index), entry in zip(subtitles, subtitle_ids):
        lines.setdefault(("subtitle", Path(path), int(index)), []).append(entry)
    offsets = []
    for offset in config.track_time_offsets:
        same = lines.get((offset.track_type.strip().lower(), Path(offset.source_path), int(offset.stream_index)), [])
        if not offset.track_entry_id and len(same) == 1:
            offset = dataclasses.replace(offset, track_entry_id=same[0])
        offsets.append(offset)
    return dataclasses.replace(
        config,
        video=videos[0] if videos else config.video,
        video_tracks=videos if config.video_tracks else [],
        audio_tracks=audio, subtitle_tracks=list(subtitles), subtitle_entry_ids=subtitle_ids,
        track_time_offsets=offsets,
    )


__all__ = ["EncodePlaylistArtifact", "EncodePlaylistPlan", "PLANNED_ROOT", "explicit_references",
           "plan_playlists", "planned_artifact", "planned_substitution", "substitute"]
