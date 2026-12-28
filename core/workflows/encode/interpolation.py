"""
core/workflows/encode/interpolation.py — Interpolation d'images RIFE (muxiveo-rife).

Le binaire ``muxiveo-rife`` (extension mvo-rife, dépôt muxiveo-plugins) lit et écrit du y4m :
la vidéo passe par un pipeline de trois processus reliés par des pipes ::

    ffmpeg (décodage + filtres logiciels) | muxiveo-rife | encodeur

Public:
    INTERPOLATION_PRESETS, INTERPOLATION_MODELS, INTERPOLATION_FACTORS, INTERPOLATION_MODES
    PipelineCommand          — commande finale précédée d'étages amont
    InterpolationSource      — couleur / décalage de départ de la source
    probe_interpolation_source(...)
    build_decode_stage(...), build_rife_stage(...)
    expand_rpu_file(...), expand_hdr10plus_json(...)
"""

from __future__ import annotations

import functools
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, TypeVar, cast

from core.bluray import append_ffmpeg_input_args, ffprobe_input_args
from core.matroska.editors.dovi import minimum_dovi_level
from core.metadata_tools import run_metadata_tool
from core.subprocess_utils import ProbeCancelledError, run_detection, subprocess_text_kwargs
from core.pipeline_command import PipelineCommand, command_stages
from core.version import MVO_RIFE_CONTRACT

if TYPE_CHECKING:
    from core.workflows.encode.models import RestoreSettings, VideoEncodeSettings

# Images transmises au moteur sous Restauration : 10 bits (précision de sortie du réseau, tramage), 4:2:0
RESTORE_DECODE_FORMAT = "yuv420p10le"

@dataclass(frozen=True)
class InterpolationPreset:
    """Préréglage qualité : moteur muxiveo-rife, modèle RIFE et arguments supplémentaires.

    Moteur, modèle et arguments viennent du ``presets.json`` de l'extension installée (``rife_presets``) ;
    ``force_fast`` et ``ultra`` restent définis par Muxiveo (règles de l'interface).
    """

    engine: str           # rife | hybrid (RIFE + compensation de mouvement par blocs)
    model: str
    force_fast: bool = False  # mode Fast (--uhd) imposé
    ultra: bool = False       # candidats supplémentaires du sélecteur (--ultra) : mode Normal et TTA x1 imposés
    args: tuple[str, ...] = ()  # options supplémentaires fournies par l'extension


# Moteur hybride : barreaux et motifs fins répétitifs gardés droits là où RIFE les fait onduler.
# v4.6 : meilleur VMAF moyen, débit le
# plus élevé et VRAM la plus basse ; v4.15 : meilleur résultat hybride (coût ≈ 2 × RIFE) ;
# Light = v4.15-lite toujours en mode Fast (petites cartes) ; Ultra = hybride avec RIFE inversé en candidat
# supplémentaire du sélecteur appris (muxiveo-rife 1.6.0).
# Qualité / Ultra : RIFE v4.15 affiné par Muxiveo (mvo2 : déformations finales bicubiques, plus de finesse) ; moteur
# sans ses couches ou modèle incomplet : mvo1 (``compatible_preset``).
INTERPOLATION_PRESETS: dict[str, InterpolationPreset] = {
    "fast": InterpolationPreset("rife", "rife-v4.6"),
    "balanced": InterpolationPreset("hybrid", "rife-v4.6"),
    "quality": InterpolationPreset("hybrid", "rife-v4.15-mvo2"),
    "ultra": InterpolationPreset("hybrid", "rife-v4.15-mvo2", ultra=True),
    "light": InterpolationPreset("rife", "rife-v4.15-lite", force_fast=True),
}
# Modèle de repli de Qualité et Ultra, connu de tous les moteurs publiés.
_FALLBACK_MODEL = "rife-v4.15-mvo1"
# Ancien préréglage « max » (presets enregistrés) : remplacé par « quality ».
INTERPOLATION_LEGACY_QUALITIES: dict[str, str] = {"max": "quality"}
INTERPOLATION_MODELS: dict[str, str] = {name: preset.model for name, preset in INTERPOLATION_PRESETS.items()}
# Préréglages qui imposent le mode Fast (--uhd).
INTERPOLATION_FAST_QUALITIES: frozenset[str] = frozenset(
    name for name, preset in INTERPOLATION_PRESETS.items() if preset.force_fast
)
# Préréglages Ultra : mode Normal et TTA x1 imposés (muxiveo-rife refuse --ultra avec --uhd ou --tta).
INTERPOLATION_ULTRA_QUALITIES: frozenset[str] = frozenset(
    name for name, preset in INTERPOLATION_PRESETS.items() if preset.ultra
)
INTERPOLATION_DEFAULT_QUALITY = "quality"
INTERPOLATION_FACTORS: tuple[float, ...] = (2, 2.5, 3, 4)
# Anciennes cadences cibles, conservées pour la compatibilité des projets enregistrés.
INTERPOLATION_TARGET_FPS: tuple[str, ...] = ("60000/1001", "60/1")
# Mode de calcul du flux optique : "fast" = muxiveo-rife --uhd (flux à demi-résolution).
INTERPOLATION_MODES: tuple[str, ...] = ("normal", "fast")
# Version minimale de muxiveo-rife : modèles v4.6 / v4.15-lite et --uhd (release 1.1.0).
RIFE_MIN_VERSION: tuple[int, int, int] = (1, 1, 0)
# Moyennage TTA (--tta) : nombre de passes moyennées par image interpolée (1 = désactivé).
INTERPOLATION_TTA_LEVELS: tuple[int, ...] = (1, 2, 4, 8)
RIFE_TTA_MIN_VERSION: tuple[int, int, int] = (1, 2, 0)
# Moteur hybride (--engine hybrid, flux optique NVIDIA facultatif) : release 1.3.0.
RIFE_HYBRID_MIN_VERSION: tuple[int, int, int] = (1, 3, 0)
# Plugin d'accélération NVIDIA TensorRT (--trt-plugin / --trt-cache) : release 1.4.0.
RIFE_TRT_MIN_VERSION: tuple[int, int, int] = (1, 4, 0)
# Préréglage Ultra (--ultra, sélecteur appris par blocs) : release 1.6.0.
RIFE_ULTRA_MIN_VERSION: tuple[int, int, int] = (1, 6, 0)
# Capacités annoncées par le binaire (--capabilities) et préréglages de l'extension (presets.json) : 1.7.0.
RIFE_CAPABILITIES_MIN_VERSION: tuple[int, int, int] = (1, 7, 0)
RIFE_FEATURE_CACHE_MIN_VERSION: tuple[int, int, int] = (1, 7, 1)
# Options des binaires antérieurs à --capabilities, selon leur version.
_LEGACY_RIFE_OPTIONS: tuple[tuple[tuple[int, int, int], frozenset[str]], ...] = (
    (RIFE_MIN_VERSION, frozenset({
        "input", "output", "factor", "fps", "model", "gpu", "matrix", "range", "chroma-loc", "scene-threshold",
        "uhd", "fp32", "padding", "threads", "allow-interlaced", "progress-interval", "quiet", "verbose",
        "list-gpus", "version",
    })),
    (RIFE_TTA_MIN_VERSION, frozenset({"tta"})),
    (RIFE_HYBRID_MIN_VERSION, frozenset({"engine", "nvof"})),
    (RIFE_TRT_MIN_VERSION, frozenset({"trt-plugin", "trt-cache", "backend"})),
    ((1, 5, 0), frozenset({"large-motion"})),
    (RIFE_ULTRA_MIN_VERSION, frozenset({"selector", "ultra"})),
    (RIFE_FEATURE_CACHE_MIN_VERSION, frozenset({"feature-cache", "feature-cache-reserve"})),
)


def interpolation_preset(quality: str | None, rife_bin: str | None = None) -> InterpolationPreset:
    """Préréglage d'un nom de qualité (ancien nom migré, inconnu → défaut), selon l'extension de ``rife_bin``."""
    presets = rife_presets(rife_bin) if rife_bin else INTERPOLATION_PRESETS
    name = INTERPOLATION_LEGACY_QUALITIES.get(str(quality or ""), str(quality or ""))
    return presets.get(name, presets[INTERPOLATION_DEFAULT_QUALITY])


def _rife_dir(rife_bin: str) -> Path | None:
    try:
        return Path(shutil.which(str(rife_bin)) or rife_bin).resolve().parent
    except OSError:
        return None


def rife_presets(rife_bin: str) -> dict[str, InterpolationPreset]:
    """Préréglages de l'extension (``presets.json`` à côté du binaire) ; table intégrée pour ce qui manque."""
    folder = _rife_dir(rife_bin)
    if folder is None:
        return dict(INTERPOLATION_PRESETS)
    try:
        info = (folder / "presets.json").stat()
        identity = (info.st_ino, info.st_size, info.st_mtime_ns)
    except OSError:
        return dict(INTERPOLATION_PRESETS)
    return dict(_rife_presets_cached(str(folder / "presets.json"), identity))


@functools.lru_cache(maxsize=8)
def _rife_presets_cached(path: str, identity: tuple[int, int, int]) -> tuple[tuple[str, InterpolationPreset], ...]:
    _ = identity
    presets = dict(INTERPOLATION_PRESETS)
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return tuple(presets.items())
    described = data.get("presets") if isinstance(data, dict) and data.get("schema") == 1 else None
    for name, base in INTERPOLATION_PRESETS.items():
        entry = described.get(name) if isinstance(described, dict) else None
        if not isinstance(entry, dict):
            continue
        engine, model, args = entry.get("engine"), entry.get("model"), entry.get("args", [])
        if engine not in ("rife", "hybrid") or not isinstance(model, str) or not model:
            continue
        if not isinstance(args, list) or not all(isinstance(a, str) and a for a in args):
            continue
        if any(a in ("-m", "--model") or a.startswith("--model=") for a in args):  # réservé au champ « model »
            continue
        presets[name] = InterpolationPreset(engine, model, base.force_fast, base.ultra, tuple(args))
    return tuple(presets.items())

# Intervalle des lignes ``progress`` de muxiveo-rife : alimentent la barre de
# progression (non journalisées, log verbose uniquement).
_RIFE_PROGRESS_INTERVAL_S = 2

_RIFE_PROGRESS_RE = re.compile(r"\[muxiveo-rife\] progress in=(\d+) out=(\d+)\b.*?\bfps=([\d.]+)")

_RIFE_VERSION_RE = re.compile(r"muxiveo-rife (\d+)\.(\d+)\.(\d+)")

_RIFE_MATRICES = {"bt709", "bt2020nc", "bt2020", "bt601", "smpte170m", "bt470bg", "smpte240m", "fcc"}
_RIFE_CHROMA_LOCATIONS = {"left", "center", "topleft"}
# Positions chroma (noms ffprobe) -> valeur H.273 de ``--chromaloc`` NVEncC.
_NVENCC_CHROMA_LOCATIONS = {"left": 0, "center": 1, "topleft": 2}
# Noms ffprobe -> NVEncC ; une valeur inconnue reste omise.
_NVENCC_PRIMARIES = {
    **{name: name for name in ("bt709", "smpte170m", "bt470m", "bt470bg", "smpte240m", "film", "bt2020")},
    "smpte428": "st428", "smpte431": "st431-2", "smpte432": "st432-1",
    "ebu3213": "ebu3213-e", "jedec-p22": "ebu3213-e",
}
_NVENCC_TRANSFERS = {name: name for name in ("bt709", "smpte170m", "bt470m", "bt470bg", "smpte240m", "linear", "log100", "log316",
                     "iec61966-2-4", "bt1361e", "iec61966-2-1", "bt2020-10", "bt2020-12", "smpte2084",
                     "smpte428", "arib-std-b67")}
_NVENCC_MATRICES = {
    **{name: name for name in ("bt709", "smpte170m", "bt470bg", "smpte240m", "fcc", "bt2020nc", "bt2020c")},
    "gbr": "GBR", "ycgco": "YCgCo",
    "chroma-derived-nc": "derived-ncl", "chroma-derived-c": "derived-cl",
    "ictcp": "ictco",
}

_RPU_START_CODE = b"\x00\x00\x00\x01"
# Niveau Dolby Vision maximal signalé (compatibilité des décodeurs TV, cf. sanitize_dovi_level).
_DOVI_MAX_COMPAT_LEVEL = 9


@dataclass(frozen=True)
class InterpolationSource:
    """Propriétés de la source utiles à l'étage RIFE et au réhorodatage."""

    matrix: str = "bt709"
    color_range: str = "limited"
    chroma_location: str = "left"
    # Écart (s) entre le départ du flux vidéo et celui du conteneur : le y4m
    # ne transporte pas de timestamps, l'encodeur le réapplique (-itsoffset).
    start_offset_s: float = 0.0
    is_vfr: bool = False
    # Cadence nominale imposée au décodage quand la source est VFR (y4m = CFR).
    cfr_rate: str = ""
    # Cadence du flux (avg_frame_rate, sinon r_frame_rate).
    frame_rate: str = ""
    # r_frame_rate du flux (rationnel exact d'une source CFR).
    nominal_rate: str = ""
    # Marquage couleur déclaré par la source ("" si absent) : le y4m ne le
    # transporte pas, l'encodeur doit le recevoir explicitement.
    primaries: str = ""
    transfer: str = ""
    colorspace: str = ""
    # Dimensions du flux source (0 si inconnues), avant recadrage et redimensionnement
    width: int = 0
    height: int = 0

    def setparams_filter(self, *, hdr_pq: bool = False, hdr_transfer: str = "", chroma: bool = False) -> str:
        """Filtre ``setparams`` posant le marquage couleur sur les images y4m.

        Depuis ffmpeg 7, l'encodeur lit ces propriétés sur les images : les options
        de sortie ``-color_*`` ne suffisent plus. ``hdr_pq`` : sortie HDR10 (BT.2020/PQ) ;
        ``hdr_transfer`` : "pq" ou "hlg" (BT.2020 + transfert correspondant) ; ``chroma`` :
        position chroma transmise au moteur reposée aussi (le y4m 10 bits ne la porte pas,
        une source « topleft » était sinon signalée « left »).
        """
        location = [("chroma_location", self.chroma_location)] if chroma else []
        if hdr_pq or hdr_transfer in {"pq", "hlg"}:
            trc = "arib-std-b67" if hdr_transfer == "hlg" else "smpte2084"
            values = [("color_primaries", "bt2020"), ("color_trc", trc), ("colorspace", "bt2020nc")]
            color_range = "tv"
        else:
            values = [(key, value) for key, value in (("color_primaries", self.primaries),
                                                      ("color_trc", self.transfer),
                                                      ("colorspace", self.colorspace)) if value]
            if not values:
                # « left » = position par défaut des décodeurs : rien à reposer.
                return f"setparams=chroma_location={self.chroma_location}" if chroma and self.chroma_location != "left" else ""
            color_range = "pc" if self.color_range == "full" else "tv"
        return "setparams=" + ":".join(f"{key}={value}" for key, value in (*values, ("range", color_range), *location))

    def nvencc_color_args(self) -> list[str]:
        """Options NVEncC rétablissant le marquage couleur de la source."""
        args = [opt for flag, value, mapping in (("--colorprim", self.primaries, _NVENCC_PRIMARIES),
                                                 ("--transfer", self.transfer, _NVENCC_TRANSFERS),
                                                 ("--colormatrix", self.colorspace, _NVENCC_MATRICES))
                if value in mapping for opt in (flag, mapping[value])]
        return [*args, "--colorrange", self.color_range] if args else []

    def nvencc_chroma_args(self) -> list[str]:
        """``--chromaloc`` NVEncC de la position chroma transmise au moteur (perdue par le pipe y4m)."""
        return ["--chromaloc", str(_NVENCC_CHROMA_LOCATIONS[self.chroma_location])]

    @property
    def decode_rate(self) -> str:
        """Cadence des trames remises à RIFE (après normalisation CFR éventuelle)."""
        return self.cfr_rate or self.frame_rate


def _float_or_none(value: object) -> float | None:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def interpolation_source_from_probe(
    stream: dict[str, object],
    *,
    format_start_time: object = None,
    tonemap_to_sdr: bool = False,
    p5_to_hdr10: bool = False,
) -> InterpolationSource:
    """Construit les propriétés d'interpolation depuis un flux ``ffprobe -show_streams``.

    Les images reçues par RIFE sont décrites telles que produites par les filtres :
    tone-mapping → BT.709 limité (prioritaire) ; source P5 convertie → BT.2020nc /
    PQ limité (la VUI P5 d'origine, IPT plage pleine, ne les décrit plus).
    """
    def declared(key: str) -> str:
        value = str(stream.get(key) or "").strip().lower()
        return "" if value in {"", "unknown", "unspecified", "reserved"} else value

    if tonemap_to_sdr:
        # Le tone mapping (avant RIFE) produit du BT.709 limité.
        matrix = "bt709"
        color_range = "limited"
        primaries = transfer = colorspace = "bt709"
    elif p5_to_hdr10:
        matrix = colorspace = "bt2020nc"
        color_range = "limited"
        primaries, transfer = "bt2020", "smpte2084"
    else:
        primaries, transfer, colorspace = declared("color_primaries"), declared("color_transfer"), declared("color_space")
        matrix = str(stream.get("color_space") or "").strip().lower()
        if matrix not in _RIFE_MATRICES:
            # matrice de calcul RIFE devinée (n'affecte pas le marquage déclaré)
            height = int(_float_or_none(stream.get("height")) or 0)
            if str(stream.get("color_transfer") or "").strip().lower() in {"smpte2084", "arib-std-b67"}:
                matrix = "bt2020nc"
            else:
                matrix = "bt709" if height > 576 else "bt601"
        color_range = "full" if str(stream.get("color_range") or "").strip().lower() in {"pc", "jpeg"} else "limited"

    chroma = str(stream.get("chroma_location") or "").strip().lower()
    if chroma not in _RIFE_CHROMA_LOCATIONS:
        chroma = "left"

    start_offset = 0.0
    stream_start = _float_or_none(stream.get("start_time"))
    container_start = _float_or_none(format_start_time)
    if stream_start is not None:
        start_offset = max(0.0, stream_start - (container_start or 0.0))

    r_rate = str(stream.get("r_frame_rate") or "")
    avg_rate = str(stream.get("avg_frame_rate") or "")
    is_vfr = bool(r_rate and avg_rate and r_rate != avg_rate and _rates_differ(r_rate, avg_rate))

    return InterpolationSource(
        matrix=matrix,
        color_range=color_range,
        chroma_location=chroma,
        start_offset_s=round(start_offset, 6),
        is_vfr=is_vfr,
        cfr_rate=nominal_cfr_rate(r_rate, avg_rate) if is_vfr else "",
        frame_rate=avg_rate if _rate_value(avg_rate) else r_rate,
        nominal_rate=r_rate if _rate_value(r_rate) else "",
        primaries=primaries,
        transfer=transfer,
        colorspace=colorspace,
        width=int(_float_or_none(stream.get("width")) or 0),
        height=int(_float_or_none(stream.get("height")) or 0),
    )


def stream_start_offset(ffprobe_bin: str, source: Path, stream_index: int) -> float:
    """Départ (s) d'un flux relativement au début du conteneur (0 si inconnu ou négatif)."""
    cmd = [ffprobe_bin, "-v", "error", "-print_format", "json", "-show_streams", "-show_format"]
    cmd.extend(ffprobe_input_args(source))
    try:
        # ffprobe configuré, arguments séparés et chemin média protégé, sans shell.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        result = subprocess.run(cmd, capture_output=True, check=False, timeout=30, **subprocess_text_kwargs())  # nosec B603
        payload = json.loads(result.stdout or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0.0
    stream: dict = next((s for s in payload.get("streams") or [] if int(s.get("index", -1)) == int(stream_index)), {})
    return interpolation_source_from_probe(
        stream, format_start_time=(payload.get("format") or {}).get("start_time")
    ).start_offset_s


def stream_start_time(ffprobe_bin: str, source: Path, stream_index: int) -> float:
    """Horodatage (s) du premier paquet d'un flux, sans référence au conteneur (0 si inconnu)."""
    stream = _probe_stream(ffprobe_bin, source, stream_index)
    value = _float_or_none(stream.get("start_time")) if stream else None
    return max(0.0, value or 0.0)


def probe_interpolation_source(
    ffprobe_bin: str,
    source: Path,
    stream_index: int,
    *,
    tonemap_to_sdr: bool = False,
    p5_to_hdr10: bool = False,
) -> InterpolationSource | None:
    """``InterpolationSource`` d'un flux sondé directement (None si la sonde échoue)."""
    stream = _probe_stream(ffprobe_bin, source, stream_index)
    if stream is None:
        return None
    return interpolation_source_from_probe(stream, tonemap_to_sdr=tonemap_to_sdr, p5_to_hdr10=p5_to_hdr10)


def nominal_cfr_rate(r_rate: str, avg_rate: str) -> str:
    """Cadence CFR de normalisation d'une source VFR (``r_frame_rate`` si plausible)."""
    r = _rate_value(r_rate)
    avg = _rate_value(avg_rate)
    if r and (not avg or r <= 2 * avg):
        return r_rate
    return avg_rate if avg else ""


def decode_normalization_rate(info: InterpolationSource, video: VideoEncodeSettings) -> str:
    """Cadence du filtre ``fps=`` unique du décodage y4m remis à RIFE ("" : aucun).

    Le y4m ne porte pas d'horodatage : le flux doit être régulier. Source VFR :
    cadence nominale. YADIF « une image par champ » double la cadence, mais en
    mode ``interlaced`` n'émet qu'une image par image progressive : sortie
    irrégulière, même sur source CFR. Avec ce désentrelacement, la normalisation
    se fait une seule fois, au double de la cadence nominale (la cadence source
    annulerait le doublement).
    """
    filters = video.filters
    if filters.field_rate_multiplier() < 2:
        return info.cfr_rate
    if not info.cfr_rate and str(filters.yadif_deint or "all").strip() != "interlaced":
        return ""  # CFR entièrement désentrelacé : deux images par image, flux régulier
    doubled_frame_rate = multiply_fps_expr(info.frame_rate, 2)
    if info.cfr_rate and doubled_frame_rate and not _rates_differ(info.cfr_rate, doubled_frame_rate, tolerance=0.01):
        # r_frame_rate = cadence des champs (H.264 entrelacé : 50/1 pour 25 images/s) : déjà le double.
        return info.cfr_rate
    return multiply_fps_expr(info.cfr_rate or info.nominal_rate or info.frame_rate, 2) or ""


def _rate_value(rate: str) -> float | None:
    num, _, den = rate.partition("/")
    try:
        n = float(num)
        d = float(den) if den else 1.0
    except ValueError:
        return None
    return n / d if d else None


def _rates_differ(left: str, right: str, *, tolerance: float = 0.001) -> bool:
    """Écart relatif > 0,1 % : au-delà des arrondis CFR (MP4 « 2997/100 » contre 30000/1001)."""
    a = _rate_value(left)
    b = _rate_value(right)
    if not a or not b:
        return False
    return abs(a - b) / max(a, b) > tolerance


# Décodage plus rapide que le moteur dans tous les cas ; un fil par cœur garde une image décodée chacun (1,1 Go en 4K
# sur 32 cœurs).
_DECODE_THREADS = 8


def build_decode_stage(
    ffmpeg_bin: str,
    source: Path | str,
    *,
    stream_index: int,
    vf: str = "",
    pre_input_args: Sequence[str] = (),
    thread_args: Sequence[str] = (),
) -> list[str]:
    """Étage 1 : décodage + filtres logiciels → y4m sur stdout."""
    cmd = [str(ffmpeg_bin), "-hide_banner", "-nostdin", "-loglevel", "error"]
    cmd.extend(["-threads", str(_DECODE_THREADS)])
    cmd.extend(pre_input_args)
    append_ffmpeg_input_args(cmd, source)
    cmd.extend(["-map", f"0:{int(stream_index)}"])
    if vf:
        cmd.extend(["-vf", vf])
    cmd.extend(thread_args)
    cmd.extend([
        "-fps_mode", "passthrough",
        "-an", "-sn", "-dn",
        "-f", "yuv4mpegpipe", "-strict", "-1", "-",
    ])
    return cmd


def restore_transfer(source: InterpolationSource) -> str:
    """Fonction de transfert des images transmises au moteur (après tone mapping éventuel) : pq | hlg | sdr."""
    transfer = (source.transfer or "").strip().lower()
    return "pq" if transfer == "smpte2084" else ("hlg" if transfer == "arib-std-b67" else "sdr")


def restore_engine_args(
    restore: RestoreSettings,
    *,
    transfer: str,
    model_dir: str = "",
    animation: bool = False,
    dither: str = "auto",
    sharpen: bool = False,
    fast: bool | None = None,
) -> list[str]:
    """Options de Restauration de muxiveo-rife (``--restore`` …) ; ``dither`` « 8 » : sortie 10 bits destinée à un
    encodeur 8 bits (codes multiples de 4, conversion exacte en aval) ; ``sharpen`` : le moteur accepte
    ``--restore-sharpen`` (compensation de netteté appliquée si ``restore.sharpen``) ; ``fast`` : mode rapide résolu
    (``restore_fast``), sinon celui du réglage (Auto → normal)."""
    args = ["--restore", restore.level, "--transfer", transfer or "sdr"]
    if restore.mode == "fast" if fast is None else fast:
        args.append("--restore-fast")
    if model_dir:
        args.extend(["--restore-model", str(model_dir)])
    if animation and restore.level == "auto":
        args.append("--restore-animation")
    if dither != "auto":
        args.extend(["--restore-dither", dither])
    if sharpen and restore.sharpen:
        args.extend(["--restore-sharpen", f"{RESTORE_SHARPEN_STRENGTH:g}"])
    return args


RESTORE_FAST_AUTO_WIDTH = 2560  # mode Auto : rapide au-delà de cette largeur (images transmises au moteur)


def engine_frame_size(video: VideoEncodeSettings, source: InterpolationSource) -> tuple[int, int]:
    """Taille des images transmises au moteur (recadrage puis redimensionnement du décodage) ; (0, 0) si inconnue."""
    if source.width <= 0 or source.height <= 0:
        return 0, 0
    from core.workflows.encode.domain.codecs import resolve_resize_dimensions
    from core.workflows.encode.runtime.dovi_geometry import absolute_dovi_crop
    crop = absolute_dovi_crop(video, (source.width, source.height))
    width = source.width - crop.left - crop.right
    height = source.height - crop.top - crop.bottom
    return resolve_resize_dimensions(width, height, video.resize) if width > 0 and height > 0 else (0, 0)


def restore_engine_width(video: VideoEncodeSettings, source: InterpolationSource) -> int:
    """Largeur des images transmises au moteur ; 0 si inconnue."""
    return engine_frame_size(video, source)[0]


def restore_fast(video: VideoEncodeSettings, source: InterpolationSource, capabilities: RifeCapabilities | None = None) -> bool:
    """Mode rapide effectif : choix explicite, sinon (Auto) au-delà de ``RESTORE_FAST_AUTO_WIDTH`` si le moteur livre
    les graphes rapides (capacités inconnues : supposés présents, comme pour la validation)."""
    mode = video.restoration.mode
    if mode != "auto":
        return mode == "fast"
    if capabilities is not None and "r2q" not in capabilities.restore_models:
        return False
    return restore_engine_width(video, source) > RESTORE_FAST_AUTO_WIDTH


def _animated(settings: RestoreSettings, animation: bool) -> bool:
    """Contenu animé : réglage « on », ou « auto » avec ``animation`` (genre)."""
    return settings.animation == "on" or (settings.animation == "auto" and animation)


def restore_args_for(video: VideoEncodeSettings, source: InterpolationSource, *, model_dir: str = "",
                     animation: bool = False, rife_bin: str = "",
                     cancel_event: threading.Event | None = None) -> list[str]:
    """Options de Restauration d'une piste ([] sans Restauration) : transfert des images transmises, contenu animé
    (réglage « on », ou « auto » avec ``animation`` : genre TMDB), tramage 8 bits si la sortie est en 8 bits,
    compensation de netteté si le moteur ``rife_bin`` la propose."""
    if not video.restores():
        return []
    from core.workflows.encode.domain.codecs import resolve_output_bit_depth
    settings = video.restoration
    animated = _animated(settings, animation)
    # Tramage 8 bits seulement si le débruitage est le dernier traitement ; sinon il quantifierait au milieu de la
    # chaîne (la réduction vient alors à l'écriture, ``engine_filter_args``, ou de l'encodeur).
    last = not video.sharpens() and not video.interpolates()
    args = restore_engine_args(settings, transfer=restore_transfer(source), model_dir=model_dir, animation=animated,
                               dither="8" if last and resolve_output_bit_depth(video) == 8 else "auto",
                               sharpen=bool(rife_bin) and settings.sharpen
                               and rife_supports(rife_bin, "restore-sharpen", cancel_event),
                               fast=restore_fast(video, source,
                                                 rife_capabilities(rife_bin, cancel_event) if rife_bin else None))
    return args


# Netteté (--sharpen) : force par niveau, calibrée sur banc (internal-docs/benchmarks/2026-12-22-nettete.md)
SHARPNESS_LEVELS: dict[str, float] = {"light": 0.25, "medium": 0.5, "strong": 1.0}
# Auto : force légère, montée par zone jusqu'à ce plafond sur les images interpolées, plus molles que le film (--sharpen-max ;
# banc du 2026-12-25 : au-delà, rien de visible)
SHARPNESS_AUTO_MAX = 2.0
# « Améliorer l'image » : netteté forte et contraste local des textures (option --relief)
ENHANCE_SHARPNESS, ENHANCE_RELIEF = 1.0, 0.6


def sharpen_args(video: VideoEncodeSettings, rife_bin: str = "", cancel_event: threading.Event | None = None) -> list[str]:
    """Options de la Netteté ; Auto : force constante légère sans interpolation ou avec un moteur sans force adaptée."""
    level = video.sharpness.level
    enhance = level == "enhance"
    args = ["--sharpen", f"{ENHANCE_SHARPNESS if enhance else SHARPNESS_LEVELS['light' if level == 'auto' else level]:g}"]
    if enhance:
        args.extend(["--relief", f"{ENHANCE_RELIEF:g}"])
    if (level == "auto" or enhance) and video.interpolates() and rife_bin and rife_supports(rife_bin, "sharpen-max", cancel_event):
        args.extend(["--sharpen-max", f"{SHARPNESS_AUTO_MAX:g}"])
    return args


def engine_filter_args(video: VideoEncodeSettings, source: InterpolationSource, *, model_dir: str = "",
                       animation: bool = False, rife_bin: str = "",
                       cancel_event: threading.Event | None = None) -> list[str]:
    """Options des traitements d'image du moteur ([] sans Restauration ni Netteté) : Restauration, Netteté, réduction
    unique à 8 bits à l'écriture, enchaînement en 16 bits, statistiques des trames si MaxCLL/MaxFALL ou les métadonnées sont contrôlés."""
    if not video.engine_filters():
        return []
    from core.workflows.encode.domain.codecs import resolve_output_bit_depth
    args = restore_args_for(video, source, model_dir=model_dir, animation=animation, rife_bin=rife_bin,
                            cancel_event=cancel_event)
    if not args:
        args = ["--transfer", restore_transfer(source) or "sdr"]
    elif (video.enhance and video.enhance_faces and not _animated(video.restoration, animation) and rife_bin
            and rebuilds_faces(rife_capabilities(rife_bin, cancel_event))):  # réseau appris sur de vrais visages
        args.append("--faces")
    if video.sharpens():
        args.extend(sharpen_args(video, rife_bin, cancel_event))
    if (resolve_output_bit_depth(video) == 8 and "--restore-dither" not in args and rife_bin
            and rife_supports(rife_bin, "output-depth", cancel_event)):
        args.extend(["--output-depth", "8"])  # moteur antérieur : réduction en fin de chaîne par l'encodeur
    # Plusieurs traitements : enchaînés en 16 bits, un seul arrondi à l'écriture (les images arrivent en 10 bits).
    if (video.restores() + video.sharpens() + video.interpolates() > 1 and rife_bin
            and rife_supports(rife_bin, "work-depth", cancel_event)):
        args.extend(["--work-depth", "16"])
    if video.restore_statistics is not None:  # luminance de l'image traitée (sources PQ)
        args.extend(["--frame-statistics", str(video.restore_statistics)])
        if video.restore_source_statistics is not None:
            args.extend(["--source-statistics", str(video.restore_source_statistics)])
    return args


def build_rife_stage(
    rife_bin: str,
    *,
    factor: float = 2,
    target_fps: str = "",
    quality: str,
    source: InterpolationSource,
    scene_threshold: float = 10.0,
    gpu: int = -1,
    mode: str = "normal",
    tta: int = 1,
    trt_plugin: str = "",
    trt_cache: str = "",
    interpolate: bool = True,
    restore_args: Sequence[str] = (),
    cancel_event: threading.Event | None = None,
) -> list[str]:
    """Étage 2 : muxiveo-rife (y4m stdin → y4m stdout), facteur entier ou cadence cible.

    ``restore_args`` (``engine_filter_args``) : Restauration avant l'interpolation, Netteté après ;
    ``interpolate=False`` : ces traitements seuls (``--factor 1``, sans les options d'interpolation).

    ``mode="fast"`` : flux optique calculé à demi-résolution (``--uhd``) ;
    ``tta`` > 1 : moyenne de ``tta`` passes (sens inverse, miroirs), coût x ``tta``.
    Préréglage hybride : ``--engine hybrid`` (flux optique NVIDIA utilisé s'il est disponible) ;
    préréglage Ultra : ``--ultra``, sans ``--uhd`` ni ``--tta`` (combinaisons refusées par muxiveo-rife).
    ``trt_plugin`` : dossier de l'accélération NVIDIA (TensorRT) ; muxiveo-rife revient seul sur Vulkan si
    elle est inutilisable (ne le passer qu'à un binaire qui prend en charge ``--trt-plugin``).
    Moteur, modèle et arguments supplémentaires : préréglage de l'extension (``presets.json``).
    """
    if not interpolate:
        cmd = [
            str(rife_bin), "--factor", "1",
            "--matrix", source.matrix,
            "--range", source.color_range,
            "--chroma-loc", source.chroma_location,
            "--progress-interval", str(_RIFE_PROGRESS_INTERVAL_S),
            *restore_args,
        ]
        if int(gpu) >= 0:
            cmd.extend(["--gpu", str(int(gpu))])
        if trt_plugin:
            cmd.extend(["--trt-plugin", str(trt_plugin)])
            if trt_cache:
                cmd.extend(["--trt-cache", str(trt_cache)])
        return cmd
    preset = compatible_preset(quality, rife_bin, cancel_event)
    rate_args = ["--fps", str(target_fps)] if target_fps else ["--factor", str(Fraction(str(factor)))]
    cmd = [
        str(rife_bin),
        *rate_args,
        "--model", _model_argument(rife_bin, preset.model),
        "--matrix", source.matrix,
        "--range", source.color_range,
        "--chroma-loc", source.chroma_location,
        "--scene-threshold", f"{max(0.0, float(scene_threshold)):g}",
        "--progress-interval", str(_RIFE_PROGRESS_INTERVAL_S),
    ]
    if preset.engine != "rife":
        cmd.extend(["--engine", preset.engine])
    cmd.extend(preset.args)
    cmd.extend(restore_args)
    if preset.ultra:
        cmd.append("--ultra")
    elif mode == "fast" or preset.force_fast:
        cmd.append("--uhd")
    if int(gpu) >= 0:
        cmd.extend(["--gpu", str(int(gpu))])
    if int(tta) > 1 and not preset.ultra:
        cmd.extend(["--tta", str(int(tta))])
    # Cache des têtes RIFE : sorties identiques, réserve VRAM vérifiée par le moteur à chaque inférence,
    # sans effet en TensorRT ni sur v4.6 ; omis si le binaire ne le prend pas en charge.
    if rife_supports(rife_bin, "feature-cache", cancel_event):  # jeton : sonde (cache froid) tuable
        cmd.append("--feature-cache")
    if trt_plugin:
        cmd.extend(["--trt-plugin", str(trt_plugin)])
        if trt_cache:
            cmd.extend(["--trt-cache", str(trt_cache)])
    return cmd


def rife_model_available(rife_bin: str, model: str, capabilities: RifeCapabilities | None = None) -> bool:
    """Vrai si le modèle est livré complet (graphe et poids) ; liste des capacités sans dossier de modèles lisible."""
    if _model_layers(rife_bin, model) is not None:
        return True
    folder = _model_dir(rife_bin, model)
    if folder is not None and folder.parent.is_dir():
        return False
    return capabilities is not None and capabilities.models is not None and model in capabilities.models


# Couches propres au moteur connues de toutes ses versions (celles d'avant ``custom_layers``).
_HISTORICAL_LAYERS = frozenset({"rife.Warp", "rife.AddRelu"})
_CUSTOM_LAYER_RE = re.compile(r"^([a-z]+\.[A-Za-z0-9_]+)\s", re.MULTILINE)


def _model_dir(rife_bin: str, model: str) -> Path | None:
    """Dossier du modèle : chemin absolu, sinon ``<dossier du binaire>/rife-models/<model>``."""
    folder = _rife_dir(rife_bin)
    return Path(model) if Path(model).is_absolute() else folder / "rife-models" / model if folder else None


def _model_layers(rife_bin: str, model: str) -> frozenset[str] | None:
    """Couches propres du graphe (``rife.Warp``, ``mvo.WarpBlend``…) ; None si le modèle est absent ou incomplet."""
    folder = _model_dir(rife_bin, model)
    if folder is None:
        return None
    try:
        if (folder / "flownet.bin").stat().st_size == 0:
            return None
        return frozenset(_CUSTOM_LAYER_RE.findall((folder / "flownet.param").read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def rife_unknown_layers(rife_bin: str, model: str, cancel_event: threading.Event | None = None) -> frozenset[str]:
    """Couches du modèle inconnues de ce moteur ; moteur sondé seulement si le graphe en a de nouvelles."""
    recent = (_model_layers(rife_bin, model) or frozenset()) - _HISTORICAL_LAYERS
    if not recent:
        return recent
    capabilities = rife_capabilities(rife_bin, cancel_event)
    return recent - capabilities.custom_layers if capabilities is not None else recent


def _model_argument(rife_bin: str, model: str) -> str:
    """Chemin absolu d'un modèle livré (un nom seul désignerait d'abord un dossier du répertoire courant)."""
    folder = _model_dir(rife_bin, model)
    return str(folder) if folder is not None and (folder / "flownet.param").is_file() else model


def compatible_preset(quality: str | None, rife_bin: str, cancel_event: threading.Event | None = None) -> InterpolationPreset:
    """Préréglage dont le modèle est utilisable par ce moteur : ``rife-v4.15-mvo1`` à la place d'un modèle affiné par
    Muxiveo incomplet ou dont une couche est inconnue du moteur ; inchangé si le repli ne convient pas non plus."""
    preset = interpolation_preset(quality, rife_bin)
    if not preset.model.startswith("rife-v4.15-mvo") or preset.model == _FALLBACK_MODEL:
        return preset
    for model in (preset.model, _FALLBACK_MODEL):
        if _model_layers(rife_bin, model) is not None and not rife_unknown_layers(rife_bin, model, cancel_event):
            return replace(preset, model=model)
    return preset


def model_fallback_warning(quality: str | None, rife_bin: str, cancel_event: threading.Event | None = None) -> str:
    """Avertissement quand le modèle du préréglage est remplacé par le modèle de repli (vide sinon)."""
    wanted, used = interpolation_preset(quality, rife_bin).model, compatible_preset(quality, rife_bin, cancel_event).model
    if wanted == used == _FALLBACK_MODEL:  # moteur antérieur dont les préréglages désignent encore ce modèle
        wanted = interpolation_preset(quality).model
        if _model_layers(rife_bin, wanted) is not None and not rife_unknown_layers(rife_bin, wanted, cancel_event):
            return ""  # modèle utilisable : choix des préréglages installés, pas un repli
    if wanted == used:
        return ""
    return (f"interpolation avec le modèle « {used} » : « {wanted} » absent ou trop récent pour ce moteur vidéo ; "
            f"{_RIFE_UPDATE_HINT}.")


@dataclass(frozen=True)
class RifeCapabilities:
    """Capacités de muxiveo-rife : ``--capabilities`` (≥ 1.7.0), sinon déduites de ``--version``."""

    version: tuple[int, int, int]
    contract: int = 1
    options: frozenset[str] = frozenset()
    models: frozenset[str] | None = None  # None : binaire sans --capabilities (contrôle par dossier)
    selector_status: str = ""             # « ok », raison d'indisponibilité, ou "" (inconnu)
    restore_models: frozenset[str] = frozenset()  # graphes de Restauration livrés (<exe>/restore-models/<nom>)
    restore_levels: frozenset[str] = frozenset()  # niveaux de Restauration déclarés (--restore)
    custom_layers: frozenset[str] = _HISTORICAL_LAYERS  # couches propres enregistrées par le moteur (≥ 1.16.0)
    face_models: frozenset[str] = frozenset()  # réseaux des visages livrés (<exe>/face-models)

    @property
    def label(self) -> str:
        return ".".join(map(str, self.version))

    def supports(self, option: str) -> bool:
        return option in self.options


def _legacy_capabilities(version: tuple[int, int, int]) -> RifeCapabilities:
    options: set[str] = set()
    for minimum, added in _LEGACY_RIFE_OPTIONS:
        if version >= minimum:
            options |= added
    return RifeCapabilities(version, 1, frozenset(options))


def _option_min_version(option: str) -> str:
    """Première version d'un binaire sans --capabilities qui reconnaît l'option."""
    for minimum, added in _LEGACY_RIFE_OPTIONS:
        if option in added:
            return ".".join(map(str, minimum))
    return ".".join(map(str, RIFE_CAPABILITIES_MIN_VERSION))


_RIFE_UPDATE_HINT = "mettre à jour le moteur vidéo MVO (page Extensions)"


def rife_support_errors(
    capabilities: RifeCapabilities | None, preset: InterpolationPreset, *, tta: int, rife_bin: str,
) -> list[str]:
    """Réglages d'interpolation non pris en charge par le binaire (contrat, options, modèle, sélecteur).

    Capacités illisibles (None) : aucun blocage ici, muxiveo-rife signalera lui-même une option inconnue.
    """
    known = capabilities.custom_layers if capabilities is not None else _HISTORICAL_LAYERS
    unknown_layers = sorted((_model_layers(rife_bin, preset.model) or frozenset()) - known)
    layer_errors = [f"Interpolation d'images : le modèle « {preset.model} » demande un moteur vidéo plus récent (couche "
                    f"inconnue : {', '.join(unknown_layers)}) ; {_RIFE_UPDATE_HINT}."] if unknown_layers else []
    if capabilities is None:
        return layer_errors
    label = capabilities.label
    if capabilities.contract != MVO_RIFE_CONTRACT:
        return [f"Interpolation d'images : muxiveo-rife {label} (contrat {capabilities.contract}) incompatible avec "
                f"cette version de Muxiveo ; {_RIFE_UPDATE_HINT}."]
    if capabilities.version < RIFE_MIN_VERSION:
        return [f"Interpolation d'images : muxiveo-rife {'.'.join(map(str, RIFE_MIN_VERSION))} ou plus récent "
                f"requis (installé : {label}) ; {_RIFE_UPDATE_HINT}."]
    features = (
        ("tta", tta > 1 and not preset.ultra, "le TTA", ""),
        ("engine", preset.engine == "hybrid", "le moteur hybride (préréglages Équilibré et Qualité)",
         ", ou choisir le préréglage Rapide"),
        ("ultra", preset.ultra, "le préréglage Ultra", ", ou choisir le préréglage Qualité"),
    )
    for option, needed, feature, alternative in features:
        if needed and not capabilities.supports(option):
            return [f"Interpolation d'images : {feature} requiert muxiveo-rife {_option_min_version(option)} ou plus "
                    f"récent (installé : {label}) ; {_RIFE_UPDATE_HINT}{alternative}."]
    unknown = [a for a in preset.args if a.startswith("--") and not capabilities.supports(a[2:])]
    if unknown:
        return [f"Interpolation d'images : option {unknown[0]} du préréglage inconnue de muxiveo-rife {label} ; "
                f"{_RIFE_UPDATE_HINT}."]
    if not rife_model_available(rife_bin, preset.model, capabilities):
        folder = _rife_dir(rife_bin)
        where = folder / "rife-models" if folder is not None else "rife-models"
        return [f"Interpolation d'images : modèle RIFE « {preset.model} » absent de {where} ; {_RIFE_UPDATE_HINT}."]
    if layer_errors:
        return layer_errors
    if preset.ultra and capabilities.selector_status not in ("", "ok"):
        return [f"Interpolation d'images : préréglage Ultra indisponible (poids du sélecteur : "
                f"{capabilities.selector_status}) ; {_RIFE_UPDATE_HINT}, ou choisir le préréglage Qualité."]
    return []


RESTORE_MIN_VERSION = (1, 12, 0)  # premier muxiveo-rife à étage de Restauration (--restore)
# Compensation de netteté (--restore-sharpen) : force du contre-accentuage temporel (décision 24 ; banc du 2026-11-11 :
# détail + 0,044, grain + 0,016, pompage inchangé) ; le moteur ne rend jamais plus que ce que le débruitage a retiré.
# Option du moteur détectée par ses capacités
RESTORE_SHARPEN_STRENGTH = 1.0
SHARPEN_MIN_VERSION = (1, 16, 0)  # premier muxiveo-rife à étage de Netteté (--sharpen)


def restore_model_name(restore: RestoreSettings) -> str:
    """Graphes de Restauration exigés par le réglage : r2 (flux au demi), r2q (mode rapide imposé, flux au quart) ; le
    mode Auto n'exige que r2 (rapide seulement si r2q est livré)."""
    return "r2q" if restore.mode == "fast" else "r2"


def restore_support_errors(capabilities: RifeCapabilities | None, restore: RestoreSettings) -> list[str]:
    """Restauration non prise en charge par le binaire (option ``restore``, graphes livrés).

    Capacités illisibles (None) : aucun blocage ici, muxiveo-rife signalera lui-même une option inconnue.
    """
    if capabilities is None:
        return []
    label = capabilities.label
    if capabilities.contract != MVO_RIFE_CONTRACT:
        return [f"MVO-R2 : muxiveo-rife {label} (contrat {capabilities.contract}) incompatible avec "
                f"cette version de Muxiveo ; {_RIFE_UPDATE_HINT}."]
    if not capabilities.supports("restore"):
        return [f"MVO-R2 : muxiveo-rife {'.'.join(map(str, RESTORE_MIN_VERSION))} ou plus récent requis "
                f"(installé : {label}) ; {_RIFE_UPDATE_HINT}."]
    model = restore_model_name(restore)
    if model not in capabilities.restore_models:
        mode = " du mode rapide" if restore.mode == "fast" else ""
        return [f"MVO-R2 : graphes{mode} « {model} » absents de l'extension muxiveo-rife {label} ; "
                f"{_RIFE_UPDATE_HINT}."]
    return []


def sharpen_support_errors(capabilities: RifeCapabilities | None) -> list[str]:
    """Netteté non prise en charge par le binaire ; capacités illisibles (None) : aucun blocage ici."""
    if capabilities is None:
        return []
    label = capabilities.label
    if capabilities.contract != MVO_RIFE_CONTRACT:
        return [f"Netteté : muxiveo-rife {label} (contrat {capabilities.contract}) incompatible avec "
                f"cette version de Muxiveo ; {_RIFE_UPDATE_HINT}."]
    if not capabilities.supports("sharpen"):
        return [f"Netteté : muxiveo-rife {'.'.join(map(str, SHARPEN_MIN_VERSION))} ou plus récent requis "
                f"(installé : {label}) ; {_RIFE_UPDATE_HINT}."]
    return []


def enhance_support_errors(capabilities: RifeCapabilities | None) -> list[str]:
    """« Améliorer l'image » non prise en charge par le binaire ; capacités illisibles (None) : aucun blocage ici."""
    if capabilities is None:
        return []
    label = capabilities.label
    if capabilities.contract != MVO_RIFE_CONTRACT:
        return [f"Améliorer l'image : muxiveo-rife {label} (contrat {capabilities.contract}) incompatible avec "
                f"cette version de Muxiveo ; {_RIFE_UPDATE_HINT}."]
    missing = [f"--{name}" for name in ("restore", "restore-sharpen", "sharpen", "relief") if not capabilities.supports(name)]
    if "total" not in capabilities.restore_levels:
        missing.append("--restore total")
    if missing:
        return [f"Améliorer l'image : fonctions absentes de l'extension muxiveo-rife {label} ({', '.join(missing)}) ; "
                f"{_RIFE_UPDATE_HINT}."]
    if "r2" not in capabilities.restore_models:
        return [f"Améliorer l'image : graphes « r2 » absents de l'extension muxiveo-rife {label} ; {_RIFE_UPDATE_HINT}."]
    return []


FACE_MODELS = frozenset({"yunet", "face-encoder", "face-decoder"})


def rebuilds_faces(capabilities: RifeCapabilities | None) -> bool:
    """« Améliorer les visages » proposé : option du moteur et jeu de réseaux complet."""
    return capabilities is not None and capabilities.supports("faces") and FACE_MODELS <= capabilities.face_models


def rife_supports(rife_bin: str, option: str, cancel_event: threading.Event | None = None) -> bool:
    """Vrai si le binaire déclare l'option (capacités illisibles : faux)."""
    capabilities = rife_capabilities(rife_bin, cancel_event)
    return capabilities is not None and capabilities.supports(option)


_T = TypeVar("_T")


class _EngineProbeCache:
    """Cache de session des sondes du moteur vidéo (``--version``, ``--capabilities``).

    Clé : binaire + identité du fichier, jamais un jeton ; verrou encapsulé, sonde hors verrou. Une sonde menée avec
    un jeton (opération headless) est tuable **et** mise en cache comme les autres : les appels suivants (commandes,
    interface) ne sondent plus. Une sonde qui lève (annulation) n'est jamais mise en cache. Au-delà de ``maxsize``
    entrées, la plus ancienne est oubliée (comme l'ancien ``lru_cache``).
    """

    def __init__(self, maxsize: int = 8) -> None:
        self._lock = threading.Lock()
        self._values: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self._maxsize = maxsize

    def get(self, key: tuple[Any, ...], probe: Callable[[], _T],
            cancel_event: threading.Event | None = None) -> _T:
        _raise_if_cancelled(cancel_event)  # jeton levé : jamais une valeur, même en cache
        with self._lock:
            if key in self._values:
                self._values.move_to_end(key)
                return cast(_T, self._values[key])
        value = probe()
        _raise_if_cancelled(cancel_event)  # sonde revenue malgré le jeton : jamais mémorisée ni rendue
        with self._lock:
            self._values[key] = value
            self._values.move_to_end(key)
            while len(self._values) > self._maxsize:
                self._values.popitem(last=False)
        return value

    def clear(self) -> None:
        with self._lock:
            self._values.clear()


def _raise_if_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise ProbeCancelledError("Sonde annulée.")


_RIFE_VERSIONS = _EngineProbeCache()
_RIFE_CAPABILITIES = _EngineProbeCache()
_ENGINE_GPUS = _EngineProbeCache()


def _file_identity(path: str) -> tuple[int, int, int]:
    try:
        info = Path(path).stat()
    except OSError:
        return (0, 0, 0)
    return (info.st_ino, info.st_size, info.st_mtime_ns)


#: Attente maximale du bail d'une sonde (vérification d'un retrait en cours, quelques millisecondes en pratique).
_PROBE_LEASE_WAIT_S = 2.0


def _engine_probe(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Sonde du moteur (``run_detection``) : version de l'extension utilisée (binaire, accélération TensorRT)
    louée le temps de la sonde, jamais retirée par un nettoyage concurrent ; version en cours de modification :
    attente brève, puis ``OSError`` (sonde jamais lancée sans bail)."""
    from core import plugins

    trt = cmd[cmd.index("--trt-plugin") + 1] if "--trt-plugin" in cmd[:-1] else None
    # Nom nu (``PATH``) : résolu ici, lancé et loué sous ce chemin (jamais un autre binaire que celui loué) ;
    # introuvable : jamais lancé (un moteur installé entre deux recherches démarrerait sans bail).
    if os.sep not in cmd[0] and (os.altsep is None or os.altsep not in cmd[0]):
        resolved = shutil.which(cmd[0])
        if resolved is None:
            raise FileNotFoundError(f"Moteur vidéo introuvable : {cmd[0]}")
        # Segment vide de ``PATH`` (dossier courant) : ``which`` rend encore un nom nu, qu'une nouvelle recherche
        # au lancement pourrait résoudre ailleurs ; chemin absolu.
        cmd = [os.path.abspath(resolved), *cmd[1:]]
    deadline = time.monotonic() + _PROBE_LEASE_WAIT_S
    while True:
        try:
            leases = plugins.leases_for(cmd[0], trt)
            break
        except plugins.PluginError as exc:
            # Version en cours de modification (vérification brève) ou retirée : jamais de sonde sans bail.
            if time.monotonic() > deadline:
                raise OSError(f"Moteur vidéo en cours de modification : {exc}") from exc
            time.sleep(0.05)
    try:
        return run_detection(cmd, **kwargs)
    finally:
        for lease in leases:
            lease.release()


def rife_capabilities(rife_bin: str, cancel_event: threading.Event | None = None) -> RifeCapabilities | None:
    """Capacités du binaire (None s'il est illisible) ; cache de session indexé sur l'identité du fichier.

    ``cancel_event`` (opération headless) : sondes ``--version`` / ``--capabilities`` tuées à l'annulation
    (``ProbeCancelledError``, jamais mise en cache) ; résultat obtenu mis en cache comme sans jeton.
    """
    resolved = str(shutil.which(str(rife_bin)) or rife_bin)
    identity = _file_identity(resolved)
    return _RIFE_CAPABILITIES.get((resolved, identity), lambda: _rife_capabilities_probe(
        resolved, _cached_rife_version(resolved, identity, cancel_event), cancel_event), cancel_event)


def _rife_capabilities_probe(rife_bin: str, version: tuple[int, int, int] | None,
                             cancel_event: threading.Event | None = None) -> RifeCapabilities | None:
    if version is None:
        return None
    if version < RIFE_CAPABILITIES_MIN_VERSION:
        return _legacy_capabilities(version)
    try:
        # Binaire RIFE configuré ; seul argument constant --capabilities, sans shell.
        result = _engine_probe([rife_bin, "--capabilities"], cancel_event=cancel_event, capture_output=True,
                               check=False, timeout=15, **subprocess_text_kwargs())
        data = json.loads(result.stdout or "")
    except (OSError, ValueError, subprocess.SubprocessError):
        return _legacy_capabilities(version)
    if not isinstance(data, dict):
        return _legacy_capabilities(version)
    selector = data.get("selector")
    selector = selector if isinstance(selector, dict) else {}
    restore = data.get("restore")
    restore = restore if isinstance(restore, dict) else {}
    contract = data.get("contract")
    options, models, restore_models = data.get("options"), data.get("models"), restore.get("models")
    levels = restore.get("levels")
    if any(value is not None and not isinstance(value, list) for value in (options, models, restore_models, levels)):
        return _legacy_capabilities(version)  # champ mal typé : JSON traité comme illisible
    layers = data.get("custom_layers")
    faces = data.get("faces")
    face_models = faces.get("models") if isinstance(faces, dict) else None  # mal typé : visages laissés tels quels
    return RifeCapabilities(
        version,
        contract if isinstance(contract, int) else 0,
        frozenset(str(o) for o in options or [] if isinstance(o, str)),
        frozenset(str(m) for m in models or [] if isinstance(m, str)),
        str(selector.get("status") or ""),
        frozenset(str(m) for m in restore_models or [] if isinstance(m, str)),
        frozenset(str(name) for name in levels or [] if isinstance(name, str)),
        _HISTORICAL_LAYERS | frozenset(x for x in layers if isinstance(x, str)) if isinstance(layers, list)
        else _HISTORICAL_LAYERS,
        frozenset(m for m in face_models if isinstance(m, str)) if isinstance(face_models, list) else frozenset(),
    )


def rife_version(rife_bin: str, cancel_event: threading.Event | None = None) -> tuple[int, int, int] | None:
    """Version annoncée par ``muxiveo-rife --version`` (None si illisible).

    Cache indexé sur l'identité du fichier : un binaire remplacé sur place par
    le setup est relu sans redémarrer l'application. ``cancel_event`` : sonde tuée à l'annulation.
    """
    return _cached_rife_version(str(rife_bin), _file_identity(str(shutil.which(str(rife_bin)) or rife_bin)),
                                cancel_event)


def _cached_rife_version(rife_bin: str, identity: tuple[int, int, int],
                         cancel_event: threading.Event | None = None) -> tuple[int, int, int] | None:
    return _RIFE_VERSIONS.get((rife_bin, identity), lambda: _rife_version_probe(rife_bin, cancel_event),
                              cancel_event)


def _rife_version_probe(rife_bin: str, cancel_event: threading.Event | None = None) -> tuple[int, int, int] | None:
    try:
        # Binaire RIFE configuré ; seul argument constant --version, sans shell.
        result = _engine_probe([str(rife_bin), "--version"], cancel_event=cancel_event, capture_output=True,
                               check=False, timeout=15, **subprocess_text_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None
    match = _RIFE_VERSION_RE.search(result.stdout or "")
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def clear_rife_version_cache() -> None:
    """Vide les caches ``muxiveo-rife`` : versions, capacités, préréglages (tests)."""
    _RIFE_VERSIONS.clear()
    _RIFE_CAPABILITIES.clear()
    _ENGINE_GPUS.clear()
    _rife_presets_cached.cache_clear()


@dataclass(frozen=True)
class NvofCapability:
    """Flux optique matériel NVIDIA (CUDA) du moteur hybride, sur le GPU utilisé par muxiveo-rife.

    Information seulement : muxiveo-rife active ou écarte le flux lui-même à chaque encodage.
    """

    available: bool = False
    device: str = ""
    reason: str = ""


@dataclass(frozen=True)
class TrtCapability:
    """Accélération NVIDIA (TensorRT) de muxiveo-rife sur son GPU par défaut.

    ``compatible`` : GPU et pilote compatibles (extension proposable) ; ``ready`` : extension fournie et
    réellement utilisable sur ce GPU. Information seulement : muxiveo-rife revient seul sur Vulkan.
    """

    compatible: bool = False
    ready: bool = False
    device: str = ""
    reason: str = ""
    memory_mb: int = 0  # mémoire propre à la carte ; 0 : inconnue (moteur antérieur à 1.17.0) ou partagée avec la RAM


@dataclass(frozen=True)
class GpuAcceleration:
    """Accélérations NVIDIA facultatives sondées en un seul ``muxiveo-rife --list-gpus``."""

    nvof: NvofCapability
    trt: TrtCapability


def _resolve_rife(rife_bin: str | None) -> str | None:
    resolved = shutil.which(str(rife_bin)) if rife_bin else None
    if not resolved and rife_bin and Path(rife_bin).is_file():
        resolved = str(rife_bin)
    return resolved


def detect_gpu_acceleration(
    rife_bin: str | None, *, trt_plugin: str = "", gpu: int = -1, timeout: float = 90.0,
    cancel_event: threading.Event | None = None,
) -> GpuAcceleration:
    """Flux optique NVIDIA et TensorRT (selon les capacités du binaire) sur le GPU d'encodage de muxiveo-rife.

    ``gpu`` : index Vulkan (-1 = GPU par défaut). ``trt_plugin`` : dossier de l'extension installée.
    ``cancel_event`` : opération headless, liste des GPU tuée à l'annulation (``ProbeCancelledError``).
    """
    return _probe_acceleration(rife_bin, trt_plugin, gpu, timeout, cancel_event)


def _probe_acceleration(rife_bin: str | None, trt_plugin: str, gpu: int, timeout: float,
                        cancel_event: threading.Event | None = None) -> GpuAcceleration:
    resolved = _resolve_rife(rife_bin)
    if not resolved:
        reason = "muxiveo-rife introuvable"
        return GpuAcceleration(NvofCapability(reason=reason), TrtCapability(reason=reason))
    capabilities = rife_capabilities(resolved, cancel_event)
    installed = capabilities.label if capabilities else "?"
    if capabilities is None or not capabilities.supports("nvof"):
        reason = f"muxiveo-rife {_option_min_version('nvof')} ou plus récent requis (installé : {installed})"
        return GpuAcceleration(NvofCapability(reason=reason), TrtCapability(reason=reason))
    with_trt = capabilities.supports("trt-plugin")
    cmd = [resolved, "--list-gpus"]
    if with_trt and trt_plugin:
        cmd.extend(["--trt-plugin", str(trt_plugin)])
    try:
        # Binaire RIFE configuré ; arguments constants (et dossier de l'extension), sans shell.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        result = _engine_probe(cmd, cancel_event=cancel_event, capture_output=True, check=False, timeout=timeout,
                               **subprocess_text_kwargs())
        if result.returncode != 0:
            raise subprocess.CalledProcessError(result.returncode, cmd)
        payload = json.loads(result.stdout or "{}")
        if not isinstance(payload, dict):
            raise ValueError("objet JSON attendu pour la liste des GPU")
        entries = payload.get("gpus") or []
        if not isinstance(entries, list):
            raise ValueError("tableau JSON attendu pour les GPU")
        gpus = [g for g in entries if isinstance(g, dict)]
        index = int(gpu) if int(gpu) >= 0 else int(payload.get("default", -1))
    except (OSError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        reason = (
            f"liste des GPU en échec (code {exc.returncode})" if isinstance(exc, subprocess.CalledProcessError)
            else f"liste des GPU illisible ({type(exc).__name__})"
        )
        return GpuAcceleration(NvofCapability(reason=reason), TrtCapability(reason=reason))
    chosen = next((g for g in gpus if g.get("index") == index), None)
    if chosen is None:
        reason = "aucun GPU Vulkan"
        return GpuAcceleration(NvofCapability(reason=reason), TrtCapability(reason=reason))
    device = str(chosen.get("name") or "")
    nvof = (
        NvofCapability(available=True, device=device) if chosen.get("nvof") is True
        else NvofCapability(device=device, reason=str(chosen.get("nvof_status") or "indisponible"))
    )
    if not with_trt:
        required = _option_min_version("trt-plugin")
        trt = TrtCapability(device=device, reason=f"muxiveo-rife {required} ou plus récent requis (installé : {installed})")
    else:
        compatible = chosen.get("trt_compatible") is True
        trt = TrtCapability(
            compatible=compatible,
            ready=compatible and chosen.get("trt") is True,
            device=device,
            reason=str(chosen.get("trt_status") or ""),
            memory_mb=_positive_int(chosen.get("memory_mb")),
        )
    return GpuAcceleration(nvof, trt)


def _positive_int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def engine_gpu_memory(rife_bin: str, gpu: int = -1, cancel_event: threading.Event | None = None) -> tuple[str, int]:
    """(nom, mémoire en Mio) de la carte utilisée par le moteur, ("", 0) si inconnue ; cache de session, sauf d'une sonde en
    échec (relancée à l'appel suivant)."""
    resolved = str(shutil.which(str(rife_bin)) or rife_bin)

    def probe() -> tuple[str, int]:
        found = detect_gpu_acceleration(resolved, gpu=gpu, cancel_event=cancel_event).trt
        if not found.device:
            raise LookupError(found.reason)
        return found.device, found.memory_mb

    try:
        return _ENGINE_GPUS.get((resolved, _file_identity(resolved), int(gpu)), probe, cancel_event)
    except LookupError:
        return "", 0


def detect_nvof(rife_bin: str | None, *, gpu: int = -1, timeout: float = 60.0) -> NvofCapability:
    """Disponibilité du flux optique NVIDIA, sondée par ``muxiveo-rife --list-gpus`` (≥ 1.3.0).

    ``gpu`` : index Vulkan (-1 = GPU par défaut de muxiveo-rife, celui des encodages).
    """
    return _probe_acceleration(rife_bin, "", gpu, timeout).nvof


@dataclass(frozen=True)
class RifeProgress:
    """Ligne ``progress`` de muxiveo-rife : trames source lues / produites, débit de sortie."""

    frames_in: int
    frames_out: int
    fps_out: float

    def percent(self, total_source_frames: int | None) -> float | None:
        if not total_source_frames or total_source_frames <= 0:
            return None
        return min(99.0, self.frames_in * 100.0 / total_source_frames)

    def eta_seconds(self, total_source_frames: int | None) -> float | None:
        """Reste à traiter au débit moyen observé (trames source / s)."""
        if not total_source_frames or self.fps_out <= 0 or self.frames_out <= 0:
            return None
        rate_in = self.fps_out * self.frames_in / self.frames_out
        if rate_in <= 0:
            return None
        return max(0, total_source_frames - self.frames_in) / rate_in


def parse_rife_progress(line: str) -> RifeProgress | None:
    """Reconnaît ``[muxiveo-rife] progress in=… out=… fps=…`` (lignes relayées du pipeline)."""
    match = _RIFE_PROGRESS_RE.search(line)
    if match is None:
        return None
    return RifeProgress(int(match.group(1)), int(match.group(2)), float(match.group(3)))


# =============================================================================
# Métadonnées dynamiques par trame (DoVi RPU, HDR10+)
# =============================================================================

def frame_repeats(index: int, ratio: Fraction | int) -> int:
    """Trames de sortie issues de la trame source ``index`` (sortie = source × ``ratio``).

    Même règle que muxiveo-rife : la trame de sortie ``k`` provient de la trame
    source ``floor(k / ratio)`` (x2 -> 2,2,2… ; x2,5 -> 3,2,3,2…).
    """
    r = Fraction(ratio)
    return math.ceil((index + 1) * r) - math.ceil(index * r)


def ratio_label(ratio: Fraction | int) -> str:
    """Libellé court du rapport de cadence (``x2``, ``x2,5``, ``x2,5025``)."""
    r = Fraction(ratio)
    if r.denominator == 1:
        return f"x{r.numerator}"
    return "x" + f"{float(r):.4f}".rstrip("0").rstrip(".").replace(".", ",")


def expand_rpu_file(source: Path, dest: Path, ratio: Fraction | int) -> int:
    """Répète chaque RPU Dolby Vision selon le rapport de cadence ; retourne le nombre de RPU écrits.

    ``dovi_tool extract-rpu`` écrit une suite de NAL UNSPEC62 préfixées par un
    start code 4 octets ; l'émulation de start code garantit qu'aucun préfixe
    n'apparaît dans une charge utile. Chaque trame interpolée hérite des
    métadonnées de la trame source qui la précède.
    """
    data = source.read_bytes()
    if not data.startswith(_RPU_START_CODE):
        raise ValueError(f"RPU illisible (start code absent) : {source}")
    units = [unit for unit in data.split(_RPU_START_CODE) if unit]
    written = 0
    with dest.open("wb") as fh:
        for index, unit in enumerate(units):
            for _ in range(frame_repeats(index, ratio)):
                fh.write(_RPU_START_CODE)
                fh.write(unit)
                written += 1
    return written


def expand_hdr10plus_json(source: Path, dest: Path, ratio: Fraction | int) -> int:
    """Répète chaque trame d'un JSON ``hdr10plus_tool extract`` selon le rapport de cadence.

    Index de séquence, index dans la scène et résumé des scènes sont
    recalculés ; retourne le nombre de trames écrites.
    """
    payload = json.loads(source.read_text(encoding="utf-8"))
    scenes = payload.get("SceneInfo")
    if not isinstance(scenes, list):
        raise ValueError(f"JSON HDR10+ sans SceneInfo : {source}")

    expanded: list[dict[str, object]] = []
    scene_starts: list[int] = []
    for index, entry in enumerate(e for e in scenes if isinstance(e, dict)):
        if entry.get("SceneFrameIndex") == 0 or not scene_starts:
            scene_starts.append(len(expanded))
        for _ in range(frame_repeats(index, ratio)):
            frame = dict(entry)
            out_index = len(expanded)
            if isinstance(entry.get("SequenceFrameIndex"), int):
                frame["SequenceFrameIndex"] = out_index
            if isinstance(entry.get("SceneFrameIndex"), int):
                frame["SceneFrameIndex"] = out_index - scene_starts[-1]
            expanded.append(frame)
    payload["SceneInfo"] = expanded

    summary = payload.get("SceneInfoSummary")
    if isinstance(summary, dict):
        bounds = [*scene_starts, len(expanded)]
        summary["SceneFirstFrameIndex"] = scene_starts
        summary["SceneFrameNumbers"] = [bounds[i + 1] - bounds[i] for i in range(len(scene_starts))]

    dest.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return len(expanded)


def dovi_scene_cut_edit(scene_frames: Iterable[int], ratio: Fraction | int) -> dict[str, object]:
    """Édition ``dovi_tool editor`` retirant le drapeau de coupe des copies interpolées.

    Après répétition, la coupe de la trame source ``s`` est portée par toutes
    ses trames de sortie ; seule la première doit rester une coupe.
    """
    cuts: dict[str, bool] = {}
    for frame in sorted(set(int(f) for f in scene_frames)):
        repeats = frame_repeats(frame, ratio)
        if repeats > 1:
            first = math.ceil(frame * Fraction(ratio))
            cuts[f"{first + 1}-{first + repeats - 1}"] = False
    return {"scene_cuts": cuts} if cuts else {}


def expand_dynamic_hdr_metadata(
    *,
    ratio: Fraction | int,
    rpu_bin: Path | None = None,
    hdr10p_json: Path | None = None,
    dovi_tool_bin: str | None = None,
    run_cmd: Callable[[list[str]], object] | None = None,
    log: Callable[[str], None] | None = None,
) -> None:
    """Étend en place le RPU DoVi et le JSON HDR10+ à la cadence interpolée.

    Avec ``dovi_tool_bin`` et ``run_cmd``, les coupes de scène Dolby Vision
    restent sur la seule trame d'origine (sinon chaque coupe serait doublée).
    """
    ratio = Fraction(ratio)
    if ratio <= 1:
        return
    label = ratio_label(ratio)
    tag = label.replace(",", "_")
    if rpu_bin is not None and rpu_bin.is_file():
        scenes_txt = rpu_bin.with_name(f"{rpu_bin.stem}.scenes.txt")
        scene_frames: list[int] = []
        if dovi_tool_bin and run_cmd is not None:
            try:
                run_cmd([dovi_tool_bin, "export", "-i", str(rpu_bin), "-d", f"scenes={scenes_txt}"])
                scene_frames = [int(line) for line in scenes_txt.read_text(encoding="utf-8").split() if line.isdigit()]
            except Exception as exc:  # noqa: BLE001 — nettoyage cosmétique, non bloquant
                if log:
                    log(f"Interpolation {label} : coupes Dolby Vision non relues ({exc}) ; drapeaux dupliqués conservés.")
            finally:
                scenes_txt.unlink(missing_ok=True)

        expanded = rpu_bin.with_name(f"{rpu_bin.stem}.{tag}{rpu_bin.suffix}")
        count = expand_rpu_file(rpu_bin, expanded, ratio)
        edit = dovi_scene_cut_edit(scene_frames, ratio)
        if edit and dovi_tool_bin and run_cmd is not None:
            edit_json = rpu_bin.with_name(f"{rpu_bin.stem}.scenes.json")
            fixed = rpu_bin.with_name(f"{rpu_bin.stem}.{tag}.scenes{rpu_bin.suffix}")
            edit_json.write_text(json.dumps(edit), encoding="utf-8")
            try:
                run_cmd([dovi_tool_bin, "editor", "-i", str(expanded), "-j", str(edit_json), "-o", str(fixed)])
                fixed.replace(expanded)
            finally:
                edit_json.unlink(missing_ok=True)
                fixed.unlink(missing_ok=True)
        expanded.replace(rpu_bin)
        if log:
            log(
                f"Interpolation {label} : RPU Dolby Vision étendu à {count} trames "
                f"({len(scene_frames)} coupe(s) de scène conservée(s))."
            )
    if hdr10p_json is not None and hdr10p_json.is_file():
        expanded = hdr10p_json.with_name(f"{hdr10p_json.stem}.{tag}{hdr10p_json.suffix}")
        count = expand_hdr10plus_json(hdr10p_json, expanded, ratio)
        expanded.replace(hdr10p_json)
        if log:
            log(f"Interpolation {label} : métadonnées HDR10+ étendues à {count} trames.")


def multiply_fps_expr(expr: str | float | None, ratio: Fraction | int) -> str | None:
    """Cadence ``expr`` (``"24000/1001"`` ou nombre) multipliée par ``ratio``."""
    if expr in (None, ""):
        return None
    try:
        value = Fraction(str(expr)) * Fraction(ratio)
    except (ValueError, ZeroDivisionError):
        return None
    return f"{value.numerator}/{value.denominator}"


def ffprobe_beside(ffmpeg_bin: str) -> str:
    """ffprobe livré à côté de ``ffmpeg_bin`` (sinon résolution par le PATH)."""
    path = Path(ffmpeg_bin)
    if path.parent != Path("."):
        return str(path.with_name("ffprobe" + path.suffix))
    return "ffprobe"


def _probe_stream(ffprobe_bin: str, source: Path, stream_index: int) -> dict | None:
    cmd = [ffprobe_bin, "-v", "error", "-print_format", "json", "-show_streams"]
    cmd.extend(ffprobe_input_args(source))
    try:
        # ffprobe configuré, arguments séparés et chemin média protégé, sans shell.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        result = subprocess.run(cmd, capture_output=True, check=False, timeout=30, **subprocess_text_kwargs())  # nosec B603
        streams = json.loads(result.stdout or "{}").get("streams") or []
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return next((s for s in streams if int(s.get("index", -1)) == int(stream_index)), None)


def _stream_rate(stream: dict) -> str:
    avg = str(stream.get("avg_frame_rate") or "")
    return avg if _rate_value(avg) else str(stream.get("r_frame_rate") or "")


def probe_frame_rate(ffprobe_bin: str, source: Path, stream_index: int) -> str | None:
    """Cadence du flux vidéo ``stream_index`` (avg_frame_rate, sinon r_frame_rate)."""
    stream = _probe_stream(ffprobe_bin, source, stream_index)
    rate = _stream_rate(stream) if stream else ""
    return rate if _rate_value(rate) else None


def resolve_frame_ratio(
    video: VideoEncodeSettings,
    *,
    ffprobe_bin: str,
    source: Path,
    stream_index: int,
) -> Fraction:
    """Trames encodées par trame source pour les métadonnées dynamiques (interpolation, YADIF une image par champ ;
    ``VideoEncodeSettings.metadata_frame_ratio``) ; sonde ffprobe seulement pour une cadence cible."""
    if not video.interpolates():
        return video.metadata_frame_ratio()
    rate = probe_frame_rate(ffprobe_bin, source, stream_index) if video.interpolation.target_fps else None
    return video.metadata_frame_ratio(rate)


def required_dovi_level(ffprobe_bin: str, source: Path, stream_index: int, ratio: Fraction | int) -> int | None:
    """Niveau Dolby Vision minimal de la sortie interpolée (dimensions source, cadence × ratio)."""
    stream = _probe_stream(ffprobe_bin, source, stream_index)
    if stream is None:
        return None
    fps = _rate_value(_stream_rate(stream)) or 0.0
    width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    if fps <= 0 or width <= 0 or height <= 0:
        return None
    # Plafond 9 (UHD 60 i/s) comme sanitize_dovi_level : un niveau >= 10 fait échouer
    # les décodeurs Dolby Vision des téléviseurs, même au-delà de 60 i/s.
    return min(minimum_dovi_level(width, height, fps * float(Fraction(ratio))), _DOVI_MAX_COMPAT_LEVEL)


def extract_hdr10plus_metadata(
    *, source: Path, stream_index: int, ffmpeg_bin: str, hdr10plus_bin: str, output_json: Path,
    run_cmd: Callable[[list[str]], object],
) -> Path:
    """JSON HDR10+ de la piste choisie, lu dans la source ou par un tube FFmpeg (aucun fichier HEVC intermédiaire)."""
    output_json.unlink(missing_ok=True)
    run_metadata_tool([hdr10plus_bin, "extract", str(source), "-o", str(output_json)],
                      [hdr10plus_bin, "extract", "-o", str(output_json), "-"],
                      source=source, stream_index=stream_index, ffmpeg_bin=ffmpeg_bin, run_cmd=run_cmd, progress=True)
    return output_json


__all__ = [
    "INTERPOLATION_DEFAULT_QUALITY",
    "INTERPOLATION_FACTORS",
    "INTERPOLATION_TARGET_FPS",
    "INTERPOLATION_MODELS",
    "INTERPOLATION_MODES",
    "INTERPOLATION_FAST_QUALITIES",
    "INTERPOLATION_ULTRA_QUALITIES",
    "INTERPOLATION_LEGACY_QUALITIES",
    "INTERPOLATION_PRESETS",
    "InterpolationPreset",
    "NvofCapability",
    "detect_nvof",
    "RIFE_HYBRID_MIN_VERSION",
    "RIFE_TRT_MIN_VERSION",
    "GpuAcceleration",
    "TrtCapability",
    "detect_gpu_acceleration",
    "RIFE_MIN_VERSION",
    "RIFE_TTA_MIN_VERSION",
    "RIFE_ULTRA_MIN_VERSION",
    "compatible_preset",
    "interpolation_preset",
    "model_fallback_warning",
    "rife_unknown_layers",
    "INTERPOLATION_TTA_LEVELS",
    "rife_capabilities",
    "rife_support_errors",
    "rife_model_available",
    "RESTORE_MIN_VERSION",
    "RESTORE_FAST_AUTO_WIDTH",
    "RESTORE_SHARPEN_STRENGTH",
    "restore_model_name",
    "restore_support_errors",
    "restore_args_for",
    "engine_filter_args",
    "rebuilds_faces",
    "SHARPNESS_AUTO_MAX",
    "SHARPNESS_LEVELS",
    "SHARPEN_MIN_VERSION",
    "sharpen_support_errors",
    "restore_engine_width",
    "restore_fast",
    "restore_engine_args",
    "restore_transfer",
    "RESTORE_DECODE_FORMAT",
    "rife_presets",
    "RifeCapabilities",
    "RIFE_CAPABILITIES_MIN_VERSION",
    "InterpolationSource",
    "PipelineCommand",
    "RifeProgress",
    "build_decode_stage",
    "build_rife_stage",
    "clear_rife_version_cache",
    "rife_version",
    "probe_interpolation_source",
    "stream_start_offset",
    "stream_start_time",
    "command_stages",
    "dovi_scene_cut_edit",
    "expand_dynamic_hdr_metadata",
    "expand_hdr10plus_json",
    "expand_rpu_file",
    "extract_hdr10plus_metadata",
    "frame_repeats",
    "probe_frame_rate",
    "ratio_label",
    "ffprobe_beside",
    "interpolation_source_from_probe",
    "decode_normalization_rate",
    "multiply_fps_expr",
    "parse_rife_progress",
    "required_dovi_level",
    "resolve_frame_ratio",
]
