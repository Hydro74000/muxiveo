"""Opérations sur les répliques de sous-titres (texte, PGS, VobSub) : lecture (``subtitle.cues``) et comparaison de
deux pistes (``sync.subtitle_compare`` : mesure libre, ou couples sous des calibrations données), données du Synchro
Studio.

Temps en millisecondes sur l'axe source de chaque piste (celui de sa lecture par FFmpeg sans ``-copyts``) ;
répliques désignées par leur rang dans la piste (``id``), commun aux deux opérations.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from core.bluray import analysis_title, require_bluray_opens
from core.service.context import ExecutionContext
from core.service.errors import ApiError, ErrorCode
from core.service.models import Model, field
from core.service.operations import operation
from core.service.ops.calibration import CalibrationInput, load_calibration
from core.service.ops.sync import SyncReviewZone, _cancellable_analysis, _video_fps
from core.workflows.preparation_cache import PreparationCache

_ERRORS = (ErrorCode.INVALID_REQUEST, ErrorCode.VALIDATION, ErrorCode.TOOL_MISSING, ErrorCode.WORKFLOW_FAILED,
           ErrorCode.CANCELLED)


@contextmanager
def _session(mode: str, ctx: ExecutionContext) -> Iterator[Any]:
    """Session OCR d'une opération (``off`` : aucune), fermée à la sortie ; moteur du port ``ocr_engine``."""
    from core.ocr.engine import installed_engine_factory, ocr_session

    session = ocr_session(mode, enabled=bool(getattr(ctx.config, "ocr_enabled", True)),
                          factory=ctx.port("ocr_engine", installed_engine_factory()))
    try:
        yield session
    finally:
        if session is not None:
            session.close()


# ── subtitle.cues ───────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class SubtitleCuesRequest(Model):
    """Répliques d'une piste de sous-titres (texte, ou états d'écran d'une piste PGS / VobSub)."""

    input: Path = field(description="Fichier de sous-titres (SRT, WebVTT, ASS, .sup, .idx) ou média qui en contient.")
    stream: str | None = field(
        default=None, description="Flux (spécificateur FFmpeg, « 0:s:1 », « 0:5 ») ; omis : premier sous-titre texte, "
                                  "sinon premier PGS / VobSub.")
    ocr: Literal["auto", "off"] = field(
        default="off", description="Piste image : texte reconnu par l'extension OCR (auto ; inactif sans elle, "
                                   "signalé), sinon texte null (off).")


@dataclass(frozen=True)
class SubtitleCueItem(Model):
    """Réplique (axe source de la piste, ms)."""

    id: int = field(description="Rang de la réplique dans la piste (identifiant des couples).", minimum=0)
    start_ms: float = field(description="Début (ms).")
    end_ms: float = field(description="Fin (ms ; état d'écran resté ouvert : fin d'observation finie).")
    text: str | None = field(description="Lignes visibles séparées par « \\n » (balises retirées) ; image : texte "
                                         "reconnu par OCR, null sans OCR ou non reconnu.")
    lines: tuple[str, ...] = field(description="Lignes visibles (image : lignes reconnues par OCR, aucune sans).")
    position: Literal["bottom", "top", "free"] = field(description="Position à l'écran.")
    italic: bool = field(description="Toutes les lignes visibles en italique (image : faux).")
    forced: bool = field(description="Réplique marquée forcée dans le flux (sous-titres texte : toujours faux).")
    image_id: str | None = field(default=None, omit_none=True,
                                 description="Image (PGS, VobSub) : clé de l'image affichée (même image ⇒ même clé).")
    line_count: int | None = field(default=None, omit_none=True, minimum=0,
                                   description="Image : nombre de lignes encrées (absent si l'image n'est pas lue).")
    box: tuple[int, ...] | None = field(
        default=None, omit_none=True,
        description="Image : boîte encrée (x, y, largeur, hauteur) en pixels du plan (absente si l'image n'est pas "
                    "lue).")


@dataclass(frozen=True)
class SubtitleCuesResult(Model):
    stream: str = field(description="Flux lu (spécificateur FFmpeg).")
    codec: str = field(description="Codec FFmpeg de la piste (subrip, ass, webvtt…).")
    language: str = field(description="Langue de la piste (ISO 639-2, « und » inconnue).")
    reader: Literal["file", "matroska-cues", "matroska", "ffmpeg", "sup"] = field(
        description="Lecteur : fichier autonome, Matroska par les Cues ou séquentiel, repli FFmpeg ; image : .sup, "
                    "Matroska natif ou producteur FFmpeg.")
    cues: tuple[SubtitleCueItem, ...] = field(description="Répliques (image : états d'écran), dans l'ordre de la piste.")
    warnings: tuple[str, ...] = ()
    plane: tuple[int, ...] | None = field(default=None, omit_none=True,
                                          description="Image : plan (largeur, hauteur) des états d'écran.")


def _rank(cue_id: tuple[str, int] | None, fallback: int) -> int:
    return int(cue_id[1]) if cue_id is not None else fallback


def _validation(exc: Exception) -> ApiError:
    return ApiError(ErrorCode.VALIDATION, str(exc))


def _open_analysis(ctx: ExecutionContext, *sources: Path) -> None:
    """Playlist Blu-ray non analysable : refus explicite avant toute sonde (motif transmis tel quel)."""
    for source in sources:
        try:
            analysis_title(source)
            require_bluray_opens(ctx.tool("ffprobe"), source, cancel_event=ctx.cancel.event)
        except ValueError as exc:
            raise _validation(exc) from exc


def _subtitle_errors(exc: Exception, ctx: ExecutionContext) -> Exception:
    """Refus de lecture d'une piste (image, flux absent, sélection) : ``validation`` ; calibration donnée
    inutilisable : ``invalid_request`` ; FFmpeg ou FFprobe introuvable au lancement : ``tool_missing`` ; le reste
    tel quel."""
    from core.subtitles.cues import IMAGE_SUBTITLES_UNSUPPORTED, MissingStreamError
    from core.subtitles.match import CalibrationUnusableError
    from core.subtitles.sources import ImageStreamError
    from core.subtitles.store import StoreRefused
    from core.workflows.subtitle_sync_scan import NoEligibleStreamError, StreamSelectionError
    from core.workflows.sync_ownership import NOT_ELIGIBLE_SENTENCE

    if isinstance(exc, CalibrationUnusableError):
        field_name = "calibration" if exc.side == "target" else "reference_calibration"
        return ApiError(ErrorCode.INVALID_REQUEST, f"{field_name} : {exc}")
    if isinstance(exc, FileNotFoundError):
        tool = next((name for name in ("ffmpeg", "ffprobe") if exc.filename == ctx.tool(name)), None)
        return ApiError(ErrorCode.TOOL_MISSING, f"Outil introuvable : {tool} ({exc.filename}).") if tool else exc
    if str(exc) == IMAGE_SUBTITLES_UNSUPPORTED:
        return ApiError(ErrorCode.VALIDATION, NOT_ELIGIBLE_SENTENCE)
    if isinstance(exc, (MissingStreamError, StreamSelectionError, NoEligibleStreamError, StoreRefused,
                        ImageStreamError)):
        return _validation(exc)
    return exc


def _image_item(cue: Any, index: int, signatures: Any, plane: tuple[int, int] | None) -> SubtitleCueItem:
    """État d'écran d'une piste image : texte null, clé, lignes et boîte de son empreinte."""
    signature = signatures.get(cue.image) if cue.image else None
    box = None
    if signature is not None and plane is not None:
        box = (round(signature.box[0] * plane[0]), round(signature.box[1] * plane[1]), *signature.pixels)
    return SubtitleCueItem(id=_rank(cue.cue_id, index), start_ms=round(float(cue.start_ms), 3),
                           end_ms=round(float(cue.end_ms), 3), text=cue.text or None, lines=tuple(cue.lines),
                           position=cue.position if cue.position in ("bottom", "top", "free") else "bottom",
                           italic=False, forced=bool(cue.forced), image_id=cue.image or None,
                           line_count=len(signature.lines) if signature is not None else None, box=box)


@operation("subtitle.cues", request=SubtitleCuesRequest, result=SubtitleCuesResult,
           summary="Lire les répliques d'une piste de sous-titres (texte, ou états d'écran PGS / VobSub ; axe source, "
                   "ms).",
           long_running=True, progress=True, errors=_ERRORS)
def subtitle_cues(request: SubtitleCuesRequest, ctx: ExecutionContext) -> SubtitleCuesResult:
    from core.subtitles.cues import ImageTrackError, SubtitleSyncError, read_subtitle_cues
    from core.workflows.subtitle_sync_scan import (
        BITMAP_SUBTITLE_CODECS, SubtitleSyncScanner, normalized_selector, subtitle_track_stream, unusable_selector,
    )

    reason = unusable_selector(request.stream)
    if reason is not None:
        raise ApiError(ErrorCode.VALIDATION, f"{reason} (stream)")
    _open_analysis(ctx, request.input)
    ffprobe, cache = ctx.tool("ffprobe"), PreparationCache()
    ctx.events.progress(pct=0.0, stage="lecture")
    signatures: Any = None

    def read() -> Any:
        nonlocal signatures
        try:
            return read_subtitle_cues(request.input, stream, ffmpeg=ctx.tool("ffmpeg"), ffprobe=ffprobe,
                                      cancel_event=ctx.cancel.event, cache=cache)
        except ImageTrackError as exc:
            if exc.codec and exc.codec not in BITMAP_SUBTITLE_CODECS:
                raise
        with _session(request.ocr, ctx) as session:
            scanner = SubtitleSyncScanner(ctx.tool("ffmpeg"), ffprobe, cancel_event=ctx.cancel.event, ocr=session)
            tracks, signatures = scanner.bitmap_tracks([(request.input, stream)], cache)
        return tracks[0]

    try:
        stream = _cancellable_analysis(ctx, lambda: subtitle_track_stream(
            ffprobe, request.input, normalized_selector(request.stream), cancel_event=ctx.cancel.event, cache=cache))
        track = _cancellable_analysis(ctx, read)
    except (SubtitleSyncError, FileNotFoundError) as exc:
        raise _subtitle_errors(exc, ctx) from exc
    ctx.events.progress(pct=100.0, stage="lecture")
    for warning in track.warnings:
        ctx.events.log("warning", warning)
    if signatures is not None:
        plane = tuple(track.canvas) if track.canvas else None
        cues = tuple(_image_item(cue, index, signatures, plane) for index, cue in enumerate(track.cues))
        return SubtitleCuesResult(stream=str(stream), codec=track.codec, language=track.language or "und",
                                  reader=track.reader, cues=cues, warnings=tuple(track.warnings), plane=plane)
    cues = tuple(
        SubtitleCueItem(id=_rank(cue.cue_id, index), start_ms=round(float(cue.start_ms), 3),
                        end_ms=round(float(cue.end_ms), 3), text=cue.text,
                        lines=tuple(cue.lines) or tuple(cue.text.split("\n")),
                        position=cue.position if cue.position in ("bottom", "top", "free") else "bottom",
                        italic=bool(cue.italic), forced=bool(cue.forced))
        for index, cue in enumerate(track.cues))
    return SubtitleCuesResult(stream=str(stream), codec=track.codec, language=track.language or "und",
                              reader=track.reader, cues=cues, warnings=tuple(track.warnings))


# ── sync.subtitle_compare ───────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class SubtitleCompareRequest(Model):
    """Comparaison de deux pistes de sous-titres (texte, PGS, VobSub, mixtes) : mesure libre (sans ``calibration``),
    ou couples cherchés sous des calibrations données (« Réapparier » du Synchro Studio)."""

    ref: Path = field(description="Fichier de référence.")
    target: Path = field(description="Fichier à caler.")
    stream_ref: str | None = field(
        default=None, description="Sous-titre de référence (spécificateur FFmpeg) ; omis : sous-titre de la langue de "
                                  "la cible (de sa nature d'abord : texte ou image), sinon premier sous-titre.")
    stream_target: str | None = field(default=None,
                                      description="Sous-titre à caler ; omis : premier sous-titre texte, sinon "
                                                  "premier PGS / VobSub.")
    calibration: CalibrationInput | None = field(
        default=None, description="Position de la cible (calibration) : couples cherchés sous elle ; omise : mesure "
                                  "libre, relative à la référence.")
    reference_calibration: CalibrationInput | None = field(
        default=None, description="Position de la référence (mode absolu du Hybrid Studio) ; avec `calibration`.")
    detect_cuts: bool = field(default=True, description="Mesure libre : coupures et ruptures (multi-segments).")
    cadence: Literal["video", "candidate", "off", "explicit"] | None = field(
        default=None, description="Mesure libre : video = conversion des vidéos prioritaire ; candidate = simple "
                                  "candidate ; off = refus (rapport 1) ; explicit = rapport imposé "
                                  "(`cadence_reference_fps`, `cadence_target_fps`). Défaut : réglage [sync] (video, "
                                  "sinon candidate).")
    cadence_reference_fps: str | None = field(
        default=None, description="Cadence de la référence du rapport imposé (« 24000/1001 », « 25 »).")
    cadence_target_fps: str | None = field(default=None,
                                           description="Cadence de la cible du rapport imposé (« 25/1 »).")
    cadence_method: Literal["auto", "atempo", "asetrate"] | None = field(
        default=None, description="Méthode audio posée sur une cadence mesurée ; défaut : réglage [sync].")
    reference_language: str | None = field(default=None,
                                           description="Langue de la référence (défaut : celle de la piste).")
    target_language: str | None = field(default=None, description="Langue de la cible (défaut : celle de la piste).")
    ocr: Literal["auto", "off"] = field(
        default="auto", description="Pistes image : texte reconnu par l'extension OCR (auto ; inactif sans elle ou si "
                                    "[plugins] ocr_enabled est faux, signalé), sinon empreintes (off).")


@dataclass(frozen=True)
class CuePairItem(Model):
    """Couple de répliques (groupes 1↔2 / 2↔1) : écarts de la cible placée face à la référence (ms)."""

    reference: tuple[int, ...] = field(description="Rangs des répliques de référence.")
    target: tuple[int, ...] = field(description="Rangs des répliques cibles.")
    delta_start_ms: float = field(description="Début de la cible placée moins début de la référence placée.")
    delta_end_ms: float = field(description="Fin de la cible placée moins fin de la référence placée.")
    score: float = field(minimum=0, maximum=1)
    kind: Literal["text", "layout", "group", "image"] = field(
        description="text : texte ; layout : indices neutres (langues différentes, image ↔ texte) ; group : groupe "
                    "1↔2 ou 2↔1 ; image : empreintes des images.")


@dataclass(frozen=True)
class SubtitleCompareResult(Model):
    mode: Literal["free", "calibrated"] = field(
        description="free : mesure libre ; calibrated : couples sous les calibrations données.")
    stream_ref: str = field(description="Sous-titre de référence lu.")
    stream_target: str = field(description="Sous-titre cible lu.")
    method: Literal["text", "ocr", "layout", "image", "correlation"] = field(
        description="text : texte des répliques ; ocr : texte reconnu d'une piste image ; layout : indices neutres "
                    "(langues différentes, image ↔ texte) ; image : empreintes (image ↔ image) ; correlation : "
                    "corrélation de l'activité (repli de la mesure libre, sans couple).")
    calibration: dict[str, Any] = field(
        description="Calibration mesurée (free) ou donnée (calibrated), contrat `sync-calibration`.")
    pairs: tuple[CuePairItem, ...] = field(description="Couples, dans l'ordre de la référence.")
    unmatched_reference: tuple[int, ...] = field(description="Répliques de référence sans couple.")
    unmatched_target: tuple[int, ...] = field(description="Répliques cibles sans couple.")
    removed_reference: tuple[int, ...] = field(
        default=(), description="Répliques de référence que sa calibration ne joue plus (calibrated).")
    removed_target: tuple[int, ...] = field(
        default=(), description="Répliques cibles que la calibration ne joue plus (calibrated).")
    median_delta_ms: float | None = field(default=None,
                                          description="Écart médian des débuts des couples (null sans couple).")
    review_zones: tuple[SyncReviewZone, ...] = field(default=(), description="Jonctions à relire (free).")
    confidence: float | None = field(default=None, omit_none=True, minimum=0, maximum=1,
                                     description="Confiance mesurée (free seulement).")
    cadence_provenance: Literal["none", "explicit", "video", "inferred"] | None = field(
        default=None, omit_none=True, description="Origine du rapport de cadence retenu (free seulement).")
    warnings: tuple[str, ...] = ()


def _pair_items(pairs: Any) -> tuple[CuePairItem, ...]:
    return tuple(CuePairItem(reference=tuple(_rank(cue_id, 0) for cue_id in pair.reference_ids),
                             target=tuple(_rank(cue_id, 0) for cue_id in pair.target_ids),
                             delta_start_ms=pair.delta_start_ms, delta_end_ms=pair.delta_end_ms,
                             score=round(max(0.0, min(1.0, float(pair.score))), 4), kind=pair.kind)
                 for pair in pairs)


def _ranks(cue_ids: Any) -> tuple[int, ...]:
    return tuple(_rank(cue_id, 0) for cue_id in cue_ids)


def _cadence_options(request: SubtitleCompareRequest, ctx: ExecutionContext, cache: PreparationCache) -> Any:
    """Rapports de cadence évalués par la mesure libre (choix du Synchro Studio : conversion des vidéos prioritaire
    ou candidate, refus, rapport imposé)."""
    from core.subtitles.match import CadenceOptions
    from core.workflows.cadence import detect_cadence_from_metadata
    from core.workflows.subtitle_sync_scan import video_cadence_options

    mode = request.cadence
    if mode is None:
        mode = "video" if getattr(ctx.config, "sync_cadence_auto_apply", True) else "candidate"
    fps = (request.cadence_reference_fps, request.cadence_target_fps)
    if (mode == "explicit") != (fps != (None, None)) or (mode == "explicit" and None in fps):
        raise ApiError(ErrorCode.INVALID_REQUEST, "cadence_reference_fps et cadence_target_fps : requis ensemble avec "
                                                  "cadence « explicit », seulement avec elle.")
    if mode == "off":
        return CadenceOptions(refused=True)
    if mode == "explicit":
        try:
            explicit = detect_cadence_from_metadata(fps[0], fps[1])
        except (ValueError, ZeroDivisionError, OverflowError) as exc:
            raise ApiError(ErrorCode.INVALID_REQUEST, f"Cadences illisibles : {exc}") from exc
        if explicit is None:
            raise ApiError(ErrorCode.INVALID_REQUEST, f"Aucune conversion de cadence entre {fps[0]} et {fps[1]}.")
        return CadenceOptions(explicit=explicit)
    log = ctx.events.log
    return video_cadence_options(_video_fps(ctx, request.ref, log, cache), _video_fps(ctx, request.target, log, cache),
                                 auto=mode == "video")


def _compare_streams(request: SubtitleCompareRequest, ctx: ExecutionContext, cache: PreparationCache
                     ) -> tuple[str, str]:
    """Flux comparés : sélecteurs normalisés, contrôlés comme ceux de ``sync.scan --type subtitle`` ; les deux doivent
    être des sous-titres éligibles (texte, PGS, VobSub)."""
    from core.service.ops.sync import known_kind, require_kind, selector_kind
    from core.workflows.subtitle_sync_scan import (
        check_explicit_streams, check_same_selectors, default_sync_streams, normalized_selector, unusable_selector,
    )

    for name in ("stream_ref", "stream_target"):
        reason = unusable_selector(getattr(request, name))
        if reason is not None:
            raise ApiError(ErrorCode.VALIDATION, f"{reason} ({name})")
    stream_ref, stream_target = normalized_selector(request.stream_ref), normalized_selector(request.stream_target)
    check_same_selectors(request.ref, request.target, stream_ref, stream_target)
    require_kind(selector_kind(stream_target), ("subtitle",), str(stream_target), request.target)
    require_kind(selector_kind(stream_ref), ("subtitle",), str(stream_ref), request.ref)
    _open_analysis(ctx, request.ref, request.target)
    ffprobe = ctx.tool("ffprobe")
    given = (stream_ref is not None, stream_target is not None)
    chosen_ref, chosen_target, ref_kind = default_sync_streams(
        ffprobe, request.ref, request.target, stream_ref, stream_target, cancel_event=ctx.cancel.event, cache=cache)
    known = check_explicit_streams(ffprobe, request.ref, request.target, chosen_ref, chosen_target, explicit=given,
                                   cancel_event=ctx.cancel.event, cache=cache)
    require_kind(known_kind(known, "target"), ("subtitle",), chosen_target, request.target)
    ref_kind = known_kind(known, "ref") or ref_kind
    if ref_kind and ref_kind != "subtitle":
        raise ApiError(ErrorCode.VALIDATION, f"Aucune piste de sous-titres de référence dans {request.ref.name}"
                       if not given[0] else
                       f"Flux « {chosen_ref} » de {request.ref.name} : sous-titre attendu pour cette comparaison.")
    return chosen_ref, chosen_target


@operation("sync.subtitle_compare", request=SubtitleCompareRequest, result=SubtitleCompareResult,
           summary="Comparer deux pistes de sous-titres (texte, PGS, VobSub) : mesure libre ou couples sous des "
                   "calibrations données (Synchro Studio).",
           long_running=True, progress=True, errors=_ERRORS)
def sync_subtitle_compare(request: SubtitleCompareRequest, ctx: ExecutionContext) -> SubtitleCompareResult:
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner, SubtitleTrackInfo

    if request.reference_calibration is not None and request.calibration is None:
        raise ApiError(ErrorCode.INVALID_REQUEST, "reference_calibration : seulement avec calibration.")
    calibration = load_calibration(request.calibration) if request.calibration is not None else None
    reference_calibration = (load_calibration(request.reference_calibration, "reference_calibration")
                             if request.reference_calibration is not None else None)
    if calibration is not None and any(value is not None for value in (
            request.cadence, request.cadence_reference_fps, request.cadence_target_fps, request.cadence_method)):
        raise ApiError(ErrorCode.INVALID_REQUEST, "cadence : mesure libre seulement (la calibration porte la sienne).")
    cache = PreparationCache()
    log = ctx.events.log
    reference = SubtitleTrackInfo(language=request.reference_language)
    target = SubtitleTrackInfo(language=request.target_language)
    ctx.events.progress(pct=0.0, stage="lecture")
    with _session(request.ocr, ctx) as session:
        scanner = SubtitleSyncScanner(ctx.tool("ffmpeg"), ctx.tool("ffprobe"), cancel_event=ctx.cancel.event,
                                      ocr=session)
        return _compare(request, ctx, cache, scanner, calibration, reference_calibration, reference, target, log)


def _compare(request: SubtitleCompareRequest, ctx: ExecutionContext, cache: PreparationCache, scanner: Any,
             calibration: Any, reference_calibration: Any, reference: Any, target: Any, log: Any
             ) -> SubtitleCompareResult:
    """Comparaison avec un scanner prêt (session OCR comprise) : mesure libre ou couples sous calibration."""
    from core.subtitles.cues import SubtitleSyncError
    from core.subtitles.match import median_delta_ms
    from core.workflows.subtitle_sync_scan import measurement_warnings, with_cadence_method

    try:
        stream_ref, stream_target = _cancellable_analysis(ctx, lambda: _compare_streams(request, ctx, cache))
        if calibration is not None:
            comparison = _cancellable_analysis(ctx, lambda: scanner.compare(
                request.ref, stream_ref, request.target, stream_target, calibration,
                reference_calibration=reference_calibration, reference=reference, target=target,
                log=lambda message: log("info", message), cache=cache))
        else:
            options = _cadence_options(request, ctx, cache)
            measurement = _cancellable_analysis(ctx, lambda: scanner.measure(
                request.ref, stream_ref, request.target, stream_target, reference=reference, target=target,
                detect_cuts=request.detect_cuts, cadence=options, log=lambda message: log("info", message),
                cache=cache))
    except (SubtitleSyncError, FileNotFoundError) as exc:
        ctx.cancel.raise_if_cancelled()
        raise _subtitle_errors(exc, ctx) from exc
    ctx.events.progress(pct=100.0, stage="appariement")
    if calibration is not None:
        for warning in comparison.warnings:
            log("warning", warning)
        return SubtitleCompareResult(
            mode="calibrated", stream_ref=stream_ref, stream_target=stream_target,
            method=comparison.method, calibration=calibration.to_dict(),
            pairs=_pair_items(comparison.pairs), unmatched_reference=_ranks(comparison.unmatched_reference),
            unmatched_target=_ranks(comparison.unmatched_target),
            removed_reference=_ranks(comparison.removed_reference), removed_target=_ranks(comparison.removed_target),
            median_delta_ms=median_delta_ms(comparison.pairs), warnings=comparison.warnings)
    for message, fields in measurement_warnings(measurement):
        log("warning", message, **fields)
    method = request.cadence_method or getattr(ctx.config, "sync_cadence_audio_method", "auto") or "auto"
    measured = with_cadence_method(measurement.calibration, method)
    return SubtitleCompareResult(
        mode="free", stream_ref=stream_ref, stream_target=stream_target, method=measurement.method,
        calibration=measured.to_dict(), pairs=_pair_items(measurement.pairs),
        unmatched_reference=_ranks(measurement.unmatched_reference),
        unmatched_target=_ranks(measurement.unmatched_target), median_delta_ms=median_delta_ms(measurement.pairs),
        review_zones=tuple(SyncReviewZone(round(float(a), 1), round(float(b), 1))
                           for a, b in measurement.review_ranges_ms()),
        confidence=round(max(0.0, min(1.0, float(measurement.confidence))), 4),
        cadence_provenance=measurement.cadence_provenance, warnings=measurement.warnings)


# ── subtitle.export_images ──────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class SubtitleExportImagesRequest(Model):
    """Images d'une piste PGS / VobSub écrites en PNG (RGBA), une par état d'écran affiché."""

    input: Path = field(description="Fichier .sup / .idx ou média qui contient la piste.")
    output_dir: Path = field(description="Dossier des PNG (créé au besoin).")
    stream: str | None = field(default=None, description="Flux (spécificateur FFmpeg) ; omis : premier PGS / VobSub.")
    force: bool = field(default=False, description="Remplacer des PNG déjà présents (sinon refus avant écriture).")


@dataclass(frozen=True)
class SubtitleImageItem(Model):
    """PNG d'un état d'écran : rang (``id`` de ``subtitle.cues``), instants (ms, axe source), zone visible."""

    id: int = field(description="Rang de l'état d'écran (``id`` de ``subtitle.cues``).", minimum=0)
    start_ms: float = field(description="Début (ms).")
    end_ms: float = field(description="Fin (ms).")
    file: str = field(description="Chemin du PNG écrit.")
    x: int = field(description="Abscisse de l'image dans le plan (px).")
    y: int = field(description="Ordonnée de l'image dans le plan (px).")
    width: int = field(description="Largeur (px).", minimum=1)
    height: int = field(description="Hauteur (px).", minimum=1)


@dataclass(frozen=True)
class SubtitleExportImagesResult(Model):
    stream: str = field(description="Flux lu.")
    codec: str = field(description="Codec FFmpeg de la piste (hdmv_pgs_subtitle, dvd_subtitle).")
    plane: tuple[int, ...] = field(description="Plan (largeur, hauteur) des états d'écran.")
    images: tuple[SubtitleImageItem, ...] = field(description="PNG écrits, dans l'ordre de la piste.")
    warnings: tuple[str, ...] = ()


def _image_name(rank: int) -> str:
    return f"{rank:05d}.png"


@operation("subtitle.export_images", request=SubtitleExportImagesRequest, result=SubtitleExportImagesResult,
           summary="Écrire les images d'une piste PGS / VobSub en PNG (RGBA), une par état d'écran.",
           long_running=True, progress=True, mutating=True,
           errors=(*_ERRORS, ErrorCode.OUTPUT_EXISTS, ErrorCode.BUSY))
def subtitle_export_images(request: SubtitleExportImagesRequest, ctx: ExecutionContext) -> SubtitleExportImagesResult:
    from core.output_commit import OutputBusyError, OutputExistsError, publish_document
    from core.png import png_bytes
    from core.service.errors import ErrorDetail
    from core.subtitles import pgs, vobsub
    from core.subtitles.budget import DecodeBudget
    from core.subtitles.cues import SubtitleSyncError
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner, normalized_selector, unusable_selector

    reason = unusable_selector(request.stream)
    if reason is not None:
        raise ApiError(ErrorCode.VALIDATION, f"{reason} (stream)")
    _open_analysis(ctx, request.input)
    ctx.events.progress(pct=0.0, stage="lecture")
    scanner = SubtitleSyncScanner(ctx.tool("ffmpeg"), ctx.tool("ffprobe"), cancel_event=ctx.cancel.event)
    try:
        track, bitmap = _cancellable_analysis(ctx, lambda: scanner.bitmap_cues(
            request.input, normalized_selector(request.stream), PreparationCache()))
    except (SubtitleSyncError, FileNotFoundError) as exc:
        raise _subtitle_errors(exc, ctx) from exc
    module = pgs if isinstance(bitmap.track, pgs.PgsTrack) else vobsub
    shown = [(cue, state) for cue, state in zip(track.cues, bitmap.track.states)
             if state.key and state.bounds() is not None]
    folder = Path(request.output_dir).expanduser()
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ApiError(ErrorCode.VALIDATION, f"Dossier {folder} inutilisable : {exc}") from exc
    names = [_image_name(_rank(cue.cue_id, position)) for position, (cue, _state) in enumerate(shown)]
    if not request.force:
        taken = [name for name in names if os.path.lexists(folder / name)]  # lien pendant compris
        if taken:
            raise ApiError(ErrorCode.OUTPUT_EXISTS, f"{len(taken)} PNG déjà présent(s) dans {folder} (premier : "
                                                    f"{taken[0]}) ; rien n'est écrit sans « force ».")
    budget = DecodeBudget()
    written: list[SubtitleImageItem] = []
    warnings = list(track.warnings)
    for position, (cue, state) in enumerate(shown):
        if ctx.cancel.cancelled:
            raise ApiError(ErrorCode.CANCELLED, f"Export annulé : {len(written)} PNG écrit(s).",
                           details=[ErrorDetail(f"images[{index}]", item.file) for index, item in enumerate(written)])
        with module.rendered(state, budget=budget) as image:
            if image.rgba is None:
                warnings.append(f"Image {_rank(cue.cue_id, position)} non rendue : aucun PNG.")
                continue
            content, x, y = png_bytes(image.rgba), image.x, image.y
            height, width = image.rgba.shape[:2]
            warnings.extend(image.warnings)
        path = folder / names[position]
        try:
            publish_document(path, content, force=request.force, mode=0o644)
        except OutputExistsError as exc:
            raise ApiError(ErrorCode.OUTPUT_EXISTS, str(exc)) from exc
        except OutputBusyError as exc:
            raise ApiError(ErrorCode.BUSY, str(exc)) from exc
        written.append(SubtitleImageItem(id=_rank(cue.cue_id, position), start_ms=round(float(cue.start_ms), 3),
                                         end_ms=round(float(cue.end_ms), 3), file=str(path), x=x, y=y, width=width,
                                         height=height))
        ctx.events.progress(pct=round(100.0 * (position + 1) / max(1, len(shown)), 1), stage="écriture")
    for warning in dict.fromkeys(warnings):
        ctx.events.log("warning", warning)
    return SubtitleExportImagesResult(stream=str(request.stream or f"0:{bitmap.stream_index}"), codec=bitmap.codec,
                                      plane=tuple(track.canvas or ()), images=tuple(written),
                                      warnings=tuple(dict.fromkeys(warnings)))
