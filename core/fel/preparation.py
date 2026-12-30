"""Confirmation au lancement et état de reprise BL d'une piste."""
from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Callable

from core.fel.context import FelExecution
from core.fel.devices import FelDevicePlan
from core.fel.decoding import G0, required_level, supports_decode_policy
from core.fel.engine import (
    FelCancelled,
    FelDecodeFailed,
    FelEngine,
    FelError,
    FelSource,
    frame_statistics_supported,
    precision_supported,
)
from core.runner import TaskCancelledError
from core.workflows.encode.dovi_policy import sub_profile_from_value, wants_fel_bake
from core.workflows.encode.models import VideoEncodeSettings
from core.workflows.encode.runtime.dovi_geometry import extract_dovi_rpu
from core.workflows.encode.runtime.dovi_static_hdr import estimate_static_hdr_from_rpu


CHROMA_LOCATIONS = frozenset({"left", "center", "topleft", "top", "bottomleft", "bottom"})


def supports_chroma_setparams(ffmpeg: str, capture: Callable[[list[str]], str]) -> bool:
    """Sonde l'option réelle, y compris les builds anciens avec rétroportage.

    Appelé seulement pendant la préparation du worker : les constructeurs de
    commandes et les aperçus synchrones de l'interface n'exécutent aucune sonde.
    """
    help_text = str(capture([ffmpeg, "-hide_banner", "-h", "filter=setparams"]) or "")
    return re.search(r"(?m)^\s+chroma_location\s+<", help_text) is not None


def source_chroma_location(ffprobe: str, source: Path, stream: int, capture: Callable[[list[str]], str]) -> str:
    """Position chroma déclarée par la piste ; à défaut celle du HEVC non signalé (left)."""
    text = str(capture([ffprobe, "-v", "error", "-select_streams", str(stream), "-show_entries",
                        "stream=chroma_location", "-of", "json", str(source)]) or "")
    try:
        # JSON : le CSV ajoute des champs vides pour la side data Dolby Vision.
        streams = json.loads(text[text.index("{"):text.rindex("}")+1]).get("streams") or [{}]
        value = str(streams[0].get("chroma_location") or "").lower()
    except (ValueError, AttributeError, IndexError):
        value = ""
    return value if value in CHROMA_LOCATIONS else "left"


def requested(video: VideoEncodeSettings) -> bool:
    return wants_fel_bake(video.bake_dovi_fel, sub_profile_from_value(video.dovi_source_profile), video.codec)


def _hevc_output(video: VideoEncodeSettings) -> bool:
    codec = str(video.codec or "").lower()
    return codec == "libx265" or "hevc" in codec


def recomputes_hdr10plus(video: VideoEncodeSettings) -> bool:
    """HDR10+ recalculé demandé, sortie HEVC (hdr10plus_tool) : copie HDR10+ active et choix « recompute », ou
    HDR10+ généré depuis le Dolby Vision (toujours l'image produite)."""
    wanted = video.generate_hdr10plus or (video.copy_hdr10plus and video.fel_hdr10plus == "recompute")
    return bool(wanted and _hevc_output(video) and not video.tonemap_to_sdr)


#: Provenances des MaxCLL/MaxFALL déduites automatiquement (source, RPU) : remplacées par la mesure.
_AUTOMATIC_LIGHT_LEVELS = {"source", "rpu_estimate", "source_metadata", "fel_rpu_l1_estimate"}
#: Provenances estimées depuis le RPU : jamais conservées face à une mesure.
_ESTIMATED_LIGHT_LEVELS = {"rpu_estimate", "fel_rpu_l1_estimate"}


def measured_by_engine(video: VideoEncodeSettings) -> VideoEncodeSettings:
    """MaxCLL/MaxFALL différés jusqu'aux statistiques du moteur vidéo ; ceux que déclare la source (pas une
    estimation) restent la référence de ``written_light_levels``."""
    provenance = video.static_hdr_light_level_source or video.static_hdr_metadata_source
    declared = "" if provenance in _ESTIMATED_LIGHT_LEVELS else video.max_cll
    return replace(video, restore_source_light_levels=declared, max_cll="",
                   static_hdr_light_level_source="restore_frame_statistics")


def measures_light_levels(video: VideoEncodeSettings) -> bool:
    """MaxCLL/MaxFALL exacts de l'image reconstruite : HDR10 statique écrit, valeurs non saisies, sortie HEVC.

    Les valeurs de la source décrivent la BL ; le plugin mesure l'image produite et les valeurs exactes
    remplacent celles du flux après l'encodage (SEI CLL et élément Colour).
    """
    provenance = video.static_hdr_light_level_source or video.static_hdr_metadata_source
    return bool(video.inject_hdr_meta and not video.tonemap_to_sdr and _hevc_output(video)
                and (not video.max_cll or provenance in _AUTOMATIC_LIGHT_LEVELS))


def prepare_fel(
    video: VideoEncodeSettings, *, source: Path, work_dir: Path, index: int,
    ffmpeg: str, dovi: str, threads: int, run: Callable[[list[str]], object],
    ffprobe: str = "ffprobe",
    capture: Callable[[list[str]], str], cancelled: Callable[[], bool], log: Callable[[str, str], None],
    engine_loader: Callable[[], FelEngine] | None = None,
    source_rpu: Path | None = None,
) -> VideoEncodeSettings:
    """``source_rpu`` : RPU d'origine (mode 0) déjà extrait et complété par la préparation, réutilisé tel quel."""
    if not requested(video):
        return video
    prefix = f"Piste vidéo #{index} — "
    try:
        engine = (engine_loader or FelEngine.installed)()
        if source_rpu is not None and source_rpu.is_file():
            rpu = source_rpu
        else:
            rpu = work_dir / f"fel_original_{index}.bin"
            extract_dovi_rpu(source=source, stream_index=video.stream_index, ffmpeg_bin=ffmpeg,
                             dovi_tool_bin=dovi, output_rpu=rpu,
                             run_cmd=run, mode="0")
        kind = engine.classify(rpu, cancelled)
        if kind != "fel":
            if video.bluray_dovi_el_type == "FEL":
                raise FelError(f"Le RPU de la playlist n'est plus reconnu comme FEL ({kind}).")
            log("INFO", prefix + f"Reconstruction FEL sans effet ({kind}).")
            return replace(video, bake_dovi_fel=False)
        devices = engine.devices()
        choice = video.fel_device
        if choice not in {"auto", "cpu"} and not any(d.uuid == choice for d in devices):
            log("WARN", prefix + "GPU FEL mémorisé indisponible : choix automatique pour cette exécution.")
            choice = "auto"
        plan = FelDevicePlan(choice, devices, video, log, precision_supported=precision_supported(engine))
        # Moteur muxiveo-rife (interpolation RIFE, Restauration) : il limite le débit et partage le GPU ;
        # une seule image FEL en vol suffit (mesures de bout en bout du plugin) et économise la mémoire vidéo.
        workers = 1 if video.uses_engine() else None
        statistics: Path | None = None
        if recomputes_hdr10plus(video) or measures_light_levels(video):
            if frame_statistics_supported(engine):
                statistics = work_dir / f"fel_statistics_{index}.jsonl"
            else:
                log("WARN", prefix + "Extension mvo-fel antérieure à 0.3.0 : HDR10+ et MaxCLL/MaxFALL de la source "
                    "conservés (mettre à jour l'extension pour les mesurer sur l'image reconstruite).")
        context = FelExecution(FelSource(engine, source, video.stream_index, max(1, threads), video.input_frame_rate, plan,
                                         precision=video.fel_precision, render_workers=workers,
                                         statistics_path=statistics),
                               rpu, video.max_cll, video.static_hdr_light_level_source,
                               source_chroma_location(ffprobe, source, video.stream_index, capture),
                               supports_chroma_setparams(ffmpeg, capture), statistics)
        result = replace(video, fel_context=context, source_color_transfer="smpte2084")
        mastering = dv_master_display(video, rpu, dovi, capture)
        if mastering:
            result = replace(result, master_display=mastering,
                             fel_context=replace(context, original_master_display=video.master_display))
            log("INFO", prefix + "Master Display de l'image reconstruite : luminance du master Dolby Vision (L6 du "
                "RPU), primaires de la source : " + mastering + ".")
        if statistics is not None:
            # MaxCLL/MaxFALL exacts mesurés pendant l'encodage, insérés ensuite : rien de provisoire
            # n'est transmis à l'encodeur.
            if measures_light_levels(video):
                result = replace(result, max_cll="", static_hdr_light_level_source="fel_frame_statistics")
            log("INFO", prefix + ("HDR10+ et MaxCLL/MaxFALL recalculés" if recomputes_hdr10plus(video)
                                  else "MaxCLL/MaxFALL mesurés") + " sur l'image reconstruite (statistiques du plugin).")
        elif video.inject_hdr_meta and not video.tonemap_to_sdr:
            if video.max_cll:
                # Valeurs de la source (mesurées sur le master) : bien plus proches que le L1 du RPU, maximum
                # robuste et moyenne de codes PQ qui sous-estiment MaxCLL et MaxFALL.
                log("INFO", prefix + f"MaxCLL/MaxFALL de la source conservés : {video.max_cll}.")
            else:
                estimate = estimate_static_hdr_from_rpu(dovi, rpu, capture, prefer_l1=True)
                result = replace(result, max_cll=estimate.max_cll, static_hdr_light_level_source="fel_rpu_l1_estimate")
                log("WARN", prefix + f"MaxCLL/MaxFALL absents de la source, estimés depuis L1 (sous-estimés) : "
                    f"{estimate.max_cll or 'indisponibles'}.")
        if video.copy_hdr10plus and (statistics is None or not recomputes_hdr10plus(video)):
            log("WARN", prefix + "HDR10+ conservé depuis la source : il décrit la BL, pas l'image reconstruite.")
        log("INFO", prefix + "FEL confirmé : reconstruction active avant les filtres et l'encodage.")
        return result
    except FelCancelled as exc:
        raise TaskCancelledError() from exc
    except (FelError, OSError, RuntimeError) as exc:
        if cancelled() or isinstance(exc, TaskCancelledError):
            raise TaskCancelledError() from exc
        if video.bluray_dovi_el_type == "FEL":
            raise FelError(f"{prefix}reconstruction FEL Blu-ray indisponible : {exc}") from exc
        log("WARN", prefix + f"Reconstruction indisponible ({exc}) : repli BL.")
        return replace(video, bake_dovi_fel=False, fel_context=None)


#: Méthodes de génération HDR10+ liées à l'image reconstruite : caduques après une reprise sur le BL.
_FEL_GENERATION_METHODS = frozenset({"fel_statistics", "measure_reconstructed"})


def relaunch_video(video: VideoEncodeSettings, error: BaseException) -> VideoEncodeSettings | None:
    """Réglages de la reprise complète, FEL conservé, après un décodage GPU interrompu : décodage processeur.
    ``None`` : autre échec, ou décodage processeur déjà utilisé (reprise sur le BL)."""
    context = video.fel_context
    if context is None or not isinstance(error, FelDecodeFailed) or required_level(context.source.decode) == G0:
        return None
    source = context.source
    if source.statistics_path is not None:
        source.statistics_path.unlink(missing_ok=True)
    plan = source.device_plan
    if plan is not None:
        plan = plan.relaunch(lost=error.device_lost, cpu=not supports_decode_policy(source.engine))
    return replace(video, fel_context=replace(context, source=replace(source, decode=G0, device_plan=plan)))


def fallback_video(video: VideoEncodeSettings) -> VideoEncodeSettings:
    """Réglages de la reprise sur le BL ; HDR10+ généré sur l'image reconstruite invalidé (JSON à refaire)."""
    context = video.fel_context
    if context is None:
        return video
    restored = replace(video, fel_context=None, bake_dovi_fel=False,
                       max_cll=context.original_max_cll, static_hdr_light_level_source=context.original_light_source)
    if video.generate_hdr10plus and video.hdr10plus_generation_method in _FEL_GENERATION_METHODS:
        restored = replace(restored, generated_hdr10plus_json=None, hdr10plus_generation_method="")
    if context.original_master_display:
        restored = replace(restored, master_display=context.original_master_display)
    # Image du BL encore débruitée ou accentuée : sa luminance reste mesurée par le moteur.
    measured = video.static_hdr_light_level_source == "restore_frame_statistics"
    return measured_by_engine(restored) if measured else restored


_LUMINANCE = re.compile(r"L\(\s*\d+\s*,\s*\d+\s*\)")


def dv_master_display(video: VideoEncodeSettings, rpu: Path, dovi: str, capture: Callable[[list[str]], str]) -> str:
    """Master Display de l'image reconstruite : celui du master Dolby Vision ; "" si inchangé.

    Le FEL intégré remplace la BL (grade HDR10 de la source) par le master DV, que décrit le L6 du RPU :
    le Master Display repris de la source garde ses primaires (L9 absent en CM v2.9) et prend la luminance
    du L6 (sinon de ``source_max_pq``). Saisie manuelle, provenance inconnue ou champ vide : inchangé.
    """
    current = (video.master_display or "").strip()
    if (not video.inject_hdr_meta or video.tonemap_to_sdr or not current
            or video.static_hdr_master_display_source != "source" or _LUMINANCE.search(current) is None):
        return ""
    # Seule la luminance est retenue : pas de comptage complet des L9.
    estimate = estimate_static_hdr_from_rpu(dovi, rpu, capture, count_l9=lambda *_args: None)
    if getattr(estimate, "luminance_source", "") not in {"rpu_l6", "rpu_source_pq"}:
        return ""
    luminance = _LUMINANCE.search(str(getattr(estimate, "master_display", "")))
    if luminance is None:
        return ""
    proposed = _LUMINANCE.sub(luminance.group(0), current)
    return proposed if proposed != current else ""
