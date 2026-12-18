"""Opérations de synchronisation : analyse du calage (audio ou sous-titres), recalage de sous-titres texte."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from core.bluray import (
    analysis_probe_args, analysis_title, disc_write_conflict, playlist_disc_files, require_bluray_opens,
)
from core.jobs.constants import EXIT_ARGS, EXIT_EXISTS, EXIT_WORKFLOW
from core.jobs.errors import JobError
from core.jobs.options import call_supported
from core.service.context import ExecutionContext
from core.service.documents import publish_request_document
from core.subprocess_utils import ProbeCancelledError, run_probe
from core.service.errors import ApiError, ErrorCode, error_code
from core.service.models import Model, field
from core.service.operations import operation
from core.workflows.audio_sync import AudioSyncError, AudioSyncTrack
from core.workflows.audio_sync_scan import AudioSyncScanner, coherent_sync_accepted, quick_check_enabled
from core.workflows.preparation_cache import PreparationCache
from core.workflows.subtitle_sync import shift_text
from core.workflows.sync_calibration import SyncCalibration
from core.sidecar_output import SidecarConflictError, guard_for


def detect_stream_kind(ffprobe: str, path: Path | str, stream_spec: str | int, default: str = "audio", *,
                       cancel_event: threading.Event | None = None, cache: PreparationCache | None = None) -> str:
    """Nature d'un flux (``audio`` / ``subtitle`` / ``video``) : extension, spécificateur, sinon ffprobe (sonde
    annulable par ``cancel_event`` : l'annulation remonte). ``cache`` : sondes partagées avec la mesure des
    sous-titres (fichier ordinaire : sonde générale et résolution du sélecteur, une seule fois chacune)."""
    path = Path(path)
    # Playlist Blu-ray de plusieurs segments : ValueError remontée (motif du refus), avant tout raccourci.
    analysis_title(path)
    if path.suffix.lower() in {".srt", ".vtt", ".ass", ".ssa", ".sup", ".idx"}:
        return "subtitle"
    # « ? » final (flux facultatif) : accepté par `-map`, refusé par `-select_streams`.
    raw_spec = str(stream_spec).strip().rstrip("?")
    # `-select_streams` attend « 11 » ou « a:1 », pas le « 0:11 » de `-map` ; casse conservée (m:title:…).
    selector = raw_spec[2:] if raw_spec.startswith("0:") else raw_spec
    kind = {"s": "subtitle", "a": "audio", "v": "video", "V": "video"}.get(selector.split(":", 1)[0])
    if kind is not None:  # préfixe de type seulement (« m:title:Stereo » n'est pas un sous-titre)
        return kind
    if cache is not None:  # fichier ou playlist (même entrée FFprobe que l'analyse)
        from core.subtitles.cues import (
            SubtitleSyncError, cached_subtitle_payload, ffprobe_stream_spec, select_stream_probe,
        )

        payload: dict | None = None
        found: list[dict] = []
        try:
            payload = cached_subtitle_payload(path, ffprobe, cancel_event, cache)
        except SubtitleSyncError as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise ProbeCancelledError(str(exc)) from exc
        except Exception:  # nosec B110 — sonde partagée impossible : sonde sélective seule
            payload = None
        try:  # sonde sélective mémorisée (index, type, codec), partagée avec le contrôle des flux
            _answered, found = select_stream_probe(path, ffprobe_stream_spec(raw_spec), ffprobe, cancel_event, cache)
        except SubtitleSyncError as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise ProbeCancelledError(str(exc)) from exc
        except Exception:  # nosec B110
            found = []
        entry: dict | None = found[0] if found else None
        if payload is not None:
            raw = payload.get("streams")
            items: list = raw if isinstance(raw, list) else []
            entry = next((item for item in items if isinstance(item, dict) and entry is not None
                          and str(item.get("index")) == str(entry.get("index"))), None)
        output = str(entry.get("codec_type") or "").lower() if entry is not None else ""
        # Sondes mémorisées seules (réponse, refus ou délai dépassé) : jamais de seconde sonde du même sélecteur.
        return output if output in {"audio", "subtitle", "video"} else default
    try:
        cmd = [str(ffprobe), "-v", "error", "-select_streams", selector,
               "-show_entries", "stream=codec_type", "-of", "json", *analysis_probe_args(path)]
        res = run_probe(cmd, timeout=10, cancel_event=cancel_event)
        streams = json.loads(res.stdout or "{}").get("streams") or []
        output = str(streams[0].get("codec_type", "")).lower() if streams and isinstance(streams[0], dict) else ""
        if output in {"audio", "subtitle", "video"}:
            return output
    except ProbeCancelledError:
        raise
    except Exception:  # nosec B110
        pass
    return default


@dataclass(frozen=True)
class SyncScanRequest(Model):
    """Calage d'une piste cible face à une référence (corrélation acoustique ou sous-titres)."""

    ref: Path = field(description="Fichier de référence.")
    target: Path = field(description="Fichier à caler.")
    stream_ref: str | None = field(
        default=None, description="Flux de référence (spécificateur FFmpeg) ; omis : 0:a:0 (type audio) ; type auto : "
                                  "premier sous-titre d'un .sup / .idx, 0:a:0 d'un média avec audio, sinon premier "
                                  "sous-titre ; type subtitle : sous-titre de la langue de la cible (de sa nature "
                                  "d'abord : texte ou image), puis premier sous-titre, sinon premier audio.")
    stream_target: str | None = field(
        default=None, description="Flux cible (spécificateur FFmpeg) ; omis : 0:a:0 (type audio) ; type auto : comme "
                                  "la référence ; type subtitle : premier sous-titre texte, sinon premier PGS / "
                                  "VobSub.")
    type: Literal["auto", "audio", "subtitle"] = field(default="auto", description="Nature de l'analyse.")
    detect_cuts: bool = field(default=False, description="Détecter coupures et ruptures (multi-segments).")
    drift_threshold_ms: int = field(default=25, description="Seuil de dérive d'une coupure (ms).")
    quick_sync_check: bool | None = field(default=None, description="Synchro rapide ; défaut : réglage [sync].")
    reject_coherent_sync: bool = field(default=False,
                                       description="Refuser une synchro cohérente en partie non vérifiée.")
    cadence_auto: bool | None = field(default=None, description="Conversion de cadence ; défaut : réglage [sync].")
    cadence_method: Literal["auto", "atempo", "asetrate"] | None = None
    output_json: Path | None = field(default=None, description="Écrire aussi la calibration dans ce fichier.")
    ocr: Literal["auto", "off"] = field(
        default="auto", description="Sous-titres image : texte reconnu par l'extension OCR (auto ; inactif sans elle ou "
                                    "si [plugins] ocr_enabled est faux, signalé), sinon empreintes (off).")


@dataclass(frozen=True)
class SyncReviewZone(Model):
    """Zone à relire (axe de sortie, ms)."""

    start_ms: float
    end_ms: float


@dataclass(frozen=True)
class SubtitleMatchResult(Model):
    """Appariement des répliques d'une mesure sous-titre ↔ sous-titre."""

    method: Literal["text", "ocr", "layout", "image", "correlation"] = field(
        description="text : texte des répliques ; ocr : texte reconnu d'une piste image ; layout : indices neutres "
                    "(langues différentes, image ↔ texte) ; image : empreintes (image ↔ image) ; correlation : "
                    "corrélation de l'activité (repli).")
    pairs: int = field(description="Couples de répliques retenus.", minimum=0)
    median_delta_ms: float | None = field(description="Écart médian des débuts sous la calibration (null sans couple).")
    review_zones: tuple[SyncReviewZone, ...] = field(description="Jonctions sans position sûre, à relire.")
    confidence: float = field(description="Confiance mesurée (0–1).", minimum=0, maximum=1)
    cadence_provenance: Literal["none", "explicit", "video", "inferred"] = field(
        description="Origine du rapport de cadence retenu.")

    @classmethod
    def of(cls, measurement: Any) -> SubtitleMatchResult:
        from core.subtitles.match import median_delta_ms

        return cls(method=measurement.method, pairs=len(measurement.pairs),
                   median_delta_ms=median_delta_ms(measurement.pairs),
                   review_zones=tuple(SyncReviewZone(round(float(a), 1), round(float(b), 1))
                                      for a, b in measurement.review_ranges_ms()),
                   confidence=round(max(0.0, min(1.0, float(measurement.confidence))), 4),
                   cadence_provenance=measurement.cadence_provenance)


@dataclass(frozen=True)
class SyncScanResult(Model):
    calibration: dict[str, Any] = field(description="Calibration (contrat `sync-calibration`).")
    subtitle_match: SubtitleMatchResult | None = field(
        default=None, omit_none=True,
        description="Appariement des répliques (sous-titre ↔ sous-titre seulement ; omis sinon).")


@dataclass(frozen=True)
class ShiftSubtitlesRequest(Model):
    """Recalage d'un fichier de sous-titres : texte (SRT, ASS, WebVTT : même format), ``.sup`` (→ ``.sup``) ou piste
    image d'un média ou d'un ``.idx`` (→ ``.mks``)."""

    input: Path
    output: Path
    offset_ms: float | None = field(default=None, description="Décalage linéaire (ms).")
    calibration: Path | None = field(default=None, description="Calibration JSON (coupures, cadence).")
    stream: str | None = field(default=None, description="Flux d'un média ou d'un .idx (spécificateur FFmpeg) ; "
                                                         "omis : premier sous-titre image.")
    force: bool = False


@dataclass(frozen=True)
class ShiftSubtitlesResult(Model):
    output: str


_SELECTOR_KINDS = {"a": "audio", "s": "subtitle", "v": "video", "V": "video", "t": "attachment", "d": "data"}


def selector_kind(selector: str | None) -> str:
    """Type imposé par le préfixe du sélecteur (``0:v:0``, ``s:1``), vrai sans aucune sonde ; ``""`` sinon."""
    return _SELECTOR_KINDS.get(str(selector).removeprefix("0:").split(":", 1)[0], "") if selector is not None else ""


def known_kind(known: dict[str, dict | None], side: str) -> str:
    """Type du flux établi par le contrôle des flux (``codec_type`` de la sonde, pièce jointe comprise), ``""``
    sinon."""
    item = known.get(side)
    return str(item.get("codec_type") or "") if item is not None else ""


_KIND_LABELS = {"audio": "audio", "subtitle": "sous-titre", "video": "vidéo", "attachment": "pièce jointe",
                "data": "données"}


def require_kind(kind: str, allowed: tuple[str, ...], selector: str, path: Path) -> None:
    """Flux de nature connue (``kind`` non vide) que la mesure ne sait pas lire → ``validation`` (diagnostic explicite
    plutôt que l'échec de FFmpeg)."""
    if kind and kind not in allowed:
        expected = " ou ".join(_KIND_LABELS[item] for item in allowed)
        raise ApiError(ErrorCode.VALIDATION, f"Flux « {selector} » de {Path(path).name} : {_KIND_LABELS.get(kind, kind)}, "
                                             f"{expected} attendu pour cette analyse.")


def _audio_scanner(request: SyncScanRequest, ctx: ExecutionContext) -> Any:
    return AudioSyncScanner(ctx.tool("ffmpeg"), ctx.tool("ffprobe"), cancel_event=ctx.cancel.event,
                            quick_check=quick_check_enabled(request, ctx.config),
                            accept_coherent=coherent_sync_accepted(request))


@operation("sync.scan", request=SyncScanRequest, result=SyncScanResult,
           summary="Analyser le calage d'une piste (audio ou sous-titres) face à une référence.",
           long_running=True, mutating=True,
           errors=(ErrorCode.TOOL_MISSING, ErrorCode.VALIDATION, ErrorCode.WORKFLOW_FAILED, ErrorCode.CANCELLED))
def sync_scan(request: SyncScanRequest, ctx: ExecutionContext) -> SyncScanResult:
    from core.workflows.subtitle_sync_scan import normalized_selector, unusable_selector

    for name in ("stream_ref", "stream_target"):
        # Sélecteur fourni mais vide (jamais confondu avec un champ omis), ou lu autrement par FFmpeg et FFprobe.
        reason = unusable_selector(getattr(request, name))
        if reason is not None:
            raise ApiError(ErrorCode.VALIDATION, f"{reason} ({name})")
    # Une seule écriture du sélecteur pour le contrôle, la sonde et la lecture (espaces, index nu préfixé).
    request = replace(request, stream_ref=normalized_selector(request.stream_ref),
                      stream_target=normalized_selector(request.stream_target))
    # Même flux évident d'un même fichier (fichier texte, sélecteurs égaux une fois normalisés) : refus avant toute
    # sonde, playlists comprises (types audio et auto : sélecteurs par défaut « 0:a:0 »).
    from core.workflows.subtitle_sync_scan import StreamSelectionError, check_same_selectors

    default = None if request.type == "subtitle" else "0:a:0"
    try:
        check_same_selectors(request.ref, request.target, request.stream_ref or default,
                             request.stream_target or default)
    except StreamSelectionError as exc:
        raise ApiError(ErrorCode.VALIDATION, str(exc)) from exc
    # Type imposé par le préfixe d'un sélecteur donné : contrôlé avant toute sonde (aucune ne peut le contredire).
    allowed_target = {"audio": ("audio",), "subtitle": ("subtitle",)}.get(request.type, ("audio", "subtitle"))
    require_kind(selector_kind(request.stream_target), allowed_target, str(request.stream_target), request.target)
    target_prefix = selector_kind(request.stream_target)
    allowed_ref = ("audio",) if request.type == "audio" or target_prefix == "audio" else ("audio", "subtitle")
    require_kind(selector_kind(request.stream_ref), allowed_ref, str(request.stream_ref), request.ref)
    # Playlist Blu-ray non analysable : refus explicite avant toute sonde (motif transmis tel quel).
    for source in (request.ref, request.target):
        try:
            analysis_title(source)
            require_bluray_opens(ctx.tool("ffprobe"), source, cancel_event=ctx.cancel.event)
        except ValueError as exc:
            raise AudioSyncError(str(exc)) from exc
    # Calibration réservée avant l'analyse : jamais sur la référence, la cible (fichiers du disque d'une playlist
    # compris : MPLS, CLPI, clips, index, copies BACKUP) ni le document de la requête.
    guard = guard_for(ctx, sources=(request.ref, request.target,
                                    *playlist_disc_files(request.ref), *playlist_disc_files(request.target)))
    if request.output_json is not None:
        conflict = disc_write_conflict(request.output_json, (request.ref, request.target))
        if conflict is not None:
            raise SidecarConflictError(f"calibration écrite : {conflict}")
    if request.output_json is not None:
        guard.claim(request.output_json, "calibration écrite")
    ffprobe, ffmpeg = ctx.tool("ffprobe"), ctx.tool("ffmpeg")
    probe_cache = PreparationCache()  # sondes partagées par le choix des flux et la mesure des sous-titres
    port = ctx.port("detect_stream_kind", detect_stream_kind)

    def detect(*args: Any, default: str) -> str:  # jeton transmis à toute fonction qui l'accepte (port CLI compris)
        return str(call_supported(port, *args, default=default, cancel_event=ctx.cancel.event, cache=probe_cache))

    def check_streams(ref_selector: str, target_selector: str, explicit: tuple[bool, bool]) -> dict[str, dict | None]:
        """Sélecteurs donnés : flux absent ou sous-titre non éligible ; même fichier : flux effectifs établis et
        distincts → sinon ``validation``. Rend les flux établis par la sonde."""
        from core.workflows.subtitle_sync_scan import StreamSelectionError, check_explicit_streams

        try:
            return check_explicit_streams(ffprobe, request.ref, request.target, ref_selector, target_selector,
                                          explicit=explicit, cancel_event=ctx.cancel.event, cache=probe_cache)
        except StreamSelectionError as exc:
            raise ApiError(ErrorCode.VALIDATION, str(exc)) from exc

    given = (request.stream_ref is not None, request.stream_target is not None)

    log = ctx.events.log
    stream_ref, stream_target = request.stream_ref, request.stream_target
    if request.type == "auto":
        from core.workflows.subtitle_sync_scan import auto_sync_stream

        # Sélecteur omis : résolu par fichier (sous-titres autonomes → sous-titre ; média avec audio → « 0:a:0 »,
        # historique ; sans audio → premier sous-titre éligible), jamais « audio » conclu sur un défaut.
        from core.workflows.subtitle_sync_scan import NoEligibleStreamError

        try:
            if stream_target is None:
                stream_target = auto_sync_stream(ffprobe, request.target, cancel_event=ctx.cancel.event,
                                                 cache=probe_cache)
            if stream_ref is None:
                stream_ref = auto_sync_stream(ffprobe, request.ref, cancel_event=ctx.cancel.event, cache=probe_cache)
        except NoEligibleStreamError as exc:
            raise ApiError(ErrorCode.VALIDATION, str(exc)) from exc
        # Sélecteurs donnés établis par la sonde (sinon refus ou arrêt) ; défaut « 0:a:0 » : historique, la mesure
        # tranche ; même fichier : flux effectifs établis et distincts. Type d'un flux établi : celui de la sonde,
        # sinon détection.
        known = check_streams(stream_ref, stream_target, given)
        tgt_kind = known_kind(known, "target") or detect(ffprobe, request.target, stream_target, default="audio")
        ref_kind = known_kind(known, "ref") or detect(ffprobe, request.ref, stream_ref, default="audio")
        # Cible audio : référence audio seule ; cible sous-titre : référence audio ou sous-titre ; jamais de vidéo.
        require_kind(tgt_kind, ("audio", "subtitle"), stream_target, request.target)
        require_kind(ref_kind, ("audio",) if tgt_kind == "audio" else ("audio", "subtitle"), stream_ref, request.ref)
    elif request.type == "subtitle":
        tgt_kind = ref_kind = ""
        # Sélecteur omis : sous-titre texte éligible (cible), même langue d'abord (référence), sinon audio ;
        # sélecteurs donnés : nature de la référence lue dans les sondes partagées avec la mesure.
        from core.workflows.subtitle_sync_scan import (
            NoEligibleStreamError, StreamSelectionError, SubtitleSyncError, default_sync_streams,
        )

        choose = ctx.port("sync_streams", default_sync_streams)
        omitted = stream_ref is None or stream_target is None
        try:
            stream_ref, stream_target, ref_kind = call_supported(
                choose, ffprobe, request.ref, request.target, stream_ref, stream_target,
                cancel_event=ctx.cancel.event, cache=probe_cache)
        except SubtitleSyncError as exc:
            ctx.cancel.raise_if_cancelled()
            if isinstance(exc, (StreamSelectionError, NoEligibleStreamError)):
                raise ApiError(ErrorCode.VALIDATION, str(exc)) from exc
            if omitted:
                raise  # sonde impossible : échec de l'analyse, pas une requête à corriger
            ref_kind = ""  # sélecteurs explicites : la lecture tranche (diagnostic de la mesure)
        assert stream_ref is not None and stream_target is not None
        known = check_streams(stream_ref, stream_target, given)
        tgt_kind = "subtitle"
        # Nature établie par le contrôle d'abord (jamais contredite), puis choix des flux, puis détection.
        ref_kind = known_kind(known, "ref") or ref_kind or detect(ffprobe, request.ref, stream_ref, default="subtitle")
        require_kind(known_kind(known, "target"), ("subtitle",), stream_target, request.target)
        require_kind(ref_kind, ("audio", "subtitle"), stream_ref, request.ref)
    else:
        stream_ref, stream_target = stream_ref or "0:a:0", stream_target or "0:a:0"
        known = check_streams(stream_ref, stream_target, given)  # sélecteurs donnés ; même fichier : flux distincts
        require_kind(known_kind(known, "target"), ("audio",), stream_target, request.target)
        require_kind(known_kind(known, "ref"), ("audio",), stream_ref, request.ref)
        tgt_kind = ref_kind = "audio"
    assert stream_ref is not None and stream_target is not None

    cadence_auto = request.cadence_auto
    if cadence_auto is None:
        cadence_auto = getattr(ctx.config, "sync_cadence_auto_apply", True)
    cadence_method = request.cadence_method or getattr(ctx.config, "sync_cadence_audio_method", "auto") or "auto"
    subtitle_match: SubtitleMatchResult | None = None
    if tgt_kind == "subtitle":
        from core.subtitles.cues import IMAGE_SUBTITLES_UNSUPPORTED
        from core.workflows.subtitle_sync_scan import (
            SubtitleSyncError, SubtitleSyncScanner, measurement_warnings, video_cadence_options, with_cadence_method,
        )
        from core.workflows.sync_ownership import NOT_ELIGIBLE_SENTENCE

        is_ref_sub = ref_kind == "subtitle"
        cadence = None
        if is_ref_sub:
            cadence = video_cadence_options(_video_fps(ctx, request.ref, log, probe_cache),
                                            _video_fps(ctx, request.target, log, probe_cache),
                                            auto=bool(cadence_auto))
        from core.ocr.engine import installed_engine_factory, ocr_session

        session = ocr_session(request.ocr, enabled=bool(getattr(ctx.config, "ocr_enabled", True)),
                              factory=ctx.port("ocr_engine", installed_engine_factory()))
        try:
            measurement = _cancellable_analysis(ctx, lambda: SubtitleSyncScanner(
                ffmpeg, ffprobe, cancel_event=ctx.cancel.event, ocr=session).measure(
                request.ref, stream_ref, request.target, stream_target, is_ref_sub=is_ref_sub,
                detect_cuts=request.detect_cuts if is_ref_sub else False, cadence=cadence,
                accept_review=coherent_sync_accepted(request), log=lambda message: log("info", message),
                cache=probe_cache))
        except SubtitleSyncError as exc:
            from core.subtitles.cues import MissingStreamError

            if str(exc) == IMAGE_SUBTITLES_UNSUPPORTED:
                raise ApiError(ErrorCode.VALIDATION, NOT_ELIGIBLE_SENTENCE) from exc
            if isinstance(exc, MissingStreamError):  # absence établie à la lecture : même code qu'au contrôle
                raise ApiError(ErrorCode.VALIDATION, str(exc)) from exc
            raise
        finally:
            if session is not None:
                session.close()
        for message, fields in measurement_warnings(measurement):
            log("warning", message, **fields)
        result = with_cadence_method(measurement.calibration, cadence_method)
        if measurement.method != "acoustic":
            subtitle_match = SubtitleMatchResult.of(measurement)
    else:
        cadence_mismatch = None
        if cadence_auto:
            try:
                from core.inspector import FileInspector
                from core.workflows.cadence import detect_cadence_from_metadata

                inspector = FileInspector(ffprobe_bin=ffprobe, mediainfo_bin=ctx.tool("mediainfo"),
                                          cancel_event=ctx.cancel.event, ffmpeg_bin=ctx.tool("ffmpeg"),
                                          dovi_tool_bin=ctx.tool("dovi_tool"))
                ref_info = inspector.inspect(request.ref)
                tgt_info = inspector.inspect(request.target)
                ref_fps = next((v.frame_rate for v in ref_info.video_tracks if v.frame_rate), None)
                tgt_fps = next((v.frame_rate for v in tgt_info.video_tracks if v.frame_rate), None)
                if ref_fps and tgt_fps:
                    cadence_mismatch = detect_cadence_from_metadata(ref_fps, tgt_fps)
                    if cadence_mismatch:
                        log("info", f"Différence de cadence détectée ({ref_fps} vs {tgt_fps}) : "
                                    f"{cadence_mismatch.description} — méthode audio : {cadence_method}")
            except Exception as exc:
                if error_code(exc) is ErrorCode.CANCELLED:
                    raise  # annulation : jamais avalée par l'avertissement « cadences »
                log("warning", f"Impossible d'analyser les cadences vidéo : {exc}")
        make_scanner = ctx.port("audio_scanner", lambda: _audio_scanner(request, ctx))
        result = _cancellable_analysis(ctx, lambda: make_scanner().scan(
            AudioSyncTrack(request.ref, stream_ref),
            AudioSyncTrack(request.target, stream_target),
            detect_cuts=request.detect_cuts,
            drift_threshold_ms=request.drift_threshold_ms,
            cadence_mismatch=cadence_mismatch,
            cadence_audio_method=cadence_method,
            acoustic_cadence=bool(cadence_auto),
            log=lambda message: log("info", message),
            warn=lambda message, **fields: log("warning", message, **fields),
        ))
    calibration = result.to_dict()
    if request.output_json is not None:
        guard.write_text(Path(request.output_json),
                         json.dumps(calibration, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        ctx.events.artifact("calibration", str(request.output_json))
    return SyncScanResult(calibration=calibration, subtitle_match=subtitle_match)


def _video_fps(ctx: ExecutionContext, path: Path, log: Any, cache: Any = None) -> Any:
    """Cadence de la première vidéo d'un fichier, lue dans la sonde partagée avec la mesure (``None`` : fichier de
    sous-titres, aucune vidéo, sonde impossible — avertissement ; l'annulation remonte)."""
    from core.subtitles.cues import IMAGE_FILE_SUFFIXES, TEXT_FILE_SUFFIXES, cached_subtitle_payload

    if Path(path).suffix.lower() in TEXT_FILE_SUFFIXES | IMAGE_FILE_SUFFIXES:
        return None
    inspect = ctx.ports.get("video_fps")
    try:
        if inspect is not None:
            return inspect(path)
        payload = cached_subtitle_payload(Path(path), ctx.tool("ffprobe"), ctx.cancel.event, cache)
        for stream in payload.get("streams") or ():
            disposition = stream.get("disposition") if isinstance(stream, dict) else None
            if (not isinstance(stream, dict) or stream.get("codec_type") != "video"
                    or (isinstance(disposition, dict) and disposition.get("attached_pic"))):
                continue
            # Même règle que l'inspection (`FileInspector`) : cadence moyenne, sinon nominale.
            rate = stream.get("avg_frame_rate") or stream.get("r_frame_rate")
            if rate not in (None, "0/0", "0"):
                return rate
        return None
    except Exception as exc:
        if error_code(exc) is ErrorCode.CANCELLED or ctx.cancel.event.is_set():
            ctx.cancel.raise_if_cancelled()
            raise
        log("warning", f"Impossible d'analyser la cadence vidéo de {Path(path).name} : {exc}")
        return None


def _cancellable_analysis(ctx: ExecutionContext, analyse: Any) -> Any:
    """Analyse de synchro sous le jeton : interrompue par lui (``AudioSyncError`` / ``SubtitleSyncError``) →
    annulation ; revenue malgré lui → annulation aussi (rien n'est écrit, jamais « succeeded »)."""
    try:
        result = analyse()
    except Exception:
        ctx.cancel.raise_if_cancelled()
        raise
    ctx.cancel.raise_if_cancelled()
    return result


@operation("sync.shift_subtitles", request=ShiftSubtitlesRequest, result=ShiftSubtitlesResult,
           summary="Recaler des sous-titres texte ou image (décalage ou calibration).", mutating=True,
           errors=(ErrorCode.INVALID_REQUEST, ErrorCode.OUTPUT_EXISTS, ErrorCode.WORKFLOW_FAILED))
def sync_shift_subtitles(request: ShiftSubtitlesRequest, ctx: ExecutionContext) -> ShiftSubtitlesResult:
    if (request.offset_ms is None) == (request.calibration is None):
        raise JobError("Indiquer soit offset_ms, soit calibration.", 2)
    if request.output.exists() and not request.force:
        raise JobError(str(request.output), EXIT_EXISTS)
    calibration = (SyncCalibration.from_dict(json.loads(Path(request.calibration).read_text(encoding="utf-8-sig")))
                   if request.calibration is not None else SyncCalibration.linear(float(request.offset_ms or 0.0)))
    from core.subtitles.cues import TEXT_FILE_SUFFIXES

    text = Path(request.input).suffix.lower() in TEXT_FILE_SUFFIXES
    _check_shift_output(request, text)
    if not text:
        return _shift_bitmap_subtitles(request, calibration, ctx)
    if request.stream is not None:
        raise JobError("--stream : réservé à un média ou à un .idx (sous-titres image).", EXIT_ARGS)
    with Path(request.input).open(encoding="utf-8-sig", newline="") as stream:
        shifted = shift_text(stream.read(), calibration, suffix=Path(request.input).suffix)
    # Destination réservée jusqu'à la publication : sans force, jamais d'écrasement, même concurrent.
    publish_request_document(request.output, shifted.encode("utf-8"), force=request.force,
                             exists_message=str(request.output))
    ctx.events.artifact("subtitles", str(request.output))
    return ShiftSubtitlesResult(output=str(request.output))


def _check_shift_output(request: ShiftSubtitlesRequest, text: bool) -> None:
    """Sortie du format de l'entrée (texte : même extension, ASS / SSA ensemble ; ``.sup`` → ``.sup`` ; piste image
    d'un média ou d'un ``.idx`` → ``.mks``), distincte de chaque fichier lu (paire ``.idx`` / ``.sub``,
    calibration ; liens compris)."""
    from core.subtitles.sources import source_files
    from core.workflows.common.path_safety import same_filesystem_target

    source, output = Path(request.input), Path(request.output).expanduser()
    suffix = source.suffix.lower()
    if text:
        allowed = {".ass", ".ssa"} if suffix in {".ass", ".ssa"} else {suffix}
    else:
        allowed = {".sup"} if suffix == ".sup" else {".mks"}
    if output.suffix.lower() not in allowed:
        raise JobError(f"Sortie {' ou '.join(sorted(allowed))} attendue pour {source.name}.", EXIT_ARGS)
    protected = [*(source_files(source) if not text else (source,)),
                 *((Path(request.calibration),) if request.calibration is not None else ())]
    if any(same_filesystem_target(Path(item), output) for item in protected):
        raise JobError("La sortie doit être distincte des fichiers lus.", EXIT_ARGS)


def _shift_bitmap_subtitles(request: ShiftSubtitlesRequest, calibration: SyncCalibration,
                            ctx: ExecutionContext) -> ShiftSubtitlesResult:
    """Piste image recalée (sortie contrôlée par :func:`_check_shift_output`) ; calibration sur l'axe source de la
    piste, instants relatifs au départ du média rendus avant tout écrêtage."""
    import tempfile

    from core.service.documents import publish_request_file
    from core.subtitles.bitmap_artifact import write_retimed_bitmap
    from core.subtitles.cues import SubtitleSyncError

    source, output = Path(request.input), Path(request.output).expanduser()
    wanted = output.suffix.lower()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".muxiveo-shift-") as work:
        candidate = Path(work) / f"shifted{wanted}"
        try:
            artifact = write_retimed_bitmap(source, request.stream, calibration, candidate, ffmpeg=ctx.tool("ffmpeg"),
                                            ffprobe=ctx.tool("ffprobe"), cancel_event=ctx.cancel.event,
                                            check=ctx.cancel.raise_if_cancelled,
                                            keep_origin=True)
        except SubtitleSyncError as exc:
            ctx.cancel.raise_if_cancelled()
            raise JobError(str(exc), EXIT_WORKFLOW) from exc
        for warning in artifact.warnings:
            ctx.events.warning(warning)
        if artifact.path is None:
            raise JobError("Le recalage retire toutes les images du sous-titre : rien à écrire.", EXIT_WORKFLOW)
        ctx.cancel.raise_if_cancelled()
        publish_request_file(candidate, output, force=request.force, exists_message=str(output))
    ctx.events.artifact("subtitles", str(output))
    return ShiftSubtitlesResult(output=str(output))


@dataclass(frozen=True)
class WaveformRequest(Model):
    """Forme d'onde d'une piste audio sur une plage (pics d'amplitude), pour un client graphique."""

    source: Path = field(description="Fichier source.")
    stream: str = field(default="0:a:0", description="Flux : index ffprobe (« 3 ») ou spécificateur (« 0:a:1 »).")
    start_s: float = field(default=0.0, minimum=0, description="Début de la plage (s).")
    duration_s: float = field(default=60.0, minimum=0.1, maximum=3600, description="Durée de la plage (s).")
    resolution_ms: int = field(default=10, minimum=1, maximum=1000, description="Largeur d'une tranche (ms).")


@dataclass(frozen=True)
class WaveformResult(Model):
    start_s: float
    resolution_ms: int
    peaks: tuple[float, ...] = field(default=(), description="Pic d'amplitude (0–1) de chaque tranche.")


@operation("sync.waveform", request=WaveformRequest, result=WaveformResult,
           summary="Forme d'onde d'une piste audio sur une plage (pics par tranche), données du Synchro Studio.",
           long_running=True, errors=(ErrorCode.TOOL_MISSING, ErrorCode.WORKFLOW_FAILED, ErrorCode.CANCELLED))
def sync_waveform(request: WaveformRequest, ctx: ExecutionContext) -> WaveformResult:
    from core.service.errors import ApiError
    from core.subprocess_utils import ProbeCancelledError
    from core.workflows.sync_waveform import WaveformError, track_peaks

    try:
        require_bluray_opens(ctx.tool("ffprobe"), request.source, cancel_event=ctx.cancel.event)
    except ValueError as exc:
        raise JobError(f"Forme d'onde impossible : {exc}", 6) from exc
    try:
        peaks = track_peaks(ctx.tool("ffmpeg"), request.source, request.stream, start_s=request.start_s,
                            duration_s=request.duration_s, resolution_ms=request.resolution_ms,
                            cancel=ctx.cancel.event, ffprobe=ctx.tool("ffprobe"))
    except ProbeCancelledError as exc:
        raise ApiError(ErrorCode.CANCELLED, "Forme d'onde annulée.") from exc
    except (WaveformError, OSError) as exc:
        raise JobError(f"Forme d'onde impossible : {exc}", 6) from exc
    return WaveformResult(start_s=request.start_s, resolution_ms=request.resolution_ms,
                          peaks=tuple(round(float(value), 4) for value in peaks))
