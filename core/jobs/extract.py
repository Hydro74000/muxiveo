"""Extraction de pistes, de couches Dolby Vision / HDR10+ et de pièces jointes (CLI, service, panneau Conteneur).

Chaque sortie est écrite dans un candidat ``.partial`` réservé à côté de la destination, puis publiée
sans écrasement imprévu (``core.output_commit``) ; un échec ou une annulation laisse la destination intacte.
Couches d'une piste vidéo HEVC : ``stream`` (la piste elle-même), ``el`` / ``bl`` (couches d'un Dolby Vision
profil 7, ``dovi_tool demux``), ``rpu`` (``dovi_tool extract-rpu``), ``hdr10plus`` (``hdr10plus_tool extract``).
"""

from __future__ import annotations

import contextlib
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from core.bluray import ffmpeg_input_args
from core.bluray_dovi import BluRayDolbyVision
from core.extractor import ExtractPlan, TrackExtractor
from core.inspector import FileInfo, HDRType
from core.jobs.constants import EXIT_ARGS, EXIT_EXISTS, EXIT_TOOL, EXIT_VALIDATION, EXIT_WORKFLOW
from core.jobs.errors import JobError
from core.output_commit import (
    ExistingPolicy,
    OutputBusyError,
    OutputChangedError,
    OutputCommitError,
    OutputRefusedError,
    OutputReservation,
    reserve_candidate,
)
from core.metadata_tools import annexb_command
from core.pipeline_command import PipelineCommand
from core.service.context import CancelToken
from core.service.errors import ApiError, ErrorCode
from core.subtitles.cue_edits import CueEdits
from core.workflows.sync_calibration import SyncCalibration

LAYERS: tuple[str, ...] = ("stream", "el", "bl", "rpu", "hdr10plus")
_LAYER_SUFFIX = {"el": ".el.hevc", "bl": ".bl.hevc", "rpu": ".rpu.bin", "hdr10plus": ".hdr10plus.json"}
LAYER_LABELS = {"el": "Couche d'amélioration Dolby Vision", "bl": "Couche de base Dolby Vision",
                "rpu": "RPU Dolby Vision", "hdr10plus": "Métadonnées HDR10+"}
_KIND_LETTER = {"v": "video", "a": "audio", "s": "subtitle"}
_HDR10PLUS_TYPES = (HDRType.HDR10PLUS, HDRType.DOLBY_VISION_HDR10PLUS)

#: Axe des instants écrits : relatifs au départ du média, ou ceux du fichier lu (artefact d'une playlist P7).
_MEDIA_AXIS: dict[str, Any] = {"keep_origin": True}
_FILE_AXIS: dict[str, Any] = {"origin_ns": 0}
_NOTHING_LEFT = "Extraction : les retouches ou la synchro ne laissent aucune réplique, rien à écrire."


@dataclass(frozen=True)
class ExtractionPlan:
    """Élément à extraire : piste (index ffprobe) ou pièce jointe, couche, plan FFmpeg, nom proposé."""

    kind: str  # video | audio | subtitle | attachment
    stream_index: int
    layer: str = "stream"
    plan: ExtractPlan | None = None
    default_name: str = ""
    label: str = ""
    attachment: int | None = None  # rang de la pièce jointe Matroska (local_index)
    attached_pic: bool = False  # image de couverture portée par un flux (MP4)
    physical_layer_index: int | None = None  # couche déjà séparée dans le Blu-ray
    ocr: bool = False  # piste image convertie en texte (SRT) par OCR
    language: str = ""  # langue de la piste conversion (modifiée dans le tableau) ; vide : celle de la source
    corrections: tuple[tuple[str, str], ...] = ()  # textes relus de la conversion (clé d'image → texte)
    edits: CueEdits = CueEdits()  # retouches des répliques (axe source de la piste)
    calibration: SyncCalibration | None = None  # horaires de la sortie prévue ; ``None`` : ceux du média
    #: Flux vidéo d'une piste Dolby Vision Blu-ray à deux flux : BL et EL réunies en P7 avant écriture.
    bluray_layers: BluRayDolbyVision | None = None
    #: Piste d'une playlist P7 lue par la lecture unique (LPCM converti en FLAC, D8).
    via_pass: bool = False

    def describe(self) -> dict[str, Any]:
        return {"kind": self.kind, "stream_index": self.stream_index, "layer": self.layer,
                "attachment": self.attachment, "format": self.label, "name": self.default_name}


@dataclass(frozen=True)
class ExtractTools:
    ffmpeg: str
    dovi_tool: str = "dovi_tool"
    hdr10plus_tool: str = "hdr10plus_tool"
    ffprobe: str = "ffprobe"


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


def _tracks(info: FileInfo) -> list[tuple[str, Any]]:
    return [("video", t) for t in info.video_tracks] + [("audio", t) for t in info.audio_tracks] + \
        [("subtitle", t) for t in info.subtitle_tracks]


def resolve_track(info: FileInfo, selector: str | int) -> tuple[str, Any]:
    """Piste désignée par son index ffprobe (``3``) ou par nature et rang (``v:0``, ``a:1``, ``s:0``)."""
    text = str(selector).strip()
    if ":" in text:
        letter, _, rank = text.partition(":")
        kind = _KIND_LETTER.get(letter.lower())
        if kind is None or not rank.isdigit():
            raise JobError(f"Extraction : sélecteur de piste invalide {text!r} (index ou v:N, a:N, s:N).", EXIT_ARGS)
        of_kind = [track for k, track in _tracks(info) if k == kind]
        if int(rank) >= len(of_kind):
            raise JobError(f"Extraction : aucune piste {text} ({len(of_kind)} de ce type).", EXIT_ARGS)
        return kind, of_kind[int(rank)]
    if not text.isdigit():
        raise JobError(f"Extraction : sélecteur de piste invalide {text!r} (index ou v:N, a:N, s:N).", EXIT_ARGS)
    for kind, track in _tracks(info):
        if track.index == int(text):
            return kind, track
    raise JobError(f"Extraction : aucune piste d'index {text} dans {info.path.name}.", EXIT_ARGS)


#: Conversion d'une piste image en texte par OCR : SRT, ou Matroska ``S_TEXT/UTF8`` (``container``).
SUBTITLE_CONVERSIONS = ("srt",)
OCR_PLAN = ExtractPlan("ocr", ".srt", "SRT (OCR)", "SubRip (*.srt)")
OCR_CONTAINER_PLAN = ExtractPlan("ocr", ".mks", "SRT (OCR, Matroska)", "Matroska (*.mks)")


def plan_track(info: FileInfo, selector: str | int, *, layer: str = "stream",
               container: bool = False, convert: str | None = None, language: str = "",
               corrections: Mapping[str, str] | None = None, edits: CueEdits | None = None,
               calibration: SyncCalibration | None = None) -> ExtractionPlan:
    """Plan d'extraction d'une piste ou d'une de ses couches HDR ; ``convert="srt"`` : piste image en texte (OCR),
    ``language`` : langue retenue pour elle (modifiée dans le tableau), sinon celle de la source ; ``corrections`` :
    textes relus de la conversion (clé d'image → texte), sans conversion : refus ; ``edits`` : retouches des
    répliques (axe source), appliquées à toute sortie d'un sous-titre texte, PGS ou VobSub ; ``calibration`` : synchro
    de ce sous-titre, écrit alors aux horaires de la sortie prévue."""
    if layer not in LAYERS:
        raise JobError(f"Extraction : couche inconnue {layer!r} ({', '.join(LAYERS)}).", EXIT_ARGS)
    kind, track = resolve_track(info, selector)
    index = int(track.index)
    codec = str(getattr(track, "codec", "") or "")
    if corrections and convert is None:
        raise JobError("Extraction : corrections OCR sans conversion en SRT.", EXIT_ARGS)
    if edits or calibration is not None:
        from core.workflows.sync_ownership import subtitle_kind

        if kind != "subtitle" or layer != "stream" or subtitle_kind(codec) is None:
            raise JobError("Extraction : retouches réservées aux sous-titres texte, PGS et VobSub.", EXIT_VALIDATION)
        return replace(plan_track(info, selector, container=container, convert=convert, language=language,
                                  corrections=corrections), edits=edits or CueEdits(), calibration=calibration)
    if convert is not None:
        from core.workflows.sync_ownership import subtitle_kind

        if convert not in SUBTITLE_CONVERSIONS:
            raise JobError(f"Extraction : conversion inconnue {convert!r} ({', '.join(SUBTITLE_CONVERSIONS)}).",
                           EXIT_ARGS)
        if kind != "subtitle" or layer != "stream" or subtitle_kind(codec) != "image":
            raise JobError("Extraction : conversion en SRT réservée aux sous-titres image (PGS, VobSub).",
                           EXIT_VALIDATION)
        plan = OCR_CONTAINER_PLAN if container else OCR_PLAN
        language = language or str(getattr(track, "language", "") or "und")
        return ExtractionPlan(kind, index, layer, plan,
                              TrackExtractor.default_output_name(info.path.stem, language, index, plan.extension),
                              plan.format_label, ocr=True, language=language,
                              corrections=tuple(sorted((corrections or {}).items())))
    found = getattr(info, "bluray_dolby_vision", None)
    if kind == "video" and found is not None and index == found.enhancement_index and layer == "stream":
        # Flux physique de l'EL (``--all``, sélection explicite) : couche EL tirée de la lecture unique, index et
        # format demandés gardés (Matroska : EL de la passe sur la chronologie de l'artefact).
        plan = TrackExtractor.plan_video("hevc", container=container)
        label = LAYER_LABELS["el"] + (f" ({found.el_type})" if found.el_type else "")
        name = (f"{info.path.stem}.t{index}{_LAYER_SUFFIX['el']}" if plan.extension != ".mkv"
                else f"{info.path.stem}.t{index}.el.mkv")
        return ExtractionPlan(kind, index, "el", plan if plan.extension == ".mkv" else None, name, label,
                              physical_layer_index=found.enhancement_index)
    if layer != "stream":
        if kind != "video" or codec.lower() != "hevc":
            raise JobError("Extraction : couches Dolby Vision / HDR10+ réservées aux pistes vidéo HEVC.",
                           EXIT_VALIDATION)
        profile = getattr(track, "dovi_profile", None)
        found = getattr(info, "bluray_dolby_vision", None)
        # Couple Blu-ray : BL, EL et RPU lus directement sur leur flux physique.
        pair = found if found is not None and index == found.base_index and layer in ("bl", "el", "rpu") else None
        if pair is not None:
            profile = 7
        if layer in ("el", "bl") and profile != 7:
            raise JobError("Extraction : couches BL / EL réservées au Dolby Vision profil 7 (double couche).",
                           EXIT_VALIDATION)
        if layer == "rpu" and profile is None:
            raise JobError("Extraction : aucune métadonnée Dolby Vision (RPU) dans cette piste.", EXIT_VALIDATION)
        if layer == "hdr10plus" and getattr(track, "hdr_type", None) not in _HDR10PLUS_TYPES:
            raise JobError("Extraction : aucune métadonnée HDR10+ dans cette piste.", EXIT_VALIDATION)
        label = LAYER_LABELS[layer]
        el_type = pair.el_type if pair is not None else getattr(track, "dovi_el_type", None)
        if layer == "el" and el_type:
            label = f"{label} ({el_type})"
        physical_index = None
        if pair is not None:
            physical_index = pair.base_index if layer == "bl" else pair.enhancement_index
        return ExtractionPlan(kind, index, layer, None, f"{info.path.stem}.t{index}{_LAYER_SUFFIX[layer]}", label,
                              physical_layer_index=physical_index)
    if kind == "subtitle":
        try:
            plan = TrackExtractor.plan_subtitle(codec)
        except ValueError as exc:
            raise JobError(str(exc), EXIT_VALIDATION) from exc
        if container and plan.extension != ".mks":
            plan = ExtractPlan("copy", ".mks", f"{codec} (Matroska)", "Matroska (*.mks)")
    elif kind == "audio" and found is not None and codec.lower() == "pcm_bluray":
        # LPCM d'une playlist P7 : converti en FLAC sans perte par la lecture unique (D8), format annoncé en conséquence.
        plan = TrackExtractor.plan_audio("flac", container=container)
        language = str(getattr(track, "language", "") or "und")
        return ExtractionPlan(kind, index, layer, plan,
                              TrackExtractor.default_output_name(info.path.stem, language, index, plan.extension),
                              f"{plan.format_label} (LPCM converti sans perte)", via_pass=True)
    elif kind == "audio":
        try:
            plan = TrackExtractor.plan_audio(codec, container=container)
        except ValueError as exc:  # PCM sans conteneur qui le reçoive tel quel : jamais de conversion implicite
            raise JobError(str(exc), EXIT_VALIDATION) from exc
    else:
        plan = TrackExtractor.plan_video(codec, container=container)
    language = str(getattr(track, "language", "") or "und")
    name = TrackExtractor.default_output_name(info.path.stem, language, index, plan.extension)
    found = getattr(info, "bluray_dolby_vision", None)
    if kind == "video" and found is not None and found.base_index == index:
        # Piste logique P7 : la BL seule reste disponible par la couche ``bl``.
        return ExtractionPlan(kind, index, layer, plan, name, f"{plan.format_label} — Dolby Vision P7 (BL+EL+RPU)",
                              bluray_layers=found)
    return ExtractionPlan(kind, index, layer, plan, name, plan.format_label)


def plan_attachment(info: FileInfo, selector: str | int) -> ExtractionPlan:
    """Pièce jointe désignée par son rang (``local_index`` affiché par ``inspect``) ou son nom de fichier."""
    text = str(selector).strip()
    attachments = list(info.attachments)
    found = next((att for att in attachments
                  if (text.isdigit() and att.local_index == int(text)) or att.filename == text), None)
    if found is None:
        raise JobError(f"Extraction : pièce jointe {text!r} introuvable ({len(attachments)} dans le fichier).",
                       EXIT_ARGS)
    name = Path(str(found.filename or "")).name or f"{info.path.stem}.attachment{found.local_index}"
    return ExtractionPlan("attachment", int(found.index), "stream", None, name, str(found.mimetype or ""),
                          attachment=int(found.local_index), attached_pic=bool(found.is_attached_pic))


def plan_all(info: FileInfo, *, container: bool = False, attachments: bool = True,
             convert: str | None = None) -> list[ExtractionPlan]:
    """Toutes les pistes extractibles (sous-titres à OCR exclus) puis les pièces jointes, noms distincts ;
    ``convert`` : pistes image converties en texte, les autres extraites telles quelles."""
    from core.workflows.sync_ownership import subtitle_kind

    if convert is not None and convert not in SUBTITLE_CONVERSIONS:
        raise JobError(f"Extraction : conversion inconnue {convert!r} ({', '.join(SUBTITLE_CONVERSIONS)}).", EXIT_ARGS)
    plans: list[ExtractionPlan] = []
    for kind, track in _tracks(info):
        image = kind == "subtitle" and subtitle_kind(str(getattr(track, "codec", "") or "")) == "image"
        with contextlib.suppress(JobError):
            plans.append(plan_track(info, track.index, container=container, convert=convert if image else None))
    if attachments:
        taken = {plan.default_name for plan in plans}
        for att in info.attachments:
            plan = plan_attachment(info, att.local_index)
            if plan.default_name in taken:  # deux pièces jointes du même nom : rang ajouté
                name = Path(plan.default_name)
                plan = replace(plan, default_name=f"{name.stem}.{att.local_index}{name.suffix}")
            taken.add(plan.default_name)
            plans.append(plan)
    return plans


def default_output_dir(source: Path) -> Path:
    """Dossier de sortie par défaut : celui de la source ; playlist Blu-ray : racine du disque (dossier qui contient
    ``BDMV``), jamais ``BDMV/PLAYLIST``."""
    from core.bluray import find_disc_root, is_bluray_playlist

    if is_bluray_playlist(source):
        root = find_disc_root(source)
        if root is not None:
            return Path(root)
    return Path(source).parent


def check_outputs(outputs: Sequence[Path], *, source: Path, force: bool) -> None:
    """Refuse toute collision avant la première extraction : doublons, source, fichiers existants sans ``force``."""
    seen: set[Path] = set()
    for output in outputs:
        resolved = Path(output).expanduser().resolve()
        if resolved == Path(source).resolve():
            raise JobError(f"Extraction : la sortie ne peut pas être la source ({output}).", EXIT_ARGS)
        if resolved in seen:
            raise JobError(f"Extraction : deux éléments écriraient {output}.", EXIT_EXISTS)
        seen.add(resolved)
    for output in seen:  # destination dont un dossier parent est une autre sortie ou un fichier existant
        if output.is_dir():
            raise JobError(f"Extraction : la sortie {output} est un dossier.", EXIT_EXISTS)
        for parent in output.parents:
            if parent in seen or parent.is_file():
                raise JobError(f"Extraction : {output} se trouverait sous le fichier {parent}.", EXIT_EXISTS)
    existing = [str(output) for output in outputs if Path(output).expanduser().exists()]
    if existing and not force:
        raise JobError("Sortie(s) déjà existante(s) (utiliser --force) : " + ", ".join(existing), EXIT_EXISTS)


def skipped_tracks(info: FileInfo, plans: Sequence[ExtractionPlan]) -> list[str]:
    """Pistes que ``plan_all`` a écartées, pour le journal."""
    kept = {index for plan in plans if plan.kind != "attachment"
            for index in (plan.stream_index, plan.physical_layer_index) if index is not None}
    return [f"#{track.index} ({track.codec})" for _kind, track in _tracks(info) if track.index not in kept]


def skip_reasons(info: FileInfo, plans: Sequence[ExtractionPlan]) -> list[tuple[str, str]]:
    """Pistes écartées par ``plan_all`` et leur motif (sous-titre à OCR, PCM sans conteneur sans conversion…)."""
    kept = {index for plan in plans if plan.kind != "attachment"
            for index in (plan.stream_index, plan.physical_layer_index) if index is not None}
    reasons: list[tuple[str, str]] = []
    for _kind, track in _tracks(info):
        if track.index in kept:
            continue
        try:
            plan_track(info, track.index)
            reason = "non extractible"
        except JobError as exc:
            reason = exc.message
        reasons.append((f"#{track.index} ({track.codec})", reason))
    return reasons


# ---------------------------------------------------------------------------
# Commandes
# ---------------------------------------------------------------------------


def layer_commands(layer: str, tools: ExtractTools, path: Path, stream_index: int, output: Path,
                   scratch: Path, *, physical_layer_index: int | None = None) -> list[Any]:
    """Commandes d'une couche HDR à essayer dans l'ordre : lecture directe par l'outil, puis flux Annex B.

    La décision de lecture directe est celle de l'inspection HDR (``direct_tool_input``).
    """
    from core.hdr_inspection.inspector import direct_tool_input

    if layer in ("el", "bl"):
        if physical_layer_index is not None:
            return [annexb_command(tools.ffmpeg, path, physical_layer_index, str(output))]
        args = ["--el-only", "-e", str(output)] if layer == "el" else ["-b", str(output), "-e", str(scratch)]
        return [PipelineCommand([tools.dovi_tool, "demux", "-", *args], [annexb_command(tools.ffmpeg, path, stream_index)])]
    if layer == "rpu":
        direct = [tools.dovi_tool, "extract-rpu", "-i", str(path), "-o", str(output)]
        piped: list[str] = [tools.dovi_tool, "extract-rpu", "-", "-o", str(output)]
    else:
        direct = [tools.hdr10plus_tool, "extract", str(path), "-o", str(output)]
        piped = [tools.hdr10plus_tool, "extract", "-o", str(output), "-"]
    input_index = stream_index if physical_layer_index is None else physical_layer_index
    pipe = PipelineCommand(piped, [annexb_command(tools.ffmpeg, path, input_index)])
    if physical_layer_index is not None or not direct_tool_input(path, stream_index):
        return [pipe]
    # MKV : le lecteur Matroska des outils peut encore refuser le fichier → repli en pipe.
    return [direct, pipe] if path.suffix.lower() == ".mkv" else [direct]


def stream_command(plan: ExtractionPlan, tools: ExtractTools, path: Path, output: Path,
                   progress_args: Sequence[str] = (), payload: Mapping[str, object] | None = None) -> list[str]:
    """Commande FFmpeg d'une piste (ou d'une couverture portée par un flux). Sous-titre : instants relatifs au départ
    du média d'après la sonde ``payload`` (:func:`standalone_subtitle_shift`), comme la conversion OCR et
    ``shift-subs`` ; FFmpeg seul ramènerait la piste d'un TS ou d'un ``.sup`` à zéro."""
    if plan.kind == "attachment":
        return [tools.ffmpeg, "-hide_banner", "-y", *ffmpeg_input_args(path), "-map", f"0:{plan.stream_index}",
                "-c", "copy", "-frames:v", "1", "-f", "image2", str(output)]
    if plan.plan is None:
        raise ValueError(f"Extraction de la piste {plan.stream_index} sans plan.")
    from core.workflows.common.audio_timestamps import input_timestamp_offset_args, standalone_subtitle_shift

    shift = (round(standalone_subtitle_shift(payload, plan.stream_index, ffmpeg=tools.ffmpeg), 6)
             if plan.kind == "subtitle" and payload else 0.0)
    return TrackExtractor.build_command(tools.ffmpeg, path, plan.stream_index, plan.kind, plan.plan, output,
                                        progress_args=progress_args,
                                        input_args=[*input_timestamp_offset_args(shift), *ffmpeg_input_args(path)])


def required_tools(plans: Sequence[ExtractionPlan], tools: ExtractTools) -> None:
    """Refus avant toute extraction si un outil nécessaire est introuvable."""
    needed = {tools.ffmpeg}
    for plan in plans:
        if plan.bluray_layers is not None:  # P7 composée par Muxiveo : FFmpeg et FFprobe seulement
            needed.add(tools.ffprobe)
        elif plan.layer == "rpu" or (plan.layer in ("el", "bl") and plan.physical_layer_index is None):
            needed.add(tools.dovi_tool)
        elif plan.layer == "hdr10plus":
            needed.add(tools.hdr10plus_tool)
    missing = sorted(tool for tool in needed if not (shutil.which(tool) or Path(tool).is_file()))
    if missing:
        raise JobError("Outil(s) introuvable(s) : " + ", ".join(missing), EXIT_TOOL)


# ---------------------------------------------------------------------------
# Exécution
# ---------------------------------------------------------------------------


RunCommand = Callable[[Any, str], None]


def tool_runner(cancel: CancelToken, on_progress_pct: Callable[[int], None] | None = None) -> RunCommand:
    """Exécute une commande par ``ToolRunner`` et attend sa fin (annulation par ``cancel``)."""
    from core.runner import ToolRunner
    from core.service.jobs import await_task, raise_for_outcome

    runner = ToolRunner(max_workers=1)

    def run(cmd: Any, label: str) -> None:
        outcome = await_task(runner.run(cmd, label=label), cancel, on_progress_pct=on_progress_pct)
        raise_for_outcome(outcome, cancel, cancelled="Extraction annulée.",
                          failed=lambda message: JobError(f"Extraction échouée : {message}", EXIT_WORKFLOW))

    return run


def task_runner(signals: Any) -> RunCommand:
    """Exécution synchrone dans le fil d'une tâche ``TaskSignals`` (annulation : ``signals.cancel()``)."""
    from core.runner import CommandError, ToolRunner

    runner = ToolRunner(max_workers=1)

    def run(cmd: Any, label: str) -> None:
        try:
            runner._run_cmd(cmd, label=label, progress_cb=signals.progress.emit,
                            progress_pct_cb=signals.progress_pct.emit, signals=signals)
        except CommandError as exc:
            raise JobError(f"Extraction échouée : {exc}", EXIT_WORKFLOW) from exc

    return run


def start_extraction(info: FileInfo, targets: Sequence[tuple[ExtractionPlan, Path]], *, tools: ExtractTools,
                     force: bool = False, existing: ExistingPolicy | None = None,
                     progress_args: Sequence[str] = (), work_root: Path | None = None,
                     ocr_factory: Callable[[], Any] | None = None) -> Any:
    """Extractions en tâche de fond (panneau Conteneur) : ``TaskSignals`` finished (chemins) / failed / cancelled.

    ``existing`` (une seule cible) : état de la destination confirmé par l'utilisateur, prioritaire sur ``force``.
    Conversion OCR : session du moteur de ``ocr_factory`` (défaut : extension installée), fermée à la fin.
    """
    if existing is not None and len(targets) != 1:
        raise ValueError("existing : une seule cible d'extraction")
    from concurrent.futures import ThreadPoolExecutor

    from core.runner import TaskCancelledError, TaskSignals

    signals = TaskSignals()
    executor = ThreadPoolExecutor(max_workers=1)

    def task() -> None:
        session = None
        if any(plan.ocr for plan, _output in targets):
            from core.ocr.engine import OcrSession, installed_engine_factory

            session = OcrSession(ocr_factory or installed_engine_factory())
        try:
            _task(session)
        finally:
            if session is not None:
                session.close()

    def _task(session: Any) -> None:
        try:
            run = task_runner(signals)
            from core.bluray import disc_write_conflict

            for _plan, output in targets:  # toutes les destinations, avant la passe
                conflict = disc_write_conflict(Path(output), [info.path])
                if conflict:
                    raise JobError(conflict, EXIT_ARGS)
            # Doublons, dossiers, sorties imbriquées ; remplacement déjà confirmé par le panneau (``force``).
            check_outputs([Path(output) for _plan, output in targets], source=Path(info.path), force=True)
            source = prepare_bluray_extraction(info, [plan for plan, _output in targets], tools=tools, run=run,
                                               work_root=work_root, output_path=Path(targets[0][1]),
                                               cancelled=signals._cancel_event.is_set,
                                               warn=lambda message: signals.progress.emit(f"WARN {message}"),
                                               progress=signals.progress.emit)
            try:
                done = [str(extract(info, plan, output, tools=tools, run=run, force=force, existing=existing,
                                    progress_args=progress_args, work_root=work_root,
                                    cancelled=signals._cancel_event.is_set, source=source,
                                    warn=lambda message: signals.progress.emit(f"WARN {message}"), ocr=session))
                        for plan, output in targets]
            finally:
                if source is not None:
                    source.close()
            signals.finished.emit("\n".join(done))
        except TaskCancelledError:
            signals.cancelled.emit()
        except ApiError as exc:  # JobError comprise
            signals.failed.emit(exc.message, exc)
        except Exception as exc:
            signals.failed.emit(str(exc), exc)

    signals.watch_future(executor.submit(task))
    executor.shutdown(wait=False)
    return signals


@dataclass
class BlurayExtractionSource:
    """Lecture unique d'une playlist Blu-ray Dolby Vision P7 pour toute une demande d'extraction (lot A4) : couches
    et pistes demandées lues une fois, confirmées, puis chaque sortie tirée de l'artefact. Mode léger (couches seules)
    : flux annexe B confirmés de la BL et de l'EL, sans P7 combinée."""

    prepared: Any  # PreparedPlaylist
    playlist: Path
    owned: Any  # dossier process (supprimé par ``close``)
    enhancement_mkv: Path | None = None

    @property
    def light(self) -> bool:
        return self.prepared.base_hevc is not None

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.owned.remove()


def needs_single_pass(plan: ExtractionPlan) -> bool:
    """Le plan touche le couple Dolby Vision d'une playlist Blu-ray (P7, BL, EL, RPU) ou en lit une piste que seule
    la lecture unique sait convertir (LPCM → FLAC) : lecture unique."""
    return (plan.bluray_layers is not None or plan.via_pass
            or (plan.layer in ("bl", "el", "rpu") and plan.physical_layer_index is not None))


def prepare_bluray_extraction(info: FileInfo, plans: Sequence[ExtractionPlan], *, tools: ExtractTools,
                              run: RunCommand, work_root: Path | None, output_path: Path,
                              cancelled: Callable[[], bool] | None = None,
                              warn: Callable[[str], None] | None = None,
                              progress: Callable[[str], None] | None = None) -> BlurayExtractionSource | None:
    """Prépare la lecture unique quand la demande touche le couple Dolby Vision d'une playlist (P7, BL, EL, RPU) ;
    ``None`` sinon (pistes lues directement). Pistes audio / sous-titres de la demande retenues dans la même passe.
    ``progress`` : lignes de progression de la lecture unique (:mod:`core.bluray_p7.progress`)."""
    pair = getattr(info, "bluray_dolby_vision", None)
    if pair is None or not any(needs_single_pass(plan) for plan in plans):
        return None
    from core.bluray_p7.confirm import PassCheckError
    from core.bluray_p7.prepare import inspect_playlist, prepare_bluray_playlist
    from core.bluray_p7.progress import throttled
    from core.runner import TaskCancelledError
    from core.workdir import create_process_work_dir

    if work_root is None:
        raise JobError("Extraction Dolby Vision P7 : dossier de travail non fourni.", EXIT_ARGS)
    from core.bluray import disc_write_conflict

    conflict = disc_write_conflict(Path(work_root) / ".muxiveo-work", [info.path])
    if conflict:  # intermédiaires jamais sous l'arborescence du disque lu
        raise JobError(conflict, EXIT_ARGS)
    retained = tuple(sorted({plan.stream_index for plan in plans if plan.kind in ("audio", "subtitle")}))
    wants_p7 = any(plan.bluray_layers is not None for plan in plans)
    light = not wants_p7 and not retained
    owned = create_process_work_dir(Path(work_root), output_path=output_path, fallback_name="extract_job")
    try:
        inventory = inspect_playlist(Path(info.path), owned.path / "sondage", ffmpeg=tools.ffmpeg,
                                     ffprobe=tools.ffprobe, cancelled=cancelled, warn=warn)
        # EL en Matroska : EL de la passe conservée (tout mode) ; EL annexe B : flux confirmé par la passe.
        keep_el = any(plan.layer == "el" and plan.plan is not None and plan.plan.extension == ".mkv" for plan in plans)
        keep_el_hevc = not light and any(plan.layer == "el" and plan.plan is None for plan in plans)
        prepared = prepare_bluray_playlist(
            Path(info.path), pair, owned.path / "p7", retained=retained,
            raw_base=not light and any(plan.layer == "bl" for plan in plans),
            expected_signatures={index: entry.signature for index, entry in inventory.items()},
            ffmpeg=tools.ffmpeg, ffprobe=tools.ffprobe, cancelled=cancelled,
            warn=warn, keep_enhancement=keep_el, layers_only=light, keep_enhancement_hevc=keep_el_hevc,
            progress=None if progress is None else throttled(
                progress, started=lambda phase: progress(f"Blu-ray P7 : {phase}…")))
        return BlurayExtractionSource(prepared, Path(info.path), owned,
                                      owned.path / "p7" / "enhancement.mkv" if keep_el else None)
    except TaskCancelledError:
        with contextlib.suppress(OSError):  # un échec de nettoyage ne masque jamais l'annulation
            owned.remove()
        raise
    except (PassCheckError, ValueError, RuntimeError, OSError) as exc:
        with contextlib.suppress(OSError):
            owned.remove()
        if isinstance(exc, JobError):
            raise
        raise JobError(f"Extraction Dolby Vision P7 : {exc}", EXIT_WORKFLOW) from exc
    except BaseException:
        with contextlib.suppress(OSError):
            owned.remove()
        raise


def _annexb_of(ffmpeg: str, source: Path, track: int, output: str) -> list[str]:
    return [ffmpeg, "-nostdin", "-y", "-loglevel", "error", "-i", str(source), "-map", f"0:{track}", "-c:v", "copy",
            "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", output]


def _extract_from_pass(source: BlurayExtractionSource, plan: ExtractionPlan, candidate: Path, *, tools: ExtractTools,
                       run: RunCommand, progress_args: Sequence[str],
                       cancelled: Callable[[], bool] | None) -> bool:
    """Sortie tirée de la lecture unique ; ``False`` si le plan ne la concerne pas (pièce jointe…)."""
    prepared = source.prepared
    if plan.kind == "attachment":
        return False

    def room(size: int | None, what: str) -> None:
        """Espace du volume de destination avant une écriture lourde, relu sur place (sorties déjà publiées
        comprises) : taille à écrire (flux copié, statistiques de la piste de l'artefact), sans marge."""
        if size is None:
            return
        from core.bluray_p7.space import InsufficientSpace, require_space

        try:
            require_space(candidate.parent, size, what, cancelled=cancelled)
        except InsufficientSpace as exc:
            raise JobError(str(exc), EXIT_WORKFLOW) from exc

    def size_of(path: Path | None) -> int | None:
        return Path(path).stat().st_size if path is not None and Path(path).exists() else None

    def track_bytes(path: Path, position: int) -> int | None:
        from core.workflows.common.track_statistics import source_statistics_by_position

        found = source_statistics_by_position(path).get(position)
        return None if found is None else found[1]

    if plan.layer == "el" and plan.plan is not None and plan.plan.extension == ".mkv":
        # EL physique en Matroska : EL de la passe, instants de la P7 (passe − avance retirée de l'artefact).
        if source.enhancement_mkv is None:
            raise ValueError("Couche EL non conservée par la passe.")
        room(size_of(source.enhancement_mkv), "extraction EL")
        from core.bluray_p7.prepare import PASS_LEAD_90K
        from core.workflows.common.ffmpeg_runtime import matroska_output_args

        shift_ms = PASS_LEAD_90K // 90 - prepared.advance_ms
        run([tools.ffmpeg, "-nostdin", "-y", "-v", "error", "-copyts", "-itsoffset", f"{-shift_ms / 1000:.3f}",
             "-i", str(source.enhancement_mkv), "-map", "0:0", "-c", "copy",
             *matroska_output_args(tools.ffmpeg, candidate), "-f", "matroska", str(candidate)], "extract-el")
        _require_first_instant(source.enhancement_mkv, candidate, shift_ms * 1_000_000, "couche EL")
        return True
    if plan.layer in ("bl", "el", "rpu", "hdr10plus"):
        if source.light:
            base, enhancement = prepared.base_hevc, prepared.enhancement_hevc
            if plan.layer in ("bl", "el"):
                room(size_of(base if plan.layer == "bl" else enhancement), f"extraction {plan.layer.upper()}")
                _copy_cancellable(base if plan.layer == "bl" else enhancement, candidate, cancelled)
            elif plan.layer == "rpu":
                run([tools.dovi_tool, "extract-rpu", "-i", str(enhancement), "-o", str(candidate)], "extract-rpu")
            else:
                run([tools.hdr10plus_tool, "extract", str(base), "-o", str(candidate)], "extract-hdr10plus")
            return True
        p7 = prepared.path
        if plan.layer == "bl":
            room(track_bytes(p7, int(prepared.raw_base_track)), "extraction BL")
            run(_annexb_of(tools.ffmpeg, p7, int(prepared.raw_base_track), str(candidate)), "extract-bl")
        elif plan.layer == "el":
            # Flux annexe B de l'EL relu et confirmé par la passe : copié tel quel.
            enhancement_hevc = prepared.enhancement_hevc
            if enhancement_hevc is None:
                raise ValueError("Couche EL non conservée par la passe.")
            room(size_of(enhancement_hevc), "extraction EL")
            _copy_cancellable(enhancement_hevc, candidate, cancelled)
        elif plan.layer == "rpu":
            run(PipelineCommand([tools.dovi_tool, "extract-rpu", "-", "-o", str(candidate)],
                                [_annexb_of(tools.ffmpeg, p7, 0, "-")]), "extract-rpu")
        else:
            run(PipelineCommand([tools.hdr10plus_tool, "extract", "-o", str(candidate), "-"],
                                [_annexb_of(tools.ffmpeg, p7, 0, "-")]), "extract-hdr10plus")
        return True
    if source.light:
        return False
    p7 = prepared.path
    if plan.bluray_layers is not None:
        if plan.plan is None:
            raise ValueError("Extraction P7 sans plan.")
        room(track_bytes(p7, 0), "extraction P7")
        if plan.plan.extension == ".mkv":
            from core.workflows.common.ffmpeg_runtime import matroska_output_args

            # Repère de l'artefact conservé (-copyts) : mêmes instants que les pistes audio / sous-titres extraites.
            run([tools.ffmpeg, "-nostdin", "-y", "-v", "error", "-copyts", "-i", str(p7), "-map", "0:0", "-c", "copy",
                 *matroska_output_args(tools.ffmpeg, candidate), "-f", "matroska", str(candidate)], "extract-p7")
            _require_p7_signal(candidate)
            _require_first_instant(p7, candidate, 0, "vidéo P7")
        else:
            run([tools.ffmpeg, "-nostdin", "-y", "-v", "error", "-i", str(p7), "-map", "0:0", "-c:v", "copy",
                 "-f", "hevc", str(candidate)], "extract-p7")
        return True
    rank = prepared.tracks.get(plan.stream_index)
    if rank is None:
        return False
    if plan.kind == "subtitle" and plan.plan is not None and plan.plan.extension == ".sup" \
            and plan.stream_index in prepared.pgs_references:
        _write_pass_sup(source, plan, candidate, cancelled)
        return True
    track_plan = plan.plan
    if plan.kind == "audio" and plan.stream_index in prepared.readable:
        # LPCM de la playlist lu en FLAC (D8) : extrait en FLAC, sans perte.
        track_plan = TrackExtractor.plan_audio("flac", container=bool(plan.plan and plan.plan.extension == ".mka"))
    if track_plan is None:
        raise ValueError(f"Extraction de la piste {plan.stream_index} sans plan.")
    # Repère de l'artefact conservé (-copyts) : une piste qui démarre après zéro garde sa place.
    run(TrackExtractor.build_command(tools.ffmpeg, p7, rank, plan.kind, track_plan, candidate,
                                     progress_args=progress_args, input_args=["-copyts", "-i", str(p7)]),
        f"extract-{plan.kind}-{plan.stream_index}")
    if plan.kind == "subtitle" and track_plan.extension == ".mks":
        _require_same_blocks(p7, rank, candidate,
                             duration_ms=max(0, prepared.out_90k - prepared.in_90k) / 90)
    return True


def _require_same_blocks(artifact: Path, rank: int, candidate: Path, *, duration_ms: float) -> None:
    """Sous-titres Matroska extraits : mêmes blocs que la piste de l'artefact (instants, durées, octets), fin à
    ``OUT`` comprise ; sinon refus. Piste sans bloc dans la playlist : FFmpeg écrit un fichier illisible, remplacé
    par un ``.mks`` natif (en-tête de la piste, aucun bloc)."""
    from core.matroska.reader import MatroskaReader

    def blocks(path: Path, number: int) -> list[tuple]:
        return [(block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000,
                 block.duration_ns if block.duration_ns is not None else (
                     None if block.duration_ms is None else block.duration_ms * 1_000_000), block.payload)
                for block in MatroskaReader(path).blocks(track_numbers={number})]

    track = MatroskaReader(artifact).tracks()[rank]
    expected = blocks(artifact, track.number)
    if not expected:
        _write_empty_track(track.raw_entry, candidate, duration_ms=duration_ms)
        return
    written = MatroskaReader(candidate).tracks()[0].number
    if expected != blocks(candidate, written):
        raise JobError("Extraction des sous-titres : blocs écrits différents de ceux de la playlist.", EXIT_WORKFLOW)


def _require_first_instant(source: Path, candidate: Path, shift_ns: int, what: str) -> None:
    """Premier bloc de la sortie (piste unique) au même instant que celui de la piste 0 de ``source`` moins
    ``shift_ns`` (à la milliseconde) ; sinon refus. Seuls les premiers blocs sont lus."""
    from core.matroska.reader import MatroskaReader

    def first(path: Path) -> int | None:
        reader = MatroskaReader(path)
        number = reader.tracks()[0].number
        block = next(iter(reader.blocks(track_numbers={number}, read_payload=False)), None)
        if block is None:
            return None
        return block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000

    expected, written = first(source), first(candidate)
    if expected is not None and (written is None or abs(written - (expected - shift_ns)) >= 1_000_000):
        raise JobError(f"Extraction {what} : premier instant écrit différent de celui de la playlist.", EXIT_WORKFLOW)


def _write_empty_track(raw_entry: bytes, output: Path, *, duration_ms: float) -> None:
    """Matroska d'une seule piste sans bloc : TrackEntry recopié, durée de la playlist, un Cluster vide."""
    from core.matroska.ebml import element, uint_element
    from core.matroska.ids import CLUSTER_ID, SEGMENT_ID, TIMESTAMP_ID, TRACK_ENTRY_ID
    from core.matroska.native_muxer import _build_ebml_header, _build_info, _build_tracks
    from core.version import WRITING_APPLICATION_TAG

    segment = (_build_info(duration_ms=duration_ms, muxing_app="Muxiveo native muxer",
                           writing_app=WRITING_APPLICATION_TAG)
               + _build_tracks(element(TRACK_ENTRY_ID, raw_entry)) + element(CLUSTER_ID, uint_element(TIMESTAMP_ID, 0)))
    output.write_bytes(_build_ebml_header() + element(SEGMENT_ID, segment))


def _require_p7_signal(path: Path) -> None:
    """Sortie Matroska d'une P7 : enregistrement Dolby Vision profil 7 (dvcC) lu dans l'en-tête Matroska, sans
    processus ni attente ; sinon refus."""
    from core.workflows.remux_bluray_dovi import validate_bluray_dovi_output
    from core.workflows.remux_models import RemuxError

    try:
        validate_bluray_dovi_output(path, (0,))
    except (RemuxError, OSError, ValueError) as exc:
        raise JobError("Extraction Dolby Vision P7 : enregistrement Dolby Vision absent de la sortie.",
                       EXIT_WORKFLOW) from exc

def _copy_cancellable(source: Path, target: Path, cancelled: Callable[[], bool] | None) -> None:
    """Copie par blocs interrompue à l'annulation (la source reste pour d'autres sorties de la demande)."""
    from core.runner import TaskCancelledError

    with source.open("rb") as origin, target.open("wb") as destination:
        while chunk := origin.read(16 * 1024**2):
            if cancelled is not None and cancelled():
                raise TaskCancelledError()
            destination.write(chunk)


def _move_cancellable(source: Path, target: Path, cancelled: Callable[[], bool] | None) -> None:
    """Déplace ``source`` sur ``target`` : renommage sur un même volume, sinon copie par blocs interrompue
    à l'annulation (copie partielle laissée au nettoyage du candidat)."""
    from core.runner import TaskCancelledError

    try:
        source.replace(target)
        return
    except OSError:
        pass  # autre volume : copie
    with source.open("rb") as origin, target.open("wb") as destination:
        while chunk := origin.read(16 * 1024**2):
            if cancelled is not None and cancelled():
                raise TaskCancelledError()
            destination.write(chunk)
    source.unlink()


def _placement(plan: ExtractionPlan, source: BlurayExtractionSource | None,
               ) -> tuple[SyncCalibration, CueEdits, dict[str, Any]]:
    """Recalage, retouches et axe d'écriture d'un sous-titre ; ``source`` : lecture unique d'une playlist P7 dont le
    fichier lu avance de ``advance_ms`` sur la piste."""
    synced = plan.calibration is not None
    calibration = plan.calibration or SyncCalibration.linear(0)
    if source is None:
        return calibration, plan.edits, {} if synced else _MEDIA_AXIS
    advance_ms = source.prepared.advance_ms
    return calibration.translated(advance_ms) if synced else calibration, plan.edits.translated(advance_ms), _FILE_AXIS


def _extract_text(info: FileInfo, plan: ExtractionPlan, candidate: Path, *, tools: ExtractTools, ocr: Any,
                  source: BlurayExtractionSource | None, cancelled: Callable[[], bool] | None,
                  warn: Callable[[str], None] | None) -> None:
    """Piste image convertie en texte (SRT ou Matroska) dans ``candidate`` : lue dans la source, ou dans le ``.sup``
    exact de la lecture unique d'une playlist P7 ; instants relatifs au départ du média (``.sup`` : les siens)."""
    from core.ocr.engine import OcrError, OcrUnavailable
    from core.runner import TaskCancelledError
    from core.subtitles.cues import SubtitleSyncError
    from core.subtitles.ocr_text import doubt_warning, write_ocr_text
    from core.workflows.common.sync_rewrite import CallbackEvent

    if ocr is None:
        raise JobError("Conversion OCR : aucune session OCR (extension mvo-ocr).", EXIT_VALIDATION)
    _kind, track = resolve_track(info, plan.stream_index)
    path: Path = Path(info.path)
    stream: int | None = plan.stream_index
    calibration, edits, axis = _placement(plan, None)
    exact: Path | None = None
    try:
        if source is not None and plan.stream_index in source.prepared.pgs_references:
            exact = candidate.with_name(candidate.name + ".sup")
            _write_pass_sup(source, plan, exact, cancelled)
            path, stream = exact, None
            calibration, edits, axis = _placement(plan, source)
        source_language = str(getattr(track, "language", "") or "und")
        edited = plan.language if plan.language and plan.language != source_language else ""
        artifact = write_ocr_text(path, stream, calibration, candidate, session=ocr,
                                  language=plan.language or source_language, entry_language=edited,
                                  ffmpeg=tools.ffmpeg,
                                  ffprobe=tools.ffprobe,
                                  observation_end_ms=(info.duration_s or 0) * 1000 or None,
                                  cancel_event=CallbackEvent(cancelled) if cancelled is not None else None,
                                  srt=plan.plan is not None and plan.plan.extension == ".srt",
                                  corrections=plan.corrections, edits=edits, **axis)
    except OcrUnavailable as exc:
        raise JobError(f"Conversion OCR impossible : {exc.reason}.", EXIT_VALIDATION) from exc
    except OcrError as exc:
        raise JobError(f"Conversion OCR en échec : {exc}.", EXIT_WORKFLOW) from exc
    except SubtitleSyncError as exc:
        if cancelled is not None and cancelled():
            raise TaskCancelledError() from exc
        raise JobError(f"Conversion OCR : {exc}", EXIT_WORKFLOW) from exc
    finally:
        if exact is not None:
            exact.unlink(missing_ok=True)
    notes = [*artifact.warnings, *filter(None, [doubt_warning(artifact.text)])]
    for note in notes:
        if warn is not None:
            warn(note)
    if artifact.path is None:
        raise JobError("Conversion OCR : aucun texte reconnu, rien à écrire."
                       if not plan.edits and plan.calibration is None else _NOTHING_LEFT,
                       EXIT_WORKFLOW)


def _write_pass_sup(source: BlurayExtractionSource, plan: ExtractionPlan, output: Path,
                    cancelled: Callable[[], bool] | None) -> None:
    """``.sup`` exact (90 kHz) d'une piste PGS de la lecture unique, sur la chronologie de l'artefact."""
    from core.bluray_p7.pgs import PgsDecodeError
    from core.bluray_p7.subtitles import write_sup

    prepared = source.prepared
    try:
        write_sup(prepared.pgs_references[plan.stream_index], output, in_90k=prepared.in_90k,
                  out_90k=prepared.out_90k, origin_90k=prepared.origin_90k, cancelled=cancelled)
    except PgsDecodeError as exc:
        raise JobError(f"Extraction PGS : {exc}", EXIT_WORKFLOW) from exc


def _extract_retouched(info: FileInfo, plan: ExtractionPlan, candidate: Path, *, tools: ExtractTools,
                       source: BlurayExtractionSource | None, cancelled: Callable[[], bool] | None,
                       warn: Callable[[str], None] | None) -> None:
    """Sous-titre retouché, dans le format et sur la chronologie de l'extraction ordinaire (sans conversion)."""
    from core.workflows.common.sync_rewrite import EmptySubtitleRewrite
    from core.workflows.remux_models import RemuxError
    from core.workflows.sync_ownership import subtitle_kind

    _kind, track = resolve_track(info, plan.stream_index)
    image = subtitle_kind(str(track.codec)) == "image"
    try:
        if image:
            _write_retouched_images(info, plan, candidate, tools=tools, source=source, cancelled=cancelled, warn=warn)
        else:
            _write_retouched_text(info, plan, track, candidate, tools=tools, cancelled=cancelled, warn=warn)
    except EmptySubtitleRewrite as exc:
        raise JobError(_NOTHING_LEFT, EXIT_WORKFLOW) from exc
    except RemuxError as exc:
        raise JobError(f"Extraction du sous-titre retouché : {exc}", EXIT_WORKFLOW) from exc


def _write_retouched_images(info: FileInfo, plan: ExtractionPlan, candidate: Path, *, tools: ExtractTools,
                            source: BlurayExtractionSource | None, cancelled: Callable[[], bool] | None,
                            warn: Callable[[str], None] | None) -> None:
    from core.runner import TaskCancelledError
    from core.subtitles.bitmap_artifact import write_retimed_bitmap
    from core.subtitles.cues import SubtitleSyncError
    from core.workflows.common.sync_rewrite import CallbackEvent, EmptySubtitleRewrite

    sup = plan.plan is not None and plan.plan.extension == ".sup"
    path: Path = Path(info.path)
    stream: int | None = plan.stream_index
    calibration, edits, axis = _placement(plan, None)
    exact: Path | None = None

    def check() -> None:
        if cancelled is not None and cancelled():
            raise TaskCancelledError()

    try:
        if source is not None and (rank := source.prepared.tracks.get(plan.stream_index)) is not None:
            calibration, edits, axis = _placement(plan, source)
            path, stream = source.prepared.path, rank
            if sup and plan.stream_index in source.prepared.pgs_references:
                exact = candidate.with_name(candidate.name + ".sup")
                _write_pass_sup(source, plan, exact, cancelled)
                path, stream = exact, None
        artifact = write_retimed_bitmap(
            path, stream, calibration, candidate, ffmpeg=tools.ffmpeg, ffprobe=tools.ffprobe,
            cancel_event=CallbackEvent(cancelled) if cancelled is not None else None, check=check, edits=edits,
            sup=sup, **axis)
    except SubtitleSyncError as exc:
        check()
        raise JobError(f"Extraction du sous-titre retouché : {exc}", EXIT_WORKFLOW) from exc
    finally:
        if exact is not None:
            exact.unlink(missing_ok=True)
    for note in artifact.warnings:
        if warn is not None:
            warn(note)
    if artifact.path is None:
        raise EmptySubtitleRewrite(_NOTHING_LEFT)


def _write_retouched_text(info: FileInfo, plan: ExtractionPlan, track: Any, candidate: Path, *, tools: ExtractTools,
                          cancelled: Callable[[], bool] | None, warn: Callable[[str], None] | None) -> None:
    import tempfile

    from core.lang_tags import Rfc5646LanguageTags
    from core.subtitles.sources import active_dispositions
    from core.workflows.common.audio_timestamps import standalone_subtitle_shift
    from core.workflows.common.sync_rewrite import SyncRewriteService, normalized_rewrite_codec

    service = SyncRewriteService(ffmpeg_bin=tools.ffmpeg, ffprobe_bin=tools.ffprobe, warn_cb=warn)
    shift = (standalone_subtitle_shift(info.ffprobe_json, plan.stream_index, ffmpeg=tools.ffmpeg)
             if info.ffprobe_json else 0.0)
    with tempfile.TemporaryDirectory(prefix="muxiveo-extract-") as folder:
        text = service.rewrite_subtitle_text(
            source=Path(info.path), stream_index=plan.stream_index, codec_key=normalized_rewrite_codec(track.codec),
            offset_ms=0, tmp_dir=Path(folder), token="piste", cancel_cb=cancelled,
            calibration=plan.calibration or SyncCalibration.linear(shift * 1000), edits=plan.edits)
        if plan.plan is not None and plan.plan.extension != ".mks":
            shutil.copyfile(text, candidate)
            return
        # Balise de la source telle quelle, sinon la langue relevée à l'inspection.
        language = ((track.raw or {}).get("tags") or {}).get("language") or Rfc5646LanguageTags.to_iso639_2(
            track.language or "") or "und"
        flags = "+".join(sorted(active_dispositions(track.raw))) or "0"
        service.wrap_subtitle_text(text, candidate, cancel_cb=cancelled, stream_args=[
            "-metadata:s:0", f"language={language}",
            *(["-metadata:s:0", f"title={track.title}"] if track.title else []), "-disposition:0", flags])


def read_attachment(path: Path, local_index: int) -> bytes:
    """Contenu d'une pièce jointe Matroska (rang ``local_index``), sans lire les autres."""
    from core.matroska.reader import MatroskaReader

    return MatroskaReader(path).attachment_data(local_index)


def extract(
    info: FileInfo,
    plan: ExtractionPlan,
    output: Path,
    *,
    tools: ExtractTools,
    run: RunCommand,
    force: bool = False,
    existing: ExistingPolicy | None = None,
    progress_args: Sequence[str] = (),
    attachment_reader: Callable[[Path, int], bytes] = read_attachment,
    work_root: Path | None = None,
    cancelled: Callable[[], bool] | None = None,
    source: BlurayExtractionSource | None = None,
    warn: Callable[[str], None] | None = None,
    ocr: Any = None,
) -> Path:
    """Extrait ``plan`` vers ``output`` (candidat ``.partial`` publié à la fin).

    ``existing`` : sort d'une destination présente (défaut : d'après ``force``), décidé sous la réservation.
    ``source`` : lecture unique d'une playlist Blu-ray P7 préparée pour toute la demande
    (:func:`prepare_bluray_extraction`) ; à défaut, un plan qui en a besoin la prépare pour lui seul dans
    ``work_root`` (``cancelled`` interrompt ses étapes internes).
    """
    output = Path(output).expanduser()
    if source is None and needs_single_pass(plan):
        from core.bluray import disc_write_conflict

        conflict = disc_write_conflict(output, [info.path])  # avant toute préparation
        if conflict:
            raise JobError(conflict, EXIT_ARGS)
        check_outputs([Path(output)], source=Path(info.path), force=True)  # dossier, source : avant la passe
        own = prepare_bluray_extraction(info, [plan], tools=tools, run=run, work_root=work_root, output_path=output,
                                        cancelled=cancelled, warn=warn)
        try:
            return extract(info, plan, output, tools=tools, run=run, force=force, existing=existing,
                           progress_args=progress_args, attachment_reader=attachment_reader, cancelled=cancelled,
                           source=own, warn=warn)
        finally:
            if own is not None:
                own.close()
    policy = existing or ExistingPolicy.from_force(force)
    if policy.refuses_existing and output.exists():
        raise JobError(f"Sortie déjà existante : {output} (utiliser --force)", EXIT_EXISTS)
    if output.resolve() == Path(info.path).resolve():
        raise JobError("Extraction : la sortie ne peut pas être la source.", EXIT_ARGS)
    from core.bluray import disc_write_conflict

    # Sortie dans l'arborescence d'un disque lu, alias d'un fichier qu'il lit, structure de disque : refus, même
    # avec --force (rejoué sous la réservation).
    conflict = disc_write_conflict(output, [info.path])
    if conflict:
        raise JobError(conflict, EXIT_ARGS)
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        reservation = OutputReservation.acquire(output, existing=policy)
    except OutputBusyError as exc:
        raise ApiError(ErrorCode.BUSY, str(exc)) from exc
    except OutputRefusedError as exc:  # apparue entre-temps, ou changée depuis la confirmation
        raise JobError(str(exc), EXIT_EXISTS) from exc
    candidate: Path | None = None
    scratch: Path | None = None
    try:
        conflict = disc_write_conflict(output, [info.path])
        if conflict:
            raise JobError(conflict, EXIT_ARGS)
        candidate = reserve_candidate(output)
        # BL : dovi_tool demux écrit aussi l'EL (``-e`` obligatoire), dans un candidat jeté à la fin.
        if plan.layer == "bl" and plan.physical_layer_index is None:
            scratch = reserve_candidate(output.with_name(output.name + ".el"))
        if plan.ocr:
            _extract_text(info, plan, candidate, tools=tools, ocr=ocr, source=source, cancelled=cancelled, warn=warn)
        elif plan.edits or plan.calibration is not None:
            _extract_retouched(info, plan, candidate, tools=tools, source=source, cancelled=cancelled, warn=warn)
        elif source is not None and _extract_from_pass(source, plan, candidate, tools=tools, run=run,
                                                        progress_args=progress_args, cancelled=cancelled):
            pass  # tiré de la lecture unique : aucune lecture de la playlist
        elif plan.kind == "attachment" and not plan.attached_pic:
            if plan.attachment is None:
                raise ValueError("Pièce jointe à extraire non désignée.")
            candidate.write_bytes(attachment_reader(Path(info.path), plan.attachment))
        elif plan.layer != "stream":
            commands = layer_commands(plan.layer, tools, Path(info.path), plan.stream_index, candidate,
                                      scratch or candidate, physical_layer_index=plan.physical_layer_index)
            for position, cmd in enumerate(commands):
                try:
                    run(cmd, f"extract-{plan.layer}")
                    break
                except JobError:
                    if position == len(commands) - 1:
                        raise
                    candidate.unlink(missing_ok=True)
        else:
            run(stream_command(plan, tools, Path(info.path), candidate, progress_args, info.ffprobe_json),
                f"extract-{plan.kind}-{plan.stream_index}")
        empty_sup = (source is not None and plan.kind == "subtitle" and plan.plan is not None
                     and plan.plan.extension == ".sup" and plan.stream_index in source.prepared.pgs_references)
        if not candidate.exists() or (candidate.stat().st_size == 0 and not empty_sup):
            raise JobError("Extraction : sortie vide (piste sans données ou couche absente).", EXIT_VALIDATION)
        if cancelled is not None and cancelled():
            from core.runner import TaskCancelledError

            raise TaskCancelledError()  # annulation pendant une étape interne : rien n'est publié
        reservation.publish(candidate)
    except OutputChangedError as exc:  # destination modifiée pendant l'extraction : les deux sont conservés
        raise JobError(str(exc), EXIT_EXISTS) from exc
    except OutputCommitError:  # publication refusée : le candidat est conservé, comme l'annonce l'erreur
        raise
    except BaseException:
        if candidate is not None:
            try:
                candidate.unlink(missing_ok=True)
            except OSError as cleanup:  # l'issue initiale (annulation, échec) reste celle signalée
                if warn is not None:
                    warn(f"Extraction : candidat {candidate} non supprimé ({cleanup}).")
        raise
    finally:
        try:
            if scratch is not None:
                scratch.unlink(missing_ok=True)
        except OSError as cleanup:
            if warn is not None:
                warn(f"Extraction : fichier temporaire {scratch} non supprimé ({cleanup}).")
        finally:
            reservation.release()
    return output
