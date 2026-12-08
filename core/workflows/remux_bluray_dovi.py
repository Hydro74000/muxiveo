"""Playlists Blu-ray Dolby Vision à double couche : lues une seule fois (``core.bluray_p7``) avant le muxage final.

Toute playlist dont une ligne de sortie est une vidéo P7 reconstituée est préparée en un artefact ``p7.mkv`` (P7,
BL brute en seconde piste si une ligne « base seule » du même couple existe, pistes audio et sous-titres retenues).
La source est alors remplacée par l'artefact : mêmes lignes, mêmes réglages (langues, titres, décalages, synchros),
seul l'index du flux change. L'artefact suit le repère de la lecture ``bluray:`` de la playlist : chaque piste garde
la place que l'utilisateur lui a vue. Après la passe, plus aucune commande ne lit la playlist ni son clip.
"""
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from core.bluray_dovi import BluRayDolbyVision
from core.matroska.mux_plan import deterministic_source_identity
from core.matroska.reader import MatroskaReader
from core.workflows.remux_mapping import resolve_mapped_tracks, track_order_parts
from core.workflows.remux_models import RemuxConfig, RemuxError, SourceInput, TrackEntry


def bluray_dovi_video_positions(config: RemuxConfig) -> tuple[int, ...]:
    """Rangs, parmi les vidéos de sortie, des pistes Blu-ray reconstituées en P7."""
    if not any(track.bluray_dolby_vision for source in config.sources for track in source.tracks):
        return ()
    return tuple(
        track.out_type_index for track in resolve_mapped_tracks(config)
        if track.track.bluray_dolby_vision is not None and not track.track.bluray_base_only
    )


def validate_bluray_dovi_output(path: Path, video_positions: tuple[int, ...]) -> None:
    """Refus si une vidéo reconstituée ne porte pas le record Dolby Vision P7 (BL + EL + RPU)."""
    if not video_positions:
        return
    video = [track for track in MatroskaReader(path).tracks() if track.track_type == 1]
    for index in video_positions:
        records = (
            mapping.get("extra_data")
            for mapping in video[index].block_addition_mappings
            if mapping.get("type") == int.from_bytes(b"dvcC", "big")
        ) if index < len(video) else ()
        if not any(
            isinstance(record, bytes) and len(record) >= 5
            and record[2] >> 1 == 7 and record[3] & 7 == 7
            for record in records
        ):
            raise RemuxError(f"Signalisation Dolby Vision P7 absente de la piste vidéo #{index + 1}.")


#: Remux d'une playlist P7 : l'artefact peut commencer après 0 (contenu coupé avant ``IN``) ; seul le muxage natif
#: garde ces horodatages bruts (FFmpeg retrancherait le départ de chaque entrée).
P7_NATIVE_MUX_REQUIRED = ("Dolby Vision Blu-ray P7 : muxage natif requis (backend Auto ou natif, sortie .mkv) ; "
                          "sinon choisissez « Remux HDR10, base seule ».")

#: Dossier des artefacts dans les aperçus : créé au lancement seulement.
PLANNED_WORK_DIR = Path("<dossier de travail>")


@dataclass(frozen=True)
class PlaylistPlan:
    """Préparation d'une playlist : couple Dolby Vision, flux retenus (index démultiplexés), BL brute."""

    source: Path
    pair: BluRayDolbyVision
    retained: tuple[int, ...]
    raw_base: bool


@dataclass(frozen=True)
class PlaylistArtifact:
    """Artefact d'une playlist : chemin et rang de chaque flux dans ``p7.mkv``."""

    path: Path
    ranks: dict[int, int]  # index démultiplexé → rang
    raw_base_rank: int | None
    #: Flux convertis à la passe (LPCM → FLAC, D8) : index démultiplexé → codec lisible.
    readable: dict[int, str] = field(default_factory=dict)
    #: Avance de l'artefact sur la lecture de la playlist (ms, ``PreparedPlaylist.advance_ms``).
    advance_ms: int = 0
    #: Signature validée de chaque flux (index démultiplexé → signature) : entre dans la clé d'UID.
    signatures: dict[int, tuple] = field(default_factory=dict)


PlaylistKey = tuple[Path, int] | Path


def playlist_key(path: Path | str) -> PlaylistKey:
    """Titre lu : racine du disque et numéro de playlist (libbluray ouvre ``BDMV/PLAYLIST`` ou sa copie ``BACKUP``
    d'après le numéro : les deux chemins désignent la même lecture) ; autre fichier : son chemin."""
    from core.bluray import find_disc_root, playlist_id_from_path

    path = Path(path)
    root, playlist_id = find_disc_root(path), playlist_id_from_path(path)
    if root is None or playlist_id is None:
        return path
    return (root.resolve(), playlist_id)


def plan_playlists(config: RemuxConfig) -> list[PlaylistPlan]:
    """Playlists à préparer, d'après les lignes de sortie (toutes occurrences d'un même titre réunies, quel que soit
    le chemin de sa playlist)."""
    mapped = resolve_mapped_tracks(config)
    pairs: dict[PlaylistKey, tuple[Path, BluRayDolbyVision]] = {}
    for item in mapped:
        pair = item.track.bluray_dolby_vision
        if pair is None or item.track.bluray_base_only:
            continue
        source = Path(item.source_path)
        if pairs.setdefault(playlist_key(source), (source, pair))[1] != pair:
            raise RemuxError(f"Deux vidéos Dolby Vision différentes retenues dans {source.name}.")
    plans = []
    for key, (source, pair) in pairs.items():
        lines = [item for item in mapped if playlist_key(item.source_path) == key]
        if any(item.track.track_type == "video" and int(item.stream_index) != pair.base_index for item in lines):
            raise RemuxError(f"Vidéo supplémentaire de {source.name} retenue avec la P7 : non prise en charge ; "
                             "retirez-la ou choisissez « Remux HDR10, base seule ».")
        retained = sorted({int(item.stream_index) for item in lines if item.track.track_type in ("audio", "subtitle")})
        raw_base = any(item.track.bluray_base_only for item in lines if item.track.track_type == "video")
        plans.append(PlaylistPlan(source, pair, tuple(retained), raw_base))
    return plans


def _rank(track: TrackEntry, plan: PlaylistPlan, artifact: PlaylistArtifact) -> int | None:
    if track.track_type == "video" and track.mkv_tid == plan.pair.base_index:
        return artifact.raw_base_rank if track.bluray_base_only else 0
    return artifact.ranks.get(track.mkv_tid)


def substitute(config: RemuxConfig,
               artifacts: dict[PlaylistKey, tuple[PlaylistPlan, PlaylistArtifact]]) -> RemuxConfig:
    """Configuration dont chaque playlist préparée est remplacée par son artefact : même ``file_index`` (réglages
    rattachés à la source), lignes conservées (identités, langues, décalages, synchros), seul ``mkv_tid`` réécrit."""
    if not artifacts:
        return config
    sources: list[SourceInput] = []
    renumbered: dict[tuple[int, str], int] = {}
    first_rank: dict[tuple[int, int], int] = {}
    for source in config.sources:
        found = artifacts.get(playlist_key(source.path))
        if found is None:
            sources.append(source)
            continue
        plan, artifact = found
        tracks: list[TrackEntry] = []
        keys: dict[int, str] = {}
        for track in source.tracks:
            rank = _rank(track, plan, artifact)
            if rank is None:
                continue  # flux non retenu : absent de l'artefact
            # UID de sortie dérivé du flux de la playlist (index démultiplexé et signature validée), jamais du rang
            # dans l'artefact.
            stream = (("bluray:bl" if track.bluray_base_only else "bluray:p7")
                      if rank in (0, artifact.raw_base_rank) and track.track_type == "video"
                      else f"bluray:{track.mkv_tid}")
            signature = artifact.signatures.get(plan.pair.base_index if stream.startswith("bluray:bl")
                                                or stream == "bluray:p7" else track.mkv_tid)
            keys[rank] = stream if signature is None else f"{stream}:{_signature_digest(signature)}"
            renumbered[(source.file_index, track.entry_id)] = rank
            first_rank.setdefault((source.file_index, track.mkv_tid), rank)
            tracks.append(_readable(replace(track, mkv_tid=rank, bluray_dolby_vision=None, bluray_base_only=None),
                                    artifact.readable.get(track.mkv_tid)))
        sources.append(replace(
            source, path=artifact.path, tracks=tracks, has_chapters=False, copy_tags=False, stream_keys=keys,
            origin_identity=source.origin_identity or deterministic_source_identity(Path(source.path)),
        ))
    sources, calibrations, chapters = _realigned(config, sources, artifacts)
    order = []
    for item in config.track_order:
        file_index, mkv_tid, entry_id = track_order_parts(item)
        if not any(file_index == source.file_index and playlist_key(source.path) in artifacts
                   for source in config.sources):
            order.append(item)
            continue
        rank = renumbered.get((file_index, entry_id)) if entry_id else first_rank.get((file_index, mkv_tid))
        if rank is None:
            raise RemuxError(f"Piste {mkv_tid} de la playlist absente de l'artefact Dolby Vision.")
        order.append((file_index, rank, entry_id) if entry_id else (file_index, rank))
    return replace(config, sources=sources, track_order=order, sync_calibrations=calibrations,
                   chapter_overrides=chapters)


def _signature_digest(signature: tuple) -> str:
    import hashlib

    return hashlib.sha256(repr(tuple(signature)).encode("utf-8")).hexdigest()[:16]


def translated_calibration(payload: dict, donor_ms: int, output_ms: int) -> dict:
    """Calibration (donneur → sortie) dont la chronologie du donneur avance de ``donor_ms`` et celle de la sortie de
    ``output_ms`` : ``o = d × r + s`` donne ``s' = s + output − donor × r``, débuts de segment + ``donor``."""
    from core.workflows.sync_calibration import SyncCalibration, SyncSegment

    calibration = SyncCalibration.from_dict(payload)
    ratio = calibration.cadence_mismatch.time_stretch_ratio if calibration.cadence_mismatch else 1.0
    segments = tuple(SyncSegment(segment.start_ms + donor_ms if index else 0.0,
                                 segment.shift_ms + output_ms - donor_ms * ratio)
                     for index, segment in enumerate(calibration.segments))
    return replace(calibration, segments=segments).to_dict()


def _realigned(config: RemuxConfig, sources: list[SourceInput],
               artifacts: dict[PlaylistKey, tuple[PlaylistPlan, PlaylistArtifact]],
               ) -> tuple[list[SourceInput], dict, list | None]:
    """Artefact en avance sur la lecture de sa playlist (premier PTS vidéo antérieur au départ du format) : toute la
    sortie suit, comme ``avoid_negative_ts`` de FFmpeg — décalage global d'assemblage des autres sources (jamais un
    réglage de synchro : ni réécriture ni miroir déclenchés), chapitres personnalisés décalés d'autant ; calibrations
    à coupures ou cadence des pistes de l'artefact ramenées à sa chronologie (décalages simples inchangés)."""
    advances = {key: artifact.advance_ms for key, (_plan, artifact) in artifacts.items()}
    total = max(advances.values(), default=0)
    if total <= 0:
        return sources, config.sync_calibrations, config.chapter_overrides
    own = {source.file_index: advances.get(playlist_key(source.path), 0) for source in config.sources}

    def moved(source: SourceInput) -> SourceInput:
        advance = own.get(source.file_index, 0)
        tracks = [replace(track, sync_calibration=translated_calibration(track.sync_calibration, advance, advance))
                  if advance and track.sync_calibration is not None else track for track in source.tracks]
        return replace(source, tracks=tracks, timeline_shift_ms=source.timeline_shift_ms + total - advance)

    calibrations = {
        key: translated_calibration(payload, own.get(int(key), 0), own.get(int(key), 0))
        if payload and str(key).isdigit() and own.get(int(key), 0) else payload
        for key, payload in config.sync_calibrations.items()
    }
    chapters = None if config.chapter_overrides is None else [
        replace(chapter, timecode_s=chapter.timecode_s + total / 1000) for chapter in config.chapter_overrides]
    return [moved(source) for source in sources], calibrations, chapters


def _readable(track: TrackEntry, codec: str | None) -> TrackEntry:
    """Piste convertie à la passe : copiée telle quelle si aucune autre cible n'était demandée, sinon la variante
    part du codec lisible."""
    if codec is None:
        return track
    label = codec.upper()
    if not track.orig_codec or track.codec == track.orig_codec:
        return replace(track, codec=label, orig_codec=label)
    return replace(track, orig_codec=label)


def _is_lpcm(track: TrackEntry) -> bool:
    return (track.orig_codec or track.codec).upper() == "PCM_BLURAY"


def readable_projection(config: RemuxConfig) -> RemuxConfig:
    """Pistes LPCM des playlists préparées projetées sur leur codec lisible (FLAC, D8), chemins inchangés : la
    validation et la compilation du plan jugent ce que l'exécution muxera (synchro physique, variantes)."""
    keys = {playlist_key(plan.source) for plan in plan_playlists(config)} if bluray_dovi_video_positions(config) \
        else set()
    if not keys:
        return config
    return replace(config, sources=[
        replace(source, tracks=[_readable(track, "flac") if _is_lpcm(track) else track for track in source.tracks])
        if playlist_key(source.path) in keys else source
        for source in config.sources
    ])


def _planned_artifact(plan: PlaylistPlan, rank: int, lpcm: set[int]) -> PlaylistArtifact:
    ranks = {index: (2 if plan.raw_base else 1) + position for position, index in enumerate(plan.retained)}
    return PlaylistArtifact(PLANNED_WORK_DIR / f"bluray-dovi-{rank}" / "p7.mkv", ranks, 1 if plan.raw_base else None,
                            {index: "flac" for index in plan.retained if index in lpcm})


def planned_remux_bluray_dovi(config: RemuxConfig) -> RemuxConfig:
    """Configuration du muxage final telle qu'après la préparation (aperçus : rien n'est lu ni écrit)."""
    plans = plan_playlists(config) if bluray_dovi_video_positions(config) else []
    lpcm = {(playlist_key(source.path), track.mkv_tid) for source in config.sources for track in source.tracks
            if _is_lpcm(track)}
    return substitute(config, {
        playlist_key(plan.source): (plan, _planned_artifact(
            plan, rank, {index for key, index in lpcm if key == playlist_key(plan.source)}))
        for rank, plan in enumerate(plans)})


def _check_inspected(config: RemuxConfig, plan: PlaylistPlan, inventory: dict) -> None:
    """Lignes inspectées face à l'inventaire du lancement : PID des couches Dolby Vision, PID et codec de chaque flux
    retenu par une ligne de sortie (une playlist modifiée depuis l'inspection désignerait d'autres flux sous les
    mêmes index)."""
    def signature(index: int) -> tuple:
        entry = inventory.get(index)
        found = tuple(entry.signature) if entry is not None else ()
        if len(found) < 3:
            raise RemuxError(f"{_CHANGED} (flux {index} absent).")
        return found

    for index, pid in ((plan.pair.base_index, plan.pair.base_pid), (plan.pair.enhancement_index, plan.pair.enhancement_pid)):
        if signature(index)[0] != pid:
            raise RemuxError(f"{_CHANGED} (vidéo Dolby Vision, flux {index}).")
    key = playlist_key(plan.source)
    for item in resolve_mapped_tracks(config):
        track = item.track
        if playlist_key(item.source_path) != key or track.track_type not in ("audio", "subtitle"):
            continue
        found = signature(int(item.stream_index))
        if track.stream_pid is not None and found[0] != track.stream_pid:
            raise RemuxError(f"{_CHANGED} (flux {item.stream_index} : PID {track.stream_pid:#x} inspecté).")
        if track.orig_codec and str(found[2] or "").upper() != track.orig_codec.upper():
            raise RemuxError(f"{_CHANGED} (flux {item.stream_index} : {track.orig_codec} inspecté).")


_CHANGED = "Playlist Blu-ray modifiée depuis son inspection ; rechargez-la"


def prepare_remux_bluray_dovi(
    config: RemuxConfig, work_dir: Path, *, ffmpeg: str, ffprobe: str, dovi_tool: str,
    run: Callable[[list[str], str], object], cancelled: Callable[[], bool], native: bool = False,
    warn: Callable[[str], None] | None = None, progress: Callable[[str], None] | None = None,
    log: Callable[[str], None] | None = None,
) -> RemuxConfig:
    """Prépare chaque playlist (une lecture) et rend la configuration qui lit les artefacts (``native`` : sans effet
    sur la préparation). ``progress`` reçoit les lignes de progression (:mod:`core.bluray_p7.progress`), ``log`` le
    début de chaque phase."""
    from core.bluray_p7.confirm import PassCheckError
    from core.bluray_p7.prepare import inspect_playlist, prepare_bluray_playlist
    from core.bluray_p7.progress import throttled

    artifacts: dict[PlaylistKey, tuple[PlaylistPlan, PlaylistArtifact]] = {}
    for rank, plan in enumerate(plan_playlists(config)):
        folder = work_dir / f"bluray-dovi-{rank}"
        try:
            inventory = inspect_playlist(plan.source, work_dir / f"bluray-dovi-{rank}-sondage", ffmpeg=ffmpeg,
                                         ffprobe=ffprobe, cancelled=cancelled, warn=warn)
            _check_inspected(config, plan, inventory)
            prepared = prepare_bluray_playlist(
                plan.source, plan.pair, folder, retained=plan.retained, raw_base=plan.raw_base,
                expected_signatures={index: entry.signature for index, entry in inventory.items()},
                ffmpeg=ffmpeg, ffprobe=ffprobe, dovi_tool=dovi_tool, run=run, cancelled=cancelled, warn=warn,
                progress=None if progress is None else throttled(
                    progress, started=None if log is None else (lambda phase: log(f"Blu-ray P7 : {phase}…"))))
        except (PassCheckError, ValueError, RuntimeError) as exc:  # refus motivé (annulation : non interceptée)
            raise RemuxError(str(exc)) from exc
        except (OSError, subprocess.SubprocessError) as exc:  # incident technique : playlist et étape nommées
            raise RemuxError(f"Préparation Dolby Vision de {plan.source.name} impossible : {exc}") from exc
        artifacts[playlist_key(plan.source)] = (plan, PlaylistArtifact(
            prepared.path, dict(prepared.tracks), prepared.raw_base_track,
            {index: codec.codec for index, codec in prepared.readable.items()}, prepared.advance_ms,
            dict(prepared.signatures)))
    return substitute(config, artifacts)
