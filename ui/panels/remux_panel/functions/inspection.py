"""Logique d'inspection/gestion des sources pour RemuxPanel."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from core.dovi_profile_detector import DoviProfileDetector
from core.i18n import translate_text
from core.inspector import FileInfo, FileInspector, InspectionError
from core.workflows.remux_models import tracks_from_file_info, video_display_info
from ui.panels.remux_panel.functions.signals import emit_video_tracks
from ui.panels.remux_panel.models import SourceFile, _pick_file_color
from ui.panels.remux_panel.theme import _C

if TYPE_CHECKING:
    from ui.panels.remux_panel.panel import RemuxPanel


def find_source(panel: "RemuxPanel", file_id: str) -> SourceFile | None:
    return next((sf for sf in panel._source_files if sf.id == file_id), None)


def has_ready_files(panel: "RemuxPanel") -> bool:
    return any(sf.info is not None for sf in panel._source_files)


def on_add_files(panel: "RemuxPanel", paths: list[str]) -> None:
    if getattr(panel, "_closing", False):
        return
    added = False
    for path_str in paths:
        path = Path(path_str)
        if any(sf.path == path for sf in panel._source_files):
            panel.log_message.emit("WARN", translate_text("{name} est déjà dans la liste.", name=path.name))
            continue

        color = _pick_file_color(panel._color_index)
        panel._color_index += 1
        sf = SourceFile(id=str(uuid.uuid4()), path=path, color=color)
        panel._source_files.append(sf)
        added = True

        name = path.name
        short = name[:18] + "…" if len(name) > 20 else name
        panel._source_names[sf.id] = short
        panel._source_colors[sf.id] = color

        panel._file_list.add_file(sf)
        panel.log_message.emit(
            "INFO", translate_text("Inspection de {name} (ffprobe + mediainfo)…", name=path.name)
        )
        # L'inspection est indépendante des calculs de synchronisation audio.
        # Un calcul long ne doit pas mettre les nouveaux drops en attente.
        panel._inspection_futures[sf.id] = panel._inspection_executor.submit(panel._inspect_file, sf.id, path)

    panel._sync_tmdb_suggested_title()
    if added:
        from ui.panels.remux_panel.functions.workflow import mark_dirty
        mark_dirty(panel)


def inspect_file(panel: "RemuxPanel", file_id: str, path: Path) -> None:
    try:
        inspector = FileInspector(
            ffprobe_bin=panel._config.tool_ffprobe,
            mediainfo_bin=panel._config.tool_mediainfo,
            verbose_output=lambda line: panel.tool_output.emit("inspector", line),
            cancel_event=getattr(panel, "_probe_cancel", None),
            ffmpeg_bin=getattr(panel._config, "tool_ffmpeg", "ffmpeg"),
            dovi_tool_bin=getattr(panel._config, "tool_dovi_tool", "dovi_tool"),
        )
        info = inspector.inspect(path)
        if not getattr(panel, "_closing", False):
            panel._inspection_done.emit(file_id, info)
    except InspectionError as exc:
        if getattr(panel, "_closing", False):
            return
        panel.log_message.emit("ERROR", str(exc))
        panel._inspection_error.emit(file_id, translate_text("Erreur d'inspection."))
    except Exception as exc:
        if getattr(panel, "_closing", False):
            return
        panel.log_message.emit("ERROR", translate_text("Erreur inattendue : {exc}", exc=exc))
        panel._inspection_error.emit(file_id, translate_text("Erreur d'inspection."))


def apply_inspection(panel: "RemuxPanel", file_id: str, info: FileInfo) -> None:
    panel._inspection_futures.pop(file_id, None)
    if panel._closing:
        return
    sf = find_source(panel, file_id)
    if sf is None:
        return

    sf.info = info
    sf.tracks = tracks_from_file_info(info, file_id=file_id)
    if pair := info.bluray_dolby_vision:
        sf.tracks = [track for track in sf.tracks if track.mkv_tid != pair.enhancement_index]
    elif info.bluray_dolby_vision_note:
        panel.log_message.emit("INFO", info.bluray_dolby_vision_note)

    panel._file_list.update_file(sf)

    source_color = panel._source_colors.get(file_id, _C.BORDER)
    panel._track_table.append_tracks(source_color, sf.tracks)
    panel._refresh_audio_sync_buttons()
    panel._attachment_panel.add_source_attachments(file_id, source_color, info.attachments)
    panel._attachment_panel.add_source_tags(file_id, source_color, info.global_tags)

    att_str = f"  {len(info.attachments)}PJ" if info.attachments else ""
    tag_str = f"  {info.tag_count}Tags" if info.tag_count else ""
    chap_str = f"  {info.chapters.count}Chap" if info.chapters else ""
    panel.log_message.emit(
        "OK",
        translate_text(
            "{name} chargé — {video}V  {audio}A  {subtitle}S{att}{tag}{chap}",
            name=info.path.name,
            video=sum(track.is_video for track in sf.tracks),
            audio=len(info.audio_tracks),
            subtitle=len(info.subtitle_tracks),
            att=att_str,
            tag=tag_str,
            chap=chap_str,
        ),
    )

    panel._update_chapters_from_sources()

    if panel._source_files[0].id == file_id and not panel._output_edit.text().strip():
        default_out = panel._config.default_output_path(info.path)
        panel._output_edit.setText(str(default_out))
        if not panel._file_title_edit.text().strip():
            panel._file_title_edit.setText(info.title)

    panel._sync_tmdb_suggested_title()
    panel.ready_changed.emit(panel._has_ready_files())
    panel._rebuild_preview()
    panel._emit_signals()
    schedule_el_detection(panel, sf)


def schedule_el_detection(panel: "RemuxPanel", sf: SourceFile) -> None:
    """FEL / MEL des pistes Dolby Vision profil 7, lu dans les 100 premiers RPU hors du fil de l'interface.

    L'inspection (ffprobe + MediaInfo) ne les distingue pas (« BL+EL+RPU » dans les deux cas) : le
    libellé est complété quand le résultat arrive, sans retarder l'ajout ni l'inspection d'autres sources.
    """
    info = sf.info
    if info is None or info.bluray_dolby_vision is not None:
        return
    targets = [(position, video.index) for position, video in enumerate(info.video_tracks)
               if video.dovi_profile == 7 and not video.dovi_el_type]
    if not targets:
        return
    path, file_id = sf.path, sf.id
    cancel = getattr(panel, "_probe_cancel", None)
    detector = DoviProfileDetector(dovi_tool_bin=str(panel._config.tool_dovi_tool),
                                   ffmpeg_bin=str(panel._config.tool_ffmpeg),
                                   ffprobe_bin=str(panel._config.tool_ffprobe))

    def task() -> None:
        found: dict[int, str] = {}
        for position, index in targets:
            if getattr(panel, "_closing", False) or (cancel is not None and cancel.is_set()):
                return
            # Première piste vidéo : lecture directe par dovi_tool ; les suivantes, par le flux FFmpeg.
            el_type = detector.detect_el_type(path, stream_index=None if position == 0 else index)
            if el_type:
                found[index] = el_type
        if found and not getattr(panel, "_closing", False):
            panel._el_types_detected.emit(file_id, found)

    panel._dovi_executor.submit(task)


def apply_el_types(panel: "RemuxPanel", file_id: str, found: dict[int, str]) -> None:
    """Complète le libellé HDR des pistes vidéo (colonne Info, bandeau de la source, panneau Encodage)."""
    sf = find_source(panel, file_id)
    if panel._closing or sf is None or sf.info is None:
        return
    videos = {video.index: video for video in sf.info.video_tracks}
    for index, el_type in found.items():
        if index in videos:
            videos[index].dovi_el_type = el_type
    for entry in sf.tracks:
        video = videos.get(entry.mkv_tid)
        if entry.track_type != "video" or video is None or entry.mkv_tid not in found:
            continue
        label = video_display_info(video)
        if entry.orig_display_info == entry.display_info:
            entry.orig_display_info = label
        entry.display_info = label
        panel._track_table.refresh_entry_info(entry.entry_id)
    panel._file_list.update_file(sf)
    panel.log_message.emit("INFO", translate_text("{name} : Dolby Vision profil 7 {layers}", name=sf.path.name,
                                                  layers=" / ".join(sorted(set(found.values())))))
    emit_video_tracks(panel)


def on_inspection_error(panel: "RemuxPanel", file_id: str, message: str) -> None:
    panel._inspection_futures.pop(file_id, None)
    if panel._closing:
        return
    panel._file_list.set_file_error(file_id, message)


def on_remove_file(panel: "RemuxPanel", file_id: str) -> None:
    sf = find_source(panel, file_id)
    if sf is None:
        return

    future = panel._inspection_futures.pop(file_id, None)
    if future is not None:
        future.cancel()
    removed_index = panel._source_files.index(sf)
    panel._source_files.remove(sf)
    # Les calibrations sont indexées par position de source : réindexer après retrait.
    calibrations = panel._workflow_options.get("sync_calibrations")
    if calibrations:
        reindexed: dict[str, dict] = {}
        for key, value in calibrations.items():
            try:
                index = int(key)
            except (TypeError, ValueError):
                continue
            if index == removed_index:
                continue
            reindexed[str(index - 1 if index > removed_index else index)] = value
        panel._workflow_options["sync_calibrations"] = reindexed
    panel._source_names.pop(file_id, None)
    panel._source_colors.pop(file_id, None)
    panel._source_sync_offsets_ms.pop(file_id, None)
    # Liens vers la source retirée : ses dépendantes gardent leur synchro telle quelle (et la nature de sa mesure).
    panel._sync_links.pop(file_id, None)
    panel._subtitle_sync_sources.discard(file_id)
    for other_id in [other for other, link in panel._sync_links.items() if link.reference_file_id == file_id]:
        panel._drop_source_link(other_id)
    panel._chapter_sync_cancelled_source_ids.discard(file_id)
    panel._cadence_declined_source_ids.discard(file_id)
    panel._drop_cadence_analyses({track.entry_id for track in sf.tracks})
    # Analyses de la synchro de la source, lancées depuis une piste déjà retirée comprises.
    panel._drop_cadence_analyses(file_id=file_id)
    panel._auto_sync_entry_ids.difference_update(
        track.entry_id
        for track in sf.tracks
        if getattr(track, "track_type", "") in {"audio", "subtitle"}
    )
    removed_ids = {track.entry_id for track in sf.tracks}
    panel._prune_track_sync_links({
        track.entry_id for track in panel._track_table.current_tracks() if track.entry_id not in removed_ids
    })
    panel._own_sync_entry_ids.difference_update(removed_ids)
    panel._file_list.remove_file(file_id)
    panel._track_table.remove_tracks_by_file_id(file_id)
    panel._refresh_audio_sync_buttons()
    panel._attachment_panel.remove_by_file_id(file_id)

    if panel._source_files:
        panel._update_chapters_from_sources()
    else:
        panel._reset_empty_state()

    panel._sync_tmdb_suggested_title()
    panel.ready_changed.emit(panel._has_ready_files())
    panel._rebuild_preview()
    panel._emit_signals()

    panel.log_message.emit("INFO", translate_text("{name} retiré de la liste.", name=sf.path.name))


__all__ = [
    "apply_inspection",
    "find_source",
    "has_ready_files",
    "inspect_file",
    "on_add_files",
    "on_inspection_error",
    "on_remove_file",
]
