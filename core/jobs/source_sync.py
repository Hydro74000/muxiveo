"""Synchro des sources et des pistes d'un job (liens en chaîne du panneau Conteneur, en headless).

``sources[i].sync`` : la source ``i`` est mesurée (ou calée par une calibration / un décalage donnés)
face à une piste de la source ``reference`` ; la mesure vaut face à l'audio d'origine de la référence
et la synchro appliquée suit la position de la référence dans la sortie
(``compose_calibrations(relative, position)``, ``core.workflows.sync_links``). Résolution dans l'ordre
des dépendances, boucle refusée. ``tracks[].sync`` : synchro propre à une piste (elle seule bouge,
comme « Synchroniser cette piste »), jamais écrasée par la synchro de sa source.
"""

from __future__ import annotations

import copy
import json
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.jobs.constants import EXIT_ARGS, EXIT_VALIDATION
from core.jobs.errors import JobError
from core.service.errors import ApiError, ErrorCode
from core.workflows.audio_sync import AudioSyncTrack
from core.workflows.audio_sync_scan import AudioSyncScanner, coherent_sync_accepted, quick_check_enabled
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
from core.workflows.sync_calibration import SyncCalibration, compose_calibrations, effective_calibration
from core.workflows.sync_links import SyncLink, SyncLoopError, dependency_order, is_negligible, measure_track
from core.workflows.sync_ownership import (
    SYNC_OWN_USER,
    MeasuredSync,
    ensure_measurable,
    first_eligible_subtitle,
    follows_physical_mirror,
    inherits_source_sync,
    own_track_payload,
)

SYNC_MODES = ("auto", "quick", "deep")
SYNC_KINDS = ("auto", "audio", "subtitle")
SYNC_KEYS = {"reference", "reference_track", "track", "mode", "type", "calibration", "offset_ms"}
_LETTERS = {"a": "audio", "s": "subtitle", "v": "video"}


def validate_sync_spec(errors: list[str], path: str, value: Any, *, track_level: bool = False) -> None:
    """Contrat de ``sources[i].sync`` / ``tracks[i].sync``."""
    if not isinstance(value, dict):
        errors.append(f"{path}: attendu object")
        return
    allowed = SYNC_KEYS - ({"track"} if track_level else set())
    for key in sorted(set(value) - allowed):
        errors.append(f"{path}.{key}: champ inconnu")
    if "reference" in value and (not isinstance(value["reference"], int) or isinstance(value["reference"], bool)
                                 or value["reference"] < 0):
        errors.append(f"{path}.reference: attendu index de source (entier ≥ 0)")
    for key in ("reference_track", "track"):
        if key in value and (not isinstance(value[key], (str, int)) or isinstance(value[key], bool)):
            errors.append(f"{path}.{key}: attendu mkv_tid (entier) ou « a:N » / « s:N »")
    if "mode" in value and value["mode"] not in SYNC_MODES:
        errors.append(f"{path}.mode: attendu {SYNC_MODES}")
    if "type" in value and value["type"] not in SYNC_KINDS:
        errors.append(f"{path}.type: attendu {SYNC_KINDS}")
    if "offset_ms" in value and (not isinstance(value["offset_ms"], int) or isinstance(value["offset_ms"], bool)):
        errors.append(f"{path}.offset_ms: attendu entier (ms)")
    if "calibration" in value and "offset_ms" in value:
        errors.append(f"{path}: calibration et offset_ms s'excluent")
    calibration = value.get("calibration")
    if isinstance(calibration, dict):
        try:
            SyncCalibration.from_dict(calibration)
        except (ValueError, TypeError) as exc:
            errors.append(f"{path}.calibration: {exc}")
    elif calibration is not None and not isinstance(calibration, str):
        errors.append(f"{path}.calibration: attendu object ou chemin de fichier")


def pick_track(source: SourceInput, selector: Any, *, kind: str | None = None, context: str = "",
               measurable: bool = True) -> TrackEntry:
    """Piste d'une source : ``mkv_tid`` (entier), ``a:N`` / ``s:N`` (rang par nature), sinon la première de
    ``kind`` (audio par défaut, puis sous-titres ; éligibles à la mesure si ``measurable`` : une calibration fournie
    n'en lit aucune)."""
    tracks = [track for track in source.tracks if not track.is_new]
    if selector is None:
        for track_type in ((kind,) if kind else ("audio", "subtitle")):
            if track_type == "subtitle" and measurable:
                # Choix automatique : sous-titre éligible à la mesure seulement (jamais un sous-titre image).
                found = first_eligible_subtitle(tracks, enabled_first=False)
            else:
                found = next((track for track in tracks if track.track_type == track_type), None)
            if found is not None:
                return found
        raise JobError(f"{context} : aucune piste {kind or 'audio ou sous-titres'} dans {source.path.name}.",
                       EXIT_VALIDATION)
    text = str(selector).strip()
    if ":" in text:
        letter, _sep, rank = text.partition(":")
        wanted = _LETTERS.get(letter.lower())
        of_kind = [track for track in tracks if track.track_type == wanted]
        if wanted is None or not rank.isdigit() or int(rank) >= len(of_kind):
            raise JobError(f"{context} : piste {text!r} introuvable dans {source.path.name}.", EXIT_VALIDATION)
        return of_kind[int(rank)]
    found = next((track for track in tracks if text.isdigit() and track.mkv_tid == int(text)), None)
    if found is None:
        raise JobError(f"{context} : piste #{text} introuvable dans {source.path.name}.", EXIT_VALIDATION)
    return found


def _source_fps(source: SourceInput) -> Any:
    from core.workflows.hybrid_matrix import _extract_source_video_fps

    return _extract_source_video_fps(source)


def measure_pair(reference: SourceInput, reference_track: TrackEntry, target: SourceInput, target_track: TrackEntry,
                 *, kind: str, mode: str, config: Any, options: Any, logger: Any,
                 audio_scanner: Any = AudioSyncScanner,
                 cancel_event: threading.Event | None = None) -> SyncCalibration | None:
    """Mesure du calage de ``target_track`` face à ``reference_track`` (corrélation acoustique ou sous-titres).

    ``cancel_event`` arrête l'analyse en cours (processus FFmpeg tués) : erreur publique ``cancelled``.
    Sous-titre non éligible (image) : diagnostic explicite avant toute lecture.
    """
    try:
        ensure_measurable(reference_track, target_track)
    except ValueError as exc:
        raise JobError(f"{target.path.name} : {exc}", EXIT_VALIDATION) from exc
    try:
        return _measure_pair(reference, reference_track, target, target_track, kind=kind, mode=mode, config=config,
                             options=options, logger=logger, audio_scanner=audio_scanner, cancel_event=cancel_event)
    except Exception as exc:
        if cancel_event is not None and cancel_event.is_set():
            raise ApiError(ErrorCode.CANCELLED, "Analyse de synchro annulée.") from exc
        raise


def _measure_pair(reference: SourceInput, reference_track: TrackEntry, target: SourceInput, target_track: TrackEntry,
                  *, kind: str, mode: str, config: Any, options: Any, logger: Any, audio_scanner: Any,
                  cancel_event: threading.Event | None) -> SyncCalibration | None:
    ffmpeg = getattr(options, "ffmpeg", None) or config.tool_ffmpeg
    ffprobe = getattr(options, "ffprobe", None) or config.tool_ffprobe
    detect_cuts = bool(getattr(options, "detect_cuts", False))
    if kind == "auto":
        kind = "audio" if reference_track.is_audio and target_track.is_audio else "subtitle"
    if kind == "audio":
        cadence_mismatch = None
        cadence_auto = getattr(options, "cadence_auto", None)
        if cadence_auto is None:
            cadence_auto = getattr(config, "sync_cadence_auto_apply", True)
        cadence_method = (getattr(options, "cadence_method", None) or getattr(config, "sync_cadence_audio_method", "auto")
                          or "auto")
        if cadence_auto:
            from core.workflows.cadence import detect_cadence_from_metadata

            ref_fps, donor_fps = _source_fps(reference), _source_fps(target)
            if ref_fps and donor_fps:
                cadence_mismatch = detect_cadence_from_metadata(ref_fps, donor_fps)
                if cadence_mismatch:
                    logger.emit("info", f"Différence de cadence vidéo détectée ({ref_fps} vs {donor_fps}) : "
                                        f"{cadence_mismatch.description} — méthode audio : {cadence_method}")
        logger.emit("info", f"Synchronisation audio dynamique : {reference.path.name} #{reference_track.mkv_tid} vs "
                            f"{target.path.name} #{target_track.mkv_tid}…")
        quick = {"quick": True, "deep": False}.get(mode, quick_check_enabled(options, config))
        scanner = audio_scanner(ffmpeg, ffprobe, quick_check=quick, accept_coherent=coherent_sync_accepted(options),
                                cancel_event=cancel_event)
        return scanner.scan(
            AudioSyncTrack(reference.path, reference_track.mkv_tid),
            AudioSyncTrack(target.path, target_track.mkv_tid),
            detect_cuts=detect_cuts,
            drift_threshold_ms=getattr(options, "drift_threshold_ms", 25) or 25,
            cadence_mismatch=cadence_mismatch,
            cadence_audio_method=cadence_method,
            log=lambda msg: logger.emit("info", msg),
            warn=lambda msg, **fields: logger.emit("warning", msg, **fields),
        )
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner

    is_ref_sub = reference_track.is_subtitle
    logger.emit("info", ("Synchronisation sous-titres dynamique : " if is_ref_sub else
                         "Synchronisation audio vs sous-titre dynamique : ")
                + f"{reference.path.name} #{reference_track.mkv_tid} vs {target.path.name} #{target_track.mkv_tid}…")
    return SubtitleSyncScanner(ffmpeg, ffprobe, cancel_event=cancel_event).scan(
        reference.path, reference_track.mkv_tid, target.path, target_track.mkv_tid, is_ref_sub=is_ref_sub,
        detect_cuts=detect_cuts if is_ref_sub else False, log=lambda msg: logger.emit("info", msg))


def _gives_calibration(spec: Mapping[str, Any]) -> bool:
    """Bloc ``sync`` à calibration fournie (``offset_ms``, ``calibration``) : aucune mesure, aucune piste lue."""
    return "offset_ms" in spec or spec.get("calibration") is not None


def _given_calibration(spec: Mapping[str, Any]) -> SyncCalibration | None:
    if "offset_ms" in spec:
        return SyncCalibration.linear(int(spec["offset_ms"]))
    calibration = spec.get("calibration")
    if isinstance(calibration, dict):
        return SyncCalibration.from_dict(calibration)
    if isinstance(calibration, str):
        try:
            return SyncCalibration.from_dict(json.loads(Path(calibration).expanduser().read_text(encoding="utf-8-sig")))
        except (OSError, ValueError, TypeError) as exc:
            raise JobError(f"Calibration illisible ({calibration}) : {exc}", EXIT_ARGS) from exc
    return None


def _relative(spec: Mapping[str, Any], reference: SourceInput, reference_track: TrackEntry, target: SourceInput,
              target_track: TrackEntry, *, config: Any, options: Any, logger: Any,
              cancel_event: threading.Event | None = None) -> tuple[SyncCalibration | None, bool]:
    """Calibration relative à la référence et sa provenance (vrai = mesurée, faux = fournie)."""
    given = _given_calibration(spec)
    if given is not None:
        return given, False
    return measure_pair(reference, reference_track, target, target_track, kind=str(spec.get("type") or "auto"),
                        mode=str(spec.get("mode") or "auto"), config=config, options=options, logger=logger,
                        cancel_event=cancel_event), True


def sync_specs(job: Mapping[str, Any], *, auto_sync_all: bool = False) -> dict[int, dict[str, Any]]:
    """``sources[i].sync`` du job ; ``auto_sync_all`` : chaque source ≥ 1 sans bloc mesurée face à la source 0."""
    specs: dict[int, dict[str, Any]] = {}
    sources = job.get("sources")
    if isinstance(sources, list):
        for index, item in enumerate(sources):
            if isinstance(item, dict) and isinstance(item.get("sync"), dict):
                specs[index] = dict(item["sync"])
        if auto_sync_all:
            for index in range(1, len(sources)):
                specs.setdefault(index, {"reference": 0})
    return specs


def _track_position(track: TrackEntry, source_index: int, job: Mapping[str, Any], sources: list[SourceInput],
                    track_order: Callable[[], Sequence[Any]] | None = None) -> SyncCalibration:
    """Position d'une piste dans la sortie, lue par la route elle-même (``output_position`` : synchro propre,
    synchro de la source, miroir physique de l'audio de sortie, mode « offset »)."""
    from core.workflows.sync_ownership import output_position, position_config

    config = position_config(RemuxConfig(
        sources, Path("position.mkv"), list(track_order() if track_order is not None else []),
        sync_mode=job.get("sync_mode", "container"), sync_subtitles=job.get("sync_subtitles", "mirror"),
        sync_calibrations=dict(job.get("sync_calibrations") or {})))
    return output_position(config, track, source_index)


def _output_tracks(job: dict[str, Any], sources: list[SourceInput],
                   track_order: Callable[[], Sequence[Any]] | None) -> Callable[[TrackEntry], bool]:
    """Pistes de la sortie du job (``track_order``, défaut : pistes activées), seules à alimenter le miroir."""
    from core.workflows.remux_mapping import resolve_mapped_tracks
    from core.workflows.remux_models import RemuxError
    from core.workflows.sync_ownership import position_config

    config = position_config(RemuxConfig(
        sources, Path("position.mkv"), list(track_order() if track_order is not None else []),
        sync_mode=job.get("sync_mode", "container"), sync_subtitles=job.get("sync_subtitles", "mirror")))
    try:
        mapped = {id(item.track) for item in resolve_mapped_tracks(config)}
    except RemuxError:  # sélection invalide : refusée plus loin, toutes les pistes comptent ici
        return lambda _track: True
    return lambda track: id(track) in mapped


@dataclass
class _SyncNode:
    """Synchro à résoudre : une source entière (``sources[i].sync``) ou une piste seule (``tracks[i].sync``)."""

    key: str
    context: str
    spec: Mapping[str, Any]
    target_index: int
    reference_index: int
    reference_track: TrackEntry
    track: TrackEntry | None = None  # piste seule (synchro propre)
    measured: MeasuredSync | None = None  # mesure déjà faite (`--auto-sync`) : relative à ``reference_track``


def _source_index_of(sources: list[SourceInput], track: TrackEntry) -> int | None:
    return next((index for index, source in enumerate(sources) if any(t is track for t in source.tracks)), None)


def _sync_nodes(sources: list[SourceInput], source_specs: Mapping[int, Mapping[str, Any]],
                track_pairs: list[tuple[dict, TrackEntry]],
                premeasured: Mapping[int, MeasuredSync] | None = None) -> dict[str, _SyncNode]:
    nodes: dict[str, _SyncNode] = {}
    for index, measured in (premeasured or {}).items():
        reference = measured.reference_track
        reference_index = next((position for position, source in enumerate(sources)
                                if any(track is reference for track in source.tracks)), None)
        if index in source_specs or reference_index is None:
            continue
        nodes[f"s{index}"] = _SyncNode(f"s{index}", f"--auto-sync (source {index})", {"reference": reference_index},
                                       index, reference_index, reference, measured=measured)
    for index, spec in source_specs.items():
        if f"s{index}" in nodes:
            continue
        reference_index = int(spec.get("reference", 0))
        context = f"sources[{index}].sync"
        if index >= len(sources) or reference_index >= len(sources):
            raise JobError(f"{context}.reference : source {reference_index} absente.", EXIT_ARGS)
        if reference_index == index:
            raise JobError(f"{context}.reference : une source ne se synchronise pas sur elle-même.", EXIT_ARGS)
        kind = "subtitle" if spec.get("type") == "subtitle" else None
        reference_track = pick_track(sources[reference_index], spec.get("reference_track"), kind=kind, context=context,
                                     measurable=not _gives_calibration(spec))
        nodes[f"s{index}"] = _SyncNode(f"s{index}", context, spec, index, reference_index, reference_track)
    for position, (spec, track) in enumerate(track_pairs):
        sync = spec.get("sync")
        if not isinstance(sync, dict):
            continue
        context = f"tracks[{position}].sync"
        if track.track_type not in ("audio", "subtitle"):
            raise JobError(f"{context} : synchro réservée aux pistes audio et sous-titres.", EXIT_VALIDATION)
        source_index = _source_index_of(sources, track)
        reference_index = int(sync.get("reference", 0))
        if source_index is None or reference_index >= len(sources):
            raise JobError(f"{context}.reference : source {reference_index} absente.", EXIT_ARGS)
        kind = "subtitle" if sync.get("type") == "subtitle" else None
        reference_track = pick_track(sources[reference_index], sync.get("reference_track"), kind=kind, context=context,
                                     measurable=not _gives_calibration(sync))
        if reference_track is track:
            raise JobError(f"{context} : la piste ne se synchronise pas sur elle-même.", EXIT_ARGS)
        nodes[f"t{position}"] = _SyncNode(f"t{position}", context, sync, source_index, reference_index,
                                          reference_track, track)
    return nodes


def _target_track(node: _SyncNode, sources: list[SourceInput]) -> TrackEntry:
    """Piste mesurée (ou recalée) par une synchro : piste seule, mesure `--auto-sync`, sinon choisie dans la source."""
    if node.track is not None:
        return node.track
    if node.measured is not None:
        return node.measured.measured_track
    target = sources[node.target_index]
    kind = "subtitle" if node.spec.get("type") == "subtitle" else None
    if (kind is None and node.spec.get("type") in (None, "auto") and node.reference_track.is_subtitle
            and not _gives_calibration(node.spec)):
        kind = "subtitle"  # référence sous-titre (source sans audio) : cible sous-titre éligible
    target_track = pick_track(target, node.spec.get("track"), kind=kind, context=node.context,
                              measurable=not _gives_calibration(node.spec))
    if node.spec.get("track") is None and target_track.is_audio and node.reference_track.is_audio:
        target_track = measure_track(target_track, node.reference_track, target.tracks)
    return target_track


def _moves(node: _SyncNode, track: TrackEntry, sources: list[SourceInput], sync_subtitles: str = "mirror") -> bool:
    """La synchro ``node`` peut-elle déplacer ``track`` ? Piste seule : elle-même ; mesure faite sur un sous-titre :
    les sous-titres de sa source seuls (l'audio reste en place), jamais une synchro `user` ; sinon les pistes
    héritières de sa source (synchros propres jamais déplacées)."""
    if node.track is not None:
        return node.track is track
    if not any(item is track for item in sources[node.target_index].tracks):
        return False
    if not _gives_calibration(node.spec) and _target_track(node, sources).is_subtitle:
        return track.is_subtitle and track.sync_own != SYNC_OWN_USER
    return inherits_source_sync(track, sync_subtitles)


def sync_order(nodes: Mapping[str, _SyncNode], sources: list[SourceInput] | None = None,
               mirror: bool = False, *, sync_subtitles: str = "mirror",
               in_output: Callable[[TrackEntry], bool] | None = None) -> list[str]:
    """Ordre de résolution : chaque synchro après celle de sa piste de référence (synchro propre), sinon de la
    synchro de source qui la déplace ; boucle refusée. ``mirror`` (physique, sous-titres en miroir) : une synchro
    calée sur un sous-titre vient aussi après les synchros de piste des audios **de sortie** de sa source
    (``in_output``, défaut : toutes ; ils placent le miroir de la référence)."""
    track_nodes = {id(node.track): key for key, node in nodes.items() if node.track is not None}
    links: dict[str, SyncLink] = {}
    for key, node in nodes.items():
        dependency = track_nodes.get(id(node.reference_track))
        source_node = nodes.get(f"s{node.reference_index}")
        if (dependency is None and source_node is not None
                and (sources is None or _moves(source_node, node.reference_track, sources, sync_subtitles))):
            dependency = f"s{node.reference_index}"
        if dependency is not None and dependency != key:
            links[key] = SyncLink(dependency, "", SyncCalibration.linear(0))
    try:
        linked = dependency_order(links)
    except SyncLoopError as exc:
        raise JobError(f"{exc} (s = source, t = entrée tracks[]).", EXIT_ARGS) from exc
    order = [key for key in nodes if key not in links] + linked
    if not mirror or sources is None:
        return order
    deps = {key: {links[key].reference_file_id} if key in links else set() for key in nodes}
    for key, node in nodes.items():
        # Seule une référence placée par le miroir (sans synchro ni décalage propres) dépend des audios de sa source.
        # Audios qui alimentent le miroir : de sortie et sans synchro propre (une synchro de piste les en retire).
        if (node.reference_track.is_subtitle and id(node.reference_track) not in track_nodes
                and follows_physical_mirror(node.reference_track, "physical", "mirror")
                and (in_output is None or in_output(node.reference_track))):
            deps[key] |= {other for other, item in nodes.items() if other != key and item.track is not None
                          and item.track.is_audio and not item.track.sync_own
                          and _source_index_of(sources, item.track) == node.reference_index
                          and (in_output is None or in_output(item.track))}
    ordered: list[str] = []
    remaining = list(order)
    while remaining:
        ready = next((key for key in remaining if deps[key] <= set(ordered)), None)
        if ready is None:
            raise JobError("Synchro en boucle (miroir d'une référence) : " + " → ".join(remaining)
                           + " (s = source, t = entrée tracks[]).", EXIT_ARGS)
        ordered.append(ready)
        remaining.remove(ready)
    return ordered


def resolve_syncs(job: dict[str, Any], sources: list[SourceInput], source_specs: Mapping[int, Mapping[str, Any]],
                  track_pairs: list[tuple[dict, TrackEntry]], *, config: Any, options: Any, logger: Any,
                  apply: Any, cancel_event: threading.Event | None = None, user_synced: set[int] | None = None,
                  track_order: Callable[[], Sequence[Any]] | None = None,
                  premeasured: Mapping[int, MeasuredSync] | None = None) -> None:
    """Résout les synchros des sources et des pistes dans l'ordre de leurs dépendances.

    Source : ``apply(calibration, source_index)`` (``apply_donor_calibration`` : toute la source, met à jour
    ``job["sync_mode"]`` / ``job["sync_calibrations"]``) ; source **mesurée sur un sous-titre** :
    ``apply(MeasuredSync, source_index)`` (``apply_measured_sync`` : sous-titres de la source seuls). Piste :
    synchro propre marquée, prioritaire à l'exécution. Chaque synchro suit la position de sa piste de référence
    dans la sortie, déjà résolue (lue par la route : ``output_position``, pistes de sortie ``track_order``, défaut :
    pistes activées). ``user_synced`` : pistes à synchro `user` reçues avec le job (défaut : relevées ici), seules
    protégées d'une mesure de piste.
    """
    nodes = _sync_nodes(sources, source_specs, track_pairs, premeasured)
    linked_sources = {node.target_index for node in nodes.values() if node.track is None}
    # Synchros `user` reçues avec le job (jamais celles que ses propres blocs `sync` viennent d'écrire).
    if user_synced is None:
        user_synced = {id(track) for source in sources for track in source.tracks
                       if track.sync_own == SYNC_OWN_USER}
    for key, node in list(nodes.items()):
        if node.track is not None and id(node.track) in user_synced and not _gives_calibration(node.spec):
            # Synchro `user` jamais remplacée par une mesure de job (seule la cible du Synchro Studio la remplace) :
            # aucune mesure lancée, nœud retiré du graphe. Une calibration fournie par le job s'applique.
            logger.emit("warning", f"{node.context} : piste #{node.track.mkv_tid} de "
                                   f"{sources[node.target_index].path.name} à synchro propre réglée par l'utilisateur "
                                   f"({node.track.time_shift_ms:+d} ms), conservée ; aucune mesure.")
            del nodes[key]
    sync_subtitles = job.get("sync_subtitles", "mirror")
    initial_mode = job.get("sync_mode")
    # État de départ (pistes, mode, calibrations) : rejoué si une synchro fait passer le job en mode physique en
    # cours de route (les positions des références déjà lues changent : miroir, calibrations de source).
    tracks_state = [(track, copy.deepcopy(vars(track))) for source in sources for track in source.tracks]
    job_state: dict[str, Any] = {key: copy.deepcopy(job[key]) for key in ("sync_mode", "sync_calibrations")
                                 if key in job}
    relatives: dict[str, tuple[SyncCalibration | None, bool]] = {}

    def run(emit: Callable[..., None]) -> None:
        mirror = job.get("sync_mode") == "physical" and sync_subtitles == "mirror"
        for key in sync_order(nodes, sources, mirror, sync_subtitles=sync_subtitles,
                              in_output=_output_tracks(job, sources, track_order) if mirror else None):
            _resolve_node(nodes[key], key, emit)

    def _resolve_node(node: _SyncNode, key: str, emit: Callable[..., None]) -> None:
        reference = sources[node.reference_index]
        target = sources[node.target_index]
        target_track = _target_track(node, sources)
        if key in relatives:
            relative, measured = relatives[key]
        elif node.measured is not None:
            relative, measured = node.measured.calibration, True
        else:
            relative, measured = _relative(node.spec, reference, node.reference_track, target, target_track,
                                           config=config, options=options, logger=logger, cancel_event=cancel_event)
        relatives[key] = (relative, measured)
        if relative is None:
            what = f"piste #{target_track.mkv_tid}" if node.track is not None else "source"
            emit("warning", f"{node.context} : aucune mesure exploitable, {what} de {target.path.name} non déplacée.")
            return
        position = _track_position(node.reference_track, node.reference_index, job, sources, track_order)
        if position.segments[0].shift_ms or len(position.segments) > 1 or position.converts_audio:
            emit("info", f"La référence {reference.path.name} #{node.reference_track.mkv_tid} est elle-même "
                         f"synchronisée : {target.path.name} suit sa position dans la sortie.")
        # Mesure : seuil appliqué à l'écart mesuré, pas à la position composée (une référence à +4 ms reste suivie).
        negligible = node.track is None and measured and is_negligible(relative)
        if negligible:
            # Écart mesuré sous le seuil de perception : la cible suit la position de sa référence, sans ajout.
            emit("info", f"Synchro de {target.path.name} : décalage {round(relative.segments[0].shift_ms):+d} "
                         "ms négligeable, non appliqué.")
            relative = SyncCalibration.linear(0)
        calibration = compose_calibrations(relative, position)
        if node.track is not None:
            # Synchro propre marquée : calibration de la piste (prioritaire à l'exécution), même constante.
            own_track_payload(node.track, calibration)
            note = (" (sa source est aussi synchronisée : la piste garde sa synchro propre)"
                    if node.target_index in linked_sources else "")
            emit("info", f"Synchro propre de la piste #{node.track.mkv_tid} de {target.path.name} : "
                         f"{node.track.time_shift_ms:+d} ms{note}.")
            return
        on_subtitle = measured and target_track.is_subtitle
        if not measured and is_negligible(calibration):
            # Calibration fournie : seuil sur la position composée (règle historique).
            emit("info", f"Synchro de {target.path.name} : décalage {round(calibration.segments[0].shift_ms):+d} "
                         "ms négligeable, non appliqué.")
            calibration = SyncCalibration.linear(0)
        elif not negligible or effective_calibration(calibration) is not None or round(calibration.segments[0].shift_ms):
            what = f"des sous-titres de {target.path.name}" if on_subtitle else f"de {target.path.name}"
            emit("info", f"Synchro {what} : {round(calibration.segments[0].shift_ms):+d} ms "
                         f"(face à {reference.path.name} #{node.reference_track.mkv_tid}).")
        if not measured:
            apply(calibration, node.target_index)  # calibration fournie : synchro de la source
        else:
            # Mesure : sa nature suit jusqu'à l'application (sous-titre → sous-titres de la source seuls).
            # Jamais désignée : seule la cible du Synchro Studio remplace une synchro `user` (un sélecteur de job
            # désigne la piste mesurée, pas une synchro à écraser).
            apply(MeasuredSync(calibration, "subtitle" if on_subtitle else "audio", target_track),
                  node.target_index)

    warned: set[str] = set()

    def first_emit(level: str, message: str, *args: Any, **kwargs: Any) -> None:
        if level == "warning":
            warned.add(message)
        logger.emit(level, message, *args, **kwargs)

    run(first_emit)
    if initial_mode == "physical" or job.get("sync_mode") != "physical":
        return
    # Passage en physique en cours de route : état de départ rétabli, synchros rejouées en physique sur les mêmes
    # mesures (aucune nouvelle analyse), chaque référence lue à sa position physique.
    for track, state in tracks_state:
        vars(track).clear()
        vars(track).update(state)
    for key in ("sync_mode", "sync_calibrations"):
        job.pop(key, None)
    job.update(job_state)
    job["sync_mode"] = "physical"
    logger.emit("info", "Synchro en mode physique (coupures, cadence ou hauteur) : positions des références "
                        "relues et synchros recomposées.")

    def replay_emit(level: str, message: str, *args: Any, **kwargs: Any) -> None:
        if level == "warning" and message not in warned:
            logger.emit(level, message, *args, **kwargs)

    run(replay_emit)
