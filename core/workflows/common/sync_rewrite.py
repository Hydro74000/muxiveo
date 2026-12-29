"""Physical timestamp rewrite helpers for explicit per-track sync offsets."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence, cast

from core.bluray import append_ffmpeg_input_args, ffprobe_input_args
from core.subprocess_utils import (
    decode_subprocess_output,
    kill_process_tree,
    run_cancellable_capture,
    watch_process_cancellation,
    subprocess_text_kwargs,
    subprocess_windows_no_window_kwargs,
)
from core.runner import TaskCancelledError
from core.subtitle_codec import CONVERT_TO_SRT
from core.workflows.remux_models import RemuxError
from core.workflows.audio_sync import SYNC_AUDIO_ORIGIN_FILTER  # noqa: F401  (réexport)
from core.workflows.common.audio_timestamps import (
    audio_source_origin, input_timestamp_offset_args, preroll_input_offset,
    matroska_early_cue_s, probe_origin_payload, probe_timestamp_payload, subtitle_extraction_base,
    timestamp_seconds,
)
from core.workflows.common.ffmpeg_runtime import matroska_output_args

if TYPE_CHECKING:
    from core.subtitles.cue_edits import CueEdits
    from core.workflows.sync_calibration import SyncCalibration


TEXT_SUBTITLE_CODECS: frozenset[str] = frozenset({
    "subrip",
    "srt",
    "ass",
    "ssa",
    "webvtt",
})

REWRITE_SUBTITLE_CODECS: frozenset[str] = TEXT_SUBTITLE_CODECS | CONVERT_TO_SRT
#: Sous-titres image recalés sous une calibration effective (coupes, cadence) ; décalage constant : conteneur.
BITMAP_REWRITE_SUBTITLE_CODECS: frozenset[str] = frozenset({"hdmv_pgs_subtitle", "dvd_subtitle"})
REWRITE_AUDIO_CODECS: frozenset[str] = frozenset({"ac3", "eac3", "aac"})
#: Downmix d'une variante AC-3 (5.1 au plus), comme ``build_audio_variant_command``.
_DOWNMIX_51_ARGS = ("-ac:a", "6", "-channel_layout:a", "5.1")


def _variant_channels(codec_key: str, channels: int) -> int:
    """Canaux de sortie d'une variante : l'AC-3 s'arrête à 5.1."""
    return 6 if codec_key == "ac3" and channels > 6 else channels
SYNC_REWRITE_STAGE_PREFIX = "__MRE_SYNC_REWRITE_STAGE__ "
SYNC_REWRITE_MODE_AUTO = ""
SYNC_REWRITE_MODE_OFFSET = "offset"
SYNC_REWRITE_OFFSET_LABEL = "Sync offset"
SYNC_REWRITE_ADVANCED_AUDIO_LABEL = "Sync réelle · audio avancé"

_OBJECT_AUDIO_MARKERS = (
    "atmos",
    "joc",
    "dolby digital plus with dolby atmos",
    "dts:x",
    "dtsx",
    "xll x",
    "truehd atmos",
)

_DTS_AUDIO_CODECS = frozenset({"dts", "dca", "dtshd", "dts_hd"})
_TRUEHD_AUDIO_CODECS = frozenset({"truehd", "mlp"})
_LOSSLESS_AUDIO_CODECS = frozenset({"flac", "alac", "wavpack", "wv", "tta"})
_LOSSLESS_TO_FLAC_AUDIO_CODECS = frozenset({"ape", "wmalossless"})
_LOSSY_AUDIO_CODECS = frozenset({"mp2", "mp3", "opus", "vorbis", "wmav1", "wmav2"})

_AC3_STANDARD_BITRATES_KBPS = (
    32, 40, 48, 56, 64, 80, 96, 112,
    128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640,
)


@dataclass(frozen=True)
class SyncRewriteUiPreview:
    label: str = ""
    can_toggle: bool = False
    is_advanced: bool = False
    warning_tooltip: str = ""
    precision_label: str = ""
    residual_label: str = ""
    strategy: str = ""


@dataclass(frozen=True)
class SyncRewritePreparedInput:
    """A physical rewrite materialized as an extra mono-stream FFmpeg input."""

    path: Path
    input_idx: int
    track_type: str
    codec: str
    mode_label: str
    bitrate_kbps: int | None = None
    strategy: str = ""
    is_advanced: bool = False
    precision_label: str = ""
    residual_label: str = ""
    ffmpeg_timestamp_offset_s: float = 0.0
    source_timestamp_offset_s: float = 0.0

    def ffmpeg_input_args(self) -> list[str]:
        """Conserve l'origine de l'artefact, y compris son pré-roll, au mux FFmpeg."""
        return [*input_timestamp_offset_args(self.ffmpeg_timestamp_offset_s),
                "-f", "matroska", "-i", str(self.path)]


#: Stratégies de réécriture (:class:`RewriteDecision`).
REWRITE_SUBTITLE = "subtitle"    # texte : horodatages réécrits
REWRITE_BITMAP = "bitmap"        # PGS / VobSub : états d'écran recalés (recopie ou régénération)
REWRITE_OCR = "ocr"              # PGS / VobSub convertis en texte (SRT) par OCR, même sans recalage
REWRITE_AUDIO = "audio"          # AC-3 / E-AC-3 / AAC simple : PCM recalé puis réencodé
REWRITE_ADVANCED = "advanced"    # autre codec, décalage constant : PCM recalé puis réencodé
REWRITE_COPY_TRIM = "copy_trim"  # codec immersif : paquets copiés à partir de la coupe


@dataclass(frozen=True)
class RewriteDecision:
    """Stratégie retenue pour une piste recalée (:meth:`SyncRewriteService.decide`) : codec et sonde de la source."""

    strategy: str
    codec_key: str
    kind: str = ""
    channels: int = 0
    probe: Mapping[str, object] = field(default_factory=dict)


class EmptySubtitleRewrite(RemuxError):
    """La transformation a supprimé tous les événements de la piste."""


class CallbackEvent(threading.Event):
    """Événement d'annulation levé aussi par un rappel (``cancel_cb`` du service), pour les lecteurs à événement."""

    def __init__(self, callback: Callable[[], bool] | None) -> None:
        super().__init__()
        self._callback = callback

    def is_set(self) -> bool:
        return super().is_set() or bool(self._callback is not None and self._callback())

    def wait(self, timeout: float | None = None) -> bool:
        """Attente bornée qui consulte aussi le rappel (le drapeau interne seul ne le reflète pas)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return False
            super().wait(0.05 if remaining is None else min(0.05, remaining))
        return True


def _positive_int(value: object) -> int | None:
    """Entier strictement positif (champ ffprobe texte ou nombre), sinon None."""
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def converted(track) -> bool:
    """Sous-titre image converti en texte à la sortie (OCR)."""
    return (getattr(track, "track_type", "") == "subtitle" and bool(getattr(track, "subtitle_convert", ""))
            and normalized_rewrite_codec(str(getattr(track, "orig_codec", "") or getattr(track, "codec", "") or ""))
            in BITMAP_REWRITE_SUBTITLE_CODECS)


def rewrite_required(track) -> bool:
    """Sous-titre converti par OCR ou retouché : toujours réécrit, recalé ou non, réécriture désactivée comprise."""
    return converted(track) or (getattr(track, "track_type", "") == "subtitle"
                                and bool(getattr(track, "subtitle_edits", None)))


def normalized_rewrite_codec(codec: str) -> str:
    raw = str(codec or "").strip().lower()
    compact = re.sub(r"[\s_./+]+", "-", raw)
    aliases = {
        "subrip": "srt",
        "e-ac-3": "eac3",
        "eac3-joc": "eac3",
        "e-ac-3-joc": "eac3",
        "ddp": "eac3",
        "dd+": "eac3",
        "dd-": "eac3",
        "aac-lc": "aac",
        "dca": "dts",
        "dts-hd": "dts",
        "dts-hd-ma": "dts",
        "dts-hd-hra": "dts",
        "dts:x": "dts",
        "dtsx": "dts",
        "dtshd": "dts",
        "lpcm": "pcm_s24le",
        "pcm": "pcm_s24le",
        "wv": "wavpack",
        "wma-lossless": "wmalossless",
        "wma1": "wmav1",
        "wma2": "wmav2",
        "pgs": "hdmv_pgs_subtitle",
        "pgssub": "hdmv_pgs_subtitle",
        "s-hdmv-pgs": "hdmv_pgs_subtitle",
        "hdmv-pgs-subtitle": "hdmv_pgs_subtitle",
        "vobsub": "dvd_subtitle",
        "dvdsub": "dvd_subtitle",
        "s-vobsub": "dvd_subtitle",
        "dvd-subtitle": "dvd_subtitle",
    }
    if compact in aliases:
        return aliases[compact]
    if compact.startswith("dts"):
        return "dts"
    if compact.startswith("truehd"):
        return "truehd"
    if compact.startswith("pcm-"):
        return raw.replace("-", "_")
    return aliases.get(raw, raw)


def _is_pcm_audio_codec(codec_key: str) -> bool:
    return codec_key.startswith("pcm_") or codec_key in {"pcm", "lpcm"}


def _is_dts_audio_codec(codec_key: str) -> bool:
    return codec_key in _DTS_AUDIO_CODECS or codec_key.startswith("dts")


def _is_truehd_audio_codec(codec_key: str) -> bool:
    return codec_key in _TRUEHD_AUDIO_CODECS


def _advanced_audio_kind(codec_key: str, *, object_audio: bool) -> str:
    if codec_key == "eac3" and object_audio:
        return "eac3_joc"
    if _is_dts_audio_codec(codec_key):
        return "dts_object" if object_audio else "dts"
    if _is_truehd_audio_codec(codec_key):
        return "truehd_object" if object_audio else "truehd"
    if _is_pcm_audio_codec(codec_key):
        return "pcm_lossless"
    if codec_key in _LOSSLESS_AUDIO_CODECS:
        return "lossless"
    if codec_key in _LOSSLESS_TO_FLAC_AUDIO_CODECS:
        return "lossless_to_flac"
    if codec_key in _LOSSY_AUDIO_CODECS:
        return "lossy"
    return ""


def advanced_rewrite_output_codec(
    source_codec_key: str, kind: str, *, target_codec: str = "", preserve_source: bool = True,
) -> str:
    """Codec produit par une réécriture audio avancée (règle unique : service et aperçu).

    Copie / coupe : codec de la source ; lossless vers FLAC : FLAC ; WavPack ;
    avec perte et variante demandée : directement le codec de la variante
    (AC-3, E-AC-3, AAC, FLAC), sinon intermédiaire FLAC (un seul encodage avec perte).
    """
    if kind in {"eac3_joc", "dts", "dts_object", "truehd_object"}:
        return source_codec_key
    if kind == "lossless_to_flac":
        output = "flac"
    elif source_codec_key == "wv":
        output = "wavpack"
    else:
        output = source_codec_key
    if kind == "lossy" and not preserve_source:
        requested = normalized_rewrite_codec(target_codec or "")
        if requested and requested != source_codec_key:
            output = requested if requested in REWRITE_AUDIO_CODECS or requested == "flac" else "flac"
    return output


def native_keeps_copy_offset(kind: str, *, native: bool, source: Path | str) -> bool:
    """Copie avec coupe inutile : assemblage natif d'un Matroska (horodatages gardés, blocs sous zéro écartés par
    l'assembleur, décalage simple exact). Critère commun à l'aperçu et à l'exécution."""
    return kind in _COPY_TRIM_KINDS and native and Path(str(source)).suffix.lower() in _MATROSKA_SUFFIXES


def planned_rewrite_codec(
    source_codec: str, target_codec: str, *, preserve_source: bool, advanced_audio: bool, offset_ms: int,
    native: bool = False, source: Path | str = "", object_audio: bool = False,
) -> str | None:
    """Codec de l'artefact d'une réécriture audio, prévu sans sonde (aperçu) ; ``None`` : non réécrite.

    La sonde peut encore refuser la réécriture (canaux, audio objet) : l'aperçu
    le présente comme une branche conditionnelle.
    """
    source_key = normalized_rewrite_codec(source_codec)
    target_key = normalized_rewrite_codec(target_codec)
    if source_key in REWRITE_AUDIO_CODECS and not object_audio:  # même critère que l'exécution (E-AC-3 JOC)
        if preserve_source:
            return source_key
        return target_key if target_key in REWRITE_AUDIO_CODECS else None
    if not advanced_audio:
        return None
    kind = _advanced_audio_kind(source_key, object_audio=object_audio)
    if not kind or not _advanced_audio_kind_supports_offset(kind, int(offset_ms)):
        return None
    if native_keeps_copy_offset(kind, native=native, source=source):
        return None
    return advanced_rewrite_output_codec(
        source_key, kind, target_codec=target_codec, preserve_source=preserve_source,
    )


_MATROSKA_SUFFIXES = frozenset({".mkv", ".mka", ".mks", ".mk3d", ".webm"})
#: Codecs réécrits par copie avec coupe (sans réencodage) : seulement pour avancer la piste.
_COPY_TRIM_KINDS = frozenset({"eac3_joc", "dts", "dts_object", "truehd_object"})


def _starts_late(probe: Mapping[str, object]) -> bool:
    """Flux qui commence plus d'une milliseconde après l'origine de son axe (playlist Blu-ray : départ de la playlist ;
    TS : son propre départ, jamais en retard)."""
    stream_start = timestamp_seconds(probe.get("start_time"))
    return stream_start - timestamp_seconds(probe.get("_timestamp_origin_s")) > 0.001


def _advanced_audio_kind_supports_offset(kind: str, offset_ms: int) -> bool:
    if kind in _COPY_TRIM_KINDS:
        return int(offset_ms or 0) < 0
    if kind in {"truehd", "pcm_lossless", "lossless", "lossless_to_flac", "lossy"}:
        return True
    return False


def _advanced_audio_warning_parts(
    *,
    codec_key: str,
    kind: str,
    offset_ms: int,
) -> tuple[str, str, str, str, str]:
    if kind == "eac3_joc":
        return (
            "EAC3+JOC / Atmos",
            "copie/coupe par paquets audio",
            "frontière frame/TU",
            "jusqu'à une frame audio",
            "Les métadonnées objet sont conservées uniquement par copie. Retard positif laissé en sync offset.",
        )
    if kind in {"dts", "dts_object"}:
        return (
            "DTS / DTS-HD / DTS:X",
            "copie/coupe par access unit",
            "frontière access-unit",
            "jusqu'à une access unit",
            "Pas de génération de silence DTS fiable; les retards positifs restent en sync offset.",
        )
    if kind == "truehd_object":
        return (
            "TrueHD Atmos",
            "copie/coupe validée par decode",
            "frontière paquet TrueHD",
            "jusqu'à une frame audio",
            "Les métadonnées Atmos ne sont pas réencodées; retard positif laissé en sync offset.",
        )
    if kind == "truehd":
        return (
            "TrueHD / MLP sans Atmos",
            "decode PCM + trim/silence + réencodage TrueHD/MLP",
            "échantillon PCM",
            "aucun résiduel attendu si le layout est supporté",
            "Réencodage lossless expérimental, non bit-perfect; fallback si layout non supporté.",
        )
    if kind in {"pcm_lossless", "lossless"}:
        return (
            "Audio lossless",
            "trim/silence + réencodage lossless",
            "échantillon PCM",
            "aucun résiduel attendu",
            "Le contenu reste lossless mais le bitstream n'est pas identique à la source.",
        )
    if kind == "lossless_to_flac":
        return (
            "Audio lossless converti",
            "trim/silence + conversion FLAC",
            "échantillon PCM",
            "aucun résiduel attendu",
            "Le codec de sortie devient FLAC quand le codec source n'a pas d'encodeur fiable.",
        )
    if kind == "lossy":
        return (
            "Audio lossy",
            "trim/silence + réencodage lossy",
            "échantillon PCM",
            "aucun résiduel attendu",
            "Réencodage avec perte générationnelle possible.",
        )
    return (
        codec_key.upper() or "Audio",
        "stratégie avancée",
        "inconnue",
        "inconnu",
        "Fallback sync offset si l'opération n'est pas sûre.",
    )


def _advanced_audio_warning_tooltip(
    *,
    codec_key: str,
    kind: str,
    offset_ms: int,
) -> tuple[str, str, str]:
    family, strategy, precision, residual, limitation = _advanced_audio_warning_parts(
        codec_key=codec_key,
        kind=kind,
        offset_ms=offset_ms,
    )
    offset_label = f"{int(offset_ms):+d} ms"
    tooltip = "\n".join((
        "Sync réelle audio avancée",
        f"Codec/famille : {family}",
        f"Décalage demandé : Δt {offset_label}",
        f"Stratégie : {strategy}",
        f"Précision attendue : {precision}",
        f"Résiduel possible : {residual}",
        f"Limitation : {limitation}",
    ))
    return tooltip, precision, residual


def track_has_object_audio_metadata(
    *,
    codec: str = "",
    title: str = "",
    display_info: str = "",
    profile: str = "",
    codec_long_name: str = "",
) -> bool:
    haystack = " ".join(
        str(part or "").lower()
        for part in (codec, title, display_info, profile, codec_long_name)
    )
    return any(marker in haystack for marker in _OBJECT_AUDIO_MARKERS)


def requested_audio_reencode(track) -> bool:
    """Variante réencodée (autre codec, ou même codec à un autre débit) : conversion demandée,
    l'audio objet éventuel de l'original n'y est déjà plus, son titre hérité ne compte pas.
    Une copie (même codec, même description) reste l'original."""
    codec = normalized_rewrite_codec(str(getattr(track, "codec", "") or ""))
    original = normalized_rewrite_codec(str(getattr(track, "orig_codec", "") or getattr(track, "codec", "") or ""))
    if not codec:
        return False
    if codec != original:
        return True
    if not getattr(track, "is_new", False):
        return False
    # Même codec : débit demandé différent (comparé en nombre, l'ordre des mentions du libellé change
    # à la relecture d'un job sans rien demander).
    display = str(getattr(track, "display_info", "") or "")
    original_display = str(getattr(track, "orig_display_info", "") or display)
    return audio_bitrate_kbps_from_display_info(display) != audio_bitrate_kbps_from_display_info(original_display)


def audio_bitrate_kbps_from_display_info(display_info: str) -> int | None:
    match = re.search(
        r"(\d+(?:[.,]\d+)?)\s*(?:kbps|kb/s|kbit/s)",
        str(display_info or ""),
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    try:
        return max(1, round(float(match.group(1).replace(",", "."))))
    except ValueError:
        return None


def normalized_sync_rewrite_mode(value: str | None) -> str:
    raw = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if raw in {"offset", "sync_offset", "standard", "sync_standard"}:
        return SYNC_REWRITE_MODE_OFFSET
    return SYNC_REWRITE_MODE_AUTO


def sync_rewrite_forced_offset(track) -> bool:
    return normalized_sync_rewrite_mode(
        str(getattr(track, "sync_rewrite_mode", "") or "")
    ) == SYNC_REWRITE_MODE_OFFSET


def ui_sync_rewrite_preview_for_track(
    track,
    *,
    enabled: bool,
    advanced_audio_enabled: bool = False,
) -> SyncRewriteUiPreview:
    """Best-effort UI preview; runtime still performs the authoritative probe."""
    offset_ms = int(getattr(track, "time_shift_ms", 0) or 0)
    if not enabled or offset_ms == 0:
        return SyncRewriteUiPreview()
    track_type = str(getattr(track, "track_type", "") or "").strip().lower()
    raw_codec = str(getattr(track, "codec", "") or "")
    codec = normalized_rewrite_codec(raw_codec)
    if track_type == "subtitle":
        if codec in REWRITE_SUBTITLE_CODECS:
            return SyncRewriteUiPreview(label="Sync réelle", can_toggle=True)
        if codec == "dvd_subtitle" and offset_ms < 0 and not sync_rewrite_forced_offset(track):
            return SyncRewriteUiPreview(label="Sync réelle")  # avance : images recalées (image à zéro gardée)
        return SyncRewriteUiPreview(label=SYNC_REWRITE_OFFSET_LABEL)
    if track_type == "audio":
        object_audio = track_has_object_audio_metadata(
            codec=" ".join([raw_codec, codec]),
            title=str(getattr(track, "title", "") or ""),
            display_info=str(getattr(track, "orig_display_info", "") or getattr(track, "display_info", "") or ""),
        )
        if codec in REWRITE_AUDIO_CODECS and not object_audio:
            return SyncRewriteUiPreview(
                label="Sync réelle · audio réencodé",
                can_toggle=True,
            )
        kind = _advanced_audio_kind(codec, object_audio=object_audio)
        if not kind or not advanced_audio_enabled or not _advanced_audio_kind_supports_offset(kind, offset_ms):
            return SyncRewriteUiPreview(label=SYNC_REWRITE_OFFSET_LABEL)
        tooltip, precision, residual = _advanced_audio_warning_tooltip(
            codec_key=codec,
            kind=kind,
            offset_ms=offset_ms,
        )
        return SyncRewriteUiPreview(
            label=SYNC_REWRITE_ADVANCED_AUDIO_LABEL,
            can_toggle=True,
            is_advanced=True,
            warning_tooltip=tooltip,
            precision_label=precision,
            residual_label=residual,
            strategy=kind,
        )
    return SyncRewriteUiPreview()


def ui_sync_rewrite_auto_label_for_track(
    track,
    *,
    enabled: bool,
    advanced_audio_enabled: bool = False,
) -> str:
    return ui_sync_rewrite_preview_for_track(
        track,
        enabled=enabled,
        advanced_audio_enabled=advanced_audio_enabled,
    ).label


def ui_sync_rewrite_label_for_track(
    track,
    *,
    enabled: bool,
    advanced_audio_enabled: bool = False,
) -> str:
    if sync_rewrite_forced_offset(track) and ui_sync_rewrite_can_toggle(
        track,
        enabled=enabled,
        advanced_audio_enabled=advanced_audio_enabled,
    ):
        return SYNC_REWRITE_OFFSET_LABEL
    return ui_sync_rewrite_auto_label_for_track(
        track,
        enabled=enabled,
        advanced_audio_enabled=advanced_audio_enabled,
    )


def ui_sync_rewrite_can_toggle(
    track,
    *,
    enabled: bool,
    advanced_audio_enabled: bool = False,
) -> bool:
    """Bascule « Sync réelle » / « Sync offset » : décalage constant seulement ; une calibration à
    coupures ou cadence impose la réécriture (le mode offset ne la porterait pas)."""
    from core.workflows.sync_calibration import effective_calibration

    if effective_calibration(getattr(track, "sync_calibration", None),
                             str(getattr(track, "track_type", "") or "audio")) is not None:
        return False
    return ui_sync_rewrite_preview_for_track(
        track,
        enabled=enabled,
        advanced_audio_enabled=advanced_audio_enabled,
    ).can_toggle


def sync_rewrite_output_token(source_path: Path | str, stream_index: int, track_type: str) -> str:
    stem = Path(str(source_path)).stem if str(source_path) else "track"
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", stem).strip("._") or "track"
    return f"{safe}_s{int(stream_index)}_{track_type}"


def sync_rewrite_stage_progress_line(track_type: str, name: str) -> str:
    payload = {
        "track_type": str(track_type or "").strip().lower(),
        "name": " ".join(str(name or "").split()),
    }
    return SYNC_REWRITE_STAGE_PREFIX + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class SyncRewriteService:
    def __init__(
        self,
        *,
        ffmpeg_bin: str,
        ffprobe_bin: str = "ffprobe",
        ffmpeg_progress_args: list[str] | None = None,
        ffmpeg_thread_args: list[str] | None = None,
        log_cb: Callable[[str], None] | None = None,
        progress_cb: Callable[[str], None] | None = None,
        audio_bitrate_per_channel: Mapping[str, int] | None = None,
        advanced_audio_enabled: bool = False,
        warn_cb: Callable[[str], None] | None = None,
    ) -> None:
        self._ffmpeg = ffmpeg_bin
        self._ffprobe = ffprobe_bin
        self._progress_args = list(ffmpeg_progress_args or [])
        self._thread_args = list(ffmpeg_thread_args or [])
        self._log = log_cb or (lambda _message: None)
        #: Avertissements (conversion OCR : répliques douteuses, images sans texte) ; défaut : journal ordinaire.
        self._warn = warn_cb or self._log
        self._progress = progress_cb
        self._advanced_audio_enabled = bool(advanced_audio_enabled)
        #: Réplique en avance de chaque piste texte d'un Matroska (lecture des blocs une fois par piste et par service).
        self._early_cues: dict[tuple[Path, int], float | None] = {}
        bitrates = dict(audio_bitrate_per_channel or {})
        self._audio_bitrate_per_channel = {
            "aac": int(bitrates.get("aac", 96) or 96),
            "ac3": int(bitrates.get("ac3", bitrates.get("eac3", 96)) or 96),
            "eac3": int(bitrates.get("eac3", 96) or 96),
        }

    @property
    def ffmpeg_bin(self) -> str:
        return self._ffmpeg

    def maybe_materialize(
        self,
        *,
        source_path: Path | str,
        stream_index: int,
        track_type: str,
        codec: str,
        title: str = "",
        display_info: str = "",
        offset_ms: int,
        tmp_dir: Path,
        input_idx: int,
        token: str | None = None,
        preserve_source_audio_params: bool = True,
        audio_target_codec: str = "",
        audio_target_bitrate_kbps: int | None = None,
        cancel_cb: Callable[[], bool] | None = None,
        calibration: SyncCalibration | dict | None = None,
        crossfade_ms: int = 80,
        native: bool = False,
        convert: str = "",
        language: str = "",
        corrections: Mapping[str, str] | tuple[tuple[str, str], ...] = (),
        edits: CueEdits | None = None,
        axis_origin_s: float | None = None,
        lossless_intermediate: bool = False,
    ) -> SyncRewritePreparedInput | None:
        """Piste recalée réécrite dans ``tmp_dir``, ou ``None`` (décalage conteneur) : décision :meth:`decide`, puis
        exécution. ``native`` : assemblage natif, qui garde les horodatages d'un Matroska et écarte lui-même les blocs
        passés sous zéro (la copie avec coupe n'y sert jamais : décalage simple, exact). ``edits`` : retouches des
        répliques, qui imposent la réécriture (piste vidée : ``EmptySubtitleRewrite``). ``axis_origin_s`` : origine de
        l'axe de la mesure dans ``source_path`` quand elle ne s'y lit pas (copie Matroska d'une source TS).
        ``lossless_intermediate`` : piste audio encore encodée après la réécriture, artefact FLAC (un seul encodage avec
        perte) ; un décalage constant est alors laissé au conteneur."""
        from core.workflows.sync_calibration import SyncCalibration, resolve_track_sync

        decision = self.decide(
            source_path=source_path, stream_index=stream_index, track_type=track_type, codec=codec, title=title,
            display_info=display_info, offset_ms=offset_ms, preserve_source_audio_params=preserve_source_audio_params,
            audio_target_codec=audio_target_codec, cancel_cb=cancel_cb, calibration=calibration, native=native,
            convert=convert, language=language, edits=edits, axis_origin_s=axis_origin_s,
            lossless_intermediate=lossless_intermediate)
        if decision is None:
            return None
        offset_ms, calib = resolve_track_sync(calibration, int(offset_ms or 0), str(track_type or ""))
        source = Path(str(source_path))
        token = token or sync_rewrite_output_token(source, stream_index, str(track_type or "").strip().lower())
        tmp_dir.mkdir(parents=True, exist_ok=True)
        probe, kind, codec_key = decision.probe, decision.kind, decision.codec_key
        self._emit_stage_progress(
            track_type="subtitle" if decision.strategy in (REWRITE_SUBTITLE, REWRITE_BITMAP, REWRITE_OCR) else "audio",
            title=title,
            stream_index=int(stream_index),
            probe=probe,
        )
        if decision.strategy == REWRITE_SUBTITLE:
            out = self._rewrite_subtitle(
                source=source,
                stream_index=int(stream_index),
                codec_key=codec_key,
                offset_ms=int(offset_ms),
                tmp_dir=tmp_dir,
                token=token,
                cancel_cb=cancel_cb,
                calibration=calib,
                axis_origin_s=axis_origin_s,
                edits=edits,
            )
            self._log(
                f"Sync réelle sous-titre: {'répliques retouchées, ' if edits else ''}timestamps réécrits "
                f"(stream={stream_index}, {self._calibration_label(calib, offset_ms)})."
            )
            return SyncRewritePreparedInput(
                path=out,
                input_idx=int(input_idx),
                track_type="subtitle",
                codec=codec_key,
                mode_label="Sync réelle",
            )

        if decision.strategy == REWRITE_OCR:
            out = self.convert_bitmap(source=source, stream_index=int(stream_index), tmp_dir=tmp_dir, token=token,
                                      cancel_cb=cancel_cb, language=language, corrections=corrections, edits=edits,
                                      calibration=calib or SyncCalibration.linear(int(offset_ms)),
                                      axis_origin_s=axis_origin_s)
            self._log(f"Sous-titre image converti en texte par OCR (stream={stream_index}, "
                      f"{self._calibration_label(calib, offset_ms)}).")
            # Placé comme l'artefact image : FFmpeg ramène un Matroska à son premier bloc, départ rendu par l'entrée.
            return SyncRewritePreparedInput(path=out, input_idx=int(input_idx), track_type="subtitle", codec="subrip",
                                            mode_label="Conversion OCR",
                                            ffmpeg_timestamp_offset_s=self._output_timestamp_offset(out, cancel_cb))

        if decision.strategy == REWRITE_BITMAP:
            out = self._rewrite_bitmap_subtitle(source=source, stream_index=int(stream_index), tmp_dir=tmp_dir,
                                                token=token, cancel_cb=cancel_cb,
                                                calibration=calib or SyncCalibration.linear(int(offset_ms)),
                                                axis_origin_s=axis_origin_s, edits=edits)
            self._log(f"Sync réelle sous-titre image : images recalées{' et retouchées' if edits else ''} (stream={stream_index}, "
                      f"{self._calibration_label(calib, offset_ms)}).")
            # FFmpeg ramène un Matroska image à son premier bloc : départ rendu par l'entrée (comme l'audio).
            return SyncRewritePreparedInput(path=out, input_idx=int(input_idx), track_type="subtitle",
                                            codec=codec_key, mode_label="Sync réelle",
                                            ffmpeg_timestamp_offset_s=self._output_timestamp_offset(out, cancel_cb))

        channels_count = decision.channels
        source_offset_s = timestamp_seconds(probe.get("_preroll_input_offset_s"))
        if decision.strategy == REWRITE_AUDIO:
            rewrite_codec_key = codec_key
            rewrite_bitrate_kbps: int | None = None
            if lossless_intermediate:
                rewrite_codec_key = "flac"
            elif preserve_source_audio_params:
                rewrite_bitrate_kbps = self._source_audio_bitrate_kbps(
                    codec_key=codec_key,
                    probe=probe,
                    display_info=display_info,
                    channels=channels_count,
                )
                if rewrite_bitrate_kbps is None:
                    self._log(
                        "Sync réelle audio: bitrate source introuvable; "
                        "fallback sur le débit configuré."
                    )
            else:
                rewrite_codec_key = normalized_rewrite_codec(audio_target_codec or codec)
                rewrite_bitrate_kbps = self._normalize_audio_bitrate_kbps(
                    rewrite_codec_key,
                    audio_target_bitrate_kbps,
                    _variant_channels(rewrite_codec_key, channels_count),
                )
            out = self._rewrite_audio(
                source=source,
                stream_index=int(stream_index),
                codec_key=rewrite_codec_key,
                offset_ms=int(offset_ms),
                tmp_dir=tmp_dir,
                token=token,
                channels=channels_count,
                bitrate_kbps=rewrite_bitrate_kbps,
                cancel_cb=cancel_cb,
                calibration=calib,
                crossfade_ms=crossfade_ms,
                source_origin_s=timestamp_seconds(probe.get("_timestamp_origin_s")),
                sample_rate=_positive_int(probe.get("sample_rate")),
                downmix_51=(
                    not preserve_source_audio_params and not lossless_intermediate
                    and _variant_channels(rewrite_codec_key, channels_count) != channels_count
                ),
            )
            bitrate_label = f", bitrate={rewrite_bitrate_kbps} kbps" if rewrite_bitrate_kbps else ""
            self._log(
                "Sync réelle audio: piste réencodée après coupe/silence "
                f"(codec={rewrite_codec_key.upper()}{bitrate_label}, stream={stream_index}, "
                f"{self._calibration_label(calib, offset_ms)})."
            )
            return SyncRewritePreparedInput(
                path=out,
                input_idx=int(input_idx),
                track_type="audio",
                codec=rewrite_codec_key,
                mode_label="Sync réelle · audio réencodé",
                bitrate_kbps=rewrite_bitrate_kbps,
                ffmpeg_timestamp_offset_s=self._output_timestamp_offset(out, cancel_cb),
                source_timestamp_offset_s=source_offset_s,
            )

        _tooltip, precision, residual = _advanced_audio_warning_tooltip(
            codec_key=codec_key,
            kind=kind,
            offset_ms=int(offset_ms),
        )
        if decision.strategy == REWRITE_COPY_TRIM:
            out = self._copy_trim_audio(
                source=source,
                stream_index=int(stream_index),
                offset_ms=int(offset_ms),
                tmp_dir=tmp_dir,
                token=token,
                cancel_cb=cancel_cb,
            )
            self._log(
                "Sync réelle audio avancée: piste copiée/coupée sans réencodage "
                f"(codec={codec_key.upper()}, stream={stream_index}, "
                f"offset={int(offset_ms)} ms, précision={precision}, résiduel={residual})."
            )
            return SyncRewritePreparedInput(
                path=out,
                input_idx=int(input_idx),
                track_type="audio",
                codec=codec_key,
                mode_label=SYNC_REWRITE_ADVANCED_AUDIO_LABEL,
                strategy=kind,
                is_advanced=True,
                precision_label=precision,
                residual_label=residual,
                ffmpeg_timestamp_offset_s=self._output_timestamp_offset(out, cancel_cb),
                source_timestamp_offset_s=source_offset_s,
            )

        # Variante demandée : un seul encodage avec perte (directement au
        # contrat), sinon intermédiaire FLAC puis variante.
        rewrite_codec_key = advanced_rewrite_output_codec(
            codec_key, kind, target_codec=audio_target_codec,
            preserve_source=preserve_source_audio_params,
        )
        downmix_51 = (
            kind == "lossy" and not preserve_source_audio_params
            and _variant_channels(rewrite_codec_key, channels_count) != channels_count
        )
        rewrite_bitrate_kbps = None if rewrite_codec_key == "flac" else self._advanced_audio_bitrate_kbps(
            codec_key=rewrite_codec_key,
            source_codec_key=codec_key,
            kind=kind,
            audio_target_bitrate_kbps=audio_target_bitrate_kbps,
            probe=probe,
            display_info=display_info,
            channels=_variant_channels(rewrite_codec_key, channels_count),
        )
        out = self._rewrite_audio_advanced(
            source=source,
            stream_index=int(stream_index),
            codec_key=rewrite_codec_key,
            offset_ms=int(offset_ms),
            tmp_dir=tmp_dir,
            token=token,
            bitrate_kbps=rewrite_bitrate_kbps,
            experimental=kind == "truehd",
            cancel_cb=cancel_cb,
            source_origin_s=timestamp_seconds(probe.get("_timestamp_origin_s")),
            downmix_51=downmix_51,
        )
        bitrate_label = f", bitrate={rewrite_bitrate_kbps} kbps" if rewrite_bitrate_kbps else ""
        self._log(
            "Sync réelle audio avancée: piste matérialisée après coupe/silence "
            f"(codec={rewrite_codec_key.upper()}{bitrate_label}, stream={stream_index}, "
            f"offset={int(offset_ms)} ms, précision={precision}, résiduel={residual})."
        )
        return SyncRewritePreparedInput(
            path=out,
            input_idx=int(input_idx),
            track_type="audio",
            codec=rewrite_codec_key,
            mode_label=SYNC_REWRITE_ADVANCED_AUDIO_LABEL,
            bitrate_kbps=rewrite_bitrate_kbps,
            strategy=kind,
            is_advanced=True,
            precision_label=precision,
            residual_label=residual,
            ffmpeg_timestamp_offset_s=self._output_timestamp_offset(out, cancel_cb),
            source_timestamp_offset_s=source_offset_s,
        )

    def decide(
        self,
        *,
        source_path: Path | str,
        stream_index: int,
        track_type: str,
        codec: str,
        title: str = "",
        display_info: str = "",
        offset_ms: int,
        preserve_source_audio_params: bool = True,
        audio_target_codec: str = "",
        cancel_cb: Callable[[], bool] | None = None,
        calibration: SyncCalibration | dict | None = None,
        native: bool = False,
        convert: str = "",
        language: str = "",
        edits: CueEdits | None = None,
        axis_origin_s: float | None = None,
        lossless_intermediate: bool = False,
    ) -> RewriteDecision | None:
        """Stratégie retenue pour une piste recalée, après sonde et sans rien écrire (partagée par la réécriture et
        l'écoute du Synchro Studio) ; ``None`` : décalage conteneur. Calibration à coupures ou cadence sans stratégie :
        ``RemuxError``. ``convert`` : piste image convertie en texte par OCR, recalée ou non ; ``edits`` : répliques
        retouchées, de même. ``axis_origin_s``, ``lossless_intermediate`` : voir :meth:`maybe_materialize`."""
        from core.workflows.sync_calibration import resolve_track_sync
        if convert and str(track_type or "").strip().lower() == "subtitle":
            if normalized_rewrite_codec(codec) not in BITMAP_REWRITE_SUBTITLE_CODECS:
                raise RemuxError(f"Conversion OCR réservée aux sous-titres image (stream={stream_index}).")
            return RewriteDecision(REWRITE_OCR, normalized_rewrite_codec(codec))
        if edits and str(track_type or "").strip().lower() == "subtitle":
            codec_key = normalized_rewrite_codec(codec)
            if codec_key in BITMAP_REWRITE_SUBTITLE_CODECS:
                return RewriteDecision(REWRITE_BITMAP, codec_key)
            if codec_key in REWRITE_SUBTITLE_CODECS:
                return RewriteDecision(REWRITE_SUBTITLE, codec_key)
            raise RemuxError(f"Retouches des répliques non prises en charge pour ce sous-titre (codec="
                             f"{codec or 'inconnu'}, stream={stream_index}).")
        # Calibration multi-segments/cadence : seule une réécriture physique la respecte.
        offset_ms, calib = resolve_track_sync(calibration, int(offset_ms or 0), str(track_type or ""))
        if int(offset_ms or 0) == 0 and calib is None:
            return None
        if cancel_cb is not None and cancel_cb():
            raise TaskCancelledError()

        track_type = str(track_type or "").strip().lower()
        codec_key = normalized_rewrite_codec(codec)
        if track_type == "subtitle":
            if codec_key in BITMAP_REWRITE_SUBTITLE_CODECS:
                # Décalage constant : porté exactement par le conteneur, sauf une avance qui couperait une image à
                # cheval sur zéro que l'assemblage ne reprend pas (VobSub ; PGS hors assemblage natif) : recalée.
                if calib is None and (int(offset_ms) >= 0 or (native and codec_key == "hdmv_pgs_subtitle")):
                    return None
                return RewriteDecision(REWRITE_BITMAP, codec_key)
            if codec_key not in REWRITE_SUBTITLE_CODECS:
                self._log(
                    "Sync réelle ignorée: sous-titre non texte ou non supporté "
                    f"(codec={codec or 'inconnu'}, stream={stream_index})."
                )
                return None
            return RewriteDecision(REWRITE_SUBTITLE, codec_key)
        if track_type != "audio":
            return None
        if lossless_intermediate and calib is None:
            self._log("Sync réelle ignorée: piste encodée ensuite, décalage constant porté par le conteneur "
                      f"(stream={stream_index}).")
            return None

        source = Path(str(source_path))
        probe = self._probe_stream(source, int(stream_index), cancel_cb=cancel_cb)
        if probe and axis_origin_s is not None:
            probe = {**probe, "_timestamp_origin_s": float(axis_origin_s)}
        source_codec_key = normalized_rewrite_codec(str(probe.get("codec_name") or codec_key))
        object_audio = self._audio_probe_has_object_metadata(
            codec_key=source_codec_key,
            title=title,
            display_info=display_info,
            probe=probe,
        ) or track_has_object_audio_metadata(
            codec=codec,
            title=title,
            display_info=display_info,
        )
        try:
            channels_count = int(str(probe.get("channels") or "0"))
        except ValueError:
            channels_count = 0
        if source_codec_key in REWRITE_AUDIO_CODECS and not object_audio:
            if channels_count <= 0:
                self._log(
                    "Sync réelle ignorée: audio AC3/EAC3/AAC non prouvé simple "
                    f"(stream={stream_index}); fallback offset."
                )
                return None
            requested_codec = normalized_rewrite_codec(audio_target_codec or codec_key)
            if (not preserve_source_audio_params and not lossless_intermediate
                    and requested_codec not in REWRITE_AUDIO_CODECS):
                self._log(
                    "Sync réelle ignorée: codec audio cible non éligible "
                    f"(codec={requested_codec or 'inconnu'}, stream={stream_index}); fallback offset."
                )
                return None
            return RewriteDecision(REWRITE_AUDIO, source_codec_key, channels=channels_count, probe=probe)

        if calib is not None:
            raise RemuxError(
                "Synchronisation multi-segments impossible sans réencodage "
                f"(codec={source_codec_key or codec or 'inconnu'}, stream={stream_index}) : "
                "choisir une piste AC3/EAC3/AAC non Atmos ou annuler la synchronisation."
            )
        if not self._advanced_audio_enabled:
            self._log(
                "Sync réelle ignorée: audio avancé désactivé "
                f"(codec={source_codec_key or codec or 'inconnu'}, stream={stream_index})."
            )
            return None

        kind = _advanced_audio_kind(source_codec_key, object_audio=object_audio)
        if native_keeps_copy_offset(kind, native=native, source=source):
            self._log(
                "Sync réelle audio avancée écartée : assemblage natif d'un Matroska, décalage simple exact "
                f"(codec={source_codec_key or codec or 'inconnu'}, stream={stream_index})."
            )
            return None
        if kind in _COPY_TRIM_KINDS and _starts_late(probe):
            # La copie avec coupe repart à 0 : le retard propre de la piste dans sa source serait perdu
            # (ex. piste décalée d'une playlist Blu-ray lue dans son artefact). Décalage simple, placement exact.
            self._log(
                "Sync réelle audio avancée écartée : piste qui démarre après le début de sa source "
                f"(codec={source_codec_key or codec or 'inconnu'}, stream={stream_index}) ; fallback offset."
            )
            return None
        if not kind or not _advanced_audio_kind_supports_offset(kind, int(offset_ms)):
            self._log(
                "Sync réelle audio avancée ignorée: stratégie absente ou non sûre "
                f"(codec={source_codec_key or codec or 'inconnu'}, stream={stream_index}, "
                f"offset={int(offset_ms)} ms); fallback offset."
            )
            return None
        if kind == "truehd" and not self._truehd_reencode_supported(probe):
            self._log(
                "Sync réelle audio avancée ignorée: TrueHD/MLP sans Atmos hors layout "
                f"supporté (stream={stream_index}); fallback offset."
            )
            return None
        return RewriteDecision(REWRITE_COPY_TRIM if kind in _COPY_TRIM_KINDS else REWRITE_ADVANCED, source_codec_key,
                               kind=kind, channels=channels_count, probe=probe)

    @staticmethod
    def _calibration_label(calibration: object, offset_ms: int) -> str:
        segments = getattr(calibration, "segments", None)
        if segments:
            return f"calibration {len(segments)} segment(s), départ {segments[0].shift_ms:+.0f} ms"
        return f"offset={int(offset_ms)} ms"

    def _probe_stream(self, source: Path, stream_index: int, *,
                      cancel_cb: Callable[[], bool] | None = None) -> dict[str, object]:
        cmd = [
            self._ffprobe,
            "-v", "error",
            "-show_entries",
            "format=start_time,format_name:stream=index,codec_name,codec_long_name,profile,channels,channel_layout,bit_rate,sample_rate,initial_padding,start_time:stream_tags=title",
            "-of", "json",
        ]
        cmd.extend(ffprobe_input_args(source))
        def check_cancelled() -> None:
            if cancel_cb is not None and cancel_cb():
                raise TaskCancelledError()

        result = run_cancellable_capture(cmd, cancel_cb=cancel_cb, check_cancelled=check_cancelled,
                                         timeout=30, **subprocess_text_kwargs())
        if result.returncode != 0:
            return {}
        try:
            payload = json.loads(result.stdout or "{}")
        except json.JSONDecodeError:
            return {}
        for stream in payload.get("streams") or []:
            try:
                if int(stream.get("index", -1)) == int(stream_index):
                    # Axe de la mesure de la piste (TS : son propre départ), où son recalage s'applique.
                    return {**stream, "_timestamp_origin_s": audio_source_origin(source, payload, int(stream_index),
                                                                                 ffmpeg=self._ffmpeg),
                            "_preroll_input_offset_s": preroll_input_offset(payload)}
            except (TypeError, ValueError):
                continue
        return {}

    def _output_timestamp_offset(self, path: Path, cancel_cb: Callable[[], bool] | None) -> float:
        payload = probe_timestamp_payload(path, self._ffprobe, cancel_cb=cancel_cb)
        fmt = payload.get("format")
        return timestamp_seconds(fmt.get("start_time")) if isinstance(fmt, dict) else 0.0

    def _audio_probe_has_object_metadata(
        self,
        *,
        codec_key: str,
        title: str,
        display_info: str,
        probe: Mapping[str, object],
    ) -> bool:
        tags = probe.get("tags") if isinstance(probe.get("tags"), dict) else {}
        probe_title = str(tags.get("title") or "") if isinstance(tags, dict) else ""
        return track_has_object_audio_metadata(
            codec=codec_key,
            title=" ".join([title, probe_title]),
            display_info=display_info,
            profile=str(probe.get("profile") or ""),
            codec_long_name=str(probe.get("codec_long_name") or ""),
        )

    def _audio_probe_is_simple(
        self,
        *,
        codec_key: str,
        title: str,
        display_info: str,
        probe: Mapping[str, object],
    ) -> bool:
        try:
            channels = int(str(probe.get("channels") or "0"))
        except ValueError:
            channels = 0
        if channels <= 0:
            return False
        return not self._audio_probe_has_object_metadata(
            codec_key=codec_key,
            title=title,
            display_info=display_info,
            probe=probe,
        )

    def _rewrite_audio(
        self,
        *,
        source: Path,
        stream_index: int,
        codec_key: str,
        offset_ms: int,
        tmp_dir: Path,
        token: str,
        channels: int,
        bitrate_kbps: int | None = None,
        cancel_cb: Callable[[], bool] | None = None,
        calibration: SyncCalibration | None = None,
        crossfade_ms: int = 80,
        source_origin_s: float = 0.0,
        sample_rate: int | None = None,
        downmix_51: bool = False,
    ) -> Path:
        destination = self._unique_path(tmp_dir, f"sync_rewrite_{token}.mka")
        cmd = [
            self._ffmpeg,
            "-hide_banner", "-y",
            *self._progress_args,
            "-copyts",
        ]
        cmd.extend(input_timestamp_offset_args(-source_origin_s))
        append_ffmpeg_input_args(cmd, source)
        if calibration is not None:
            from core.workflows.physical_sync import audio_filter as calibrated_audio_filter
            graph = calibrated_audio_filter(calibration, crossfade_ms, sample_rate=sample_rate).replace(
                "[0:a:0]", f"[0:{stream_index}]{SYNC_AUDIO_ORIGIN_FILTER},",
            )
            cmd.extend(["-filter_complex", graph, "-map", "[out]", *self._thread_args])
        else:
            if offset_ms > 0:
                audio_filter = f"adelay={int(offset_ms)}:all=1,asetpts=PTS-STARTPTS"
            else:
                audio_filter = f"atrim=start={abs(offset_ms) / 1000.0:.3f},asetpts=PTS-STARTPTS"
            cmd.extend([
                "-map", f"0:{stream_index}",
                "-vn", "-sn", "-dn",
                *self._thread_args,
                "-af", f"{SYNC_AUDIO_ORIGIN_FILTER},{audio_filter}",
            ])
        if codec_key == "flac":  # intermédiaire sans perte d'une piste encodée ensuite
            cmd.extend(["-c:a", "flac", "-sample_fmt", "s32"])
        else:
            bitrate = bitrate_kbps if bitrate_kbps and bitrate_kbps > 0 else self._audio_bitrate_kbps(
                codec_key, 6 if downmix_51 else channels,
            )
            cmd.extend(["-c:a", codec_key, "-b:a", f"{bitrate}k", *(_DOWNMIX_51_ARGS if downmix_51 else ())])
        # Le PCM est déjà recalé par asetpts ; préserver le pré-roll encodeur
        # pour que le CodecDelay Matroska ne crée pas un retard supplémentaire.
        cmd.extend([
            *matroska_output_args(self._ffmpeg),
            "-f", "matroska",
            str(destination),
        ])
        self._run_checked(cmd, destination, "Réécriture sync audio échouée", cancel_cb=cancel_cb)
        return destination

    @staticmethod
    def _truehd_reencode_supported(probe: Mapping[str, object]) -> bool:
        try:
            channels = int(str(probe.get("channels") or "0"))
        except ValueError:
            channels = 0
        # FFmpeg's TrueHD/MLP encoder is experimental and currently tops out at
        # 5.1-class layouts. Refuse unknown/7.1+ layouts instead of guessing.
        return 0 < channels <= 6

    def _advanced_audio_bitrate_kbps(
        self,
        *,
        codec_key: str,
        source_codec_key: str,
        kind: str,
        audio_target_bitrate_kbps: int | None,
        probe: Mapping[str, object],
        display_info: str,
        channels: int,
    ) -> int | None:
        if kind != "lossy":
            return None
        requested = self._normalize_audio_bitrate_kbps(codec_key, audio_target_bitrate_kbps, channels)
        if requested is not None:
            return requested
        source = self._source_audio_bitrate_kbps(
            codec_key=source_codec_key,
            probe=probe,
            display_info=display_info,
            channels=channels,
        )
        if source is not None:
            return source
        return self._audio_bitrate_kbps_for(codec_key, channels, 96)

    @staticmethod
    def _advanced_audio_encoder_args(codec_key: str, *, bitrate_kbps: int | None, experimental: bool) -> list[str]:
        encoder = {
            "mp3": "libmp3lame",
            "opus": "libopus",
            "vorbis": "libvorbis",
            "wv": "wavpack",
        }.get(codec_key, codec_key)
        args: list[str] = []
        if experimental:
            args.extend(["-strict", "-2"])
        args.extend(["-c:a", encoder])
        if bitrate_kbps and bitrate_kbps > 0:
            args.extend(["-b:a", f"{int(bitrate_kbps)}k"])
        return args

    def _rewrite_audio_advanced(
        self,
        *,
        source: Path,
        stream_index: int,
        codec_key: str,
        offset_ms: int,
        tmp_dir: Path,
        token: str,
        bitrate_kbps: int | None = None,
        experimental: bool = False,
        cancel_cb: Callable[[], bool] | None = None,
        source_origin_s: float = 0.0,
        downmix_51: bool = False,
    ) -> Path:
        destination = self._unique_path(tmp_dir, f"sync_rewrite_{token}.mka")
        if offset_ms > 0:
            audio_filter = f"adelay={int(offset_ms)}:all=1,asetpts=PTS-STARTPTS"
        else:
            audio_filter = f"atrim=start={abs(offset_ms) / 1000.0:.3f},asetpts=PTS-STARTPTS"
        cmd = [
            self._ffmpeg,
            "-hide_banner", "-y",
            *self._progress_args,
            "-copyts",
        ]
        cmd.extend(input_timestamp_offset_args(-source_origin_s))
        append_ffmpeg_input_args(cmd, source)
        cmd.extend([
            "-map", f"0:{stream_index}",
            "-vn", "-sn", "-dn",
            *self._thread_args,
            "-af", f"{SYNC_AUDIO_ORIGIN_FILTER},{audio_filter}",
            *self._advanced_audio_encoder_args(
                codec_key,
                bitrate_kbps=bitrate_kbps,
                experimental=experimental,
            ),
            *(_DOWNMIX_51_ARGS if downmix_51 else ()),
        ])
        cmd.extend([
            *matroska_output_args(self._ffmpeg),
            "-f", "matroska",
            str(destination),
        ])
        self._run_checked(cmd, destination, "Réécriture sync audio avancée échouée", cancel_cb=cancel_cb)
        return destination

    def _copy_trim_audio(
        self,
        *,
        source: Path,
        stream_index: int,
        offset_ms: int,
        tmp_dir: Path,
        token: str,
        cancel_cb: Callable[[], bool] | None = None,
    ) -> Path:
        if int(offset_ms or 0) >= 0:
            raise RemuxError("Copie/coupe audio avancée impossible pour un retard positif.")
        destination = self._unique_path(tmp_dir, f"sync_rewrite_{token}.mka")
        cmd = [
            self._ffmpeg,
            "-hide_banner", "-y",
            *self._progress_args,
        ]
        append_ffmpeg_input_args(cmd, source)
        cmd.extend([
            "-map", f"0:{stream_index}",
            "-vn", "-sn", "-dn",
            "-ss", f"{abs(int(offset_ms)) / 1000.0:.3f}",
            "-c:a", "copy",
            "-bsf:a", "setts=pts=PTS-STARTPTS:dts=DTS-STARTDTS",
            "-avoid_negative_ts", "make_zero",
            *matroska_output_args(self._ffmpeg),
            "-f", "matroska",
            str(destination),
        ])
        self._run_checked(cmd, destination, "Copie/coupe sync audio avancée échouée", cancel_cb=cancel_cb)
        return destination

    def rewrite_subtitle_text(
        self,
        *,
        source: Path,
        stream_index: int,
        codec_key: str,
        offset_ms: int,
        tmp_dir: Path,
        token: str,
        cancel_cb: Callable[[], bool] | None = None,
        calibration: SyncCalibration | None = None,
        axis_origin_s: float | None = None,
        edits: CueEdits | None = None,
    ) -> Path:
        """Piste texte retouchée puis recalée, écrite dans son format (SRT, ASS, WebVTT) ; plus aucune réplique :
        ``EmptySubtitleRewrite``."""
        text_kind, ext, codec_arg = self._subtitle_text_plan(codec_key)
        extracted = self._unique_path(tmp_dir, f"sync_rewrite_{token}_raw{ext}")
        shifted = self._unique_path(tmp_dir, f"sync_rewrite_{token}_shifted{ext}")
        # Un texte ne porte pas d'instant négatif : FFmpeg, faute de pouvoir écrire une réplique antérieure au départ
        # de la source, décalerait toute la piste pour la ramener à zéro. Extraction en -copyts sur une base jamais
        # postérieure à la première réplique ; le reste de l'origine que FFmpeg aurait retirée est intégré au
        # recalage, qui décide seul de ce qui passe sous zéro.
        signed = text_kind == "ass"
        early = None
        if not signed:
            key = (source, int(stream_index))
            if key not in self._early_cues:
                self._early_cues[key] = matroska_early_cue_s(source, stream_index, self._ffprobe, cancel_cb=cancel_cb)
            early = self._early_cues[key]
        base_s, origin_s = subtitle_extraction_base(
            probe_origin_payload(source, self._ffprobe, cancel_cb=cancel_cb), stream_index, early,
            signed_text=signed, ffmpeg=self._ffmpeg)
        if axis_origin_s is not None:  # axe de la mesure absent de l'entrée lue (copie Matroska d'un TS)
            origin_s = float(axis_origin_s)
            base_s = origin_s if signed else min(base_s, origin_s)
        origin_ms = (origin_s - base_s) * 1000
        extract_cmd = [
            self._ffmpeg,
            "-hide_banner", "-y",
            *self._progress_args,
            "-copyts",
            *input_timestamp_offset_args(-base_s),
        ]
        append_ffmpeg_input_args(extract_cmd, source)
        extract_cmd.extend([
            "-map", f"0:{stream_index}",
            "-c:s", codec_arg,
            str(extracted),
        ])
        self._run_checked(extract_cmd, extracted, "Extraction sous-titre pour sync réelle échouée", cancel_cb=cancel_cb)
        from core.workflows.subtitle_sync import shift_file
        from core.workflows.sync_calibration import SyncCalibration
        try:
            shift_file(extracted, shifted, (calibration or SyncCalibration.linear(offset_ms)).translated(origin_ms),
                       edits=edits, origin_ms=origin_ms, warn=self._warn)
        except Exception:
            if calibration is not None or edits:
                raise
            text = extracted.read_text(encoding="utf-8-sig", errors="replace")
            shifted.write_text(self._shift_subtitle_text(text, text_kind, round(offset_ms - origin_ms)),
                               encoding="utf-8")
        shifted_text = shifted.read_text(encoding="utf-8-sig")
        has_events = (
            bool(re.search(r"^Dialogue:", shifted_text, re.MULTILINE | re.IGNORECASE))
            if text_kind == "ass" else "-->" in shifted_text
        )
        if not has_events:
            raise EmptySubtitleRewrite("La réécriture a supprimé tous les événements du sous-titre.")
        return shifted

    def _rewrite_subtitle(self, *, tmp_dir: Path, token: str, cancel_cb: Callable[[], bool] | None = None,
                          **request: Any) -> Path:
        """:meth:`rewrite_subtitle_text` encapsulé en Matroska."""
        shifted = self.rewrite_subtitle_text(tmp_dir=tmp_dir, token=token, cancel_cb=cancel_cb, **request)
        return self.wrap_subtitle_text(shifted, self._unique_path(tmp_dir, f"sync_rewrite_{token}.mks"),
                                       cancel_cb=cancel_cb)

    def wrap_subtitle_text(self, text: Path, destination: Path, *, stream_args: Sequence[str] = (),
                           cancel_cb: Callable[[], bool] | None = None) -> Path:
        """Fichier de sous-titres texte copié dans un Matroska ; ``stream_args`` : langue, titre… de la piste."""
        wrap_cmd = [
            self._ffmpeg,
            "-hide_banner", "-y",
            *self._progress_args,
            "-i", str(text),
            "-map", "0:0",
            "-c:s", "copy",
            *stream_args,
            *matroska_output_args(self._ffmpeg),
            "-f", "matroska",
            str(destination),
        ]
        self._run_checked(wrap_cmd, destination, "Encapsulation sous-titre sync réelle échouée", cancel_cb=cancel_cb)
        return destination

    def convert_bitmap(self, *, source: Path, stream_index: int, tmp_dir: Path, token: str,
                       cancel_cb: Callable[[], bool] | None, calibration: SyncCalibration, language: str,
                       corrections: Mapping[str, str] | tuple[tuple[str, str], ...] = (),
                       edits: CueEdits | None = None, axis_origin_s: float | None = None) -> Path:
        """Piste image convertie en texte par OCR et placée sous ``calibration`` (:func:`write_ocr_artifact`) ;
        ``axis_origin_s`` : voir :meth:`maybe_materialize`."""
        return write_ocr_artifact(source, stream_index, calibration, self._unique_path(tmp_dir, f"ocr_{token}.mks"),
                                  language=language, ffmpeg=self._ffmpeg, ffprobe=self._ffprobe, cancel_cb=cancel_cb,
                                  log=self._warn, corrections=corrections, edits=edits, axis_origin_s=axis_origin_s)

    def rewrite_bitmap(self, *, source: Path, stream_index: int, tmp_dir: Path, token: str,
                       cancel_cb: Callable[[], bool] | None, calibration: SyncCalibration,
                       edits: CueEdits | None = None) -> Path:
        """Piste image recalée par ``calibration`` (sans décision : appelant qui l'a déjà prise)."""
        return self._rewrite_bitmap_subtitle(source=source, stream_index=stream_index, tmp_dir=tmp_dir, token=token,
                                             cancel_cb=cancel_cb, calibration=calibration, edits=edits)

    def _rewrite_bitmap_subtitle(self, *, source: Path, stream_index: int, tmp_dir: Path, token: str,
                                 cancel_cb: Callable[[], bool] | None, calibration: SyncCalibration,
                                 axis_origin_s: float | None = None, edits: CueEdits | None = None) -> Path:
        """Piste image recalée et retouchée (:mod:`core.subtitles.bitmap_artifact`) ; plus aucune image : ``EmptySubtitleRewrite``,
        refus du recalage : ``RemuxError`` ; ``axis_origin_s`` : voir :meth:`maybe_materialize`."""
        from core.subtitles.bitmap_artifact import write_retimed_bitmap
        from core.subtitles.cue_edits import CueEdits
        from core.subtitles.cues import SubtitleSyncError

        cancel_event = CallbackEvent(cancel_cb)

        def check() -> None:
            if cancel_cb is not None and cancel_cb():
                raise TaskCancelledError()

        destination = self._unique_path(tmp_dir, f"sync_rewrite_{token}.mks")
        try:
            artifact = write_retimed_bitmap(source, stream_index, calibration, destination, ffmpeg=self._ffmpeg,
                                            ffprobe=self._ffprobe, cancel_event=cancel_event, check=check,
                                            origin_ns=_origin_ns(axis_origin_s), edits=edits or CueEdits())
        except SubtitleSyncError as exc:
            check()
            raise RemuxError(f"Sync réelle sous-titre image impossible (stream={stream_index}) : {exc}") from exc
        for warning in artifact.warnings:
            self._warn(warning)
        if artifact.path is None:
            raise EmptySubtitleRewrite("La réécriture a supprimé toutes les images du sous-titre.")
        return destination

    @staticmethod
    def _subtitle_text_plan(codec_key: str) -> tuple[str, str, str]:
        if codec_key in {"ass", "ssa"}:
            return "ass", ".ass", "copy"
        if codec_key == "webvtt":
            return "webvtt", ".vtt", "copy"
        if codec_key in {"subrip", "srt"}:
            return "srt", ".srt", "copy"
        return "srt", ".srt", "srt"

    def _emit_stage_progress(
        self,
        *,
        track_type: str,
        title: str,
        stream_index: int,
        probe: Mapping[str, object] | None = None,
    ) -> None:
        if self._progress is None:
            return
        self._progress(sync_rewrite_stage_progress_line(
            track_type,
            self._progress_track_name(title=title, stream_index=stream_index, probe=probe),
        ))

    @staticmethod
    def _progress_track_name(
        *,
        title: str,
        stream_index: int,
        probe: Mapping[str, object] | None = None,
    ) -> str:
        tags = probe.get("tags") if isinstance(probe, Mapping) and isinstance(probe.get("tags"), Mapping) else {}
        probe_title = str(tags.get("title") or "") if isinstance(tags, Mapping) else ""
        name = " ".join(str(title or probe_title or "").split())
        return name or f"#{int(stream_index)}"

    def _emit_tool_progress(self, line: str) -> None:
        if self._progress is not None:
            self._progress(line)
        else:
            self._log(line)

    def _run_checked(
        self,
        cmd: list[str],
        destination: Path,
        error_prefix: str,
        *,
        cancel_cb: Callable[[], bool] | None = None,
    ) -> None:
        self._emit_tool_progress("$ " + " ".join(str(part) for part in cmd))
        # Commande FFmpeg construite par le service (argv), sans shell.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        with subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **subprocess_windows_no_window_kwargs(),
        ) as proc:
            assert proc.stdout is not None
            lines: list[str] = []
            buf = b""
            try:
                with watch_process_cancellation(proc, cancel_cb):
                    while chunk := proc.stdout.read(256):
                        if cancel_cb is not None and cancel_cb():
                            raise TaskCancelledError()
                        chunk_bytes: bytes
                        if isinstance(chunk, str):
                            chunk_bytes = chunk.encode()
                        else:
                            chunk_bytes = cast(bytes, chunk)
                        buf += chunk_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
                        *complete, buf = buf.split(b"\n")
                        for raw in complete:
                            stripped = decode_subprocess_output(raw).rstrip()
                            if not stripped:
                                continue
                            lines.append(stripped)
                            self._emit_tool_progress(stripped)
                    if buf.strip():
                        stripped = decode_subprocess_output(buf.strip())
                        if stripped:
                            lines.append(stripped)
                            self._emit_tool_progress(stripped)
                    proc.wait()
                    if cancel_cb is not None and cancel_cb():
                        raise TaskCancelledError()
            except BaseException:
                # Inclut l'annulation et les erreurs des callbacks de progression.
                # Tuer avant Popen.__exit__, qui attend sinon indéfiniment.
                kill_process_tree(proc, timeout=0.2)
                raise

        output = "\n".join(lines[-10000:])
        if proc.returncode != 0 or not destination.exists() or destination.stat().st_size == 0:
            raise RemuxError(f"{error_prefix}: {output[-2000:].strip()}")

    @staticmethod
    def _audio_bitrate_kbps_for(codec_key: str, channels: int, per_channel: int) -> int:
        bitrate = max(1, int(channels or 2)) * max(1, int(per_channel or 96))
        if codec_key == "ac3":
            return min(640, bitrate)
        if codec_key == "eac3":
            return min(6144, bitrate)
        return bitrate

    def _audio_bitrate_kbps(self, codec_key: str, channels: int) -> int:
        return self._audio_bitrate_kbps_for(
            codec_key,
            channels,
            self._audio_bitrate_per_channel.get(codec_key, 96),
        )

    @classmethod
    def _normalize_audio_bitrate_kbps(
        cls,
        codec_key: str,
        bitrate_kbps: int | None,
        channels: int,
    ) -> int | None:
        try:
            bitrate = int(bitrate_kbps or 0)
        except (TypeError, ValueError):
            bitrate = 0
        if bitrate <= 0:
            return None
        if codec_key == "ac3":
            return min(_AC3_STANDARD_BITRATES_KBPS, key=lambda choice: abs(choice - bitrate))
        if codec_key == "eac3":
            return min(6144, bitrate)
        if codec_key == "aac":
            return max(1, bitrate)
        return max(1, bitrate)

    @classmethod
    def _source_audio_bitrate_kbps(
        cls,
        *,
        codec_key: str,
        probe: Mapping[str, object],
        display_info: str,
        channels: int,
    ) -> int | None:
        raw_bps = probe.get("bit_rate")
        try:
            bitrate_bps = int(str(raw_bps or "0"))
        except ValueError:
            bitrate_bps = 0
        if bitrate_bps > 0:
            return cls._normalize_audio_bitrate_kbps(
                codec_key,
                max(1, round(bitrate_bps / 1000)),
                channels,
            )
        bitrate = audio_bitrate_kbps_from_display_info(display_info)
        if bitrate is None:
            return None
        return cls._normalize_audio_bitrate_kbps(codec_key, bitrate, channels)

    @classmethod
    def _shift_subtitle_text(cls, text: str, kind: str, offset_ms: int) -> str:
        from core.workflows.subtitle_sync import shift_text
        from core.workflows.sync_calibration import SyncCalibration
        suffix_map = {
            "ass": ".ass",
            "ssa": ".ssa",
            "webvtt": ".vtt",
            "vtt": ".vtt",
            "srt": ".srt",
            "subrip": ".srt",
        }
        suffix = suffix_map.get(str(kind or "").strip().lower(), ".srt")
        try:
            return shift_text(text, SyncCalibration.linear(offset_ms), suffix=suffix)
        except Exception:
            if kind in {"ass", "ssa"}:
                return cls._shift_ass(text, offset_ms)
            if kind in {"webvtt", "vtt"}:
                return cls._shift_webvtt(text, offset_ms)
            return cls._shift_srt(text, offset_ms)

    @staticmethod
    def _shift_ms(start_ms: int, end_ms: int, offset_ms: int) -> tuple[int, int] | None:
        new_start = int(start_ms) + int(offset_ms)
        new_end = int(end_ms) + int(offset_ms)
        if new_end <= 0:
            return None
        new_start = max(0, new_start)
        if new_end <= new_start:
            return None
        return new_start, new_end

    @classmethod
    def _shift_srt(cls, text: str, offset_ms: int) -> str:
        from core.workflows.subtitle_sync import shift_text
        from core.workflows.sync_calibration import SyncCalibration
        try:
            return shift_text(text, SyncCalibration.linear(offset_ms), suffix=".srt")
        except Exception:  # nosec B110
            pass
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        blocks = re.split(r"\n{2,}", normalized.strip())
        out: list[str] = []
        index = 1
        for block in blocks:
            lines = block.split("\n")
            time_idx = next((i for i, line in enumerate(lines) if "-->" in line), -1)
            if time_idx < 0:
                continue
            parsed = cls._parse_timing_line(lines[time_idx], comma=True)
            if parsed is None:
                continue
            start_ms, end_ms, suffix = parsed
            shifted = cls._shift_ms(start_ms, end_ms, offset_ms)
            if shifted is None:
                continue
            body = lines[time_idx + 1:]
            out.append("\n".join([
                str(index),
                f"{cls._format_srt_time(shifted[0])} --> {cls._format_srt_time(shifted[1])}{suffix}",
                *body,
            ]))
            index += 1
        return "\n\n".join(out) + ("\n" if out else "")

    @classmethod
    def _shift_webvtt(cls, text: str, offset_ms: int) -> str:
        from core.workflows.subtitle_sync import shift_text
        from core.workflows.sync_calibration import SyncCalibration
        try:
            return shift_text(text, SyncCalibration.linear(offset_ms), suffix=".vtt")
        except Exception:  # nosec B110
            pass
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        blocks = re.split(r"\n{2,}", normalized.strip())
        out: list[str] = []
        for block in blocks:
            lines = block.split("\n")
            time_idx = next((i for i, line in enumerate(lines) if "-->" in line), -1)
            if time_idx < 0:
                out.append(block)
                continue
            parsed = cls._parse_timing_line(lines[time_idx], comma=False)
            if parsed is None:
                out.append(block)
                continue
            shifted = cls._shift_ms(parsed[0], parsed[1], offset_ms)
            if shifted is None:
                continue
            lines[time_idx] = (
                f"{cls._format_vtt_time(shifted[0])} --> {cls._format_vtt_time(shifted[1])}{parsed[2]}"
            )
            out.append("\n".join(lines))
        return "\n\n".join(out).rstrip() + "\n"

    @classmethod
    def _shift_ass(cls, text: str, offset_ms: int) -> str:
        from core.workflows.subtitle_sync import shift_text
        from core.workflows.sync_calibration import SyncCalibration
        try:
            return shift_text(text, SyncCalibration.linear(offset_ms), suffix=".ass")
        except Exception:  # nosec B110
            pass
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        start_idx = 1
        end_idx = 2
        out: list[str] = []
        for line in lines:
            stripped = line.strip()
            if stripped.lower().startswith("format:"):
                fields = [part.strip().lower() for part in stripped.split(":", 1)[1].split(",")]
                if "start" in fields and "end" in fields:
                    start_idx = fields.index("start")
                    end_idx = fields.index("end")
                out.append(line)
                continue
            if not stripped.lower().startswith("dialogue:"):
                out.append(line)
                continue
            prefix, payload = line.split(":", 1)
            field_count = max(start_idx, end_idx) + 1
            parts = payload.lstrip().split(",", field_count)
            if len(parts) <= max(start_idx, end_idx):
                out.append(line)
                continue
            start_ms = cls._parse_ass_time(parts[start_idx].strip())
            end_ms = cls._parse_ass_time(parts[end_idx].strip())
            if start_ms is None or end_ms is None:
                out.append(line)
                continue
            shifted = cls._shift_ms(start_ms, end_ms, offset_ms)
            if shifted is None:
                continue
            parts[start_idx] = cls._format_ass_time(shifted[0])
            parts[end_idx] = cls._format_ass_time(shifted[1])
            out.append(f"{prefix}: {','.join(parts)}")
        return "\n".join(out).rstrip() + "\n"

    @staticmethod
    def _parse_timing_line(line: str, *, comma: bool) -> tuple[int, int, str] | None:
        match = re.match(r"\s*(\S+)\s+-->\s+(\S+)(.*)$", line)
        if not match:
            return None
        start = SyncRewriteService._parse_sub_time(match.group(1), comma=comma)
        end = SyncRewriteService._parse_sub_time(match.group(2), comma=comma)
        if start is None or end is None:
            return None
        return start, end, match.group(3)

    @staticmethod
    def _parse_sub_time(value: str, *, comma: bool) -> int | None:
        sep = "," if comma else "."
        pattern = rf"^(?:(\d+):)?(\d{{2}}):(\d{{2}}){re.escape(sep)}(\d{{3}})$"
        match = re.match(pattern, value.strip())
        if not match:
            return None
        hours = int(match.group(1) or 0)
        minutes = int(match.group(2))
        seconds = int(match.group(3))
        millis = int(match.group(4))
        return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis

    @staticmethod
    def _format_srt_time(ms: int) -> str:
        base = SyncRewriteService._split_ms(ms)
        return f"{base[0]:02d}:{base[1]:02d}:{base[2]:02d},{base[3]:03d}"

    @staticmethod
    def _format_vtt_time(ms: int) -> str:
        base = SyncRewriteService._split_ms(ms)
        return f"{base[0]:02d}:{base[1]:02d}:{base[2]:02d}.{base[3]:03d}"

    @staticmethod
    def _split_ms(ms: int) -> tuple[int, int, int, int]:
        value = max(0, int(ms))
        millis = value % 1000
        total_seconds = value // 1000
        seconds = total_seconds % 60
        total_minutes = total_seconds // 60
        minutes = total_minutes % 60
        hours = total_minutes // 60
        return hours, minutes, seconds, millis

    @staticmethod
    def _parse_ass_time(value: str) -> int | None:
        match = re.match(r"^(\d+):(\d{2}):(\d{2})[.](\d{1,2})$", value.strip())
        if not match:
            return None
        centis = int(match.group(4).ljust(2, "0")[:2])
        return ((int(match.group(1)) * 60 + int(match.group(2))) * 60 + int(match.group(3))) * 1000 + centis * 10

    @staticmethod
    def _format_ass_time(ms: int) -> str:
        hours, minutes, seconds, millis = SyncRewriteService._split_ms(ms)
        return f"{hours}:{minutes:02d}:{seconds:02d}.{millis // 10:02d}"

    @staticmethod
    def _unique_path(base_dir: Path, filename: str) -> Path:
        candidate = base_dir / filename
        if not candidate.exists():
            return candidate
        stem = candidate.stem
        suffix = candidate.suffix
        index = 1
        while True:
            alt = base_dir / f"{stem}_{index}{suffix}"
            if not alt.exists():
                return alt
            index += 1


def _origin_ns(axis_origin_s: float | None) -> int | None:
    """Origine de l'axe de la mesure (s) en ns pour les lecteurs de pistes image ; ``None`` : la leur."""
    return None if axis_origin_s is None else round(float(axis_origin_s) * 1_000_000_000)


def write_ocr_artifact(source: Path, stream_index: int, calibration: SyncCalibration, destination: Path, *,
                       language: str, ffmpeg: str, ffprobe: str, cancel_cb: Callable[[], bool] | None = None,
                       log: Callable[[str], None] | None = None,
                       corrections: Mapping[str, str] | tuple[tuple[str, str], ...] = (),
                       edits: CueEdits | None = None, axis_origin_s: float | None = None) -> Path:
    """Piste image convertie en texte par OCR (:mod:`core.subtitles.ocr_text`), placée sous ``calibration`` dans
    l'artefact Matroska ``S_TEXT/UTF8`` ``destination`` ; session OCR propre à la conversion ; ``corrections`` : textes
    relus (clé d'image → texte) ; ``edits`` : retouches des répliques. OCR indisponible, aucun texte reconnu :
    ``RemuxError`` (jamais une copie de l'image) ; répliques toutes supprimées ou coupées : ``EmptySubtitleRewrite``."""
    from core.ocr import engine as ocr_engine
    from core.subtitles.cues import SubtitleSyncError
    from core.subtitles.ocr_text import doubt_warning, write_ocr_text

    session = ocr_engine.OcrSession(ocr_engine.installed_engine_factory())
    try:
        artifact = write_ocr_text(source, stream_index, calibration, destination, session=session, language=language,
                                  ffmpeg=ffmpeg, ffprobe=ffprobe, cancel_event=CallbackEvent(cancel_cb), srt=False,
                                  corrections=corrections, edits=edits, origin_ns=_origin_ns(axis_origin_s))
    except ocr_engine.OcrUnavailable as exc:
        raise RemuxError(f"Conversion OCR impossible (stream={stream_index}) : {exc.reason}.") from exc
    except ocr_engine.OcrError as exc:
        raise RemuxError(f"Conversion OCR en échec (stream={stream_index}) : {exc}.") from exc
    except SubtitleSyncError as exc:
        if cancel_cb is not None and cancel_cb():
            raise TaskCancelledError() from exc
        raise RemuxError(f"Conversion OCR (stream={stream_index}) : {exc}") from exc
    finally:
        session.close()
    for warning in (*artifact.warnings, *filter(None, [doubt_warning(artifact.text)])):
        if log is not None:
            log(warning)
    if artifact.path is None:
        if artifact.text.cues or not artifact.text.empty_ms:
            raise EmptySubtitleRewrite(f"Conversion OCR : plus aucune réplique dans le sous-titre (stream={stream_index}).")
        raise RemuxError(f"Conversion OCR : aucun texte reconnu dans le sous-titre image (stream={stream_index}).")
    return destination


__all__ = [
    "EmptySubtitleRewrite",
    "advanced_rewrite_output_codec",
    "planned_rewrite_codec",
    "REWRITE_AUDIO_CODECS",
    "BITMAP_REWRITE_SUBTITLE_CODECS",
    "REWRITE_OCR",
    "converted",
    "rewrite_required",
    "write_ocr_artifact",
    "CallbackEvent",
    "REWRITE_BITMAP",
    "REWRITE_SUBTITLE_CODECS",
    "SYNC_REWRITE_MODE_AUTO",
    "SYNC_REWRITE_MODE_OFFSET",
    "SYNC_REWRITE_ADVANCED_AUDIO_LABEL",
    "SYNC_REWRITE_OFFSET_LABEL",
    "SYNC_REWRITE_STAGE_PREFIX",
    "SyncRewritePreparedInput",
    "SyncRewriteService",
    "SyncRewriteUiPreview",
    "audio_bitrate_kbps_from_display_info",
    "normalized_rewrite_codec",
    "normalized_sync_rewrite_mode",
    "sync_rewrite_forced_offset",
    "sync_rewrite_stage_progress_line",
    "sync_rewrite_output_token",
    "track_has_object_audio_metadata",
    "ui_sync_rewrite_auto_label_for_track",
    "ui_sync_rewrite_can_toggle",
    "ui_sync_rewrite_label_for_track",
    "ui_sync_rewrite_preview_for_track",
]
