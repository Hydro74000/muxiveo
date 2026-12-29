"""Bridge helpers between remux and encode workflow configurations."""

from __future__ import annotations

from dataclasses import replace as dataclasses_replace
from pathlib import Path

from core.subtitles.cue_edits import CueEdits
from core.workflows.common.sync_rewrite import converted
from core.workflows.common.track_types import TrackMetaPatch, TrackOffset, TrackType
from core.workflows.encode.models import EncodeConfig
from core.workflows.remux_models import RemuxConfig, TrackEntry
from core.workflows.remux_mapping import track_sync_payload
from core.workflows.sync_calibration import resolve_track_sync


def merge_remux_into_encode_config(
    encode_cfg: EncodeConfig,
    remux_cfg: RemuxConfig,
) -> EncodeConfig:
    """Enrichit l'encode config avec les informations issues du remux panel."""
    sub_tracks: list[tuple[Path, int]] = []
    attachment_streams: list[tuple[Path, int]] = []
    tag_sources: list[Path] = []

    source_by_index = {src.file_index: src for src in remux_cfg.sources}
    remux_track_map: dict[tuple[Path, int], TrackEntry] = {}
    remux_track_map_by_id: dict[str, TrackEntry] = {}
    source_index_by_entry: dict[str, int] = {}

    for src in remux_cfg.sources:
        for track in src.tracks:
            remux_track_map[(src.path, track.mkv_tid)] = track
            remux_track_map_by_id[track.entry_id] = track
            source_index_by_entry[track.entry_id] = src.file_index
        for att in src.selected_attachments:
            attachment_streams.append((src.path, att.index))
        if src.copy_tags:
            tag_sources.append(src.path)

    ordered_tracks: list[tuple[Path, TrackEntry]] = []
    for item in remux_cfg.track_order:
        file_index = int(item[0])
        mkv_tid = int(item[1])
        entry_id = str(item[2]).strip() if len(item) > 2 else ""
        ordered_source = source_by_index.get(file_index)
        if ordered_source is None:
            continue
        # Ancien format sans identifiant : piste cherchée dans l'occurrence désignée (deux occurrences du même
        # fichier ont chacune leurs lignes).
        ordered_track = (
            remux_track_map_by_id.get(entry_id)
            if entry_id
            else next((track for track in ordered_source.tracks if track.mkv_tid == mkv_tid), None)
        )
        if ordered_track is None:
            continue
        ordered_tracks.append((ordered_source.path, ordered_track))

    # La sélection du job conteneur fait foi, même vide (tous les sous-titres
    # décochés) : jamais de repli sur la copie générique du panneau Encodage.
    sub_lines = [(src_path, track) for src_path, track in ordered_tracks if track.track_type == "subtitle"]
    sub_tracks = [(src_path, track.mkv_tid) for src_path, track in sub_lines]

    tag_overrides = remux_cfg.tag_overrides
    track_meta_edits: list[TrackMetaPatch] = []
    track_time_offsets: list[TrackOffset] = []
    video_tracks = encode_cfg.video_tracks or ([encode_cfg.video] if encode_cfg.video is not None else [])

    def _make_edit(track_order: int, track: TrackEntry) -> TrackMetaPatch | None:
        lang = (track.language or "").strip()
        orig_lang = (track.orig_language or "").strip()
        title = (track.title or "").strip()
        # Titre / langue vides = effacés en sortie (sinon repris du flux source). Une variante
        # (clone) a pour valeurs d'origine celles du clone, pas celles du flux physique.
        is_clone = bool(track.source_entry_id)
        title_cleared = not title and (bool((track.orig_title or "").strip()) or is_clone)
        if not lang and (orig_lang or is_clone):
            lang = "und"
        has_flag_state = any((
            not track.flag_enabled,
            track.flag_default,
            track.flag_forced,
            track.flag_hearing_impaired,
            track.flag_visual_impaired,
            track.flag_original,
            track.flag_commentary,
        ))
        has_flag_change = any((
            track.flag_enabled != track.orig_flag_enabled,
            track.flag_default != track.orig_flag_default,
            track.flag_forced != track.orig_flag_forced,
            track.flag_hearing_impaired != track.orig_flag_hearing_impaired,
            track.flag_visual_impaired != track.orig_flag_visual_impaired,
            track.flag_original != track.orig_flag_original,
            track.flag_commentary != track.orig_flag_commentary,
        ))
        if not lang and not title and not title_cleared and not has_flag_state and not has_flag_change:
            return None
        return TrackMetaPatch(
            track_order=track_order,
            language=lang,
            title=title if title else ("" if title_cleared else None),
            flag_enabled=track.flag_enabled,
            flag_default=track.flag_default,
            flag_forced=track.flag_forced,
            flag_hearing_impaired=track.flag_hearing_impaired,
            flag_visual_impaired=track.flag_visual_impaired,
            flag_original=track.flag_original,
            flag_commentary=track.flag_commentary,
        )

    def _append_track_offset(track_type: str, src_path: Path, stream_index: int, track: TrackEntry | None) -> None:
        if track is None:
            return
        offset_ms = int(getattr(track, "time_shift_ms", 0) or 0)
        calibration = track_sync_payload(remux_cfg, track, source_index_by_entry[track.entry_id])
        measured = calibration is not None
        offset_ms, projected = resolve_track_sync(calibration, offset_ms, track_type)
        calibration = projected.to_dict() if projected is not None else None
        if offset_ms == 0 and calibration is None and not measured:
            return  # aucun réglage ; une mesure à 0 ms est gardée (provenance de la synchro)
        track_time_offsets.append(TrackOffset(
            track_type=track_type,
            source_path=src_path,
            stream_index=int(stream_index),
            offset_ms=offset_ms,
            sync_rewrite_mode=str(getattr(track, "sync_rewrite_mode", "") or ""),
            calibration=calibration,
            track_entry_id=track.entry_id,
            measured=measured,
        ))

    def _find_track(src_path: Path, stream_index: int, track_type: str) -> TrackEntry | None:
        track = remux_track_map.get((src_path, stream_index))
        if track is not None and track.track_type == track_type:
            return track
        return None

    # Lignes sans identifiant : appariées dans l'ordre des lignes du job conteneur (k-ième piste du même flux ↔ k-ième
    # ligne), jamais à la dernière piste indexée par chemin ; l'identifiant trouvé leur est rendu.
    # Identifiants explicites réservés d'abord : une ligne déjà désignée n'est jamais rendue à une ligne anonyme.
    claimed = {str(entry) for entry in (*(video.track_entry_id for video in video_tracks),
                                        *(audio.track_entry_id for audio in encode_cfg.audio_tracks)) if entry}
    pending: dict[tuple[str, Path, int], list[TrackEntry]] = {}
    for src_path, track in ordered_tracks:
        if track.entry_id in claimed:
            continue
        pending.setdefault((track.track_type, Path(src_path), int(track.mkv_tid)), []).append(track)

    def _next_line(track_type: str, src_path: Path, stream_index: int) -> TrackEntry | None:
        queue = pending.get((track_type, Path(src_path), int(stream_index)))
        if queue:
            return queue.pop(0)
        found = _find_track(Path(src_path), int(stream_index), track_type)
        return None if found is not None and found.entry_id in claimed else found

    resolved_videos = []
    for video_order, video_settings in enumerate(video_tracks, start=1):
        video_src = Path(video_settings.source_path or encode_cfg.source)
        if video_settings.track_entry_id:
            video_entry = remux_track_map_by_id.get(video_settings.track_entry_id)
        else:
            video_entry = _next_line("video", video_src, int(video_settings.stream_index))
            if video_entry is not None:
                video_settings = dataclasses_replace(video_settings, track_entry_id=video_entry.entry_id)
        resolved_videos.append(video_settings)
        if video_entry is None:
            continue
        edit = _make_edit(video_order, video_entry)
        if edit:
            track_meta_edits.append(edit)
        _append_track_offset(TrackType.VIDEO.value, video_src, int(video_settings.stream_index), video_entry)

    video_tracks = resolved_videos
    audio_offset = len(video_tracks) + 1
    resolved_audio = []
    for audio_order, audio_settings in enumerate(encode_cfg.audio_tracks):
        src_path = audio_settings.source_path or encode_cfg.source
        if audio_settings.track_entry_id:
            audio_entry = remux_track_map_by_id.get(audio_settings.track_entry_id)
        else:
            audio_entry = _next_line("audio", Path(src_path), int(audio_settings.stream_index))
            if audio_entry is not None:
                audio_settings = dataclasses_replace(audio_settings, track_entry_id=audio_entry.entry_id)
        resolved_audio.append(audio_settings)
        if audio_entry is None:
            continue
        edit = _make_edit(audio_offset + audio_order, audio_entry)
        if edit:
            track_meta_edits.append(edit)
        _append_track_offset(TrackType.AUDIO.value, src_path, audio_settings.stream_index, audio_entry)

    sub_offset = audio_offset + len(encode_cfg.audio_tracks)
    subtitle_conversions: dict[str, tuple[str, str, tuple[tuple[str, str], ...]]] = {}
    subtitle_edits: dict[str, CueEdits] = {}
    for sub_order, (sub_path, subtitle_entry) in enumerate(sub_lines):
        sub_sid = subtitle_entry.mkv_tid
        edit = _make_edit(sub_offset + sub_order, subtitle_entry)
        if edit:
            track_meta_edits.append(edit)
        _append_track_offset(TrackType.SUBTITLE.value, sub_path, sub_sid, subtitle_entry)
        if converted(subtitle_entry):
            subtitle_conversions[subtitle_entry.entry_id] = (
                subtitle_entry.subtitle_convert, subtitle_entry.language,
                tuple(sorted(subtitle_entry.subtitle_corrections.items())))
        if subtitle_entry.subtitle_edits:
            subtitle_edits[subtitle_entry.entry_id] = subtitle_entry.subtitle_edits

    chapter_overrides = remux_cfg.chapter_overrides
    if (
        not sub_tracks
        and not attachment_streams
        and not tag_sources
        and tag_overrides is None
        and not track_meta_edits
        and not track_time_offsets
        and not subtitle_conversions
        and not subtitle_edits
        and encode_cfg.keep_chapters == remux_cfg.keep_chapters
        and remux_cfg.chapter_overrides is None
    ):
        # Le backend de muxage et l'absence de sous-titres du job conteneur
        # restent propagés, sans reconstruire l'objet quand rien ne change.
        inspected = _inspected_streams(ordered_tracks)
        if (
            encode_cfg.mux_backend == remux_cfg.mux_backend
            and not encode_cfg.copy_subtitles
            and not encode_cfg.subtitle_tracks
            and encode_cfg.inspected_streams == inspected
        ):
            return encode_cfg
        return dataclasses_replace(
            encode_cfg, mux_backend=remux_cfg.mux_backend, copy_subtitles=False, subtitle_tracks=[],
            inspected_streams=inspected,  # identité inspectée transmise même sans autre réglage
        )

    return dataclasses_replace(
        encode_cfg,
        video_tracks=video_tracks,
        audio_tracks=resolved_audio,
        copy_subtitles=False,
        subtitle_tracks=sub_tracks,
        subtitle_entry_ids=[track.entry_id for _path, track in sub_lines],
        inspected_streams=_inspected_streams(ordered_tracks),
        keep_chapters=remux_cfg.keep_chapters,
        chapter_overrides=chapter_overrides,
        attachment_streams=attachment_streams,
        tag_sources=[] if tag_overrides is not None else tag_sources,
        tag_overrides=tag_overrides,
        track_meta_edits=track_meta_edits,
        track_time_offsets=track_time_offsets,
        subtitle_conversions=subtitle_conversions,
        subtitle_edits=subtitle_edits,
        mux_backend=remux_cfg.mux_backend,
    )


def _inspected_streams(ordered_tracks) -> dict[str, tuple[int | None, str]]:
    """Identité inspectée de chaque ligne d'une playlist Blu-ray (``"chemin|index"`` → (PID, codec)) ; couche EL
    implicite d'un couple Dolby Vision Blu-ray sélectionné comprise. Seul le contrôle des playlists la lit
    (``EncodeWorkflow._check_inspected_streams``) : rien pour les autres fichiers."""
    from core.bluray import is_bluray_playlist

    found: dict[str, tuple[int | None, str]] = {}
    for path, track in ordered_tracks:
        if not is_bluray_playlist(Path(path)):
            continue
        found[f"{path}|{track.mkv_tid}"] = (track.stream_pid, track.orig_codec or track.codec)
        pair = getattr(track, "bluray_dolby_vision", None)
        if pair is not None and not getattr(track, "bluray_base_only", False):
            found[f"{path}|{pair.enhancement_index}"] = (pair.enhancement_pid, "HEVC")
    return found
