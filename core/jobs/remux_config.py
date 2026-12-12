"""Build RemuxConfig objects from CLI JSON jobs."""

from __future__ import annotations

from dataclasses import replace
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from core.config import AppConfig
from core.media_info_fetcher import (
    MediaDetails,
    TmdbError,
    TmdbFetcher,
    TmdbResponseCache,
    clean_filename_for_search,
    default_tmdb_bearer_token,
    extract_year_from_filename,
)
from core.version import APP_CONFIG_DIR_NAME, APP_ENV_PREFIX
from core.workflows.preparation_cache import PreparationContext
from core.workflows.sync_calibration import SyncCalibration, effective_calibration
from core.workflows.sync_ownership import (
    MeasuredSync,
    apply_subtitle_measurement,
    compose_with_reference,
    inherits_source_sync,
    output_position,
    position_config,
)
from core.workflows.remux_models import (
    RemuxConfig, SourceInput, TrackEntry, clone_track_entry, normalize_mux_backend,
)
from core.profiles.selectors import (
    SelectorResolutionError,
    apply_track_spec,
    resolve_track_selector,
    resolve_track_selector_relaxed,
)

from core.jobs.chapters import chapter_entries
from core.jobs.constants import EXIT_ARGS, EXIT_VALIDATION
from core.jobs.contract import validate_job_contract
from core.jobs.errors import JobError
from core.json_documents import path_kind
from core.jobs.inspection import inspect_sources
from core.jobs.json_io import deep_merge
from core.jobs.logging import JobLogger as Logger
from core.jobs.options import CommonOptions
from core.jobs.output_template import build_output_context, render_output_template
from core.jobs.tmdb import auto_tmdb_metadata_enabled, normalized_tmdb_options


TMDB_MKV_TAG_KEYS = frozenset(
    {
        "DATE_RELEASED",
        "GENRE",
        "DIRECTOR",
        "CAST",
        "SUBTITLE",
        "SYNOPSIS",
        "COUNTRY",
        "URL",
        "DESCRIPTION",
        "COLLECTION",
        "SEASON",
        "EPISODE",
    }
)


def _fallback_profile_name(job: dict[str, Any]) -> str:
    fallback = job.get("fallback_profile")
    if isinstance(fallback, dict):
        return str(fallback.get("name") or "").strip()
    return str(fallback or "").strip()


def _track_from_spec(
    spec: dict[str, Any],
    tracks: list[TrackEntry],
    *,
    strict_selectors: bool = False,
    relaxed_selectors: bool = False,
    context: str = "tracks",
) -> TrackEntry | None:
    selector = spec.get("selector")
    if isinstance(selector, dict):
        if relaxed_selectors:
            return resolve_track_selector_relaxed(
                selector,
                tracks,
                context=context,
            )
        return resolve_track_selector(
            selector,
            tracks,
            context=context,
            strict=strict_selectors,
        )
    raw_source = spec.get("source", spec.get("source_index", 0))
    source_index = int(0 if raw_source is None else raw_source)
    file_id = f"src{source_index}"
    tid = spec.get("id", spec.get("mkv_tid", spec.get("stream")))
    if tid is None:
        return None
    track_id = int(tid)
    lookup = {(t.file_id, t.mkv_tid): t for t in tracks}
    return lookup.get((file_id, track_id))


def apply_explicit_track_edits(
    job: dict[str, Any],
    tracks: list[TrackEntry],
    *,
    strict_selectors: bool = False,
    relaxed_selectors: bool = False,
) -> list[tuple[dict[str, Any], TrackEntry]]:
    """Applique ``tracks[]`` ; retourne les paires (entrée, piste) appliquées."""
    specs = job.get("tracks", [])
    if not isinstance(specs, list):
        return []
    source_tracks = [track for track in tracks if not track.is_new]
    applied: list[tuple[dict[str, Any], TrackEntry]] = []
    for index, spec in enumerate(specs):
        if not isinstance(spec, dict):
            continue
        try:
            track = _track_from_spec(
                spec,
                source_tracks,
                strict_selectors=strict_selectors,
                relaxed_selectors=relaxed_selectors,
                context=f"tracks[{index}]",
            )
        except SelectorResolutionError as exc:
            if (
                relaxed_selectors
                and spec.get("enabled") is False
                and exc.report.get("error") == "track_selector_unmatched_relaxed"
            ):
                continue
            if _fallback_profile_name(job):
                exc.report["suggested_profile"] = _fallback_profile_name(job)
            raise
        if track is None:
            continue
        apply_track_spec(track, spec)
        applied.append((spec, track))
    return applied


def apply_audio_variants(
    job: dict[str, Any],
    sources,
    tracks: list[TrackEntry],
    *,
    strict_selectors: bool = False,
    relaxed_selectors: bool = False,
) -> None:
    specs = job.get("audio_variants", job.get("derived_audio_tracks", []))
    if not isinstance(specs, list):
        return
    source_by_file_id = {
        track.file_id: source
        for source in sources
        for track in source.tracks
    }
    for index, spec in enumerate(specs):
        if not isinstance(spec, dict):
            continue
        selector = spec.get("source_selector", spec.get("selector"))
        if not isinstance(selector, dict):
            continue
        source_tracks = [track for track in tracks if not track.is_new]
        try:
            source_track = (
                resolve_track_selector_relaxed(
                    selector,
                    source_tracks,
                    context=f"audio_variants[{index}]",
                )
                if relaxed_selectors
                else resolve_track_selector(
                    selector,
                    source_tracks,
                    context=f"audio_variants[{index}]",
                    strict=strict_selectors,
                )
            )
        except SelectorResolutionError as exc:
            if _fallback_profile_name(job):
                exc.report["suggested_profile"] = _fallback_profile_name(job)
            raise
        if source_track is None or source_track.track_type != "audio":
            continue
        new_entry = clone_track_entry(source_track, entry_id=str(spec.get("entry_id") or "") or None)
        codec = str(spec.get("codec") or spec.get("target_codec") or "").strip()
        bitrate = int(spec.get("bitrate_kbps") or 0)
        if codec:
            new_entry.codec = codec.upper() if codec.lower() != "copy" else source_track.codec
        if codec and codec.lower() != "copy":
            parts = [
                part.strip()
                for part in str(source_track.display_info or "").replace("·", "  ").split("  ")
                if part.strip() and "kbps" not in part.lower()
            ]
            if bitrate > 0:
                parts.append(f"{bitrate} kbps")
            new_entry.display_info = "  ".join(parts)
        apply_track_spec(new_entry, {**spec, "enabled": spec.get("enabled", True)})
        source = source_by_file_id.get(source_track.file_id)
        if source is not None:
            source.tracks.append(new_entry)
        tracks.append(new_entry)


def track_order(
    job: dict[str, Any],
    tracks: list[TrackEntry],
    *,
    strict_selectors: bool = False,
    relaxed_selectors: bool = False,
) -> list[tuple[int, int, str]]:
    explicit = job.get("track_order")
    if isinstance(explicit, list):
        order: list[tuple[int, int, str]] = []
        by_key = {(t.file_id, t.mkv_tid): t for t in tracks}
        source_tracks = [track for track in tracks if not track.is_new]
        for index, item in enumerate(explicit):
            if isinstance(item, dict):
                selector = item.get("selector")
                if isinstance(selector, dict):
                    selector_tracks = tracks if selector.get("entry_id") else source_tracks
                    try:
                        track = (
                            resolve_track_selector_relaxed(
                                selector,
                                selector_tracks,
                                context=f"track_order[{index}]",
                            )
                            if relaxed_selectors
                            else resolve_track_selector(
                                selector,
                                selector_tracks,
                                context=f"track_order[{index}]",
                                strict=strict_selectors,
                            )
                        )
                    except SelectorResolutionError as exc:
                        if _fallback_profile_name(job):
                            exc.report["suggested_profile"] = _fallback_profile_name(job)
                        raise
                    if track is not None and track.enabled:
                        source_index = int(track.file_id.removeprefix("src")) if track.file_id.startswith("src") else 0
                        order.append((source_index, track.mkv_tid, track.entry_id))
                    continue
                raw_source = item.get("source", item.get("source_index", 0))
                source_index = int(0 if raw_source is None else raw_source)
                raw_tid = item.get("id", item.get("mkv_tid", item.get("stream")))
                if raw_tid is None:
                    continue
                tid = int(raw_tid)
            else:
                source_index = int(item[0])
                tid = int(item[1])
            track = by_key.get((f"src{source_index}", tid))
            if track is not None and track.enabled:
                order.append((source_index, tid, track.entry_id))
        return order
    return [
        (int(track.file_id.removeprefix("src")), track.mkv_tid, track.entry_id)
        for track in tracks
        if track.enabled
    ]


def resolve_tmdb_metadata(
    job: dict[str, Any],
    config: AppConfig,
    first_source: Path,
    logger: Logger,
    *,
    source_title: str = "",
    response_cache: TmdbResponseCache | None = None,
) -> tuple[str, dict[str, str] | None, tuple[str, str] | None, MediaDetails | None]:
    tmdb = normalized_tmdb_options(job, first_source, source_title=source_title)
    if not tmdb:
        return "", None, None, None

    api_key = str(tmdb.get("api_key") or config.tmdb_api_key or "").strip()
    bearer = str(tmdb.get("bearer_token") or config.tmdb_bearer_token or "").strip()
    if not api_key and not bearer:
        bearer = default_tmdb_bearer_token()
    if not api_key and not bearer:
        raise JobError(
            "Authentification TMDB manquante. Renseigner --tmdb-apikey, "
            f"la variable d'environnement {APP_ENV_PREFIX}_TMDB_BEARER_TOKEN, "
            "ou la clé `metadata/tmdb_api_key` (resp. `tmdb_bearer_token`) "
            f"dans ~/.config/{APP_CONFIG_DIR_NAME}/config.ini.",
            EXIT_VALIDATION,
        )
    fetcher = TmdbFetcher(
        api_key=api_key,
        bearer_token=bearer,
        language=str(tmdb.get("language") or "fr-FR"),
        response_cache=response_cache,
    )
    kind = str(tmdb.get("kind") or "all")
    season = str(tmdb.get("season") or "")
    episode = str(tmdb.get("episode") or "")
    tmdb_id = tmdb.get("id", tmdb.get("tmdb_id"))
    if tmdb_id:
        title = str(tmdb.get("title") or clean_filename_for_search(first_source) or first_source.stem)
        from core.media_info_fetcher import MediaSearchResult

        result_kind = str(tmdb.get("kind") or "all")
        if result_kind not in {"movie", "tv"}:
            result_kind = "tv" if season and episode else "movie"
        result = MediaSearchResult(
            tmdb_id=int(tmdb_id),
            title=title,
            year=str(tmdb.get("year") or ""),
            kind=result_kind,
        )
    else:
        query = str(tmdb.get("query") or clean_filename_for_search(first_source) or first_source.stem)
        year = str(tmdb.get("year") or extract_year_from_filename(first_source) or "")
        results = fetcher.search(query, kind=kind, year=year)
        if not results:
            raise JobError(f"Aucun résultat TMDB pour : {query}", EXIT_VALIDATION)
        result = results[0]
        logger.emit("info", f"TMDB premier résultat retenu : {result.title} ({result.year}) #{result.tmdb_id}")

    details = fetcher.get_details(result, season=season, episode=episode)
    title = details.formatted_container_title()
    cover = (
        (details.cover_url, details.cover_filename)
        if tmdb.get("cover", True) and details.cover_url and details.cover_filename
        else None
    )
    return title, details.to_mkv_tags(), cover, details


def resolve_final_output(
    *,
    cli_output: str | None,
    job: dict[str, Any],
    sources: list[SourceInput],
    details: MediaDetails | None,
    tracks: list[TrackEntry] | None = None,
    final_track_order: list[tuple[int, int, str]] | None = None,
    preview: bool = False,
    variables: dict[str, Any] | None = None,
    base_dir: Path | None = Path(),
    exact: bool = False,
) -> Path:
    """Calcule le chemin de sortie final, en rendant le template si présent.

    Priorité : ``cli_output`` > ``job.output_template`` > ``job.output`` >
    fallback preview > erreur. Gabarit rendu relatif sans dossier de sortie : sous ``base_dir`` (dossier de
    référence ; ``None`` : refusé, jamais le dossier courant d'un service). ``exact`` (requête de l'API) :
    dossiers de sortie utilisés tels qu'admis, blancs compris (CLI et GUI : blancs retirés, historique).
    """
    if cli_output:
        return Path(str(cli_output)).expanduser()
    template = str(job.get("output_template") or "").strip()
    if template and sources:
        template_variables = variables if isinstance(variables, dict) else job.get("variables")
        if not isinstance(template_variables, dict):
            template_variables = {}
        ctx = build_output_context(
            sources[0].path,
            details,
            tracks=tracks,
            track_order=final_track_order,
            output_all=bool(job.get("output_all", False)),
            variables=template_variables,
        )
        rendered = render_output_template(template, ctx)
        kind = path_kind(rendered)
        if kind == "unusable":  # « C:/out.mkv » sous POSIX, « \\out.mkv » sous Windows : jamais rattaché
            raise JobError(f"Sortie rendue inutilisable sur ce système : {rendered}", EXIT_VALIDATION)
        rendered_path = Path(rendered).expanduser()
        if kind == "absolute":
            return rendered_path
        def admitted(value: Any) -> str:
            text = str(value or "")
            return text if exact else text.strip()

        batch_dir = admitted(job.get("_batch_output_dir"))
        if batch_dir:
            return Path(batch_dir).expanduser() / rendered_path
        # `-o dossier` + template relatif : le dossier sert de base (sinon le dossier de référence).
        raw_output = admitted(job.get("output"))
        if raw_output and (raw_output.endswith(("/", "\\")) or Path(raw_output).expanduser().is_dir()):
            return Path(raw_output).expanduser() / rendered_path
        if base_dir is None:
            raise JobError(f"Sortie relative « {rendered} » sans dossier de référence : indiquer un dossier de "
                           "sortie (`output` terminé par /) ou un gabarit absolu.", EXIT_VALIDATION)
        return Path(base_dir) / rendered_path
    raw = job.get("output")
    if raw:
        return Path(str(raw)).expanduser()
    if preview and sources:
        return sources[0].path.with_suffix(".profile-preview.mkv")
    raise JobError(
        "Une sortie est requise (`--output`, `--output-template`, ou `output` JSON).",
        EXIT_ARGS,
    )


def resolve_metadata_file_title(job: dict[str, Any], tmdb_title: str, *, tmdb_wins: bool = False) -> str:
    explicit = str(job.get("file_title") or "")
    if tmdb_wins and tmdb_title:
        return tmdb_title
    return explicit or tmdb_title or ""


def merge_tmdb_tag_overrides(
    tmdb_tags: dict[str, str] | None,
    tag_overrides: Any,
    *,
    tmdb_wins: bool = False,
) -> dict[str, str] | None:
    explicit = dict(tag_overrides) if isinstance(tag_overrides, dict) else None
    if not tmdb_tags:
        return explicit
    if explicit is None:
        return dict(tmdb_tags)
    if tmdb_wins:
        cleaned_explicit = {
            key: value
            for key, value in explicit.items()
            if key not in TMDB_MKV_TAG_KEYS or key not in tmdb_tags
        }
        return deep_merge(cleaned_explicit, tmdb_tags)
    return deep_merge(tmdb_tags, explicit)


def apply_donor_calibration(
    calibration: SyncCalibration,
    *,
    sync_mode: str,
    sources: list[SourceInput],
    sync_subtitles: str,
    sync_calibrations: Mapping[str, Any] | None = None,
    source_index: int = 1,
) -> tuple[str, dict[str, Any]]:
    """Synchro d'une source donneuse : réécriture physique (mode physique, coupures refusées sinon,
    cadence ou hauteur imposant ce mode) ou décalage conteneur de ses pistes audio (et sous-titres
    en miroir). Les calibrations des autres sources sont conservées.

    Retourne (mode de synchro, calibrations par source).
    """
    calibrations = dict(sync_calibrations or {})
    key = str(source_index)
    if sync_mode == "physical" or calibration.converts_audio:
        calibrations[key] = calibration.to_dict()
        return "physical", calibrations
    if len(calibration.segments) != 1:
        raise JobError("Le mode container ne prend pas en charge les coupures multi-segments (utilisez --sync-mode physical).", EXIT_ARGS)
    calibrations.pop(key, None)
    if len(sources) > source_index:
        for track in sources[source_index].tracks:
            if inherits_source_sync(track, sync_subtitles):  # synchro propre marquée : jamais déplacée
                track.time_shift_ms = round(calibration.segments[0].shift_ms)
    return sync_mode, calibrations


def apply_measured_sync(
    measured: MeasuredSync,
    *,
    sync_mode: str,
    sources: list[SourceInput],
    sync_subtitles: str,
    sync_calibrations: Mapping[str, Any] | None = None,
    source_index: int = 1,
    warn: Callable[[str], None] = lambda _message: None,
    track_order: Sequence[Any] | Callable[[], Sequence[Any]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Mesure appliquée selon sa nature (jobs, profils, Hybrid par paires) : mesurée sur l'audio, synchro de la
    source (``apply_donor_calibration``) ; mesurée sur un sous-titre, synchro propre des sous-titres de la source
    seuls (``apply_subtitle_measurement`` : l'audio ne bouge pas, mode du job inchangé). ``track_order`` : pistes
    de sortie (ordre du job, ou fonction qui le résout ; défaut : pistes activées), d'où la position conservée d'un
    sous-titre protégé est lue par la route elle-même (``output_position`` : préparation physique, conteneur).
    Mesure relative à une référence brute (``reference_track``) : composée d'abord avec la position de sortie de
    cette référence, lue par la même route (comme ``resolve_syncs``)."""
    if measured.reference_track is not None:
        order = track_order() if callable(track_order) else track_order
        where = RemuxConfig(sources, Path("position.mkv"), list(order or []), sync_mode=sync_mode,
                            sync_subtitles=sync_subtitles, sync_calibrations=dict(sync_calibrations or {}))
        measured = replace(measured, calibration=compose_with_reference(measured.calibration, where,
                                                                        measured.reference_track),
                           reference_track=None)
    if not measured.on_subtitle:
        return apply_donor_calibration(measured.calibration, sync_mode=sync_mode, sources=sources,
                                       sync_subtitles=sync_subtitles, sync_calibrations=sync_calibrations,
                                       source_index=source_index)
    calibrations = dict(sync_calibrations or {})
    if len(sources) > source_index:
        source = sources[source_index]
        state: list[RemuxConfig] = []

        def position(track: TrackEntry) -> SyncCalibration:
            if not state:
                order = track_order() if callable(track_order) else track_order
                state.append(position_config(RemuxConfig(
                    sources, Path("position.mkv"), list(order or []), sync_mode=sync_mode,
                    sync_subtitles=sync_subtitles, sync_calibrations=calibrations)))
            return output_position(state[0], track, source_index)

        apply_subtitle_measurement(measured, source.tracks, position=position, warn=warn,
                                   source_name=source.path.name)
    return sync_mode, calibrations


def build_remux_config(
    job: dict[str, Any],
    config: AppConfig,
    options: CommonOptions,
    logger: Logger,
    *,
    cli_inputs: list[str] | None = None,
    cli_output: str | None = None,
    select_tracks: Callable[[list[SourceInput]], None] | None = None,
    context: PreparationContext | None = None,
) -> RemuxConfig:
    context = context or PreparationContext()
    job = dict(job)
    for key in ("sync_mode", "sync_subtitles", "clean_nfo", "crossfade_ms"):
        value = getattr(options, key, None)
        if value is not None:
            job[key] = value
    if getattr(options, "auto_sync", False):
        job["auto_sync"] = True
    if getattr(options, "detect_cuts", False):
        job["detect_cuts"] = True
    if getattr(options, "calibration", None):
        job["calibration"] = options.calibration
    validate_job_contract(job, require_version=False)
    with context.measure("inspection"):
        sources, infos, tracks = inspect_sources(job, config, options, logger, cli_inputs=cli_inputs,
                                                 cache=context.cache, cancel_event=context.cancel_event)
    strict_selectors = str(job.get("kind") or "") == "exact-job"
    relaxed_selectors = bool(job.get("_relaxed_selectors"))
    if isinstance(job.get("track_order"), list):
        # Un ordre explicite (ancien job) peut encore désigner l'EL physique.
        for source, info in zip(sources, infos):
            if pair := getattr(info, "bluray_dolby_vision", None):
                for entry in source.tracks:
                    if entry.mkv_tid == pair.enhancement_index:
                        entry.enabled = True
    apply_audio_variants(
        job,
        sources,
        tracks,
        strict_selectors=strict_selectors,
        relaxed_selectors=relaxed_selectors,
    )
    edited_tracks = apply_explicit_track_edits(
        job,
        tracks,
        strict_selectors=strict_selectors,
        relaxed_selectors=relaxed_selectors,
    )
    if not isinstance(job.get("track_order"), list):
        physical_el_keys = {
            (f"src{source.file_index}", pair.enhancement_index)
            for source, info in zip(sources, infos)
            if (pair := getattr(info, "bluray_dolby_vision", None)) is not None
        }
        explicit_selection = {entry.entry_id for spec, entry in edited_tracks if "enabled" in spec}
        for _, entry in edited_tracks:
            if (entry.entry_id not in explicit_selection and entry.time_shift_ms
                    and (entry.file_id, entry.mkv_tid) in physical_el_keys):
                # Décalage d'un ancien job sur l'EL physique conservé, sans la retenir pour un simple
                # titre ou une langue.
                entry.enabled = True
    if select_tracks is not None:
        select_tracks(sources)
    if options.remove_closed_captions is not None:
        for track in tracks:
            if track.is_video and track.has_closed_captions:
                track.remove_closed_captions = options.remove_closed_captions

    # Synchronisation explicite via calibration ou dynamique via auto_sync
    from core.jobs.source_sync import resolve_syncs, sync_specs

    # Synchros `user` reçues avec le job, relevées avant toute mesure (`--auto-sync` en écrit aussi).
    received_user = {id(track) for source in sources for track in source.tracks if track.sync_own == "user"}

    source_syncs = sync_specs(job, auto_sync_all=bool(job.get("auto_sync_all") or getattr(options, "auto_sync_all", False)))
    calib_file = job.get("calibration") or getattr(options, "calibration", None)
    if 1 in source_syncs and calib_file:
        raise JobError("--calibration et sources[1].sync (ou --auto-sync-all) s'excluent.", EXIT_ARGS)
    calib = None
    measured: MeasuredSync | None = None
    if 1 in source_syncs:
        pass  # source 1 : lien de synchro du job (ci-dessous)
    elif calib_file and not job.get("sync_calibrations"):
        import json
        calib = SyncCalibration.from_dict(json.loads(Path(calib_file).expanduser().read_text(encoding="utf-8-sig")))
    elif (job.get("auto_sync") or getattr(options, "auto_sync", False)) and not job.get("sync_calibrations") and len(sources) >= 2:
        from core.jobs.dynamic_sync import perform_dynamic_sync
        measured = perform_dynamic_sync(sources, tracks, config, options, logger, **context.cancel_kwargs())
    elif job.get("sync_calibrations") and job.get("sync_mode", "container") == "container":
        calib_payload = job["sync_calibrations"].get("1")
        calib = SyncCalibration.from_dict(calib_payload) if calib_payload else None
        if strict_selectors and effective_calibration(calib) is not None:
            # Job exact (session, export) : coupures ou cadence déjà résolues, réécrites par le
            # backend en mode container ; jamais converties en décalage ni basculées en physique.
            calib = None
    if calib is not None:
        job["sync_mode"], job["sync_calibrations"] = apply_donor_calibration(
            calib, sync_mode=job.get("sync_mode", "container"), sources=sources,
            sync_subtitles=job.get("sync_subtitles", "mirror"), sync_calibrations=job.get("sync_calibrations"),
        )
    def mapped() -> Sequence[Any]:
        """Pistes de sortie (ordre du job, indépendant de la synchro) : position conservée d'un sous-titre protégé."""
        return track_order(job, tracks, strict_selectors=strict_selectors, relaxed_selectors=relaxed_selectors)

    # Mesure `--auto-sync` : appliquée par le graphe des synchros du job, comme un `sources[1].sync` (après les
    # synchros qui placent sa référence) ; sans référence ni piste connues, appliquée telle quelle.
    premeasured: dict[int, MeasuredSync] = {}
    if measured is not None and measured.reference_track is not None and measured.measured_track is not None:
        premeasured[1] = measured
    elif measured is not None:
        job["sync_mode"], job["sync_calibrations"] = apply_measured_sync(
            measured, sync_mode=job.get("sync_mode", "container"), sources=sources,
            sync_subtitles=job.get("sync_subtitles", "mirror"), sync_calibrations=job.get("sync_calibrations"),
            warn=lambda message: logger.emit("warning", message), track_order=mapped,
        )

    warned: set[str] = set()

    def warn_once(message: str) -> None:
        # Synchros rejouées (passes successives de `resolve_syncs`) : chaque avertissement une seule fois.
        if message not in warned:
            warned.add(message)
            logger.emit("warning", message)

    def apply_source_sync(calibration: SyncCalibration | MeasuredSync, source_index: int) -> None:
        if isinstance(calibration, MeasuredSync):
            job["sync_mode"], job["sync_calibrations"] = apply_measured_sync(
                calibration, sync_mode=job.get("sync_mode", "container"), sources=sources,
                sync_subtitles=job.get("sync_subtitles", "mirror"), sync_calibrations=job.get("sync_calibrations"),
                source_index=source_index, warn=warn_once, track_order=mapped,
            )
            return
        job["sync_mode"], job["sync_calibrations"] = apply_donor_calibration(
            calibration, sync_mode=job.get("sync_mode", "container"), sources=sources,
            sync_subtitles=job.get("sync_subtitles", "mirror"), sync_calibrations=job.get("sync_calibrations"),
            source_index=source_index,
        )

    if premeasured or source_syncs or any(isinstance(spec.get("sync"), dict) for spec, _track in edited_tracks):
        resolve_syncs(job, sources, source_syncs, edited_tracks, config=config, options=options, logger=logger,
                      apply=apply_source_sync, cancel_event=context.cancel_event, user_synced=received_user,
                      track_order=mapped, premeasured=premeasured)

    from core.workflows.subtitle_heuristics import classify_subtitles
    with context.measure("sous-titres"):
        classify_subtitles(sources, infos, ffmpeg=options.ffmpeg or config.tool_ffmpeg,
            forced=options.auto_forced_subs, sdh=options.auto_sdh, threshold=options.forced_threshold,
            cache=context.cache, cancel_event=context.cancel_event)
    keep_chapters, chapter_overrides, chapter_source_index = chapter_entries(job, infos)
    tmdb_title = ""
    tmdb_tags = None
    tmdb_cover = None
    tmdb_details: MediaDetails | None = None
    try:
        tmdb_title, tmdb_tags, tmdb_cover, tmdb_details = resolve_tmdb_metadata(
            job,
            config,
            sources[0].path,
            logger,
            source_title=infos[0].title if infos else "",
        )
    except TmdbError as exc:
        raise JobError(str(exc), EXIT_VALIDATION) from exc

    final_track_order = track_order(
        job,
        tracks,
        strict_selectors=strict_selectors,
        relaxed_selectors=relaxed_selectors,
    )
    notes = {f"src{source.file_index}": str(getattr(info, "bluray_dolby_vision_note", "") or "")
             for source, info in zip(sources, infos)}
    written = {(f"src{index}", stream) for index, stream, _ in final_track_order}
    for spec, entry in edited_tracks:
        if (spec.get("bluray_base_only") is False and entry.is_video and entry.bluray_dolby_vision is None
                and (entry.file_id, entry.mkv_tid) in written):
            # Piste P7 demandée explicitement et écrite : jamais une sortie HDR10 seule à la place.
            raise JobError(
                f"Piste vidéo {entry.mkv_tid} : Dolby Vision Blu-ray P7 demandée mais indisponible — "
                + (notes.get(entry.file_id) or "aucune couche d'amélioration Dolby Vision associée."),
                EXIT_VALIDATION,
            )
    for source, info in zip(sources, infos):
        pair = getattr(info, "bluray_dolby_vision", None)
        if pair is None:
            continue
        selected = {stream for index, stream, _ in final_track_order if index == source.file_index}
        physical_el_selected = pair.enhancement_index in selected
        if pair.base_index in selected:
            for entry in source.tracks:
                if entry.mkv_tid == pair.base_index and entry.bluray_base_only is None:
                    # Ancienne sélection : disposition physique conservée. Un exact-job récent demande la piste
                    # P7 logique par bluray_base_only=False explicite.
                    entry.bluray_base_only = physical_el_selected or isinstance(job.get("track_order"), list)
        if not physical_el_selected:
            source.tracks = [entry for entry in source.tracks if entry.mkv_tid != pair.enhancement_index]
    if options.auto_forced_subs:
        from core.workflows.subtitle_heuristics import forced_first
        final_track_order = forced_first(final_track_order, sources)
    output = resolve_final_output(
        cli_output=cli_output,
        job=job,
        sources=sources,
        details=tmdb_details,
        tracks=tracks,
        final_track_order=final_track_order,
        variables=job.get("variables") if isinstance(job.get("variables"), dict) else None,
        base_dir=options.base_dir,
        exact=bool(getattr(options, "api", False)),
    )

    tmdb_wins = auto_tmdb_metadata_enabled(job)
    tag_overrides = merge_tmdb_tag_overrides(
        tmdb_tags,
        job.get("tag_overrides", None),
        tmdb_wins=tmdb_wins,
    )

    work_dir = Path(str(options.work_dir or job.get("work_dir") or config.work_dir)).expanduser().resolve()
    # Chemins résolus en absolu : les runners peuvent exécuter les commandes
    # depuis un répertoire de travail différent du cwd de la CLI.
    sources = [replace(source, path=source.path.expanduser().resolve()) for source in sources]
    return RemuxConfig(
        sources=sources,
        output=output.expanduser().resolve(),
        track_order=final_track_order,
        keep_chapters=keep_chapters,
        chapter_overrides=chapter_overrides,
        chapter_source_index=chapter_source_index,
        extra_attachments=[Path(str(p)).expanduser().resolve() for p in job.get("extra_attachments", [])],
        work_dir=work_dir,
        file_title=resolve_metadata_file_title(job, tmdb_title, tmdb_wins=tmdb_wins),
        tag_overrides=tag_overrides if isinstance(tag_overrides, dict) else None,
        tmdb_cover=tmdb_cover or (tuple(job["tmdb_cover"]) if job.get("tmdb_cover") else None),
        sync_mode=job.get("sync_mode", "container"),
        sync_subtitles=job.get("sync_subtitles", "mirror"),
        sync_calibrations=job.get("sync_calibrations", {}),
        crossfade_ms=job.get("crossfade_ms", 80),
        clean_nfo=job.get("clean_nfo", True),
        allow_missing_output_dir=bool(job.get("_allow_missing_output_dir", False)),
        # Job sans champ → réglage global [matroska] ; champ présent = choix explicite.
        mux_backend=normalize_mux_backend(str(job.get("mux_backend", config.matroska_mux_backend))),
    )


def config_to_template(job: dict[str, Any], *, include_output: bool = False) -> dict[str, Any]:
    template = {
        "version": 1,
        "kind": "exact-job",
        "chapters": job.get("chapters", {}),
        "tmdb": job.get("tmdb", False),
        "extra_attachments": job.get("extra_attachments", []),
        # Absent = réglage global au chargement : jamais un choix figé à l'export.
        "mux_backend": job.get("mux_backend"),
        "tag_overrides": job.get("tag_overrides", None),
    }
    if include_output and job.get("output"):
        template["output"] = job["output"]
    return {k: v for k, v in template.items() if v not in ({}, None, False, [])}
