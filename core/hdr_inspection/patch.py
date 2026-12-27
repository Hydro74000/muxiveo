"""Correction des métadonnées HDR d'un fichier sans réencodage (HDR Studio).

HDR10 statique (MaxCLL/MaxFALL et écran de mastering : SEI du flux et élément Colour du conteneur), RPU Dolby Vision
(``dovi_tool editor`` : L6, zone active L5, L11, écran de mastering du RPU, retrait CM v4.0) et
HDR10+ (retrait, écran ciblé, profil A, plafond). Flux vidéo extrait en Annex B, corrigé par les
outils, puis replacé bloc pour bloc dans une copie du MKV (autres pistes, chapitres, pièces
jointes et tags conservés) ; publication protégée de la sortie (candidat ``.partial``).
"""
from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from core.hdr_inspection.json_stream import iter_json_array, read_json_head
from core.hdr_inspection.pq import nits_to_pq
from core.hdr_inspection.snapshot import PRIMARY_SETS
from core.i18n import translate_text
from core.metadata_tools import annexb_command
from core.output_commit import ExistingPolicy, OutputCommitError, OutputReservation, reserve_candidate
from core.runner import TaskCancelledError

if TYPE_CHECKING:
    from core.hdr_inspection.inspector import InspectionReport
    from core.hdr_inspection.measure import ImageMeasurement
    from core.workflows.encode.runtime.dovi_rpu_gaps import RpuGaps

#: Lance une commande (liste), lève en cas d'échec ou d'annulation.
RunCommand = Callable[[list[str]], object]
StepCallback = Callable[[str, float, float], None]
#: Place gardée pour les fichiers de travail tirés de la miniature, en plus de 2 % de la source.
_MINIATURE_MARGIN = 64 << 20
#: Avertissement d'exécution : (code stable, message, champs structurés).
WarnCallback = Callable[[str, str, dict], None]
#: Avertissement des outils quand le RPU ou le JSON HDR10+ n'a pas le nombre d'images du flux.
_LENGTH_MISMATCH_RE = re.compile(r"mismatched lengths?[^\n]*", re.IGNORECASE)
_VERSION_RE = re.compile(r'"Version"\s*:\s*"([^"]*)"')
#: Valeurs L11 (Dolby Vision) : type de contenu.
L11_CONTENT_TYPES = (0, 1, 2, 3, 4)


class PatchError(RuntimeError):
    """Correction impossible (entrée, place, outil)."""


class PatchCancelled(Exception):
    """Correction annulée par l'utilisateur."""


@dataclass(frozen=True)
class MasteringEdit:
    """Écran de mastering (SMPTE ST 2086) : primaires nommées (``PRIMARY_SETS``), luminances en nits."""

    primaries: str
    min_nits: float
    max_nits: float

    def __post_init__(self) -> None:
        if self.primaries not in PRIMARY_SETS:
            raise ValueError(translate_text("Primaires inconnues : {name}", name=self.primaries))
        if not (0 < self.max_nits <= 10000 and 0 <= self.min_nits < self.max_nits and self.min_nits <= 50):
            raise ValueError(translate_text(
                "Écran de mastering invalide : luminance max. de 1 à 10 000 nits, min. inférieure à la max."))

    def master_display(self) -> str:
        """Chaîne x265 ``G(x,y)B(x,y)R(x,y)WP(x,y)L(max,min)`` (unités SEI : 0,00002 et 0,0001 nit)."""
        red, green, blue, white = PRIMARY_SETS[self.primaries]

        def point(xy: tuple[float, float]) -> str:
            return f"({round(xy[0] * 50000)},{round(xy[1] * 50000)})"

        return (f"G{point(green)}B{point(blue)}R{point(red)}WP{point(white)}"
                f"L({round(self.max_nits * 10000)},{round(self.min_nits * 10000)})")

    def colour(self) -> tuple[float, float, float, float, float, float, float, float, float, float]:
        """Élément Matroska MasteringMetadata : R, G, B, blanc (x, y), luminances max. et min."""
        red, green, blue, white = PRIMARY_SETS[self.primaries]
        return (*red, *green, *blue, *white, float(self.max_nits), float(self.min_nits))


@dataclass(frozen=True)
class StaticEdit:
    """HDR10 statique écrit dans le flux (SEI) et le conteneur (Colour) ; ``None`` : conservé."""

    max_cll: int | None = None
    max_fall: int | None = None
    mastering: MasteringEdit | None = None

    def __post_init__(self) -> None:
        if (self.max_cll is None) != (self.max_fall is None):
            raise ValueError(translate_text("MaxCLL et MaxFALL se modifient ensemble."))
        if self.max_cll is not None and self.max_fall is not None and (
                not (0 <= self.max_cll <= 65535 and 0 <= self.max_fall <= 65535)
                or self.max_fall > max(self.max_cll, 0) > 0):
            raise ValueError(translate_text("MaxCLL/MaxFALL invalides : MaxFALL doit rester sous MaxCLL."))

    @property
    def light_levels(self) -> tuple[int, int] | None:
        return None if self.max_cll is None or self.max_fall is None else (self.max_cll, self.max_fall)

    def is_empty(self) -> bool:
        return self.light_levels is None and self.mastering is None


#: Primaires L9 (index Dolby Vision) → primaires nommées de l'écran de mastering.
_L9_PRIMARIES = {0: "Display P3", 1: "BT.709", 2: "BT.2020"}


def standard_mastering(peak_nits: float | None, primaries: str = "Display P3") -> MasteringEdit:
    """Écran de mastering usuel couvrant ``peak_nits`` : 1000 nits (0,0001), sinon 4000 (0,005), sinon 10 000."""
    if peak_nits is None or peak_nits <= 1000:
        return MasteringEdit(primaries, 0.0001, 1000)
    if peak_nits <= 4000:
        return MasteringEdit(primaries, 0.005, 4000)
    return MasteringEdit(primaries, 0.0001, 10000)


def suggested_mastering(report: InspectionReport,
                        measurement: ImageMeasurement | None = None) -> tuple[MasteringEdit, str]:
    """Écran de mastering proposé et sa provenance : L6 du RPU, écran du RPU (L0), sinon standard selon le pic.

    Primaires : celles du MDCV du fichier si reconnues, sinon L9 du RPU, sinon Display P3.
    """
    dovi = report.dovi
    current = report.snapshot.mastering
    primaries = current.primaries if current is not None and current.primaries in PRIMARY_SETS else None
    if primaries is None and dovi is not None and dovi.l9_primaries:
        primaries = _L9_PRIMARIES.get(dovi.l9_primaries[0])
    primaries = primaries or "Display P3"
    if dovi is not None:
        sets = [item for item in dovi.l6 if item.max_mastering > 0]
        if sets:
            l6 = max(sets, key=lambda item: item.frames)
            if l6.min_mastering < l6.max_mastering:
                return MasteringEdit(primaries, float(l6.min_mastering), float(l6.max_mastering)), "l6"
        if dovi.source_display:
            low, high = dovi.source_display[0]
            if 0 <= low < high:
                return MasteringEdit(primaries, float(low), float(high)), "source_display"
    peaks: list[float] = []
    if measurement is not None and measurement.frames:
        peaks.append(float(measurement.max_cll()))
    hdr10plus = report.hdr10plus
    if not peaks and hdr10plus is not None and hdr10plus.frames:
        peaks.append(hdr10plus.credible_peak_nits())
    if not peaks and dovi is not None and dovi.frames:
        peaks.append(dovi.l1_peak_nits())
    return standard_mastering(max(peaks) if peaks else None, primaries), "standard"


@dataclass(frozen=True)
class RpuEdit:
    """Modifications du RPU (``None`` : conservé)."""

    #: L6 : luminance max. du mastering (nits), min. (nits), MaxCLL, MaxFALL.
    l6: tuple[int, float, int, int] | None = None
    #: Zone active L5 de toutes les images : gauche, droite, haut, bas (pixels).
    active_area: tuple[int, int, int, int] | None = None
    #: L11 : type de contenu, point blanc, mode de référence.
    l11: tuple[int, int, bool] | None = None
    #: Écran de mastering du RPU (source_min_pq / source_max_pq), en nits.
    source_display: tuple[float, float] | None = None
    remove_cmv4: bool = False

    def is_empty(self) -> bool:
        return not (self.l6 or self.active_area or self.l11 or self.source_display or self.remove_cmv4)

    def editor_config(self) -> dict:
        """Configuration JSON de ``dovi_tool editor``."""
        config: dict = {}
        if self.l6 is not None:
            max_mastering, min_mastering, max_cll, max_fall = self.l6
            config["level6"] = {
                "max_display_mastering_luminance": int(max_mastering),
                "min_display_mastering_luminance": int(round(min_mastering * 10000)),
                "max_content_light_level": int(max_cll),
                "max_frame_average_light_level": int(max_fall),
            }
        if self.active_area is not None:
            left, right, top, bottom = (int(v) for v in self.active_area)
            config["active_area"] = {"crop": False, "edits": {"all": 0},
                                     "presets": [{"id": 0, "left": left, "right": right, "top": top, "bottom": bottom}]}
        if self.l11 is not None:
            content, whitepoint, reference = self.l11
            config["level11"] = {"content_type": int(content), "whitepoint": int(whitepoint),
                                 "reference_mode_flag": bool(reference)}
        if self.source_display is not None:
            low, high = self.source_display
            config["min_pq"] = int(round(float(nits_to_pq(low)) * 4095))
            config["max_pq"] = int(round(float(nits_to_pq(high)) * 4095))
        if self.remove_cmv4:
            config["remove_cmv4"] = True
        return config


@dataclass(frozen=True)
class Hdr10PlusEdit:
    remove: bool = False
    #: TargetedSystemDisplayMaximumLuminance (nits) de toutes les images.
    targeted_display: int | None = None
    #: Courbe de Bézier retirée : profil A.
    drop_bezier: bool = False
    #: Plafond (nits) des MaxScl, AverageRGB et percentiles (valeurs saturées, pics aberrants).
    cap_nits: float | None = None
    #: HDR10+ recalculé depuis la mesure de l'image : (``ImageMeasurement``, débuts de plans), profil A.
    recompute: tuple[object, object] | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        # Profil A (Bézier retirée) et HDR10+ recalculé imposent une cible 0 : une cible positive serait annoncée
        # par le plan puis écrite 0 (contradiction refusée ici, pour l'onglet Édition comme pour hdr.patch).
        if self.targeted_display and (self.drop_bezier or self.recompute is not None):
            raise ValueError(translate_text(
                "HDR10+ : cible d'affichage (TSDML) incompatible avec le profil A ou le recalcul (cible 0 imposée)."))

    def is_empty(self) -> bool:
        return not (self.remove or self.targeted_display is not None or self.drop_bezier or self.cap_nits
                    or self.recompute is not None)


@dataclass(frozen=True)
class PatchPlan:
    source: Path
    stream_index: int
    output: Path
    static: StaticEdit | None = None
    rpu: RpuEdit | None = None
    hdr10plus: Hdr10PlusEdit | None = None
    notes: tuple[str, ...] = field(default=())
    #: Sort d'une sortie déjà présente, décidé sous la réservation (None : remplacement admis).
    existing: ExistingPolicy | None = field(default=None, compare=False)
    #: Images de la source sans RPU (rangs d'affichage), relevées par :func:`analyze_rpu_gaps` ;
    #: ``rpu_gaps_checked`` faux : relevé fait par le patcher lui-même avant la réinjection du RPU.
    rpu_gaps: "RpuGaps | None" = field(default=None, compare=False)
    rpu_gaps_checked: bool = field(default=False, compare=False)
    #: Compte exact des images de la piste (vérifié avant le plan) : HDR10+ recalculé d'un autre nombre d'images
    #: refusé avant l'injection.
    expected_frames: int | None = field(default=None, compare=False)

    @property
    def writes_per_frame(self) -> bool:
        """HDR10+ recalculé depuis la mesure (écriture image par image) : compte exact vérifié exigé."""
        return self.hdr10plus is not None and self.hdr10plus.recompute is not None and not self.hdr10plus.remove

    def is_empty(self) -> bool:
        return ((self.static is None or self.static.is_empty()) and (self.rpu is None or self.rpu.is_empty())
                and (self.hdr10plus is None or self.hdr10plus.is_empty()))


def transform_hdr10plus(source: Path, target: Path, edit: Hdr10PlusEdit) -> int:
    """Réécrit le JSON HDR10+ (lecture en flux) ; renvoie le nombre d'images."""
    head = read_json_head(source)
    profile_match = re.search(r'"HDR10plusProfile"\s*:\s*"([^"]*)"', head)
    version = _VERSION_RE.search(head)
    profile = "A" if edit.drop_bezier else (profile_match.group(1) if profile_match else "A")
    cap = int(round(edit.cap_nits * 10)) if edit.cap_nits else None
    firsts: list[int] = []
    lengths: list[int] = []
    frame = 0
    with Path(target).open("w", encoding="utf-8") as out:
        out.write(json.dumps({"HDR10plusProfile": profile, "Version": version.group(1) if version else "1.0"},
                             separators=(",", ":")).join(('{"JSONInfo":', ',"SceneInfo":[')))
        for frame, info in enumerate(iter_json_array(source, key="SceneInfo")):
            if not isinstance(info, dict):
                raise PatchError(translate_text("JSON HDR10+ invalide (image {frame}).", frame=frame))
            if edit.drop_bezier:
                info.pop("BezierCurveData", None)
                info["TargetedSystemDisplayMaximumLuminance"] = 0
            elif edit.targeted_display is not None:
                info["TargetedSystemDisplayMaximumLuminance"] = int(edit.targeted_display)
            luminance = info.get("LuminanceParameters")
            if cap is not None and isinstance(luminance, dict):
                luminance["MaxScl"] = [min(int(v), cap) for v in luminance.get("MaxScl") or ()]
                if isinstance(luminance.get("AverageRGB"), int):
                    luminance["AverageRGB"] = min(luminance["AverageRGB"], cap)
                distribution = luminance.get("LuminanceDistributions") or {}
                indices = distribution.get("DistributionIndex") or []
                values = distribution.get("DistributionValues") or []
                # Position 10 : pourcentage de pixels ≤ 100 nits, jamais plafonné.
                distribution["DistributionValues"] = [v if i == 10 else min(int(v), cap) for i, v in zip(indices, values)]
            if info.get("SceneFrameIndex") == 0 or not firsts:
                firsts.append(frame)
                lengths.append(0)
            lengths[-1] += 1
            out.write(("," if frame else "") + json.dumps(info, separators=(",", ":")))
        out.write('],"SceneInfoSummary":' + json.dumps(
            {"SceneFirstFrameIndex": firsts, "SceneFrameNumbers": lengths}, separators=(",", ":"))
                  + ',"ToolInfo":{"Tool":"Muxiveo HDR Studio","Version":"1.0"}}')
    return frame + 1 if firsts else 0


def _existing(path: Path) -> Path:
    probe = Path(path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return probe


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(_existing(path)).free


def _same_volume(first: Path, second: Path) -> bool:
    try:
        return _existing(first).stat().st_dev == _existing(second).stat().st_dev
    except OSError:
        return False


def analyze_rpu_gaps(plan: PatchPlan, report: "InspectionReport | None" = None, *,
                     cancelled: Callable[[], bool] | None = None) -> "RpuGaps | None":
    """Images de la source sans RPU, à compléter avant la réinjection du RPU édité (None : rien à réinjecter, ou
    rangs non localisables dans ce flux).

    Sans lecture quand le rapport dynamique compte autant de RPU que d'images (compte exact) ; sinon lecture
    complète de la piste (MKV : blocs et horodatages ; HEVC brut : POC). Annulation → :class:`PatchCancelled`.
    """
    if plan.rpu is None or plan.rpu.is_empty():
        return None
    from core.workflows.encode.runtime.dovi_rpu_gaps import RpuGaps, scan_annexb_rpu_gaps, scan_rpu_gaps

    snapshot = getattr(report, "snapshot", None)
    dovi = getattr(report, "dovi", None)
    if snapshot is not None and dovi is not None and snapshot.frames_exact and snapshot.frames == dovi.frames:
        return RpuGaps(frames=int(dovi.frames), missing=(), with_el=(), trailing=False)
    source = Path(plan.source)
    try:
        if source.suffix.lower() == ".mkv":
            return scan_rpu_gaps(source, plan.stream_index, cancelled=cancelled)
        return scan_annexb_rpu_gaps(source, cancelled=cancelled)
    except InterruptedError as exc:
        raise PatchCancelled() from exc
    except Exception as exc:  # noqa: BLE001 — flux non localisable : comportement des outils, avertissement relevé
        from core.matroska.hevc.access_units import HevcStreamCancelled

        if isinstance(exc, HevcStreamCancelled):
            raise PatchCancelled() from exc
        return None


def rpu_completion_warning(gaps: "RpuGaps") -> tuple[str, dict]:
    """Avertissement ``dovi_rpu_completed`` : message et champs structurés (rangs, images)."""
    ranks = ", ".join(str(rank) for rank in gaps.missing[:8]) + ("…" if len(gaps.missing) > 8 else "")
    message = translate_text("{count} image(s) de la source sans RPU Dolby Vision (rangs d'affichage {ranks}) : RPU "
                             "de l'image précédente répété à leur rang.", count=len(gaps.missing), ranks=ranks)
    return message, {"ranks": list(gaps.missing), "frames": gaps.frames}


class MetadataPatcher:
    """Exécute un :class:`PatchPlan` dans ``work_dir`` (dossier process jetable).

    ``on_step(libellé, début, largeur)`` est appelé avant chaque commande : la fenêtre reçoit le
    pourcentage de l'outil ; un outil à deux balayages 0→100 % (``inject-rpu``, ``hdr10plus_tool
    inject``) occupe deux fenêtres consécutives de même largeur.
    """

    def __init__(self, *, ffmpeg_bin: str, dovi_tool_bin: str, hdr10plus_bin: str, run_cmd: RunCommand,
                 work_dir: Path, on_step: StepCallback | None = None,
                 on_stage: Callable[[str], None] | None = None,
                 cancelled: Callable[[], bool] | None = None,
                 progress: Callable[[float], None] | None = None,
                 warn: WarnCallback | None = None) -> None:
        self._ffmpeg, self._dovi, self._hdr10plus = ffmpeg_bin, dovi_tool_bin, hdr10plus_bin
        self._warn = warn
        self._run = run_cmd
        self._work = Path(work_dir)
        self._on_step = on_step
        self._on_stage = on_stage
        self._cancelled = cancelled or (lambda: False)
        self._progress = progress

    def _step(self, label: str, start: float, span: float, stage: str) -> None:
        """Nouvelle étape : ``stage`` = identifiant stable (``on_stage``), ``label`` = texte affiché (``on_step``)."""
        if self._cancelled():
            raise PatchCancelled
        if self._on_stage is not None:
            self._on_stage(stage)
        if self._on_step is not None:
            self._on_step(label, start, span)

    def _report(self, fraction: float) -> None:
        """Avancement global (0–1) d'une étape Python ; lève :class:`PatchCancelled` sur annulation."""
        if self._cancelled():
            raise PatchCancelled
        if self._progress is not None:
            self._progress(fraction)

    def _emit_warning(self, code: str, message: str, **fields: object) -> None:
        if self._warn is not None:
            self._warn(code, message, dict(fields))

    def _tool(self, cmd: list[str], *, strict: bool = False) -> object:
        """Lance un outil ; ses avertissements de longueur (RPU / HDR10+ ≠ images) sont restitués, jamais tus.

        ``strict`` (HDR10+ recalculé, une entrée par image) : écart de longueur → :class:`PatchError`, rien publié."""
        output = self._run(cmd)
        if isinstance(output, str):
            for match in _LENGTH_MISMATCH_RE.finditer(output):
                if strict:
                    raise PatchError(translate_text(
                        "{tool} : {detail} — HDR10+ recalculé d'un autre nombre d'images que la vidéo, correction "
                        "refusée.", tool=Path(cmd[0]).name, detail=match.group(0).strip()))
                self._emit_warning("tool_length_mismatch", translate_text(
                    "{tool} : {detail} (métadonnées complétées ou tronquées par l'outil).",
                    tool=Path(cmd[0]).name, detail=match.group(0).strip()))
        return output

    def _complete_rpu(self, plan: PatchPlan, edited: Path) -> Path:
        """RPU édité complété aux rangs d'affichage des images de la source qui n'en ont pas (RPU précédent)."""
        gaps = plan.rpu_gaps if plan.rpu_gaps_checked else analyze_rpu_gaps(plan, cancelled=self._cancelled)
        if gaps is None or not gaps.missing:
            return edited
        from core.workflows.encode.runtime.dovi_rpu_gaps import fill_rpu_gaps

        completed = self._work / "rpu_edit_complete.bin"
        fill_rpu_gaps(dovi_tool_bin=self._dovi, rpu_input=edited, output_rpu=completed, positions=gaps.missing,
                      run_cmd=self._run)
        message, fields = rpu_completion_warning(gaps)
        self._emit_warning("dovi_rpu_completed", message, **fields)
        return completed

    def _check_space(self, plan: PatchPlan, *, miniature: bool = False) -> None:
        size = plan.source.stat().st_size
        # Flux Annex B courant + suivant dans le dossier de travail (miniature : quelques Mo) ; copie complète à
        # côté de la sortie (les deux sur le même volume : somme des besoins).
        work_need = (0.02 * size + _MINIATURE_MARGIN if miniature else 2.1 * size) + (
            1.05 * size if _same_volume(self._work, plan.output.parent) else 0)
        if _free_bytes(self._work) < work_need:
            raise PatchError(translate_text(
                "Espace insuffisant dans le dossier de travail : {needed} Go nécessaires.",
                needed=round(work_need / 1e9, 1)))
        if _free_bytes(plan.output.parent) < 1.05 * size:
            raise PatchError(translate_text(
                "Espace insuffisant à côté de la sortie : {needed} Go nécessaires.", needed=round(1.05 * size / 1e9, 1)))

    def _miniature(self, plan: PatchPlan, output: Path, start: float, span: float) -> bool:
        """Miniature de la piste corrigée (:mod:`core.matroska.hevc.miniature`) ; False si elle n'en admet pas."""
        from core.matroska.hevc.miniature import MiniatureError, write_miniature

        try:
            write_miniature(plan.source, output, track_index=plan.stream_index, cancel_cb=self._cancelled,
                            progress_cb=lambda fraction: self._report(start + span * fraction))
            return True
        except MiniatureError:
            output.unlink(missing_ok=True)
            return False

    def run(self, plan: PatchPlan) -> Path:
        """Corrige ``plan.source`` vers ``plan.output`` ; renvoie la sortie publiée."""
        source, output = Path(plan.source), Path(plan.output)
        if plan.is_empty():
            raise PatchError(translate_text("Aucune modification demandée."))
        if output.resolve() == source.resolve():
            raise PatchError(translate_text("La sortie doit être un autre fichier que la source."))
        suffix = source.suffix.lower()
        if suffix not in {".mkv", ".hevc", ".h265", ".265"}:
            raise PatchError(translate_text("Correction réservée aux fichiers MKV et HEVC bruts."))
        self._check_space(plan, miniature=suffix == ".mkv")
        steps = ["extract"] if suffix == ".mkv" else []
        if plan.rpu is not None and not plan.rpu.is_empty():
            steps.append("rpu")
        if plan.hdr10plus is not None and not plan.hdr10plus.is_empty():
            steps.append("hdr10plus")
        if plan.static is not None and not plan.static.is_empty():
            steps.append("static")
        steps.append("write")
        # Poids ≈ volume lu/écrit. HEVC brut : RPU/HDR10+ 3 à 4 passes outil, SEI et écriture 2. MKV : les outils ne
        # lisent que la miniature de la piste, le fichier n'est réécrit qu'une fois.
        weights = ({"extract": 1.0, "rpu": 0.6, "hdr10plus": 0.4, "static": 0.1, "write": 4.0} if suffix == ".mkv"
                   else {"rpu": 4.0, "hdr10plus": 4.0, "static": 2.0, "write": 2.0})
        total_weight = sum(weights[step] for step in steps)
        position = 0.0
        current = source
        miniature = False
        from core.matroska.hevc.access_units import HevcStreamCancelled, write_valid_nal_units
        from core.matroska.hevc.miniature import MiniatureError, restored_unit
        from core.matroska.hevc.payload_rewriter import HevcPayloadAlignmentError, rewrite_file_video_payloads
        from core.matroska.writer import MatroskaWriteCancelled

        temporaries: list[Path] = []

        def advance(produced: Path) -> Path:
            nonlocal current
            if current != source:
                current.unlink(missing_ok=True)
            current = produced
            return produced

        try:
            with OutputReservation.acquire(output, existing=plan.existing) as reservation:
                if "extract" in steps:
                    span = weights["extract"] / total_weight
                    self._step(translate_text("Extraction du flux vidéo…"), position, span, "extract_video")
                    target, reduced = self._work / "video.hevc", self._work / "miniature.mkv"
                    temporaries += [reduced, target]
                    miniature = self._miniature(plan, reduced, position, span)
                    if not miniature:
                        self._check_space(plan)
                    self._run(annexb_command(self._ffmpeg, reduced if miniature else source,
                                             0 if miniature else plan.stream_index, str(target)))
                    reduced.unlink(missing_ok=True)
                    advance(target)
                    position += span
                if "rpu" in steps:
                    assert plan.rpu is not None
                    span = weights["rpu"] / total_weight
                    label = translate_text("Édition du RPU Dolby Vision…")
                    window = span / 3  # extract-rpu, puis inject-rpu (analyse + réécriture)
                    self._step(label, position, window, "edit_rpu")
                    rpu, edited, config = self._work / "rpu.bin", self._work / "rpu_edit.bin", self._work / "rpu_edit.json"
                    temporaries += [rpu, edited, config]
                    config.write_text(json.dumps(plan.rpu.editor_config()), encoding="utf-8")
                    self._run([self._dovi, "extract-rpu", "-i", str(current), "-o", str(rpu)])
                    self._step(label, position + window, window, "edit_rpu")
                    self._run([self._dovi, "editor", "-i", str(rpu), "-j", str(config), "-o", str(edited)])
                    completed = self._complete_rpu(plan, edited)
                    if completed != edited:
                        temporaries.append(completed)
                    target = self._work / "video_rpu.hevc"
                    temporaries.append(target)
                    self._step(label, position + window, window, "edit_rpu")
                    self._tool([self._dovi, "inject-rpu", "-i", str(current), "-r", str(completed), "-o", str(target)])
                    advance(target)
                    position += span
                if "hdr10plus" in steps:
                    assert plan.hdr10plus is not None
                    span = weights["hdr10plus"] / total_weight
                    label = translate_text("Édition du HDR10+…")
                    extract_json = plan.hdr10plus.recompute is None and not plan.hdr10plus.remove
                    # Balayages outil : extract 1, inject 2 (il remplace tout HDR10+ présent), remove 1 seul.
                    window = span if plan.hdr10plus.remove else span / (3 if extract_json else 2)
                    sub = position
                    self._step(label, sub, window, "edit_hdr10plus")
                    extracted, edited_json = self._work / "hdr10plus.json", self._work / "hdr10plus_edit.json"
                    temporaries += [extracted, edited_json]
                    if plan.hdr10plus.recompute is not None and not plan.hdr10plus.remove:
                        # Statistiques de la mesure → JSON profil A, puis options éventuelles (TSDML, plafond).
                        from core.fel.hdr10plus import statistics_from_measurement, write_hdr10plus_json

                        write_hdr10plus_json(statistics_from_measurement(*plan.hdr10plus.recompute), extracted)
                        written = transform_hdr10plus(extracted, edited_json, plan.hdr10plus)
                        extracted.unlink(missing_ok=True)
                        if plan.expected_frames is not None and written != plan.expected_frames:
                            raise PatchError(translate_text(
                                "HDR10+ recalculé : {written} images pour {expected} dans la piste, correction "
                                "refusée.", written=written, expected=plan.expected_frames))
                    elif not plan.hdr10plus.remove:
                        self._run([self._hdr10plus, "extract", str(current), "-o", str(extracted)])
                        transform_hdr10plus(extracted, edited_json, plan.hdr10plus)
                        extracted.unlink(missing_ok=True)
                        sub += window
                        self._step(label, sub, window, "edit_hdr10plus")
                    target = self._work / "video_hdr10plus.hevc"
                    temporaries.append(target)
                    if plan.hdr10plus.remove:
                        self._run([self._hdr10plus, "remove", "-i", str(current), "-o", str(target)])
                    else:
                        self._tool([self._hdr10plus, "inject", "-i", str(current), "-j", str(edited_json),
                                    "-o", str(target)], strict=plan.writes_per_frame)
                    advance(target)
                    position += span
                if "static" in steps:
                    assert plan.static is not None
                    span = weights["static"] / total_weight
                    self._step(translate_text("HDR10 statique du flux…"), position, span, "static_hdr")
                    from core.workflows.hevc_static_hdr_metadata import replace_static_hdr_sei_file

                    target = self._work / "video_static.hevc"
                    temporaries.append(target)
                    levels, mastering = plan.static.light_levels, plan.static.mastering
                    start, part = position, span
                    result = replace_static_hdr_sei_file(
                        current, target, master_display=mastering.master_display() if mastering else "",
                        max_cll=f"{levels[0]},{levels[1]}" if levels else "",
                        progress_cb=lambda fraction: self._report(start + part * fraction))
                    if not result.applied:
                        raise PatchError(translate_text("SEI HDR10 statiques non écrits dans le flux."))
                    advance(target)
                    position += span
                if self._cancelled():
                    raise PatchCancelled
                span = weights["write"] / total_weight
                self._step(translate_text("Écriture du fichier corrigé…"), position, span, "write")
                candidate = reserve_candidate(output)
                keep_candidate = False
                total = source.stat().st_size
                report = self._progress
                start = position
                try:
                    if suffix == ".mkv":
                        removed = rewrite_file_video_payloads(
                            source=source, track_index=plan.stream_index, injected_hevc=current, output=candidate,
                            restore=restored_unit if miniature else None,
                            light_levels=plan.static.light_levels if plan.static else None,
                            mastering=plan.static.mastering.colour() if plan.static and plan.static.mastering else None,
                            cancel_cb=self._cancelled,
                            progress_cb=(lambda p: report(start + span * _write_fraction(p, total)))
                            if report is not None else None).discarded_nal_units
                    else:
                        # HEVC brut : copie du flux corrigé sans ses NAL invalides (comme la sortie Matroska).
                        size = max(1, current.stat().st_size)
                        removed = write_valid_nal_units(
                            current, candidate, cancel_cb=self._cancelled,
                            progress_cb=(lambda read: report(start + span * min(1.0, read / size)))
                            if report is not None else None)
                    if removed:
                        self._emit_warning("invalid_nal_removed", translate_text(
                            "Flux vidéo : {count} NAL à en-tête invalide retirée(s) (ignorées par les "
                            "décodeurs) — fichier corrigé conforme.", count=removed), count=removed)
                    if self._cancelled():
                        raise PatchCancelled
                    try:
                        reservation.publish(candidate)
                    except OutputCommitError:
                        # Publication refusée (destination apparue ou modifiée) : le fichier corrigé
                        # reste à côté de la sortie ; l'erreur en donne le chemin pour le récupérer.
                        keep_candidate = True
                        raise
                except BaseException:
                    if not keep_candidate:
                        candidate.unlink(missing_ok=True)
                    raise
            return output
        except (TaskCancelledError, MatroskaWriteCancelled, HevcStreamCancelled) as exc:
            raise PatchCancelled from exc
        except (HevcPayloadAlignmentError, MiniatureError) as exc:  # image perdue, déplacée ou changée par un outil
            raise PatchError(str(exc)) from exc
        finally:
            for item in temporaries:
                if item != source:
                    item.unlink(missing_ok=True)


def _write_fraction(progress: object, total_bytes: int) -> float:
    """Avancement de l'écriture Matroska (0–1) : pourcentage du writer, sinon octets écrits / source."""
    percent = getattr(progress, "percent", None)
    if isinstance(percent, (int, float)):
        return max(0.0, min(1.0, percent / 100))
    written = getattr(progress, "bytes_written", 0)
    return max(0.0, min(1.0, written / total_bytes)) if total_bytes > 0 and isinstance(written, int) else 0.0
