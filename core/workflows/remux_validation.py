"""Validation commune du remux, partagée par les backends natif et FFmpeg."""

from __future__ import annotations

import math
import os
import shutil as _shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Callable

from core.bluray import validate_bluray_source
from core.file_types import windows_filename_error, windows_path_length_error
from core.workflows.common.metadata import STREAM_SPEC_BY_TRACK_TYPE
from core.workflows.common.path_safety import same_filesystem_target as _same_filesystem_target
from core.workflows.common.sync_rewrite import (
    BITMAP_REWRITE_SUBTITLE_CODECS, REWRITE_AUDIO_CODECS, REWRITE_SUBTITLE_CODECS,
    normalized_rewrite_codec, requested_audio_reencode, track_has_object_audio_metadata,
)
from core.workflows.sync_calibration import effective_calibration
from core.workflows.remux_models import RemuxConfig, TrackEntry
from core.workflows.remux_mapping import track_sync_payload
from core.workflows.remux_plan import MuxExecutionPlan, select_mux_backend


TrackOrderItem = tuple[int, int] | tuple[int, int, str]
TrackOrderParts = Callable[[TrackOrderItem], tuple[int, int, str | None]]
DirWritable = Callable[[Path], bool]


def _tool_available(binary: str) -> bool:
    candidate = Path(binary)
    if candidate.is_file():
        return True
    return _shutil.which(binary) is not None


def track_order_errors(config: RemuxConfig, *, track_order_parts: TrackOrderParts) -> list[str]:
    """Refus propres aux pistes de sortie (références, types, décalages, calibrations que la sortie ne sait pas
    appliquer) : partagés par la validation et l'écoute du Synchro Studio, qui annonce un lancement refusé."""
    errors: list[str] = []
    track_map_by_id = {
        (src.file_index, t.entry_id): t
        for src in config.sources
        for t in src.tracks
    }
    track_map_by_pair: dict[tuple[int, int], list[TrackEntry]] = {}
    for src in config.sources:
        for source_track in src.tracks:
            track_map_by_pair.setdefault((src.file_index, source_track.mkv_tid), []).append(source_track)
    valid_file_indexes = {src.file_index for src in config.sources}

    for order_item in config.track_order:
        file_index, mkv_tid, entry_id = track_order_parts(order_item)
        if file_index not in valid_file_indexes:
            errors.append(f"track_order référence une source inconnue : file_index={file_index}")
            continue
        selected_track: TrackEntry | None = (
            track_map_by_id.get((file_index, entry_id))
            if entry_id
            else next(iter(track_map_by_pair.get((file_index, mkv_tid), [])), None)
        )
        if selected_track is None:
            errors.append(
                "track_order référence une piste introuvable : "
                f"file_index={file_index}, stream={mkv_tid}"
            )
            continue
        if selected_track.track_type not in STREAM_SPEC_BY_TRACK_TYPE:
            errors.append(
                "Type de piste non supporté par le remux : "
                f"{selected_track.track_type} (file_index={file_index}, stream={mkv_tid})"
            )
            continue
        if selected_track.track_type == "video" and int(selected_track.time_shift_ms) < 0:
            errors.append(
                "Décalage vidéo négatif interdit : "
                f"file_index={file_index}, stream={mkv_tid}, offset={selected_track.time_shift_ms} ms"
            )
        calibration = effective_calibration(
            track_sync_payload(config, selected_track, file_index),
            selected_track.track_type,
        )
        if calibration is not None and selected_track.track_type in {"audio", "subtitle"}:
            # Mode physique : la préparation encode l'audio dans le codec de sortie de la piste (variante
            # AAC d'un DTS comprise, `physical_sync.preparation_commands`) ; critères identiques ici.
            physical_audio = config.sync_mode == "physical" and selected_track.track_type == "audio"
            source_codec = selected_track.codec if physical_audio else (selected_track.orig_codec or selected_track.codec)
            codec = normalized_rewrite_codec(source_codec)
            object_audio = not (physical_audio and requested_audio_reencode(selected_track)) and (
                track_has_object_audio_metadata(
                    codec=source_codec, title=selected_track.title,
                    display_info=(selected_track.display_info if physical_audio
                                  else selected_track.orig_display_info or selected_track.display_info),
                ))
            audio_codecs = REWRITE_AUDIO_CODECS | ({"flac"} if config.sync_mode == "physical" else set())
            # Mode container : la réécriture décode la source et produit la variante dans son codec cible.
            target_codec = normalized_rewrite_codec(selected_track.codec)
            variant_target = (not physical_audio and selected_track.track_type == "audio"
                              and target_codec != codec and target_codec not in REWRITE_AUDIO_CODECS)
            # Sous-titre image : recalé par la réécriture conteneur (lot B8) ; préparation physique : pas encore.
            bitmap_ok = config.sync_mode == "container" and codec in BITMAP_REWRITE_SUBTITLE_CODECS
            unsupported = (
                selected_track.track_type == "subtitle" and codec not in REWRITE_SUBTITLE_CODECS and not bitmap_ok
            ) or (
                selected_track.track_type == "audio" and (object_audio or codec not in audio_codecs or variant_target)
            )
            if unsupported:
                errors.append(
                    "Calibration multi-segments/cadence incompatible avec la piste "
                    f"{selected_track.title or selected_track.track_type} "
                    f"(source={file_index}, stream={mkv_tid}, "
                    f"codec={target_codec if variant_target else codec}). "
                    "Retirer cette piste de la sortie, annuler sa calibration ou fournir une variante compatible."
                )
    return errors


def validate_remux_config(
    config: RemuxConfig,
    *,
    track_order_parts: TrackOrderParts,
    dir_writable: DirWritable,
    plan: MuxExecutionPlan | None = None,
    tool_paths: Mapping[str, str] | None = None,
) -> list[str]:
    """Validation obligatoire avant tout dispatch de backend.

    ``plan`` permet de consommer le :class:`MuxExecutionPlan` déjà compilé
    (mêmes diagnostics que la preview et l'exécution). ``tool_paths`` mappe
    les rôles d'outils du plan vers les binaires configurés.
    """
    errors: list[str] = []

    if plan is not None:
        requested = plan.requested_backend
        native_reasons: tuple[str, ...] = plan.native_diagnostics
        errors.extend(plan.mapping_errors)
    else:
        try:
            decision = select_mux_backend(config)
        except ValueError as exc:
            return [str(exc)]
        requested = decision.requested
        native_reasons = decision.native_reasons
    if requested == "native" and native_reasons:
        errors.extend(f"Backend natif indisponible : {reason}." for reason in native_reasons)

    if not config.sources:
        errors.append("Aucun fichier source.")
        return errors

    if config.output.suffix.lower() != ".mkv":
        errors.append("La sortie remux doit être un fichier .mkv.")
    name_error = windows_filename_error(config.output.name)
    if name_error:
        errors.append(name_error)

    from core.bluray import disc_write_conflict

    # Sortie dans l'arborescence d'un disque lu (playlist, clips, copie BACKUP) : refus, même avec --force.
    conflict = disc_write_conflict(config.output, [src.path for src in config.sources])
    if conflict:
        errors.append(conflict)
    # Dossier de travail effectif (intermédiaires, passe Blu-ray ; défaut compris : dossier temporaire du système,
    # comme les backends) : jamais sous l'arborescence du disque lu. Résultat distinct de celui de la sortie.
    sources = [src.path for src in config.sources]
    if config.work_dir is not None:
        roots = [Path(config.work_dir)]
    elif tempfile.tempdir is not None:
        roots = [Path(tempfile.tempdir)]
    else:
        # Premier appel de ``gettempdir`` : il sonde ses candidats par une écriture ; les dossiers des variables
        # d'environnement sont contrôlés avant, sans rien y écrire.
        roots = [Path(value) for name in ("TMPDIR", "TEMP", "TMP") if (value := os.environ.get(name))]
    work_conflict = next((found for root in roots
                          if (found := disc_write_conflict(root / ".muxiveo-work", sources))), None)
    if work_conflict is None and config.work_dir is None:
        work_conflict = disc_write_conflict(Path(tempfile.gettempdir()) / ".muxiveo-work", sources)
    if work_conflict:
        errors.append(f"Dossier de travail : {work_conflict}")

    file_indexes = [src.file_index for src in config.sources]
    if len(set(file_indexes)) != len(file_indexes):
        errors.append("Indices de source dupliqués dans la configuration (file_index).")

    for src in config.sources:
        if not src.path.is_file():
            errors.append(f"Fichier source introuvable : {src.path}")
        else:
            try:
                with src.path.open("rb"):
                    pass
            except OSError as exc:
                errors.append(f"Fichier source illisible : {src.path} ({exc})")
        errors.extend(validate_bluray_source(src.path))
        if _same_filesystem_target(src.path, config.output):
            errors.append(f"Le fichier de sortie doit être différent de la source : {src.path.name}")

        seen_attachment_indexes: set[int] = set()
        seen_attachment_local_indexes: set[int] = set()
        for att in src.selected_attachments:
            if att.index < 0:
                errors.append(
                    "Pièce jointe source invalide : "
                    f"index négatif ({att.index}) dans {src.path.name}"
                )
            if att.local_index < 0:
                errors.append(
                    "Pièce jointe source invalide : "
                    f"local_index négatif ({att.local_index}) dans {src.path.name}"
                )
            if att.index in seen_attachment_indexes:
                errors.append(
                    "Pièce jointe source dupliquée : "
                    f"stream {att.index} dans {src.path.name}"
                )
            if att.local_index in seen_attachment_local_indexes:
                errors.append(
                    "Pièce jointe source dupliquée : "
                    f"local_index {att.local_index} dans {src.path.name}"
                )
            seen_attachment_indexes.add(att.index)
            seen_attachment_local_indexes.add(att.local_index)

    output_dir = config.output.parent
    length_error = windows_path_length_error(config.output)
    if length_error:
        errors.append(length_error)
    elif not output_dir.exists():
        if not bool(getattr(config, "allow_missing_output_dir", False)):
            errors.append(f"Dossier de sortie inexistant : {output_dir}")
    elif conflict:
        pass  # dossier protégé : aucune sonde d'écriture n'y est tentée
    elif not dir_writable(output_dir):
        errors.append(
            "Dossier de sortie non inscriptible : "
            f"{output_dir} (vérifiez les protections Windows sur les dossiers Bibliothèques)."
        )

    if not config.track_order:
        errors.append("Aucune piste sélectionnée.")

    errors.extend(track_order_errors(config, track_order_parts=track_order_parts))

    for extra in config.extra_attachments:
        if not extra.is_file():
            errors.append(f"Pièce jointe manuelle introuvable : {extra}")

    if config.chapter_overrides is not None:
        for idx, chapter in enumerate(config.chapter_overrides):
            try:
                tc = float(getattr(chapter, "timecode_s", 0.0))
            except (TypeError, ValueError):
                errors.append(f"Chapitre #{idx + 1} invalide : timecode non numérique.")
                continue
            if not math.isfinite(tc):
                errors.append(f"Chapitre #{idx + 1} invalide : timecode non fini ({tc}).")
            elif tc < 0:
                errors.append(f"Chapitre #{idx + 1} invalide : timecode négatif ({tc}).")

    if plan is not None:
        resolved_tools = dict(tool_paths or {})
        for tool_role in plan.required_tools:
            binary = resolved_tools.get(tool_role) or tool_role
            if not _tool_available(binary):
                errors.append(f"Outil requis indisponible : {tool_role} ({binary})")

    return errors
