"""Runtime runner for the FFmpeg remux workflow."""

from __future__ import annotations

import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from core.output_commit import OutputCommitError, publish_candidate, reserve_candidate
from core.runner import TaskCancelledError, TaskSignals
from core.workflows.common.validation_override import ValidationOverride, validate_final_output
from core.workdir import (
    download_tmdb_cover,
    normalized_tmdb_cover_filename,
    prepare_process_work_dir,
    relocate_tmdb_covers_to_process_dir,
    remove_path,
)
from core.workflows.common.chapters import probe_media_duration_seconds, write_ffmetadata_chapters
from core.workflows.common.ffmpeg_runtime import (
    ffmpeg_version_log_line,
    cli_path as _cli_path,
    ffmpeg_progress_args as _ffmpeg_progress_args,
)
from core.workflows.common.sync_rewrite import SyncRewriteService
from core.workflows.remux_sync_rewrite import (
    SyncRewriteSettings,
    audio_rewrite_preserve_source,
    materialize_sync_rewrites,
    plan_sync_rewrites,
    probe_preroll_offset,
    rewrite_input_offsets,
)
from core.matroska.contract import MatroskaOutputContract, without_expected_attachment
from core.matroska.validation import MatroskaPacketValidation, scan_interleave, validate_matroska_output
from core.matroska.writer import MatroskaWriteCancelled
from core.workflows.common.track_statistics import derive_output_statistics
from core.workflows.remux_plan import passthrough_source_refs
from core.workflows.common.attachments import canonical_attachment_output_name
from core.workflows.remux_attachments import extract_attached_pics as _extract_attached_pics_helper
from core.workflows.remux_mapping import (
    MappedTrack,
    requires_file_sync_fallback_for_offsets as _requires_file_sync_fallback_for_offsets_helper,
)
from core.workflows.remux_models import RemuxConfig, RemuxError
from core.workflows.remux_plan import MuxExecutionPlan
from core.workflows.remux_sync import (
    decide_strict_interleave_with_prescan as _decide_strict_interleave_with_prescan_helper,
    prepare_timeline_sync_inputs as _prepare_timeline_sync_inputs_helper,
)
from core.workflows.remux_timeline_sync import (
    FfmpegTimelineSync,
    LiveSyncSession,
    SyncPreparedInput,
    TimelineSyncFallbackHelper,
)
from core.workflows.common.matroska_finalize import ffmpeg_output_interleave_warnings, repair_ffmpeg_interleave


@dataclass(frozen=True)
class RemuxRuntimeRunnerCallbacks:
    ffmpeg_bin: str
    ffprobe_bin: str
    ffmpeg_thread_args: Callable[[], list[str]]
    build_command: Callable[..., list[str]]
    log_workflow_type: Callable[[str], None]
    log_step: Callable[[int, str], None]
    log: Callable[[str, str], None]
    bind_temp_cleanup: Callable[[TaskSignals, list[Path]], None]
    run_cmd: Callable[[list[str], Path | None, str, Callable[[str], None], TaskSignals], str]
    apply_muxing_post_action: Callable[[Path], object]
    apply_language_post_action: Callable[[Path], object]
    write_nfo: Callable[[Path], None]
    apply_statistics_post_action: Callable[..., object] = lambda _path, **_kwargs: None
    apply_track_enabled_post_action: Callable[[Path, MatroskaOutputContract], object] = (
        lambda _path, _contract: None
    )
    sync_rewrite_enabled: Callable[[], bool] = lambda: False
    sync_advanced_audio_rewrite_enabled: Callable[[], bool] = lambda: False
    sync_rewrite_audio_bitrates: Callable[[], dict[str, int]] = lambda: {}
    validation_override: ValidationOverride | None = None
    dovi_tool_bin: str = "dovi_tool"


class RemuxRuntimeRunner:
    def __init__(self, callbacks: RemuxRuntimeRunnerCallbacks) -> None:
        self._cb = callbacks

    #: Compatibilité : règle partagée avec le backend natif.
    _audio_rewrite_preserve_source = staticmethod(audio_rewrite_preserve_source)

    def run(self, config: RemuxConfig, plan: MuxExecutionPlan) -> TaskSignals:
        cb = self._cb
        cb.log_workflow_type("REMUX")
        cb.log_step(1, "Plan remux validé")
        cb.log("INFO", f"Remuxage (FFmpeg) → {config.output.name}")
        cb.log_step(2, "Préparation workspace et attachments")
        work_root = config.work_dir or Path(tempfile.gettempdir())
        process_work_dir = prepare_process_work_dir(
            work_root,
            output_path=config.output,
            fallback_name="remux_job",
        )
        output_contract = plan.output_contract
        run_config = config
        cwd = process_work_dir

        signals = TaskSignals()
        cb.bind_temp_cleanup(signals, [process_work_dir])
        executor = ThreadPoolExecutor(max_workers=1)

        def _task() -> None:
            nonlocal output_contract, run_config, plan
            tmp_dir = process_work_dir
            chapter_meta_file: Path | None = None
            live_sync_session: LiveSyncSession | None = None
            sync_prepared: list[SyncPreparedInput] = []
            sync_cleanup_paths: list[Path] = []
            candidate: Path | None = None
            try:
                if signals._cancel_event.is_set():
                    raise TaskCancelledError()
                # Sondé dans le fil de travail (``-version`` jamais sur le fil de l'interface).
                cb.log("INFO", ffmpeg_version_log_line(cb.ffmpeg_bin))
                relocated_attachments = relocate_tmdb_covers_to_process_dir(
                    [Path(p) for p in config.extra_attachments],
                    work_root=work_root,
                    process_dir=process_work_dir,
                )
                run_config = replace(config, extra_attachments=relocated_attachments)
                from core.workflows.remux_bluray_dovi import (
                    bluray_dovi_video_positions, prepare_remux_bluray_dovi, validate_bluray_dovi_output,
                )
                from core.workflows.remux_plan import plan_remux

                dovi_positions = bluray_dovi_video_positions(run_config)
                if dovi_positions:
                    cb.log("INFO", "Préparation des couches Dolby Vision Blu-ray.")
                    run_config = prepare_remux_bluray_dovi(
                        run_config, tmp_dir, ffmpeg=cb.ffmpeg_bin, ffprobe=cb.ffprobe_bin,
                        dovi_tool=cb.dovi_tool_bin,
                        run=lambda command, label: cb.run_cmd(command, cwd, label, signals.progress.emit, signals),
                        cancelled=signals._cancel_event.is_set,
                    )
                    plan = plan_remux(run_config, ffmpeg_bin=cb.ffmpeg_bin, ffprobe_bin=cb.ffprobe_bin)
                    output_contract = plan.output_contract
                if config.sync_mode == "physical":
                    from core.workflows.physical_sync import prepare_physical
                    run_config = prepare_physical(
                        run_config,
                        tmp_dir,
                        cb.ffmpeg_bin,
                        lambda command, label: cb.run_cmd(command, cwd, label, signals.progress.emit, signals),
                        log=cb.log,
                        ffprobe=cb.ffprobe_bin,
                        cancel_cb=signals._cancel_event.is_set,
                    )
                    plan = plan_remux(run_config, ffmpeg_bin=cb.ffmpeg_bin)
                    output_contract = plan.output_contract
                if config.tmdb_cover is not None:
                    tmdb_url, raw_tmdb_filename = config.tmdb_cover
                    tmdb_filename = normalized_tmdb_cover_filename(raw_tmdb_filename)
                    try:
                        cb.log("INFO", f"Téléchargement cover TMDB : {tmdb_filename}")
                        cover_path = download_tmdb_cover(
                            tmdb_url,
                            tmdb_filename,
                            process_work_dir / "attachments",
                        )
                        if signals._cancel_event.is_set():
                            raise TaskCancelledError()
                        run_config = replace(
                            run_config,
                            extra_attachments=[*run_config.extra_attachments, cover_path],
                            tmdb_cover=None,
                        )
                    except TaskCancelledError:
                        raise
                    except Exception as exc:
                        cb.log("WARN", f"Impossible de télécharger la cover TMDB : {exc}")
                        run_config = replace(run_config, tmdb_cover=None)
                        # Le workflow continue sans cover : le contrat de validation
                        # ne doit plus l'exiger — sinon la sortie, pourtant correcte,
                        # serait rejetée tardivement. Clé de retrait = nom canonique,
                        # identique à celui attendu par le contrat.
                        output_contract = without_expected_attachment(
                            output_contract,
                            canonical_attachment_output_name(Path(tmdb_filename)),
                        )

                extra_inputs: list[Path | str] = []
                cb.log_step(3, "Analyse du mapping pistes + pré-scan de risque")
                rewrite_settings = SyncRewriteSettings(
                    enabled=cb.sync_rewrite_enabled(),
                    advanced_audio=cb.sync_advanced_audio_rewrite_enabled(),
                    audio_bitrates=cb.sync_rewrite_audio_bitrates(),
                )
                # Décision partagée avec le backend natif (calibration sans réécriture → erreur).
                mapped_tracks, rewrite_intents = plan_sync_rewrites(
                    run_config, list(plan.mapped_tracks), rewrite_settings,
                )
                strict_interleave = _decide_strict_interleave_with_prescan_helper(
                    run_config,
                    resolve_mapped_tracks=lambda _config: list(plan.mapped_tracks),
                    log_cb=cb.log,
                )

                extracted_pics = _extract_attached_pics_helper(
                    run_config,
                    tmp_dir,
                    signals,
                    ffmpeg_bin=cb.ffmpeg_bin,
                    cli_path=_cli_path,
                    log_cb=cb.log,
                )
                if extracted_pics:
                    run_config = replace(run_config, extra_attachments=[*run_config.extra_attachments, *extracted_pics])

                # Réécriture d'abord, sur les références d'origine : la synchro
                # timeline remplace ensuite source et index des pistes étrangères
                # (fichier extrait, FIFO), qu'une réécriture ne doit jamais lire.
                rewritten_inputs: list[SyncPreparedInput] = []
                rewritten_by_index: dict[int, MappedTrack] = {}
                if rewrite_settings.enabled:
                    cb.log_step(4, "Réécriture réelle des décalages audio/sous-titres")
                    rewrite_service = SyncRewriteService(
                        ffmpeg_bin=cb.ffmpeg_bin,
                        ffprobe_bin=cb.ffprobe_bin,
                        ffmpeg_progress_args=_ffmpeg_progress_args(),
                        ffmpeg_thread_args=cb.ffmpeg_thread_args(),
                        audio_bitrate_per_channel=dict(rewrite_settings.audio_bitrates),
                        advanced_audio_enabled=rewrite_settings.advanced_audio,
                        log_cb=lambda msg: cb.log("INFO", msg),
                        progress_cb=signals.progress.emit,
                    )
                    materialized = materialize_sync_rewrites(
                        run_config, rewrite_intents, service=rewrite_service, tmp_dir=tmp_dir,
                        first_input_idx=len(run_config.sources), cancel_cb=signals._cancel_event.is_set,
                    )
                    for item in materialized:
                        prepared = item.prepared
                        if prepared is None:  # sous-titre vidé : refusé à la réécriture (FFmpeg)
                            raise RemuxError("Synchronisation : piste réécrite sans artefact.")
                        mapped_track = item.intent.mapped_track
                        consumed_track = replace(
                            mapped_track.track,
                            time_shift_ms=0,
                            sync_rewrite_label=prepared.mode_label,
                            sync_calibration=None,
                            # Codec de l'artefact : une variante déjà produite par la
                            # réécriture n'est jamais réencodée une seconde fois.
                            orig_codec=prepared.codec or mapped_track.track.orig_codec,
                        )
                        rewritten_by_index[item.intent.index] = replace(
                            mapped_track,
                            source_input_idx=prepared.input_idx,
                            source_path=prepared.path,
                            stream_index=0,
                            track=consumed_track,
                        )
                        rewritten_inputs.append(SyncPreparedInput(
                            key=(
                                mapped_track.source_file_index,
                                mapped_track.stream_index,
                                mapped_track.track.track_type,
                            ),
                            path=prepared.path,
                            input_idx=prepared.input_idx,
                            container_format="matroska",
                        ))
                    # -itsoffset du muxage final (règle partagée avec le placement natif).
                    run_config = replace(run_config, input_timestamp_offsets=rewrite_input_offsets(
                        run_config.input_timestamp_offsets, materialized,
                        [source.path for source in run_config.sources],
                        probe_preroll_offset(cb.ffprobe_bin, signals._cancel_event.is_set),
                    ))
                else:
                    cb.log_step(4, "Réécriture réelle des décalages désactivée")

                # Synchro timeline : pistes non réécrites seulement (les autres sont déjà placées).
                remaining = [track for index, track in enumerate(mapped_tracks) if index not in rewritten_by_index]
                if strict_interleave:
                    cb.log_step(5, "Synchronisation timeline multi-source (live/fallback)")
                    allow_live_sync = True
                    if _requires_file_sync_fallback_for_offsets_helper(remaining):
                        allow_live_sync = False
                        cb.log(
                            "INFO",
                            "Décalage sur piste étrangère détecté : sync live désactivé, fallback fichier forcé.",
                        )
                    remaining, timeline_prepared, live_sync_session = _prepare_timeline_sync_inputs_helper(
                        run_config,
                        remaining,
                        tmp_dir,
                        signals,
                        allow_live=allow_live_sync,
                        ffmpeg_bin=cb.ffmpeg_bin,
                        ffmpeg_thread_args=cb.ffmpeg_thread_args(),
                        log_cb=cb.log,
                        syncer_factory=FfmpegTimelineSync,
                        fallback_helper_factory=TimelineSyncFallbackHelper,
                        base_input_idx=len(run_config.sources) + len(rewritten_inputs),
                        ffprobe_bin=cb.ffprobe_bin,
                    )
                else:
                    cb.log_step(5, "Synchronisation timeline multi-source (non requise)")
                    timeline_prepared = []
                kept = iter(remaining)
                mapped_tracks = [
                    rewritten_by_index[index] if index in rewritten_by_index else next(kept)
                    for index in range(len(mapped_tracks))
                ]
                # Ordre des entrées FFmpeg : réécritures, puis synchro timeline.
                sync_prepared = [*rewritten_inputs, *timeline_prepared]
                restored = {Path(item.path): item.input_offset_s for item in timeline_prepared
                            if getattr(item, "input_offset_s", 0.0)}
                if restored:
                    # Sous-titres extraits seuls : origine retirée par FFmpeg rétablie (-itsoffset).
                    offsets = dict(run_config.input_timestamp_offsets)
                    for path, value in restored.items():
                        offsets[path] = offsets.get(path, 0.0) + value
                    run_config = replace(run_config, input_timestamp_offsets=offsets)

                sync_cleanup_paths = [p for p in (item.path for item in sync_prepared) if isinstance(p, Path)]
                sync_inputs: list[Path | str] = [item.path for item in sync_prepared]
                sync_input_formats: list[str] = [item.container_format for item in sync_prepared]

                chapter_input_index: int | None = None
                if run_config.chapter_overrides:
                    cb.log_step(6, "Matérialisation des chapitres FFMetadata")
                    duration_s = probe_media_duration_seconds(cb.ffprobe_bin, run_config.sources[0].path)
                    chapter_meta_file = write_ffmetadata_chapters(
                        entries=run_config.chapter_overrides,
                        out_dir=tmp_dir,
                        duration_s=duration_s,
                    )
                    extra_inputs.append(chapter_meta_file)
                    chapter_input_index = len(run_config.sources) + len(sync_inputs) + len(extra_inputs) - 1
                else:
                    cb.log_step(6, "Chapitres: copie source ou désactivé (pas d'override)")

                cb.log_step(7, "Construction de la commande ffmpeg remux")
                cmd = cb.build_command(
                    run_config,
                    sync_inputs=sync_inputs,
                    sync_input_formats=sync_input_formats,
                    extra_inputs=extra_inputs,
                    chapter_input_index=chapter_input_index,
                    strict_interleave_override=strict_interleave,
                    mapped_tracks_override=mapped_tracks,
                )
                # Écriture atomique : FFmpeg produit un candidat « .mkv.partial »
                # (format Matroska explicite) ; la sortie finale n'est remplacée
                # qu'après post-patchs et validation.
                expected_output = {str(run_config.output), _cli_path(run_config.output)}
                if not cmd or str(cmd[-1]) not in expected_output:
                    raise RemuxError("Commande remux sans chemin de sortie attendu en dernière position.")
                if signals._cancel_event.is_set():
                    raise TaskCancelledError()
                # Candidat réservé (nom unique) : aucun `.partial` étranger
                # n'est réutilisé ni supprimé.
                candidate = reserve_candidate(run_config.output)
                cmd = [*cmd[:-1], "-f", "matroska", str(candidate)]
                cb.log("INFO", "$ " + " ".join(str(c) for c in cmd))

                cb.log_step(8, "Exécution du remux ffmpeg (candidat atomique)")
                cb.run_cmd(
                    cmd,
                    cwd,
                    "ffmpeg-remux",
                    lambda line: signals.progress.emit(line),
                    signals,
                )
                cb.log_step(9, "Post-actions sur le candidat (patchs conteneur)")
                caption_indexes = {index for index, item in enumerate(mapped_tracks)
                                   if item.track.is_video and item.track.remove_closed_captions}
                if caption_indexes:
                    from core.matroska.closed_captions import strip_candidate_captions
                    from core.matroska.progress import native_mux_progress_callback
                    cb.log("INFO", "Retrait ciblé des sous-titres embarqués EIA-608/708 (sans réencodage)")
                    strip_candidate_captions(candidate, caption_indexes, cancel_cb=signals._cancel_event.is_set,
                        progress_cb=native_mux_progress_callback(signals.progress.emit, label="Retrait EIA-608/708"))
                cb.apply_muxing_post_action(candidate)
                cb.apply_language_post_action(candidate)
                # FlagEnabled : aucune disposition FFmpeg ne l'exprime, il est
                # écrit ici d'après le contrat (pistes désactivées demandées).
                cb.apply_track_enabled_post_action(candidate, output_contract)
                # Copie stricte : les compteurs de la sortie sont ceux des
                # pistes sources, déjà publiés par leurs tags. Les mesurer sur
                # la sortie relirait le fichier entier pour rien.
                derived_statistics = None
                if not caption_indexes and not any(p for p in sync_cleanup_paths if any(m.source_path == p for m in mapped_tracks)):
                    passthrough_refs = passthrough_source_refs(mapped_tracks)
                    if passthrough_refs is not None:
                        derived_statistics = derive_output_statistics(passthrough_refs)
                statistics_result = cb.apply_statistics_post_action(
                    candidate, statistics_by_position=derived_statistics,
                )
                cb.log_step(10, "Validation du candidat puis commit atomique")
                # Le patch de statistiques a déjà parcouru les paquets : son
                # résumé évite une seconde lecture intégrale du candidat.
                packet_validation = getattr(statistics_result, "packet_validation", None)
                if plan.requested_backend == "auto" and run_config.output.suffix.lower() == ".mkv":
                    # Repli FFmpeg en Auto : un candidat mal entrelacé est réassemblé
                    # nativement (copie fidèle vérifiée) avant la validation.
                    report = (
                        packet_validation.interleave
                        if isinstance(packet_validation, MatroskaPacketValidation)
                        and packet_validation.interleave is not None
                        else scan_interleave(candidate, cancelled=signals._cancel_event.is_set)
                    )
                    if repair_ffmpeg_interleave(
                        candidate, output_contract, report,
                        cancelled=signals._cancel_event.is_set, log=cb.log,
                    ):
                        packet_validation = None  # mesures du premier fichier périmées
                validation_errors = validate_matroska_output(
                    candidate,
                    output_contract,
                    packet_validation=(
                        packet_validation
                        if isinstance(packet_validation, MatroskaPacketValidation)
                        else None
                    ),
                )
                validate_final_output(
                    candidate, validation_errors, lambda: cb.run_cmd(
                    [
                        cb.ffprobe_bin, "-v", "error", "-show_entries",
                        "format=format_name", "-of", "json", str(candidate),
                    ],
                    cwd,
                    "ffprobe-validation",
                    lambda line: signals.progress.emit(line),
                    signals,
                    ),
                    message_prefix="Validation de la sortie remux échouée : ",
                    override=cb.validation_override,
                    cancelled=signals._cancel_event.is_set,
                    warn=lambda message: cb.log("WARN", message),
                )
                if signals._cancel_event.is_set():
                    raise TaskCancelledError()
                for message in ffmpeg_output_interleave_warnings(
                    candidate,
                    packet_validation if isinstance(packet_validation, MatroskaPacketValidation) else None,
                    cancelled=signals._cancel_event.is_set,
                ):
                    cb.log("WARN", message)
                if signals._cancel_event.is_set():
                    raise TaskCancelledError()
                validate_bluray_dovi_output(candidate, dovi_positions)
                publish_candidate(candidate, run_config.output)
                # Un échec NFO après commit ne transforme plus un média valide
                # en workflow échoué.
                try:
                    cb.write_nfo(run_config.output)
                except Exception as nfo_exc:
                    cb.log("WARN", f"Génération NFO échouée après commit : {nfo_exc}")
                # Même contrat que le backend natif : le chemin produit (le
                # journal ffmpeg est déjà diffusé via `progress`).
                signals.finished.emit(str(run_config.output))
            except (TaskCancelledError, MatroskaWriteCancelled):
                # Nettoyage tolérant : une OSError ici (fichier verrouillé, nom
                # invalide sous Windows) priverait l'appelant du signal terminal.
                if candidate is not None:
                    remove_path(candidate)
                signals.cancelled.emit()
            except OutputCommitError as exc:
                # Destination apparue pendant le job : elle et le résultat sont conservés.
                signals.failed.emit(str(exc), exc)
            except Exception as exc:
                if candidate is not None:
                    remove_path(candidate)
                signals.failed.emit(str(exc), exc)
            finally:
                if live_sync_session is not None:
                    for proc in live_sync_session.processes:
                        signals._unregister_proc(proc)
                    live_sync_session.close()
                try:
                    if chapter_meta_file is not None:
                        chapter_meta_file.unlink(missing_ok=True)
                except Exception:
                    pass
                for path in sync_cleanup_paths:
                    try:
                        remove_path(path)
                    except OSError:
                        pass

        signals.watch_future(executor.submit(_task))
        executor.shutdown(wait=False)
        return signals
