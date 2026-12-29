"""Opération d'extraction : pistes, couches Dolby Vision / HDR10+ et pièces jointes d'une source."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from core.inspector import FileInspector
from core.jobs.constants import EXIT_ARGS, EXIT_VALIDATION
from core.jobs.errors import JobError
from core.jobs.extract import (
    ExtractionPlan,
    ExtractTools,
    check_outputs,
    default_output_dir,
    extract,
    plan_all,
    plan_attachment,
    needs_single_pass,
    plan_track,
    prepare_bluray_extraction,
    required_tools,
    skip_reasons,
    tool_runner,
)
from core.jobs.schema import subtitle_edits_schema
from core.service.context import ExecutionContext
from core.service.errors import ApiError, ErrorCode
from core.service.models import Model, field, list_of
from core.service.operations import operation
from core.subtitles.cue_edits import CueEditError, CueEdits


@dataclass(frozen=True)
class ExtractItem(Model):
    """Élément à extraire : une piste (et l'une de ses couches) ou une pièce jointe."""

    track: str | None = field(default=None, description="Piste : index ffprobe (\"3\") ou nature et rang "
                                                         "(\"v:0\", \"a:1\", \"s:0\").")
    layer: Literal["stream", "el", "bl", "rpu", "hdr10plus"] = field(
        default="stream", description="Couche d'une piste vidéo HEVC : flux, EL / BL (Dolby Vision profil 7), "
                                      "RPU, HDR10+.")
    attachment: str | None = field(default=None, description="Pièce jointe : rang (`inspect`) ou nom de fichier.")
    output: Path | None = field(default=None, description="Fichier de sortie (défaut : nom proposé, output_dir).")
    ocr_corrections: dict[str, str] = field(
        default_factory=dict, description="Relecture de la conversion OCR de cette piste (`subtitle_convert`) : clé "
                                          "d'image → texte (lignes séparées par \\n ; vide : réplique supprimée).")
    subtitle_edits: dict[str, Any] | None = field(
        default=None, schema=subtitle_edits_schema(),
        description="Retouches des répliques d'un sous-titre texte, PGS ou VobSub (`tracks[].subtitle_edits` d'un job), "
                    "appliquées avant l'écriture.")


@dataclass(frozen=True)
class ExtractRequest(Model):
    """Extraction de pistes, couches HDR ou pièces jointes d'une source vers des fichiers autonomes."""

    source: Path = field(description="Fichier source.")
    items: tuple[ExtractItem, ...] = field(default=(), description="Éléments à extraire (exclusif avec all).")
    all: bool = field(default=False, description="Toutes les pistes extractibles et toutes les pièces jointes.")
    output_dir: Path | None = field(default=None, description="Dossier des sorties (défaut : celui de la source).")
    container: bool = field(default=False, description="Pistes en Matroska (.mkv / .mka / .mks) au lieu du flux "
                                                       "élémentaire.")
    force: bool = field(default=False, description="Remplacer les sorties existantes.")
    dry_run: bool = field(default=False, description="Lister les sorties prévues sans rien extraire.")
    subtitle_convert: Literal["srt"] | None = field(
        default=None, description="Sous-titres image (PGS, VobSub) convertis en SRT par OCR (extension mvo-ocr) ; "
                                  "piste désignée non image : refus.")


@dataclass(frozen=True)
class ExtractOutput(Model):
    """Sortie d'un élément extrait (ou prévu, ``dry_run``)."""

    kind: Literal["video", "audio", "subtitle", "attachment"]
    stream_index: int = field(description="Index ffprobe du flux.")
    layer: Literal["stream", "el", "bl", "rpu", "hdr10plus"] = field()
    attachment: int | None = field(description="Rang de la pièce jointe Matroska ; null pour une piste.")
    format: str = field(description="Format écrit (libellé), type MIME d'une pièce jointe.")
    name: str = field(description="Nom proposé.")
    path: str = field()


@dataclass(frozen=True)
class ExtractResult(Model):
    outputs: tuple[dict[str, Any], ...] = field(
        default=(), description="Une entrée par élément : nature, piste, couche, format, chemin.",
        schema=list_of(ExtractOutput))
    dry_run: bool = False


def _plans(request: ExtractRequest, info: Any) -> list[tuple[ExtractionPlan, Path | None]]:
    if request.all == bool(request.items):
        raise ApiError(ErrorCode.INVALID_REQUEST, "Extraction : indiquer `items` ou `all`, pas les deux.")
    if request.all:
        return [(plan, None) for plan in plan_all(info, container=request.container,
                                                  convert=request.subtitle_convert)]
    plans: list[tuple[ExtractionPlan, Path | None]] = []
    for position, item in enumerate(request.items):
        if (item.track is None) == (item.attachment is None):
            raise ApiError(ErrorCode.INVALID_REQUEST, f"items[{position}] : `track` ou `attachment`, un seul.")
        if item.attachment is not None:
            if item.layer != "stream":
                raise ApiError(ErrorCode.INVALID_REQUEST, f"items[{position}] : `layer` réservé aux pistes.")
            if request.subtitle_convert is not None:
                raise ApiError(ErrorCode.INVALID_REQUEST,
                               f"items[{position}] : `subtitle_convert` réservé aux sous-titres image.")
            if item.ocr_corrections:
                raise ApiError(ErrorCode.INVALID_REQUEST,
                               f"items[{position}] : `ocr_corrections` réservé aux sous-titres image.")
            if item.subtitle_edits is not None:
                raise ApiError(ErrorCode.INVALID_REQUEST, f"items[{position}] : `subtitle_edits` réservé aux "
                                                          "sous-titres.")
            plans.append((plan_attachment(info, item.attachment), item.output))
        else:
            if item.track is None:
                raise ApiError(ErrorCode.INVALID_REQUEST, f"items[{position}] : `track` ou `attachment` attendu.")
            try:
                edits = CueEdits.from_dict(item.subtitle_edits) if item.subtitle_edits is not None else None
            except CueEditError as exc:
                raise ApiError(ErrorCode.INVALID_REQUEST, f"items[{position}].subtitle_edits : {exc}") from exc
            plans.append((plan_track(info, item.track, layer=item.layer, container=request.container,
                                     convert=request.subtitle_convert, corrections=item.ocr_corrections, edits=edits),
                          item.output))
    return plans


def _ocr_session(info: Any, plans: list[ExtractionPlan], ctx: ExecutionContext) -> Any:
    """Session OCR d'une demande qui convertit des pistes image (sinon ``None``) : moteur et modèle de chaque langue
    vérifiés avant toute extraction (refus explicite, jamais une copie à la place)."""
    if not any(plan.ocr for plan in plans):
        return None
    from core.lang_tags import language_key
    from core.ocr.engine import OcrSession, OcrUnavailable, installed_engine_factory

    session = OcrSession(ctx.port("ocr_engine", installed_engine_factory()))
    try:
        engine = session.engine()
        for plan in plans:
            if plan.ocr:
                language = language_key(plan.language)
                if not language or engine.model(language) is None:
                    raise OcrUnavailable(f"langue « {language or 'und'} » sans modèle OCR (piste {plan.stream_index})")
    except OcrUnavailable as exc:
        session.close()
        raise JobError(f"Conversion OCR impossible : {exc.reason}.", EXIT_VALIDATION) from exc
    except BaseException:
        session.close()
        raise
    return session


@operation(
    "media.extract",
    queue="job", request=ExtractRequest,
    result=ExtractResult,
    summary="Extraire des pistes (flux élémentaire ou Matroska), couches Dolby Vision (EL, BL, RPU), HDR10+ "
            "ou pièces jointes.",
    long_running=True, progress=True,
    mutating=True,
    errors=(ErrorCode.VALIDATION, ErrorCode.TOOL_MISSING, ErrorCode.WORKFLOW_FAILED, ErrorCode.CANCELLED,
            ErrorCode.BUSY),
)
def media_extract(request: ExtractRequest, ctx: ExecutionContext) -> ExtractResult:
    info = FileInspector(ffprobe_bin=ctx.tool("ffprobe"), mediainfo_bin=ctx.tool("mediainfo"),
                         cancel_event=ctx.cancel.event, ffmpeg_bin=ctx.tool("ffmpeg"),
                         dovi_tool_bin=ctx.tool("dovi_tool")).inspect(request.source)
    planned = _plans(request, info)
    if request.all:
        for track, reason in skip_reasons(info, [plan for plan, _out in planned]):
            ctx.events.warning(f"Piste {track} ignorée : {reason}", code="extract_skipped")
    output_dir = Path(request.output_dir or default_output_dir(Path(request.source)))
    targets = [(plan, out if out is not None else output_dir / plan.default_name) for plan, out in planned]
    check_outputs([target for _plan, target in targets], source=Path(request.source), force=request.force)
    from core.bluray import disc_write_conflict

    for _plan, target in targets:  # toutes les destinations, avant la passe, --force compris
        conflict = disc_write_conflict(Path(target), [Path(request.source)])
        if conflict:
            raise JobError(conflict, EXIT_ARGS)
    results = [{**plan.describe(), "path": str(target)} for plan, target in targets]
    session = _ocr_session(info, [plan for plan, _target in targets], ctx)
    if request.dry_run:
        if session is not None:
            session.close()
        return ExtractResult(outputs=tuple(results), dry_run=True)
    try:
        return _run(request, ctx, info, targets, results, output_dir, session)
    finally:
        if session is not None:
            session.close()


def _run(request: ExtractRequest, ctx: ExecutionContext, info: Any, targets: list[tuple[ExtractionPlan, Path]],
         results: list[dict[str, Any]], output_dir: Path, session: Any) -> ExtractResult:
    tools = ExtractTools(ffmpeg=ctx.tool("ffmpeg"), dovi_tool=ctx.tool("dovi_tool"),
                         hdr10plus_tool=ctx.tool("hdr10plus"), ffprobe=ctx.tool("ffprobe"))
    required_tools([plan for plan, _target in targets], tools)
    # Dossier de travail : lecture unique d'une playlist Blu-ray Dolby Vision P7 (une passe pour toute la demande).
    work_root = (Path(ctx.overrides.work_dir or ctx.config.work_dir)
                 if any(needs_single_pass(plan) for plan, _target in targets) else None)
    source = prepare_bluray_extraction(
        info, [plan for plan, _target in targets], tools=tools, run=tool_runner(ctx.cancel), work_root=work_root,
        output_path=targets[0][1] if targets else output_dir, cancelled=ctx.cancel.event.is_set,
        warn=lambda message: ctx.events.warning(message, code="bluray_p7"))
    try:
        total = len(targets)
        for position, (plan, target) in enumerate(targets):
            ctx.cancel.raise_if_cancelled()
            ctx.events.progress(pct=100.0 * position / total, stage=plan.kind, layer=plan.layer,
                                label=plan.label or None)
            ctx.events.log("info", f"Extraction {position + 1}/{total} : {plan.label or plan.kind} → {target}")

            def stage_pct(pct: int, done: int = position) -> None:
                ctx.events.progress(pct=(done + pct / 100.0) * 100.0 / total)

            code = "ocr" if plan.ocr else "subtitle_edits" if plan.edits else "bluray_p7"

            def warn(message: str, code: str = code) -> None:
                ctx.events.warning(message, code=code)

            extract(info, plan, target, tools=tools, run=tool_runner(ctx.cancel, stage_pct), force=request.force,
                    work_root=work_root, cancelled=ctx.cancel.event.is_set, source=source, warn=warn, ocr=session)
            ctx.events.artifact("output", str(target))
    finally:
        if source is not None:
            source.close()
    ctx.events.progress(pct=100.0)
    return ExtractResult(outputs=tuple(results))
