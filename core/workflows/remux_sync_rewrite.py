"""
core/workflows/remux_sync_rewrite.py — Réécriture de synchro du Remux, commune aux deux backends.

Une piste audio / sous-titres décalée (mode « container ») ou calibrée est
réécrite en Matroska mono-piste quand ``[sync] rewrite_enabled`` le permet.
Les backends FFmpeg et natif prennent la même décision et produisent le même
artefact ; seul le muxage final diffère.

- **Intention planifiée** (:func:`plan_sync_rewrites`, sans sonde, aperçu) :
  décalage ou calibration à appliquer, réécriture requise si une calibration
  est effective.
- **Décision définitive** (:func:`materialize_sync_rewrites`, au lancement) :
  :meth:`SyncRewriteService.maybe_materialize` sonde la piste (canaux, profil
  immersif, codec réel) ; ``None`` → décalage conteneur, sauf réécriture
  requise (erreur explicite).
- Toujours lancée sur la source d'origine et son index d'origine, avant toute
  normalisation (synchro timeline FFmpeg, canonicalisation, lecture en flux).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.workflows.common.audio_timestamps import (
    TS_DISCONT_FORMATS,
    ffmpeg_input_origin,
    preroll_input_offset,
    probe_origin_payload,
    probe_timestamp_payload,
)

from core.workflows.common.sync_rewrite import (
    BITMAP_REWRITE_SUBTITLE_CODECS,
    EmptySubtitleRewrite,
    RewriteDecision,
    SyncRewritePreparedInput,
    SyncRewriteService,
    audio_bitrate_kbps_from_display_info,
    converted,
    normalized_rewrite_codec,
    rewrite_required,
    sync_rewrite_forced_offset,
)
from core.workflows.remux_mapping import MappedTrack, track_sync_payload
from core.workflows.remux_models import RemuxConfig, RemuxError
from core.workflows.sync_calibration import SyncCalibration, effective_calibration, resolve_track_sync

if TYPE_CHECKING:
    from core.subtitles.cue_edits import CueEdits


@dataclass(frozen=True)
class SyncRewriteSettings:
    """Réglages de la réécriture, transmis explicitement (``AppConfig`` → workflow → backends, aperçu)."""

    enabled: bool = False
    advanced_audio: bool = False
    audio_bitrates: Mapping[str, int] = field(default_factory=dict)

    @classmethod
    def from_config(cls, config: Any) -> SyncRewriteSettings:
        """Réglages d'un remux lancé avec la configuration de l'application (``AppConfig``)."""
        aac, eac3 = (int(getattr(config, f"{codec}_bitrate_per_channel_kbps") or 96) for codec in ("aac", "eac3"))
        return cls(bool(config.sync_rewrite_enabled), bool(config.sync_advanced_audio_rewrite_enabled),
                   {"aac": aac, "ac3": eac3, "eac3": eac3})


@dataclass(frozen=True)
class SyncRewriteIntent:
    """Piste à réécrire si elle est éligible après sonde (rang dans la liste des pistes mappées)."""

    index: int
    mapped_track: MappedTrack
    offset_ms: int
    calibration: SyncCalibration | None
    convert: str = ""  # sous-titre image converti en texte (OCR), recalé ou non
    edits: CueEdits | None = None  # répliques retouchées, recalées ou non

    @property
    def required(self) -> bool:
        """Une calibration effective n'a pas d'équivalent en décalage conteneur ; une conversion, des retouches non
        plus."""
        return self.calibration is not None or bool(self.convert) or bool(self.edits)


@dataclass(frozen=True)
class MaterializedRewrite:
    """Piste réécrite : artefact Matroska mono-piste (``prepared``) ou sous-titre vidé (``empty``)."""

    intent: SyncRewriteIntent
    prepared: SyncRewritePreparedInput | None = None
    empty: bool = False


_CALIBRATION_NEEDS_REWRITE = (
    "Synchronisation multi-segments : la réécriture sync réelle est requise "
    "(activer sync.rewrite_enabled ou choisir sync_mode=physical)."
)


def plan_sync_rewrites(
    config: RemuxConfig,
    mapped_tracks: Sequence[MappedTrack],
    settings: SyncRewriteSettings,
) -> tuple[list[MappedTrack], list[SyncRewriteIntent]]:
    """Pistes mappées (décalage résolu depuis la calibration) et intentions de réécriture.

    Règles de l'étape historique du backend FFmpeg : décalage nul sans
    calibration → rien ; mode « offset » forcé → décalage conteneur, seulement
    sans calibration ; réécriture désactivée avec une calibration effective →
    erreur. Mode ``physical`` : la préparation physique s'en charge. Sous-titre
    image converti en texte (``subtitle_convert``) ou retouché (``subtitle_edits``) :
    toujours réécrit (recalage compris), réécriture désactivée ou décalage forcé compris.
    """
    tracks = list(mapped_tracks)
    if config.sync_mode != "container":
        return tracks, []
    if not settings.enabled:
        if any(
            mapped.track.track_type in {"audio", "subtitle"} and not rewrite_required(mapped.track)
            and effective_calibration(
                track_sync_payload(config, mapped.track, mapped.source_file_index),
                mapped.track.track_type,
            ) is not None
            for mapped in tracks
        ):
            raise RemuxError(_CALIBRATION_NEEDS_REWRITE)
    intents: list[SyncRewriteIntent] = []
    for index, mapped in enumerate(tracks):
        if mapped.track.track_type not in {"audio", "subtitle"}:
            continue
        if not settings.enabled and not rewrite_required(mapped.track):
            continue
        offset_ms, calibration = resolve_track_sync(
            track_sync_payload(config, mapped.track, mapped.source_file_index),
            int(mapped.track.time_shift_ms or 0),
            mapped.track.track_type,
        )
        if offset_ms != mapped.track.time_shift_ms:
            mapped = replace(mapped, track=replace(mapped.track, time_shift_ms=offset_ms))
            tracks[index] = mapped
        if rewrite_required(mapped.track):
            intents.append(SyncRewriteIntent(
                index, mapped, int(offset_ms), calibration, edits=mapped.track.subtitle_edits,
                convert=mapped.track.subtitle_convert if converted(mapped.track) else ""))
            continue
        if offset_ms == 0 and calibration is None:
            continue
        if calibration is None and sync_rewrite_forced_offset(mapped.track):
            continue
        if (calibration is None and offset_ms > 0 and mapped.track.track_type == "subtitle"
                and normalized_rewrite_codec(mapped.track.orig_codec or mapped.track.codec)
                in BITMAP_REWRITE_SUBTITLE_CODECS):
            continue  # image retardée : décalage conteneur, jamais réécrite (sonde inutile)
        intents.append(SyncRewriteIntent(index, mapped, int(offset_ms), calibration))
    return tracks, intents


def require_conversions_done(config: RemuxConfig) -> None:
    """Après les préparations : aucune piste sélectionnée encore à convertir par OCR ou à retoucher (sinon la source
    serait copiée à la place de ce qui est demandé) ; ``RemuxError``."""
    from core.workflows.remux_mapping import resolve_mapped_tracks

    require_rewrites_done(resolve_mapped_tracks(config))  # pistes réellement en sortie


def require_rewrites_done(mapped_tracks: Sequence[MappedTrack]) -> None:
    """:func:`require_conversions_done` sur des pistes de sortie déjà résolues."""
    for mapped in mapped_tracks:
        if converted(mapped.track):
            raise RemuxError(f"Conversion OCR non réalisée pour le sous-titre image #{mapped.stream_index} : "
                             "jamais copié en image.")
        if rewrite_required(mapped.track):
            raise RemuxError(f"Retouches du sous-titre #{mapped.stream_index} non écrites : jamais copié sans elles.")


def audio_rewrite_preserve_source(track) -> bool:
    """Réécriture aux paramètres de la source (codec, débit) : aucune variante demandée sur la piste."""
    source_codec = normalized_rewrite_codec(str(getattr(track, "orig_codec", "") or getattr(track, "codec", "") or ""))
    current_codec = normalized_rewrite_codec(str(getattr(track, "codec", "") or ""))
    if current_codec and source_codec and current_codec != source_codec:
        return False
    source_bitrate = audio_bitrate_kbps_from_display_info(str(getattr(track, "orig_display_info", "") or ""))
    current_bitrate = audio_bitrate_kbps_from_display_info(str(getattr(track, "display_info", "") or ""))
    if source_bitrate is not None and current_bitrate is not None and source_bitrate != current_bitrate:
        return False
    source_display = str(getattr(track, "orig_display_info", "") or "")
    current_display = str(getattr(track, "display_info", "") or "")
    if source_display != current_display and (source_bitrate is None) != (current_bitrate is None):
        return False
    return True


def rewrite_token(mapped: MappedTrack) -> str:
    """Nom stable de l'artefact : source, index, rang de sortie, type (deux copies → deux artefacts)."""
    return (
        f"remux_f{mapped.source_file_index}_s{mapped.stream_index}_"
        f"{mapped.out_type_index}_{mapped.track.track_type}"
    )


def _rewrite_request(intent: SyncRewriteIntent, *, native: bool,
                     cancel_cb: Callable[[], bool] | None) -> dict[str, Any]:
    """Arguments communs à la décision et à l'exécution d'une réécriture."""
    mapped = intent.mapped_track
    track = mapped.track
    return {
        "source_path": mapped.source_path,
        "stream_index": int(mapped.stream_index),
        "track_type": track.track_type,
        "codec": track.orig_codec or track.codec,
        "title": track.title,
        "display_info": track.orig_display_info or track.display_info,
        "offset_ms": intent.offset_ms,
        "preserve_source_audio_params": audio_rewrite_preserve_source(track),
        "audio_target_codec": track.codec,
        "cancel_cb": cancel_cb,
        "calibration": intent.calibration,
        "native": native,
        "convert": intent.convert,
        "edits": intent.edits,
        "language": track.language,
    }


def _require_rewrite(intent: SyncRewriteIntent) -> None:
    """Piste non réécrite : refus si sa calibration n'a pas d'équivalent en décalage conteneur."""
    if intent.required:
        raise RemuxError(
            "Calibration multi-segments non applicable à cette piste "
            f"(#{intent.mapped_track.stream_index}) : synchronisation interrompue.",
        )


def decide_sync_rewrite(
    intent: SyncRewriteIntent,
    *,
    service: SyncRewriteService,
    native: bool,
    cancel_cb: Callable[[], bool] | None = None,
) -> RewriteDecision | None:
    """Décision définitive (sonde) que prendrait :func:`materialize_sync_rewrites`, sans rien écrire : ``None`` →
    décalage conteneur, mêmes refus."""
    decision = service.decide(**_rewrite_request(intent, native=native, cancel_cb=cancel_cb))
    if decision is None:
        _require_rewrite(intent)
    return decision


def materialize_sync_rewrites(
    config: RemuxConfig,
    intents: Sequence[SyncRewriteIntent],
    *,
    service: SyncRewriteService,
    tmp_dir: Path,
    first_input_idx: int,
    cancel_cb: Callable[[], bool] | None = None,
    allow_empty_subtitles: bool = False,
    native: bool = False,
) -> list[MaterializedRewrite]:
    """Décision définitive (sonde) et artefacts, sur les références d'origine des pistes.

    ``None`` du service → décalage conteneur conservé, sauf réécriture requise
    (``RemuxError``). ``allow_empty_subtitles`` : sous-titre dont tous les
    événements disparaissent → piste vide (le backend garde son TrackEntry).
    """
    results: list[MaterializedRewrite] = []
    input_idx = int(first_input_idx)
    for intent in intents:
        mapped = intent.mapped_track
        track = mapped.track
        try:
            prepared = service.maybe_materialize(
                **_rewrite_request(intent, native=native, cancel_cb=cancel_cb),
                corrections=tuple(track.subtitle_corrections.items()),
                tmp_dir=tmp_dir,
                input_idx=input_idx,
                token=rewrite_token(mapped),
                audio_target_bitrate_kbps=audio_bitrate_kbps_from_display_info(track.display_info),
                crossfade_ms=config.crossfade_ms,
            )
        except EmptySubtitleRewrite:
            if not allow_empty_subtitles or track.track_type != "subtitle":
                raise
            results.append(MaterializedRewrite(intent, empty=True))
            continue
        if prepared is None:
            _require_rewrite(intent)
            continue
        results.append(MaterializedRewrite(intent, prepared))
        input_idx += 1
    return results


# =============================================================================
# Placement temporel : celui du muxage final FFmpeg, mesuré
# =============================================================================

def rewrite_input_offsets(
    base: Mapping[Path, float],
    materialized: Sequence[MaterializedRewrite],
    sources: Sequence[Path],
    probe_preroll: Callable[[Path], float],
) -> dict[Path, float]:
    """``-itsoffset`` du muxage final FFmpeg : artefacts réécrits et sources (pré-roll).

    Règle historique du backend FFmpeg, partagée avec le natif qui en déduit le
    placement : artefact → ``ffmpeg_timestamp_offset_s`` ; source d'un audio
    réécrit → ``source_timestamp_offset_s`` (premier venu) ; dès qu'un audio est
    réécrit, toute autre source reçoit son pré-roll (CodecDelay de ses pistes
    audio, même non retenues).
    """
    offsets = {Path(path): float(value) for path, value in base.items()}
    any_audio = False
    for item in materialized:
        prepared = item.prepared
        if prepared is None:
            continue
        offsets[Path(prepared.path)] = prepared.ffmpeg_timestamp_offset_s
        if item.intent.mapped_track.track.track_type == "audio":
            any_audio = True
            offsets.setdefault(Path(item.intent.mapped_track.source_path), prepared.source_timestamp_offset_s)
    if any_audio:
        for source in sources:
            if Path(source) not in offsets:
                offsets[Path(source)] = probe_preroll(Path(source))
    return offsets


def probe_preroll_offset(ffprobe: str, cancel_cb: Callable[[], bool] | None = None) -> Callable[[Path], float]:
    """Pré-roll d'entrée d'une source (sonde courte), pour :func:`rewrite_input_offsets`."""
    return lambda source: preroll_input_offset(probe_timestamp_payload(source, ffprobe, cancel_cb=cancel_cb))


@dataclass(frozen=True)
class NativeRewrite:
    """Piste réécrite substituée dans le plan natif ; décalage final connu une fois ``R(S)`` établi.

    ``relative_s`` = placement relatif à la source dans le muxage final FFmpeg :
    ``itsoffset(A) − Δ(A) − (itsoffset(S) − Δ(S))``.
    """

    source_index: int           # nouvelle source (artefact mono-piste)
    origin_source_index: int    # source d'origine
    origin_path: Path
    relative_s: float
    #: Origine à appliquer si la source d'origine n'a plus aucune route native : Δ(S) − itsoffset(S).
    ffmpeg_origin_s: float
    #: Piste image : artefact recalé de nouveau avec un décalage de route (ms) intégré avant l'écrêtage (sinon
    #: l'assemblage écarterait une image passée sous zéro).
    regenerate: Callable[[int], Path] | None = field(default=None, compare=False)


def _with_resolved_offsets(config: RemuxConfig, resolved: Sequence[MappedTrack]) -> RemuxConfig:
    """Décalages résolus depuis les calibrations reportés dans les pistes de la configuration."""
    offsets = {
        (mapped.source_file_index, mapped.track.entry_id): int(mapped.track.time_shift_ms or 0)
        for mapped in resolved
    }
    sources = []
    for source in config.sources:
        tracks = [
            replace(track, time_shift_ms=offsets[(source.file_index, track.entry_id)])
            if offsets.get((source.file_index, track.entry_id), track.time_shift_ms) != track.time_shift_ms
            else track
            for track in source.tracks
        ]
        sources.append(replace(source, tracks=tracks))
    return replace(config, sources=sources)


def prepare_native_sync_rewrites(
    config: RemuxConfig,
    settings: SyncRewriteSettings,
    *,
    service: SyncRewriteService,
    ffprobe_bin: str,
    tmp_dir: Path,
    empty_subtitle_artifact: Callable[[MappedTrack], Path],
    cancel_cb: Callable[[], bool] | None = None,
) -> tuple[RemuxConfig, list[NativeRewrite]]:
    """Pistes réécrites substituées par des sources mono-piste, pour l'assemblage natif.

    Même décision et mêmes artefacts que le backend FFmpeg ; chaque piste
    réécrite garde sa provenance (``rewrite_origin``). Le décalage final de sa
    route dépend de l'origine native de la source (``R(S)``), connue après la
    canonicalisation : voir :func:`finalize_native_rewrite_shifts`.
    """
    from core.workflows.remux_mapping import resolve_mapped_tracks
    from core.matroska.mux_plan import deterministic_source_identity
    from core.workflows.remux_models import SourceInput

    mapped_tracks = resolve_mapped_tracks(config)
    resolved, intents = plan_sync_rewrites(config, mapped_tracks, settings)
    config = _with_resolved_offsets(config, resolved)
    intents = _with_timeline_shifts(config, intents)
    if not intents:
        return config, []
    materialized = materialize_sync_rewrites(
        config, intents, service=service, tmp_dir=tmp_dir, first_input_idx=0,
        cancel_cb=cancel_cb, allow_empty_subtitles=True, native=True,
    )
    if not materialized:
        return config, []
    offsets = rewrite_input_offsets(
        config.input_timestamp_offsets, materialized, [source.path for source in config.sources],
        probe_preroll_offset(ffprobe_bin, cancel_cb),
    )
    rewritten = {(item.intent.mapped_track.source_file_index, item.intent.mapped_track.track.entry_id)
                 for item in materialized}
    # Flux que le muxage final FFmpeg retiendrait de chaque source (origine d'un format à discontinuités).
    retained: dict[int, list[int]] = {}
    for mapped in resolved:
        if (mapped.source_file_index, mapped.track.entry_id) not in rewritten:
            retained.setdefault(mapped.source_file_index, []).append(int(mapped.stream_index))
    payloads: dict[Path, dict[str, object]] = {}

    def origin(path: Path, streams: Sequence[int] = ()) -> float:
        if path not in payloads:
            payloads[path] = probe_origin_payload(path, ffprobe_bin, cancel_cb=cancel_cb)
        return ffmpeg_input_origin(payloads[path], streams, ffmpeg=service.ffmpeg_bin)

    by_index = {source.file_index: source for source in config.sources}
    sources = list(config.sources)
    order = list(config.track_order)
    next_index = max(by_index, default=-1) + 1
    rewrites: list[NativeRewrite] = []
    for item in materialized:
        mapped = item.intent.mapped_track
        track = mapped.track
        source_path = Path(mapped.source_path)
        if item.empty or item.prepared is None:
            artifact = empty_subtitle_artifact(mapped)
            codec = "subrip" if item.intent.convert else track.orig_codec or track.codec
            relative, ffmpeg_origin = 0.0, 0.0  # piste sans paquet : placement sans objet
        else:
            artifact = Path(item.prepared.path)
            codec = item.prepared.codec or track.orig_codec or track.codec
            delta_s = origin(source_path, retained.get(mapped.source_file_index, ()))
            its_s = offsets.get(source_path, 0.0)
            relative = offsets.get(artifact, 0.0) - origin(artifact) - (its_s - delta_s)
            ffmpeg_origin = delta_s - its_s
        honors_contract = normalized_rewrite_codec(codec) == normalized_rewrite_codec(track.codec)
        new_track = replace(
            track,
            mkv_tid=0,
            time_shift_ms=0,
            sync_rewrite_label="",
            sync_rewrite_mode="",
            sync_calibration=None,
            subtitle_edits=None,
            is_new=False,
            # Variante déjà produite par la réécriture : aucune seconde transformation.
            orig_codec=codec,
            orig_display_info=track.display_info if honors_contract else track.orig_display_info,
            rewrite_origin=(source_path, int(mapped.stream_index)),
        )
        origin_source = by_index[mapped.source_file_index]
        sources.append(SourceInput(
            artifact, next_index, [new_track],
            origin_identity=origin_source.origin_identity or deterministic_source_identity(origin_source.path),
            # Décalage global déjà intégré à la réécriture (avant tout écrêtage à zéro).
        ))
        for position, entry in enumerate(order):
            if (
                int(entry[0]) == mapped.source_file_index and int(entry[1]) == int(mapped.stream_index)
                and (len(entry) < 3 or entry[2] == track.entry_id)
            ):
                order[position] = (next_index, 0, new_track.entry_id)
        regenerate = None
        if item.prepared is not None and (
                item.intent.convert
                or normalized_rewrite_codec(item.prepared.codec) in BITMAP_REWRITE_SUBTITLE_CODECS):
            regenerate = _bitmap_regeneration(item.intent, service, tmp_dir, cancel_cb, empty_subtitle_artifact)
        rewrites.append(NativeRewrite(next_index, mapped.source_file_index, source_path, relative, ffmpeg_origin,
                                      regenerate))
        next_index += 1
    # Mode container conservé, calibrations consommées par la réécriture.
    return replace(config, sources=sources, track_order=order), rewrites


def _bitmap_regeneration(intent: SyncRewriteIntent, service: SyncRewriteService, tmp_dir: Path,
                         cancel_cb: Callable[[], bool] | None,
                         empty_subtitle_artifact: Callable[[MappedTrack], Path]) -> Callable[[int], Path]:
    """Recalage de la piste image avec un décalage de route ``shift_ms`` intégré : même source, même calibration ;
    piste convertie : de nouveau convertie (textes repris du cache de l'OCR)."""
    def regenerate(shift_ms: int) -> Path:
        calibration = intent.calibration or SyncCalibration.linear(intent.offset_ms)
        moved = calibration.with_start_offset(calibration.segments[0].shift_ms + shift_ms)
        mapped = intent.mapped_track
        try:
            if intent.convert:
                return service.convert_bitmap(source=Path(mapped.source_path), stream_index=int(mapped.stream_index),
                                              tmp_dir=tmp_dir, token=f"{rewrite_token(mapped)}_placed",
                                              cancel_cb=cancel_cb, calibration=moved, language=mapped.track.language,
                                              corrections=tuple(mapped.track.subtitle_corrections.items()),
                                              edits=intent.edits)
            return service.rewrite_bitmap(source=Path(mapped.source_path), stream_index=int(mapped.stream_index),
                                          tmp_dir=tmp_dir, token=f"{rewrite_token(mapped)}_placed",
                                          cancel_cb=cancel_cb, calibration=moved, edits=intent.edits)
        except EmptySubtitleRewrite:
            return empty_subtitle_artifact(mapped)

    return regenerate


def _with_timeline_shifts(config: RemuxConfig, intents: list[SyncRewriteIntent]) -> list[SyncRewriteIntent]:
    """Décalage global d'assemblage d'une source (``SourceInput.timeline_shift_ms``) intégré à la réécriture de ses
    pistes, qui décide seule de ce qui passe sous zéro : appliqué après, il arriverait trop tard (réplique déjà
    écrêtée). Les intentions restent celles des réglages de synchro (la translation n'en crée aucune)."""
    from dataclasses import replace as replace_intent

    shifts = {source.file_index: source.timeline_shift_ms for source in config.sources}
    moved: list[SyncRewriteIntent] = []
    for intent in intents:
        shift = shifts.get(intent.mapped_track.source_file_index, 0)
        if shift:
            intent = replace_intent(
                intent, offset_ms=int(intent.offset_ms) + shift,
                calibration=None if intent.calibration is None else intent.calibration.with_start_offset(
                    intent.calibration.segments[0].shift_ms + shift))
        moved.append(intent)
    return moved


def finalize_native_rewrite_shifts(
    config: RemuxConfig,
    rewrites: Sequence[NativeRewrite],
    native_origin: Callable[[NativeRewrite], float | None],
) -> RemuxConfig:
    """Décalage de route de chaque piste réécrite : ``relative − R(S)``.

    ``native_origin`` renvoie ``R(S)`` (MKV lu tel quel : 0 ; flux : ``start_time`` ;
    canonicalisé : mesuré), ou ``None`` si la source d'origine n'a plus aucune
    route native : la piste est alors placée comme FFmpeg place sa source.
    """
    shifts: dict[int, int] = {}
    paths: dict[int, Path] = {}
    for rewrite in rewrites:
        origin_s = native_origin(rewrite)
        if origin_s is None:
            origin_s = rewrite.ffmpeg_origin_s
        shift = round((rewrite.relative_s - origin_s) * 1000)
        if shift < 0 and rewrite.regenerate is not None:  # image : décalage intégré au recalage, avant l'écrêtage
            paths[rewrite.source_index] = rewrite.regenerate(shift)
            shift = 0
        shifts[rewrite.source_index] = shift
    if not shifts:
        return config
    return replace(config, sources=[
        replace(source, path=paths.get(source.file_index, source.path),
                tracks=[replace(track, time_shift_ms=shifts[source.file_index]) for track in source.tracks])
        if source.file_index in shifts else source
        for source in config.sources
    ])


__all__ = [
    "MaterializedRewrite",
    "NativeRewrite",
    "TS_DISCONT_FORMATS",
    "ffmpeg_input_origin",
    "probe_origin_payload",
    "probe_preroll_offset",
    "rewrite_input_offsets",
    "SyncRewriteIntent",
    "SyncRewriteSettings",
    "audio_rewrite_preserve_source",
    "finalize_native_rewrite_shifts",
    "prepare_native_sync_rewrites",
    "require_conversions_done",
    "require_rewrites_done",
    "materialize_sync_rewrites",
    "plan_sync_rewrites",
    "rewrite_token",
]
