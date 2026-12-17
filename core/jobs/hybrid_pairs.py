"""Hybridation par paires (référence + donneur) : appariement et préparation d'une paire.

Restes de l'ancien moteur par paires de la commande ``hybrid`` (qui utilise désormais le moteur du Hybrid
Studio, ``core.jobs.hybrid_studio``) : :func:`pairs_for` et :func:`prepare_pair`, employés par ``cli.hybrid`` et
les tests oracle. Les étapes (construction du job, profil, analyse de synchro) sont injectées (:class:`HybridSteps`).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from core.config import AppConfig
from core.jobs.constants import EXIT_ARGS
from core.jobs.errors import JobError
from core.jobs.logging import JobLogger as Logger
from core.jobs.options import CommonOptions
from core.workflows.audio_sync import AudioSyncTrack
from core.workflows.hybrid import HybridPair, episode_key, pair_directories
from core.workflows.remux_models import RemuxConfig
from core.workflows.sync_calibration import SyncCalibration
from core.workflows.sync_ownership import first_eligible_subtitle, reference_subtitle


@dataclass(frozen=True)
class HybridOptions:
    """Réglages d'une hybridation par paires (équivalent des options de la commande ``hybrid``)."""

    output_dir: Path
    common: CommonOptions = field(default_factory=CommonOptions)
    profile: str = ""
    auto_tmdb: int | None = None  # None : sans TMDB ; 0 : recherche ; > 0 : ID TMDB
    tmdb_apikey: str = ""
    no_cover: bool = False
    tag: str = "MVO"
    output_template: str = ""
    output_all: bool = False
    export_workflow: str = ""
    dry_run: bool = False
    force: bool = False
    continue_on_error: bool = False
    report_json: str = ""


@dataclass(frozen=True)
class HybridSteps:
    """Étapes d'une paire : construction (job, profil), analyse de synchro audio, exécution."""

    build: Callable[[dict[str, Any], AppConfig, CommonOptions, Logger], RemuxConfig]
    load_profile: Callable[[str, AppConfig], dict[str, Any]]
    build_profile: Callable[..., tuple[RemuxConfig, Any]]
    audio_scanner: Callable[[], Any]
    run: Callable[..., int]  # (config, options, logger, remux_config, *, force) -> code de sortie
    preview: Callable[[AppConfig, CommonOptions, RemuxConfig], dict[str, Any]]


# Valeurs par défaut d'une hybridation (option absente) : réécriture physique, sous-titres en miroir, fondu 80 ms.
def _sync_mode(common: CommonOptions) -> str:
    return common.sync_mode or "physical"


def _sync_subtitles(common: CommonOptions) -> str:
    return common.sync_subtitles or "mirror"


def _crossfade_ms(common: CommonOptions) -> int:
    return 80 if common.crossfade_ms is None else common.crossfade_ms


def _clean_nfo(common: CommonOptions) -> bool:
    return True if common.clean_nfo is None else common.clean_nfo


def pairs_for(ref: str | None, donor: str | None, ref_dir: str | None, donor_dir: str | None) -> list[HybridPair]:
    """Paires à hybrider : une paire de fichiers, ou deux dossiers appariés par épisode."""
    if ref and donor and not (ref_dir or donor_dir):
        ref_path, donor_path = Path(ref).expanduser().resolve(), Path(donor).expanduser().resolve()
        if not ref_path.is_file() or not donor_path.is_file() or ref_path == donor_path:
            raise JobError("Sources hybrides invalides.", EXIT_ARGS)
        try:
            season, episode = episode_key(ref_path)
        except ValueError:
            season, episode = 0, 0
        return [HybridPair(ref_path, donor_path, season, episode)]
    if ref_dir and donor_dir and not (ref or donor):
        return pair_directories(Path(ref_dir).expanduser(), Path(donor_dir).expanduser())
    raise JobError("Choisir --ref/--donor ou --ref-dir/--donor-dir.", EXIT_ARGS)


def prepare_pair(pair: HybridPair, options: HybridOptions, config: AppConfig, logger: Logger,
                 steps: HybridSteps) -> tuple[RemuxConfig, SyncCalibration]:
    """Job de remux d'une paire et calibration de synchro du donneur."""
    common = options.common
    outdir = Path(options.output_dir).expanduser().resolve()
    job: dict[str, Any] = {"sources": [str(pair.reference), str(pair.donor)],
                           "output": str(outdir / (pair.reference.stem + ".Hybrid.mkv")),
                           "mux_backend": "native", "sync_mode": common.sync_mode,
                           "sync_subtitles": common.sync_subtitles, "crossfade_ms": common.crossfade_ms,
                           "clean_nfo": common.clean_nfo, "chapters": {"source_index": 0},
                           "_allow_missing_output_dir": True}
    if options.auto_tmdb is not None:
        job["tmdb"] = {"enabled": True, "kind": "tv", "season": str(pair.season),
                       "episode": str(pair.episode), "cover": not options.no_cover}
        if options.auto_tmdb:
            job["tmdb"]["id"] = options.auto_tmdb
        if options.tmdb_apikey:
            job["tmdb"]["api_key"] = options.tmdb_apikey
    profile: dict = {}
    # La paire mesure elle-même son donneur après le filtrage de ses pistes : aucune synchro du constructeur avant
    # (sinon deux mesures concurrentes, la première marquant des pistes sœurs).
    unsynced_common = replace(common, auto_sync=False, auto_sync_all=False, calibration=None)
    if options.profile:
        profile = steps.load_profile(options.profile, config)
        unsynced = {key: value for key, value in profile.items() if key not in ("auto_sync", "sync")}
        result, _ = steps.build_profile(unsynced,
                                        cli_inputs=[str(pair.reference), str(pair.donor)], cli_output=job["output"],
                                        config=config, options=unsynced_common,
                                        logger=logger, preview=True, metadata_job=job)
        result = replace(result, mux_backend="native", sync_mode=_sync_mode(common),
                         sync_subtitles=_sync_subtitles(common), crossfade_ms=_crossfade_ms(common),
                         clean_nfo=_clean_nfo(common))
    else:
        result = steps.build(job, config, unsynced_common, logger)
    # La référence fournit toujours la vidéo et les chapitres. Le profil reste
    # maître de la sélection des pistes audio/sous-titres.
    for track in result.sources[0].tracks:
        if track.track_type == "video":
            track.enabled = True
    ref_audio = next((t for t in result.sources[0].tracks if t.track_type == "audio"), None)
    donor_tracks = result.sources[1].tracks
    for track in donor_tracks:
        if track.track_type == "video":
            track.enabled = False
        if track.track_type == "audio" and ref_audio and track.language == ref_audio.language:
            track.enabled = False
        if track.track_type == "subtitle" and ref_audio and track.language == ref_audio.language:
            track.enabled = False
    all_tracks = [track for source in result.sources for track in source.tracks]
    ref_video = next((t for t in result.sources[0].tracks if t.track_type == "video"), None)
    if not options.profile:
        result.track_order = [(s.file_index, t.mkv_tid, t.entry_id) for s in result.sources for t in s.tracks
                              if t.enabled]
    else:
        allowed = {t.entry_id for t in all_tracks if t.enabled}
        filtered_order = [item for item in result.track_order if len(item) < 3 or item[2] in allowed]
        final_order: list[Any] = []
        if ref_video:
            final_order.append((0, ref_video.mkv_tid, ref_video.entry_id))
        for item in filtered_order:
            if ref_video and (item[0] == 0 and item[1] == ref_video.mkv_tid):
                continue
            final_order.append(item)
        result.track_order = final_order
    ref_audio = next((t for t in result.sources[0].tracks if t.track_type == "audio"), None)
    target_audio = next((t for t in donor_tracks if t.track_type == "audio" and t.enabled), None)
    # Choix automatiques : sous-titres éligibles à la mesure seulement (jamais un sous-titre image).
    target_sub = first_eligible_subtitle([t for t in donor_tracks if t.enabled])

    sync_audio = None
    if ref_audio is not None and ref_audio.language:
        sync_audio = next((t for t in result.sources[1].tracks
                           if t.track_type == "audio" and t.language == ref_audio.language), None)
    if sync_audio is None:
        sync_audio = target_audio

    cadence_mismatch = None
    cadence_auto: Any = common.cadence_auto
    if cadence_auto is None:
        cadence_auto = getattr(config, "sync_cadence_auto_apply", True)
    cadence_method = common.cadence_method or getattr(config, "sync_cadence_audio_method", "auto") or "auto"
    ref_fps = donor_fps = None
    if len(result.sources) >= 2:
        from core.workflows.hybrid_matrix import _extract_source_video_fps

        # Cadences des vidéos : conversion imposée si automatique, sinon simple candidate d'un appariement.
        ref_fps = _extract_source_video_fps(result.sources[0])
        donor_fps = _extract_source_video_fps(result.sources[1])

    if cadence_auto and len(result.sources) >= 2:
        from core.workflows.cadence import detect_cadence_from_metadata

        if ref_fps and donor_fps:
            cadence_mismatch = detect_cadence_from_metadata(ref_fps, donor_fps)
            if cadence_mismatch:
                logger.emit(
                    "info",
                    f"Différence de cadence vidéo détectée ({ref_fps} vs {donor_fps}) : "
                    f"{cadence_mismatch.description} — méthode audio : {cadence_method}",
                )

    calibration: SyncCalibration
    measured_track: Any = None  # sous-titre mesuré : seuls les sous-titres du donneur bougent
    measured_reference: Any = None  # piste de référence d'une mesure (relative à elle, brute)
    if common.calibration:
        calibration = SyncCalibration.from_dict(json.loads(Path(common.calibration).expanduser().read_text(encoding="utf-8-sig")))
    elif sync_audio is not None and ref_audio is not None:
        measured_reference = ref_audio
        calibration = steps.audio_scanner().scan(
            AudioSyncTrack(pair.reference, ref_audio.mkv_tid),
            AudioSyncTrack(pair.donor, sync_audio.mkv_tid),
            detect_cuts=common.detect_cuts,
            drift_threshold_ms=common.drift_threshold_ms,
            cadence_mismatch=cadence_mismatch,
            cadence_audio_method=cadence_method,
            acoustic_cadence=bool(cadence_auto),
            log=lambda text: logger.emit("info", text),
            warn=lambda text, **fields: logger.emit("warning", text, **fields),
        )
    elif target_sub is not None:
        from core.workflows.audio_sync_scan import coherent_sync_accepted
        from core.workflows.preparation_cache import PreparationCache
        from core.workflows.subtitle_sync_scan import (
            SubtitleSyncScanner, SubtitleTrackInfo, measurement_warnings, video_cadence_options,
        )

        from core.ocr.engine import ocr_session

        # OCR des sous-titres image : moteur chargé pour cette mesure, libéré à sa fin.
        sub_scanner = SubtitleSyncScanner(common.ffmpeg or config.tool_ffmpeg, common.ffprobe or config.tool_ffprobe,
                                          ocr=ocr_session("auto", enabled=bool(getattr(config, "ocr_enabled", True))))
        measured_track = target_sub
        # Référence : sous-titre éligible de la langue de la cible, sinon premier éligible, sinon audio.
        ref_sub = reference_subtitle(result.sources[0].tracks, target_sub)
        measured_reference = ref_sub if ref_sub is not None else ref_audio
        if measured_reference is None:
            raise JobError("Une piste de référence audio ou sous-titre est requise.", EXIT_ARGS)
        is_ref_sub = ref_sub is not None
        try:
            measurement = sub_scanner.measure(
                pair.reference, measured_reference.mkv_tid, pair.donor, target_sub.mkv_tid,
                reference=SubtitleTrackInfo.of(ref_sub) if is_ref_sub else None,
                target=SubtitleTrackInfo.of(target_sub), is_ref_sub=is_ref_sub,
                detect_cuts=common.detect_cuts if is_ref_sub else False,
                cadence=video_cadence_options(ref_fps, donor_fps, auto=bool(cadence_auto)) if is_ref_sub else None,
                accept_review=coherent_sync_accepted(common), log=lambda text: logger.emit("info", text),
                cache=PreparationCache())
        finally:
            if sub_scanner.ocr is not None:
                sub_scanner.ocr.close()
        for message, fields in measurement_warnings(measurement):
            logger.emit("warning", message, **fields)
        calibration = measurement.calibration
    else:
        raise JobError("Une piste donneuse audio ou sous-titre est requise.", EXIT_ARGS)

    # Cadence ou hauteur (calibration chaînée importée) : seule la réécriture physique les conserve.
    from core.jobs.remux_config import apply_donor_calibration, apply_measured_sync
    from core.workflows.sync_ownership import MeasuredSync, compose_with_reference

    if measured_track is not None:
        result.sync_mode, result.sync_calibrations = apply_measured_sync(
            MeasuredSync(calibration, "subtitle", measured_track, reference_track=measured_reference),
            sync_mode=result.sync_mode,
            sources=result.sources, sync_subtitles=_sync_subtitles(common),
            sync_calibrations=result.sync_calibrations, warn=lambda text: logger.emit("warning", text),
            track_order=result.track_order,
        )
    else:
        if measured_reference is not None:
            # Mesure relative à la référence brute : placée sur l'axe de sortie (position de la référence).
            calibration = compose_with_reference(calibration, result, measured_reference)
        result.sync_mode, result.sync_calibrations = apply_donor_calibration(
            calibration, sync_mode=result.sync_mode, sources=result.sources, sync_subtitles=_sync_subtitles(common),
            sync_calibrations=result.sync_calibrations,
        )
    if common.auto_forced_subs:
        from core.workflows.subtitle_heuristics import forced_first

        result.track_order = forced_first(result.track_order, result.sources)
    # Template explicite, sinon celui du profil, sinon nom par défaut (comme Hybrid Studio).
    from core.profiles.decision import profile_output_template, profile_variables

    template = options.output_template or profile_output_template(profile)
    if template:
        from core.jobs.output_template import render_output_filename
        from core.jobs.remux_config import resolve_tmdb_metadata
        from core.workflows.hybrid_matrix import MatrixEpisode, matrix_output_context

        details = resolve_tmdb_metadata(job, config, pair.reference, logger)[3] if job.get("tmdb") else None
        # Même contexte que Hybrid Studio : {season_episode}, {season} et {episode} sans TMDB.
        context = matrix_output_context(
            MatrixEpisode(season=pair.season, episode=pair.episode, master_file=pair.reference), pair.reference,
            details=details, tracks=all_tracks, track_order=cast(Any, list(result.track_order)),
            variables=profile_variables(profile), group=options.tag, output_all=options.output_all,
        )
        try:
            result.output = outdir / render_output_filename(template, context)
        except ValueError as exc:
            raise JobError(str(exc), EXIT_ARGS) from exc
    return result, calibration
