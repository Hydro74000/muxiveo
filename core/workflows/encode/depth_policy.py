"""Avertissements sur les saisies avancées qui dégradent l'image ou la décrivent mal (non bloquants).

Reconnaissance textuelle des cas courants, sans modèle complet de FFmpeg ni de NVEncC ; les saisies ne sont jamais
réécrites. Les chaînes que Muxiveo construit lui-même ne réduisent pas à 8 bits avant un traitement.
"""

from __future__ import annotations

import re
import shlex

from core.workflows.encode.catalog import NVENCC_VIDEO_CODECS
from core.workflows.encode.domain.codecs import (
    output_hdr_transfer,
    resolve_output_bit_depth,
    source_bit_depth_from_stream,
    supports_output_10bit,
    transfer_kind,
)
from core.workflows.encode.interpolation import InterpolationSource
from core.workflows.encode.models import VideoEncodeSettings

_FORMAT_RE = re.compile(r"format=(?:pix_fmts=)?([A-Za-z0-9_|]+)$")
# Étages sans calcul sur les pixels : une réduction placée juste avant eux ne coûte rien.
_NEUTRAL_FILTERS = ("format", "setparams", "setsar", "setdar", "setpts", "sidedata", "hwupload", "hwdownload", "null", "copy")
_FILTER_OPTIONS = {"-vf", "-filter:v", "-filter:v:0"}

_RANGES = {"pc": "full", "full": "full", "jpeg": "full", "on": "full", "1": "full",
           "tv": "limited", "limited": "limited", "mpeg": "limited", "studio": "limited", "off": "limited", "0": "limited"}
_FFMPEG_RANGES = {"1": "limited", "2": "full"}  # -color_range : numérotation propre à FFmpeg
_UNDECIDED = {"", "auto", "undef", "unknown", "unspecified", "0", "2"}  # matrice, primaires, transfert non précisés
_MATRICES = {"1": "bt709", "9": "bt2020nc", "bt2020_ncl": "bt2020nc", "bt2020ncl": "bt2020nc", "bt2020-ncl": "bt2020nc",
             "5": "bt601", "6": "bt601", "bt470bg": "bt601", "smpte170m": "bt601"}
_PRIMARIES = {"1": "bt709", "9": "bt2020"}
_TRANSFERS = {"1": "bt709", "14": "bt2020-10", "15": "bt2020-12", "16": "smpte2084", "18": "arib-std-b67"}
# Option ou clé → (propriété, valeurs connues). Clés de libx265, x264 et SVT-AV1 sans tiret.
_COLOR_OPTIONS = {
    "-color_range": "range", "--colorrange": "range", "range": "range", "fullrange": "range", "color-range": "range",
    "-colorspace": "matrix", "colormatrix": "matrix", "matrix-coefficients": "matrix",
    "-color_primaries": "primaries", "colorprim": "primaries", "color-primaries": "primaries",
    "-color_trc": "transfer", "transfer": "transfer", "transfer-characteristics": "transfer",
}
_VALUES = {"range": _RANGES, "matrix": _MATRICES, "primaries": _PRIMARIES, "transfer": _TRANSFERS}
_LABELS = {"range": "plage", "matrix": "matrice", "primaries": "primaires", "transfer": "transfert"}


def _tokens(text: str) -> list[str]:
    try:
        return shlex.split(text or "")
    except ValueError:  # guillemets non fermés : refusés par la validation
        return []


def _ten_bit_frames(video: VideoEncodeSettings) -> bool:
    return int(video.source_bit_depth or 0) > 8 or video.p5_to_hdr10 or video.engine_filters()


def manual_format_warning(video: VideoEncodeSettings) -> str:
    """``-vf`` saisi qui réduit à 8 bits avant un autre filtre, ou avant une sortie 10 bits ("" sinon)."""
    if video.codec in NVENCC_VIDEO_CODECS or not _ten_bit_frames(video):
        return ""
    tokens = _tokens(video.extra_params)
    for option, chain in zip(tokens, tokens[1:]):
        if option not in _FILTER_OPTIONS:
            continue
        filters = [item.strip() for item in re.split(r"[,;]", chain) if item.strip()]
        for position, item in enumerate(filters):
            match = _FORMAT_RE.fullmatch(item)
            if match is None or source_bit_depth_from_stream({"pix_fmt": match.group(1).split("|")[0]}) != 8:
                continue
            later = next((f for f in filters[position + 1:] if re.split(r"[=@]", f)[0] not in _NEUTRAL_FILTERS), "")
            if later:
                return f"filtre saisi « {item} » : image réduite à 8 bits avant « {later} » (dégradés moins fins)."
            if resolve_output_bit_depth(video) == 10:
                return f"filtre saisi « {item} » : image réduite à 8 bits avant une sortie 10 bits (dégradés moins fins)."
    return ""


def _nvencc_output_depth(video: VideoEncodeSettings) -> int:
    """Profondeur demandée à NVEncC : ``--output-depth`` saisi (retiré d'une sortie HDR), sinon celle de l'onglet Video."""
    if output_hdr_transfer(video):
        return resolve_output_bit_depth(video)
    tokens = _tokens(video.extra_params)
    typed = [value if option == "--output-depth" else option.partition("=")[2]
             for option, value in zip(tokens, [*tokens[1:], ""]) if option.split("=")[0] == "--output-depth"]
    if typed and typed[-1] in ("8", "10") and (typed[-1] == "8" or supports_output_10bit(video)):
        return int(typed[-1])
    return resolve_output_bit_depth(video)


def nvencc_reduction_warning(video: VideoEncodeSettings, *, native: bool) -> str:
    """NVEncC en sortie 8 bits : il réduit l'image avant ses propres filtres (journal de NVEncC 9.36). ``native`` :
    les filtres de l'onglet Video sont les siens."""
    if video.codec not in NVENCC_VIDEO_CODECS or not _ten_bit_frames(video) or _nvencc_output_depth(video) != 8:
        return ""
    typed = [token.split("=")[0] for token in _tokens(video.extra_params) if token.startswith("--vpp-")]
    filters = video.filters
    named = [name for name, active in (("désentrelacement", filters.yadif_enabled), ("NLMeans", filters.nlmeans_enabled),
                                       ("redimensionnement", video.resize.is_active()),
                                       ("tone mapping", video.tonemap_to_sdr)) if native and active]
    if not (named or typed):
        return ""
    return (f"NVEncC en sortie 8 bits réduit l'image avant ses filtres ({', '.join([*named, *typed])}) : dégradés moins "
            "fins ; une sortie 10 bits garde leur précision.")


def _declared_colors(video: VideoEncodeSettings) -> list[tuple[str, str, str]]:
    """(propriété, option, valeur) des marquages couleur saisis."""
    text = video.extra_params or ""
    pairs: list[tuple[str, str]] = []
    if video.codec in {"libx265", "libsvtav1"}:
        pairs = [tuple(part.split("=", 1)) for part in text.split(":") if "=" in part]  # type: ignore[misc]
    else:
        tokens = _tokens(text)
        for option, value in zip(tokens, [*tokens[1:], ""]):
            if not option.startswith("-"):
                continue
            name, separator, inline = option.partition("=")
            pairs.append((name, inline) if separator else (option, value))
            if option in {"-x264-params", "-x264opts"}:
                pairs.extend(tuple(part.split("=", 1)) for part in value.split(":") if "=" in part)  # type: ignore[misc]
    return [(_COLOR_OPTIONS[name.strip()], name.strip(), value.strip().lower())
            for name, value in pairs if name.strip() in _COLOR_OPTIONS and value.strip()]


def contradictory_color_warnings(video: VideoEncodeSettings, image: InterpolationSource) -> list[str]:
    """Plage, matrice, primaires ou transfert saisis contraires à l'image encodée ; ``image`` : couleurs des images
    après tone mapping ou conversion P5."""
    kind = output_hdr_transfer(video)
    if kind:
        expected = {"range": image.color_range, "matrix": "bt2020nc", "primaries": "bt2020",
                    "transfer": "arib-std-b67" if kind == "hlg" else "smpte2084"}
    else:
        # Source sans aucun marquage : sa plage n'est pas connue, la saisie peut la corriger.
        known = image.primaries or image.transfer or image.colorspace or image.color_range == "full"
        expected = {"range": image.color_range if known else "", "matrix": _MATRICES.get(image.colorspace, image.colorspace),
                    "primaries": image.primaries, "transfer": image.transfer}
    warnings: list[str] = []
    for prop, option, raw in _declared_colors(video):
        values = {**_RANGES, **_FFMPEG_RANGES} if option == "-color_range" else _VALUES[prop]
        value, wanted = values.get(raw, raw), str(expected[prop] or "").lower()
        if wanted in _UNDECIDED or (value in _UNDECIDED):
            continue
        # Transferts SDR (bt709, bt2020-10, smpte170m…) : même courbe à la lecture.
        same = transfer_kind(value) == transfer_kind(wanted) if prop == "transfer" else value == wanted
        if not same:
            warnings.append(f"paramètre avancé {option} « {raw} » contraire à l'image ({_LABELS[prop]} {wanted}) : "
                            "couleurs ou contrastes faux à la lecture.")
    return warnings


__all__ = ["contradictory_color_warnings", "manual_format_warning", "nvencc_reduction_warning"]
