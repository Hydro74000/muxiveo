"""
core/workflows/encode/models.py — Data models and enums for encoding.

Public:
    QualityMode
    VideoEncodeSettings, AudioTrackSettings, EncodeConfig, EncodePreset
    FrameInterpolationSettings
    EncodeError
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from fractions import Fraction
from pathlib import Path
from typing import Protocol
from core.fel.context import FelExecution
from core.matroska.editors.dovi import DolbyVisionConfigRecord
from core.subtitles.cue_edits import CueEdits

from core.workflows.common.track_types import TrackMetaEdit, TrackTimeOffset


class ChapterEntryLike(Protocol):
    timecode_s: float
    name: str


SubtitleTrackRef = tuple[Path, int]
AttachmentStreamRef = tuple[Path, int]


# =============================================================================
# Enums et constantes
# =============================================================================

class QualityMode(str, Enum):
    CRF     = "crf"
    CQ      = "cq"
    BITRATE = "bitrate"
    SIZE    = "size"

    def label(self) -> str:
        return {
            "crf": "CRF",
            "cq": "CQ (qualité HW)",
            "bitrate": "Débit (kbps)",
            "size": "Taille cible (Mo)",
        }[self.value]


class EncodePreviewMode(str, Enum):
    IMAGE = "image"
    VIDEO = "video"


PREVIEW_VIDEO_THUMBNAIL_COUNT = 5
PREVIEW_FRAME_MIN_OFFSET_S = 1.0
PREVIEW_FRAME_TAIL_OFFSET_S = 5.0

AC3_STANDARD_BITRATES_KBPS: list[int] = [
    32, 40, 48, 56, 64, 80, 96, 112,
    128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640,
]
AUDIO_BITRATES_PER_CHANNEL_KBPS: list[int] = AC3_STANDARD_BITRATES_KBPS.copy()
DEFAULT_AUDIO_KBPS_PER_CHANNEL = 96
AAC_MAX_BITS_PER_CHANNEL_FRAME = 6144
AAC_FRAME_SAMPLES = 1024
EAC3_MAX_BITRATE_KBPS = 6144
EAC3_MAX_KBPS_PER_CHANNEL = EAC3_MAX_BITRATE_KBPS // 6
_DEFAULT_AUDIO_SAMPLE_RATE_HZ = 48_000


def audio_output_channel_count(codec: str, channels: int | None, channel_layout: str | None = None) -> int:
    """Nombre de canaux de sortie utilisé pour les calculs de débit."""
    count = channels if channels and channels > 0 else 0
    layout = (channel_layout or "").lower()
    if count <= 0:
        if "7.1" in layout:
            count = 8
        elif "5.1" in layout:
            count = 6
        elif "stereo" in layout:
            count = 2
        elif "mono" in layout:
            count = 1
        else:
            count = 2
    if codec in {"ac3", "eac3"} and count > 6:
        return 6
    return count


def audio_codec_max_bitrate_kbps(
    codec: str,
    channels: int | None = None,
    sample_rate: int | None = None,
    channel_layout: str | None = None,
) -> int:
    """Plafond par piste après calcul par canal quand le codec l'exige."""
    output_channels = audio_output_channel_count(codec, channels, channel_layout)
    if codec == "ac3":
        return AC3_STANDARD_BITRATES_KBPS[-1]
    if codec == "eac3":
        return min(EAC3_MAX_BITRATE_KBPS, EAC3_MAX_KBPS_PER_CHANNEL * output_channels)
    if codec == "aac":
        rate = sample_rate if sample_rate and sample_rate > 0 else _DEFAULT_AUDIO_SAMPLE_RATE_HZ
        per_channel = int(rate * AAC_MAX_BITS_PER_CHANNEL_FRAME / AAC_FRAME_SAMPLES / 1000)
        return max(1, per_channel * output_channels)
    return max(1, output_channels)


def audio_bitrate_choices_kbps(
    codec: str,
    channels: int | None = None,
    sample_rate: int | None = None,
    channel_layout: str | None = None,
) -> list[int]:
    """Liste de débits proposée par piste pour un codec et un nombre de canaux."""
    if codec == "ac3":
        return AC3_STANDARD_BITRATES_KBPS.copy()

    output_channels = audio_output_channel_count(codec, channels, channel_layout)
    maximum = audio_codec_max_bitrate_kbps(codec, channels, sample_rate, channel_layout)
    choices = [
        per_channel * output_channels
        for per_channel in AUDIO_BITRATES_PER_CHANNEL_KBPS
        if per_channel * output_channels <= maximum
    ]
    if not choices:
        choices = [maximum]
    elif choices[-1] != maximum:
        choices.append(maximum)
    return sorted(set(choices))


def default_audio_bitrate_kbps(
    codec: str,
    channels: int | None = None,
    sample_rate: int | None = None,
    channel_layout: str | None = None,
    kbps_per_channel: int | None = None,
) -> int:
    """Débit par défaut par canal (AAC/EAC-3 : configurable, autres : 96 kbps), arrondi au choix valide."""
    output_channels = audio_output_channel_count(codec, channels, channel_layout)
    per_channel = kbps_per_channel if kbps_per_channel is not None else DEFAULT_AUDIO_KBPS_PER_CHANNEL
    target = per_channel * output_channels
    return normalize_audio_bitrate_kbps(codec, target, channels, sample_rate, channel_layout)


def normalize_audio_bitrate_kbps(
    codec: str,
    bitrate_kbps: int | None,
    channels: int | None = None,
    sample_rate: int | None = None,
    channel_layout: str | None = None,
) -> int:
    """Normalise un débit pour éviter les valeurs impossibles envoyées à FFmpeg."""
    try:
        bitrate = int(bitrate_kbps or 0)
    except (TypeError, ValueError):
        bitrate = 0
    if codec == "ac3":
        if bitrate <= AC3_STANDARD_BITRATES_KBPS[0]:
            return AC3_STANDARD_BITRATES_KBPS[0]
        if bitrate >= AC3_STANDARD_BITRATES_KBPS[-1]:
            return AC3_STANDARD_BITRATES_KBPS[-1]
        return min(AC3_STANDARD_BITRATES_KBPS, key=lambda choice: abs(choice - bitrate))
    choices = audio_bitrate_choices_kbps(codec, channels, sample_rate, channel_layout)
    if bitrate <= choices[0]:
        return choices[0]
    if bitrate >= choices[-1]:
        return choices[-1]
    return min(choices, key=lambda choice: abs(choice - bitrate))

# =============================================================================
# Dataclasses
# =============================================================================

def _dataclass_from_value(cls, value):
    if isinstance(value, cls):
        return value
    if isinstance(value, dict):
        allowed = cls.__dataclass_fields__
        return cls(**{k: v for k, v in value.items() if k in allowed})
    return cls()


@dataclass
class VideoResizeSettings:
    """Réglages de redimensionnement vidéo."""
    enabled: bool = False
    mode: str = "preset"          # preset | percent | size
    preset: str = "720p"
    percent: int = 100
    width: int = 1280
    height: int = 720
    keep_aspect: bool = True
    allow_upscale: bool = False
    algorithm: str = "lanczos"

    def is_active(self) -> bool:
        return bool(self.enabled)

    @classmethod
    def from_value(cls, value: object) -> "VideoResizeSettings":
        return _dataclass_from_value(cls, value)


@dataclass
class VideoCropSettings:
    """Réglages de recadrage vidéo."""
    enabled: bool = False
    unit: str = "px"              # px | percent
    top: int = 0
    bottom: int = 0
    left: int = 0
    right: int = 0
    auto: bool = False

    def is_active(self) -> bool:
        return bool(self.enabled and (self.auto or any((self.top, self.bottom, self.left, self.right))))

    @classmethod
    def from_value(cls, value: object) -> "VideoCropSettings":
        return _dataclass_from_value(cls, value)


DENOISE_FILTERS = ("mvo-r2", "nlmeans", "nlmeans-cpu")
# Alias numériques de FFmpeg ramenés aux noms : la cadence de sortie et NVEncC sont décidés d'après eux.
_YADIF_MODES = {"0": "send_frame", "1": "send_field", "2": "send_frame_nospatial", "3": "send_field_nospatial"}
_YADIF_PARITIES = {"-1": "auto", "0": "tff", "1": "bff"}
_YADIF_DEINT = {"0": "all", "1": "interlaced"}


@dataclass
class VideoFilterSettings:
    """Filtres vidéo typés appliqués avant encodage."""
    yadif_enabled: bool = False
    yadif_mode: str = "send_frame"
    yadif_parity: str = "auto"
    yadif_deint: str = "all"
    deblock_enabled: bool = False
    deblock_strength: str = "medium"
    deblock_block: int = 8
    nlmeans_enabled: bool = False
    nlmeans_strength: str = "light"
    nlmeans_profile: str = "standard"
    # Filtre de la ligne Débruitage du panneau (DENOISE_FILTERS), mémorisé case décochée ; actifs effectifs :
    # ``nlmeans_enabled`` et ``VideoEncodeSettings.restoration``. « nlmeans-cpu » : filtre processeur 8 bits accepté
    # sur une source de plus de 8 bits.
    denoise_filter: str = "mvo-r2"
    chroma_smooth_enabled: bool = False
    chroma_smooth_strength: str = "medium"

    def __post_init__(self) -> None:
        if self.denoise_filter not in DENOISE_FILTERS:
            self.denoise_filter = "mvo-r2"
        self.yadif_mode = _YADIF_MODES.get(str(self.yadif_mode).strip(), self.yadif_mode)
        self.yadif_parity = _YADIF_PARITIES.get(str(self.yadif_parity).strip(), self.yadif_parity)
        self.yadif_deint = _YADIF_DEINT.get(str(self.yadif_deint).strip(), self.yadif_deint)

    def nlmeans_on_cpu(self) -> bool:
        """NLMeans processeur (8 bits) choisi explicitement."""
        return self.nlmeans_enabled and self.denoise_filter == "nlmeans-cpu"

    def field_rate_multiplier(self) -> int:
        """Images produites par trame source au désentrelacement (2 : YADIF une image par champ)."""
        if self.yadif_enabled and str(self.yadif_mode or "").startswith("send_field"):
            return 2
        return 1

    def is_active(self) -> bool:
        return bool(
            self.yadif_enabled
            or self.deblock_enabled
            or self.nlmeans_enabled
            or self.chroma_smooth_enabled
        )

    @classmethod
    def from_value(cls, value: object) -> "VideoFilterSettings":
        return _dataclass_from_value(cls, value)


@dataclass
class FrameInterpolationSettings:
    """Interpolation d'images RIFE (muxiveo-rife) : multiplication de la cadence."""
    enabled: bool = False
    factor: float = 2                 # multiplicateur de cadence (2,5 = 24 -> 60)
    target_fps: str = ""              # cadence cible (ex. "60000/1001"), prioritaire sur factor
    quality: str = "quality"          # fast | balanced | quality | ultra | light (moteur + modèle, interpolation.py)
    mode: str = "normal"              # normal | fast (flux optique à demi-résolution, --uhd)
    tta: int = 1                      # moyennage TTA (1 = désactivé, 2 / 4 / 8 passes, coût x n)
    scene_threshold: float = 10.0     # seuil de coupe 0-100 (0 = désactivé)
    gpu: int = -1                     # index GPU Vulkan (-1 = automatique)

    def __post_init__(self) -> None:
        # Ancien préréglage « max » (presets enregistrés) → « quality ».
        if self.quality == "max":
            self.quality = "quality"

    def is_active(self) -> bool:
        return bool(self.enabled) and (bool(self.target_fps) or self.factor > 1)

    def fast_mode(self) -> bool:
        """Mode Fast effectif : choisi, ou imposé par le préréglage Light (jamais en Ultra)."""
        if self.quality == "ultra":
            return False
        return self.mode == "fast" or self.quality == "light"

    def tta_passes(self) -> int:
        """Passes TTA effectives (Ultra : 1, muxiveo-rife refuse --ultra avec --tta)."""
        return 1 if self.quality == "ultra" else max(1, int(self.tta))

    def ratio(self, source_rate: str | None = None) -> Fraction:
        """Rapport cadence de sortie / cadence source (``target_fps`` exige ``source_rate``)."""
        if self.target_fps:
            try:
                source = Fraction(str(source_rate))
                return Fraction(str(self.target_fps)) / source if source > 0 else Fraction(1)
            except (TypeError, ValueError, ZeroDivisionError):
                return Fraction(1)
        return max(Fraction(1), Fraction(str(self.factor)))

    @classmethod
    def from_value(cls, value: object) -> "FrameInterpolationSettings":
        return _dataclass_from_value(cls, value)


RESTORE_LEVELS = ("auto", "leger", "moyen", "fort", "total")  # total : « Améliorer l'image » seulement
RESTORE_ANIMATION = ("auto", "on", "off")
RESTORE_MODES = ("auto", "normal", "fast")


@dataclass
class RestoreSettings:
    """Restauration (grain et bruit, réseau R2 de muxiveo-rife ``--restore``), appliquée avant l'interpolation."""
    enabled: bool = False
    level: str = "auto"         # auto | leger | moyen | fort (part du résidu réinjectée, adaptée par plan)
    # auto (rapide au-delà de 2560 px de large : même détail mesuré en UHD, 34–38 % de temps en moins) | normal | fast
    # (flux optique au quart de la définition, poids du mode rapide)
    mode: str = "auto"
    animation: str = "auto"     # auto (genre TMDB « Animation ») | on | off : niveau auto un cran vers fort
    sharpen: bool = True        # compensation de netteté (contre-accentuage temporel du moteur, si disponible)

    def __post_init__(self) -> None:
        if self.level not in RESTORE_LEVELS:
            self.level = "auto"
        if self.mode not in RESTORE_MODES:
            self.mode = "auto"
        if self.animation not in RESTORE_ANIMATION:
            self.animation = "auto"

    def is_active(self) -> bool:
        return bool(self.enabled)

    @classmethod
    def from_value(cls, value: object) -> "RestoreSettings":
        # réglages antérieurs à 5.2.0 : « fast » booléen ; vrai → rapide, faux (ancien défaut) → auto
        if isinstance(value, dict) and "mode" not in value and "fast" in value:
            value = {**value, "mode": "fast" if value.get("fast") is True else "auto"}
        return _dataclass_from_value(cls, value)


SHARPNESS_CHOICES = ("auto", "light", "medium", "strong", "enhance")  # enhance : « Améliorer l'image » seulement


@dataclass
class SharpnessSettings:
    """Netteté (muxiveo-rife ``--sharpen``) : accentue la luma de toutes les images produites, en dernier."""
    enabled: bool = False
    level: str = "medium"       # auto | light | medium | strong (interpolation.sharpen_args)
    automatic: bool = False     # aucun choix de l'utilisateur : Auto avec l'interpolation (``resolved``)

    def __post_init__(self) -> None:
        if self.level not in SHARPNESS_CHOICES:
            self.level = "medium"

    def resolved(self, *, interpolates: bool, supported: bool) -> "SharpnessSettings":
        """Réglage effectif : le choix de l'utilisateur, sinon Auto si la piste est interpolée et que le moteur
        installé la propose (jamais un refus pour un réglage que personne n'a demandé)."""
        if not self.automatic:
            return self
        active = interpolates and supported
        return SharpnessSettings(enabled=active, level="auto" if active else "medium", automatic=True)

    def is_active(self) -> bool:
        return bool(self.enabled)

    @classmethod
    def from_value(cls, value: object) -> "SharpnessSettings":
        """``None`` (réglage absent d'un preset, d'un projet) : automatique."""
        return cls(automatic=True) if value is None else _dataclass_from_value(cls, value)


def with_enhancement(video: "VideoEncodeSettings") -> "VideoEncodeSettings":
    """« Améliorer l'image » appliquée : MVO-R2 total (grain retiré, trame des tissus gardée) et Netteté avec relief, à la
    place du débruitage et de la Netteté de la piste ; sans effet en Copy, où les réglages masqués ne s'appliquent pas
    non plus. Contenu animé (genre) : visages jamais reconstruits (``interpolation.engine_filter_args``)."""
    if not video.enhance:
        return replace(video, enhance_faces=False) if video.enhance_faces else video
    if video.codec == "copy":
        return replace(video, enhance=False, enhance_faces=False, restoration=replace(video.restoration, enabled=False),
                       sharpness=replace(video.sharpness, enabled=False),
                       filters=replace(video.filters, nlmeans_enabled=False))
    return replace(video,
                   restoration=RestoreSettings(enabled=True, level="total", mode="auto", animation="auto", sharpen=True),
                   sharpness=SharpnessSettings(enabled=True, level="enhance"),
                   filters=replace(video.filters, nlmeans_enabled=False))


def fel_hdr10plus_choice(value: object) -> str:
    """HDR10+ d'une sortie FEL : « recompute » (défaut) ou « source » ; valeur inconnue → défaut."""
    return value if isinstance(value, str) and value in {"recompute", "source"} else "recompute"


def migrate_bit_depth(value: str | None, force_8bit: bool = False, force_10bit: bool = False) -> str:
    """Migre les anciens flags ; un choix canonique, même Auto, reste prioritaire."""
    if value is None:
        return "8" if force_8bit else "10" if force_10bit else "auto"
    return str(value).strip().lower()


@dataclass
class VideoEncodeSettings:
    """Paramètres d'encodage vidéo."""
    stream_index:     int          = 0      # index global ffprobe de la piste vidéo source
    source_path:      Path | None  = None   # None = même fichier que EncodeConfig.source
    track_entry_id:   str | None   = None   # GUID TrackEntry synchronisé avec RemuxPanel
    # Cadence imposée (-r) à la copie d'un flux brut (HEVC / H.264 sans horodatage) ; renseignée par le workflow.
    input_frame_rate: str          = ""
    codec:            str          = "libx265"
    quality_mode:     QualityMode  = QualityMode.CRF
    # Mode de débit du codec (catalog.VIDEO_RATE_CONTROLS : "crf", "vbr_cq",
    # "cqp", "qvbr", "cbr"…) ; "" = équivalent de ``quality_mode`` (ancien format).
    rate_control:     str          = ""
    crf:              int          = 18   # valeur de qualité des codecs logiciels
    cq:               int          = 26   # valeur de qualité des codecs matériels
    bitrate_kbps:     int          = 5000
    target_size_mb:   int          = 4000
    preset:           str          = "slow"
    extra_params:     str          = ""    # x265-params / svtav1-params passthrough
    # None à l'entrée distingue un ancien payload d'un Auto explicite.
    bit_depth:        str | None  = None
    source_bit_depth: int         = 0      # 0 = inconnue, renseignée piste par piste
    source_pix_fmt:   str          = ""     # pix_fmt ffprobe ("" inconnu) : sous-échantillonnage
    source_codec:     str         = ""     # codec ffprobe (vérification du décodage HW)
    encoder_supports_10bit: bool | None = None  # capacité matérielle sondée (NVEncC H.264)
    # Alias de lecture historiques, sans effet après migration vers bit_depth.
    force_8bit:       bool         = False
    force_10bit:      bool         = False
    # Transformations vidéo
    resize:           VideoResizeSettings = field(default_factory=VideoResizeSettings)
    crop:             VideoCropSettings = field(default_factory=VideoCropSettings)
    filters:          VideoFilterSettings = field(default_factory=VideoFilterSettings)
    interpolation:    FrameInterpolationSettings = field(default_factory=FrameInterpolationSettings)
    restoration:      RestoreSettings = field(default_factory=RestoreSettings)
    sharpness:        SharpnessSettings = field(default_factory=SharpnessSettings)
    enhance:          bool         = False  # « Améliorer l'image » : remplace les deux précédents (with_enhancement)
    enhance_faces:    bool         = False  # avec « Améliorer l'image » : reconstruit aussi les visages flous
    # HDR statique
    inject_hdr_meta:  bool         = False
    master_display:   str          = ""   # ex. "G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(40000000,50)"
    max_cll:          str          = ""   # ex. "1000,400"
    static_hdr_metadata_source: str = ""
    # Provenance de MaxCLL/MaxFALL quand elle diffère de celle du Master Display
    # ("rpu_estimate" : complété au lancement depuis le RPU d'une source P5).
    static_hdr_light_level_source: str = ""
    # Provenance du Master Display saisi dans le panneau : "source" (valeur de la source, non modifiée),
    # "manual" (saisie) ; "" inconnu (profils antérieurs, CLI : la valeur est conservée).
    static_hdr_master_display_source: str = ""
    static_hdr_metadata_confidence: str = ""
    static_hdr_metadata_analysis_mode: str = ""
    static_hdr_metadata_analysis_request: str = ""
    # HDR dynamique
    copy_dv:          bool         = False
    bake_dovi_fel:    bool | None  = None  # None/absent : désactivé ; True : demande explicite.
    fel_device: str = "auto"  # auto | cpu | UUID Vulkan stable.
    fel_precision: str = "exact"  # exact (Lent, recommandé) | standard | fast.
    # HDR10+ d'une sortie FEL intégré (copie HDR10+ active, HEVC) : « recompute » mesuré sur l'image
    # reconstruite (plugin ≥ 0.3.0, MaxCLL/MaxFALL exacts) ; « source » : celui de la source (BL).
    fel_hdr10plus: str = "recompute"
    fel_context: FelExecution | None = field(default=None, repr=False, compare=False)
    bluray_base_only: bool = False
    # Inspection : piste logique d'un couple Dolby Vision Blu-ray (BL + EL sur deux flux) ; la préparation
    # le confirme par sa propre détection, la validation s'en sert sans sonder la playlist.
    bluray_dolby_vision_pair: bool = field(default=False, repr=False, compare=False)
    bluray_dovi_el_type: str | None = field(default=None, repr=False, compare=False)
    # Départ de la vidéo P7 dans l'artefact de la lecture unique (s), restauré après une étape vidéo seule ;
    # None : départ nul (vidéo en tête de l'artefact).
    bluray_dovi_start_offset_s: float | None = field(default=None, repr=False, compare=False)
    # Restauration en HDR10 : statistiques de l'image restaurée écrites par le moteur (MaxCLL/MaxFALL exacts).
    restore_statistics: Path | None = field(default=None, repr=False, compare=False)
    # Trames lues mesurées avant la Restauration, et MaxCLL,MaxFALL de la source : conservés si la Restauration ne
    # les change que par des pixels isolés.
    restore_source_statistics: Path | None = field(default=None, repr=False, compare=False)
    restore_source_light_levels: str = field(default="", repr=False, compare=False)
    copy_hdr10plus:   bool         = False
    # HDR10+ généré depuis le Dolby Vision de la source (``core/hdr10plus_generation.py``), effectif selon
    # ``effective_hdr10plus_generation`` : remplace la copie HDR10+ (``copy_hdr10plus`` alors faux).
    generate_hdr10plus: bool       = False
    # Posés par le workflow : JSON préparé (indexé sur les images de la source), méthode retenue, et mesure
    # écrite dans le cache du HDR Studio (jamais pour un segment d'aperçu).
    generated_hdr10plus_json: Path | None = field(default=None, repr=False, compare=False)
    hdr10plus_generation_method: str = field(default="", repr=False, compare=False)
    hdr10plus_generation_cache_write: bool = field(default=True, repr=False, compare=False)
    dovi_profile:     str          = "0"
    # color_transfer ffprobe du flux source ("smpte2084", "arib-std-b67", "bt709"…,
    # "" si inconnu) : détermine si la sortie est HDR et sa VUI (PQ / HLG).
    source_color_transfer: str = ""
    # Transformation interne P5 IPT -> base layer HDR10 BT.2020/PQ via
    # libplacebo. Activée par le workflow, jamais directement par le panel.
    p5_to_hdr10:      bool         = False
    # NLMeans par nlmeans_vulkan (10 bits) : posé par le workflow si Vulkan est
    # disponible et compatible avec le périphérique de l'encodeur, jamais par le panel.
    nlmeans_vulkan:   bool         = False
    # GPU dédié Vulkan (index) et parallélisme ``t`` de nlmeans_vulkan (selon la résolution).
    vulkan_device:    str          = ""
    vulkan_parallelism: int        = 1
    # Sous-profil Dolby Vision de la source ("p5", "p7_fel", "p8_1"… ; "" inconnu),
    # inspecté par le panel pour la profondeur, confirmé par le workflow (``dovi_policy``).
    dovi_source_profile: str       = ""
    # RPU d'une source P5 converti en P8.1 (``dovi_tool -m 3 extract-rpu``), extrait
    # une fois à la préparation et réutilisé par les runtimes (copie DV active).
    p5_rpu_path:      Path | None  = None
    # RPU Dolby Vision complet de la source (mode 0), extrait une fois à la préparation et
    # complété si des images n'en portent pas (``dovi_rpu_gaps``) ; les runtimes en dérivent
    # leur RPU (P8.1, recadrage) au lieu de relire la source.
    source_rpu_path:  Path | None  = None
    # Record Dolby Vision à écrire sur une piste copiée dont la source n'en porte pas (HEVC brut, TS sans
    # descripteur). Posé par le workflow (``resolve_dovi_sources``).
    copied_dovi_record: DolbyVisionConfigRecord | None = None
    # Source sans record et sous-profil non identifié : copie intacte, non signalée dans le conteneur.
    copied_dovi_unsignalled: bool = False
    # Recadrage absolu (gauche, haut, droite, bas) que le RPU réinjecté doit suivre
    # (offsets L5 par scène). Posé par le workflow (``resolve_ffmpeg_dovi_geometry``).
    dovi_rpu_crop:    tuple[int, int, int, int] | None = None
    # Échelle (horizontale, verticale) de l'image recadrée vers la sortie, que les
    # offsets L5 du RPU suivent après le recadrage (redimensionnement hors NVENC).
    dovi_rpu_scale:   tuple[float, float] | None = None
    # Normalisation expérimentale du bitstream HEVC après injection
    # HDR dynamique : retire les SEI pic_timing pour rapprocher la
    # structure SEI des encodes fonctionnels observés.
    # Le code existe toujours mais le hook workflow est actuellement désactivé.
    strip_pic_timing_sei: bool     = False
    # Tone mapping
    tonemap_to_sdr:   bool         = False
    tonemap_algorithm: str         = "hable"

    def __post_init__(self) -> None:
        self.bit_depth = migrate_bit_depth(self.bit_depth, self.force_8bit, self.force_10bit)
        self.resize = VideoResizeSettings.from_value(self.resize)
        self.crop = VideoCropSettings.from_value(self.crop)
        self.filters = VideoFilterSettings.from_value(self.filters)
        self.interpolation = FrameInterpolationSettings.from_value(self.interpolation)
        self.restoration = RestoreSettings.from_value(self.restoration)
        self.sharpness = SharpnessSettings.from_value(self.sharpness)
        from core.fel.devices import device_choice, precision_choice
        self.fel_device = device_choice(self.fel_device)
        self.fel_precision = precision_choice(self.fel_precision)
        self.fel_hdr10plus = fel_hdr10plus_choice(self.fel_hdr10plus)
        if not isinstance(self.quality_mode, QualityMode):
            self.quality_mode = QualityMode(str(self.quality_mode))
        if self.rate_control:
            # La famille du mode de débit fait foi (taille cible, 2 passes…).
            from core.workflows.encode.catalog import rate_control_spec

            spec = rate_control_spec(self.codec, self.rate_control)
            if spec is not None:
                self.quality_mode = QualityMode(spec.family)

    def has_video_transform(self) -> bool:
        return bool(
            self.resize.is_active()
            or self.crop.is_active()
            or self.filters.is_active()
            or self.interpolation.is_active()
            or self.restoration.is_active()
            or self.sharpness.is_active()
            or self.tonemap_to_sdr
            or self.p5_to_hdr10
        )

    def interpolates(self) -> bool:
        """Interpolation RIFE active sur une piste réencodée (changement de cadence)."""
        return self.codec != "copy" and self.interpolation.is_active()

    def restores(self) -> bool:
        """Restauration active sur une piste réencodée."""
        return self.codec != "copy" and self.restoration.is_active()

    def sharpens(self) -> bool:
        """Netteté active sur une piste réencodée."""
        return self.codec != "copy" and self.sharpness.is_active()

    def engine_filters(self) -> bool:
        """Traitement d'image du moteur (Restauration, Netteté) : images transmises en 10 bits, profondeur Auto en 10
        bits, luminance de la sortie mesurée."""
        return self.restores() or self.sharpens()

    def uses_engine(self) -> bool:
        """Moteur muxiveo-rife dans le pipeline (interpolation, Restauration, Netteté) : images transmises en y4m,
        sans marquage couleur ni métadonnées (rétablis par l'encodeur)."""
        return self.interpolates() or self.engine_filters()

    def frame_ratio(self, source_rate: str | None = None) -> Fraction:
        """Trames encodées par trame source (1 sans interpolation ; x2,5 pour 23,976 -> 59,94)."""
        if not self.interpolates():
            return Fraction(1)
        ratio = self.interpolation.ratio(source_rate)
        if not self.interpolation.target_fps:
            # Le facteur s'applique aux images désentrelacées (YADIF une image par champ : x2).
            ratio *= self.filters.field_rate_multiplier()
        return ratio

    def metadata_frame_ratio(self, source_rate: str | None = None) -> Fraction:
        """Trames encodées par trame source pour les métadonnées dynamiques (RPU, HDR10+).

        Interpolation : :meth:`frame_ratio` (cadence cible : cible / source, sans multiplicateur de champs ;
        facteur : facteur × multiplicateur). Sinon YADIF « une image par champ » désentrelaçant toutes les images
        (``deint=all``) : ×2. ``deint=interlaced`` (production irrégulière) : 1, l'audit des trames refuse un écart.
        """
        if self.interpolates():
            return self.frame_ratio(source_rate)
        if self.codec == "copy" or str(self.filters.yadif_deint or "all").strip() == "interlaced":
            return Fraction(1)
        return Fraction(self.filters.field_rate_multiplier())


@dataclass
class AudioTrackSettings:
    """Paramètres d'encodage pour une piste audio."""
    stream_index:        int         # index global ffprobe dans le fichier source
    codec:               str = "copy"
    bitrate_kbps:        int = 384
    extract_truehd_core: bool = False   # strip Atmos via BSF truehd_core
    input_channels:      int | None = None   # nb de canaux de la piste source (ffprobe)
    input_channel_layout: str | None = None  # layout source (ex: "7.1", "5.1(side)")
    source_path:         Path | None = None  # None = même fichier que la vidéo (config.source)
    track_entry_id:      str | None = None   # GUID de l'objet TrackEntry synchronisé entre panels


@dataclass(frozen=True)
class EncodePreviewRequest:
    """Demande de génération de preview réelle depuis l'UI."""
    mode: str = EncodePreviewMode.IMAGE.value
    timecode_s: float = 0.0
    duration_s: float = 5.0
    random_scene: bool = False

    def normalized_mode(self) -> EncodePreviewMode:
        try:
            return EncodePreviewMode(str(self.mode).strip().lower())
        except ValueError:
            return EncodePreviewMode.IMAGE

    def normalized_duration_s(self) -> float:
        if self.normalized_mode() == EncodePreviewMode.VIDEO:
            return max(5.0, min(30.0, float(self.duration_s or 5.0)))
        return max(0.5, min(5.0, float(self.duration_s or 2.0)))


@dataclass(frozen=True)
class EncodePreviewCapture:
    """Une capture image (chemin + scène + label)."""
    image_path: Path
    scene_time_s: float
    label: str = ""


@dataclass(frozen=True)
class EncodePreviewResult:
    """Résultat sérialisable émis par TaskSignals.finished."""
    mode: str
    captures: tuple[EncodePreviewCapture, ...] = ()
    video_path: Path | None = None
    warning: str = ""

    def to_json(self) -> str:
        return json.dumps(
            {
                "mode": self.mode,
                "captures": [
                    {
                        "image_path": str(c.image_path),
                        "scene_time_s": c.scene_time_s,
                        "label": c.label,
                    }
                    for c in self.captures
                ],
                "video_path": str(self.video_path) if self.video_path is not None else None,
                "warning": self.warning,
            },
            ensure_ascii=False,
        )


@dataclass(frozen=True)
class VideoTrackEncodePlan:
    """Résumé UI d'un plan d'encodage vidéo pour une piste remux."""
    track_entry_id: str
    codec_summary: str
    target_codec: str = "copy"
    hdr_badges: tuple[str, ...] = ()
    filter_badges: tuple[str, ...] = ()
    is_modified: bool = False


@dataclass
class EncodeConfig:
    """Configuration complète d'un encodage."""
    source:           Path
    output:           Path
    video:            VideoEncodeSettings | None = None
    video_tracks:     list[VideoEncodeSettings] = field(default_factory=list)
    audio_tracks:     list[AudioTrackSettings] = field(default_factory=list)
    copy_subtitles:   bool         = True
    # Pistes de sous-titres multi-sources : (chemin_source, stream_index_ffprobe)
    # Si non vide, remplace le copy_subtitles générique.
    subtitle_tracks:  list[SubtitleTrackRef] = field(default_factory=list)
    keep_chapters:    bool         = True
    #: Chapitres personnalisés à appliquer en post-traitement FFmpeg.
    #: None  → comportement keep_chapters (copie depuis la source ou rien).
    #: list  → écrase les chapitres existants avec ces entrées.
    chapter_overrides: list[ChapterEntryLike] | None = None
    # Flux d'attachements à copier : (chemin_source, stream_index_ffprobe)
    # Sélection individuelle — remplace l'ancien attachment_sources global.
    attachment_streams: list[AttachmentStreamRef] = field(default_factory=list)
    # Fichiers externes à attacher (ajout manuel, via -attach ffmpeg).
    extra_attachments:  list[Path] = field(default_factory=list)
    # Sources dont on copie les tags globaux via post-traitement FFmpeg.
    tag_sources:      list[Path] = field(default_factory=list)
    #: Balises MKV globales à écrire directement (prioritaire sur tag_sources).
    #: None  → utiliser tag_sources si présents.
    #: dict  → écrire ces balises et ignorer tag_sources.
    #: {}    → supprimer les balises globales (-map_metadata:g -1:g) ; les
    #:         titres de chapitres et les tags de pistes sont préservés.
    tag_overrides:    dict | None = None                    # dict[str, str] | None
    # Éditions de métadonnées de pistes (langue, titre) appliquées via FFmpeg.
    track_meta_edits: list[TrackMetaEdit] = field(default_factory=list)
    # Décalages temporels par piste (ms), appliqués directement au runtime encode.
    track_time_offsets: list[TrackTimeOffset] = field(default_factory=list)
    #: Sous-titres image convertis en texte par OCR : identifiant de ligne (``subtitle_entry_ids``) → (conversion
    #: ``srt``, langue de la piste, textes relus triés) ; clé (source, index) résolue à l'usage (chemins absolus,
    #: alias, artefact P7).
    subtitle_conversions: dict[str, tuple[str, str, tuple[tuple[str, str], ...]]] = field(default_factory=dict)
    #: Retouches des répliques d'un sous-titre (axe source), par identifiant de ligne comme les conversions.
    subtitle_edits: dict[str, CueEdits] = field(default_factory=dict)
    file_title:       str          = ""     # balise Title du segment de sortie
    duration_s:       float | None = None   # requis pour le mode taille cible
    #: Taille du fichier complet (Mio) visée par les pistes vidéo en mode taille.
    #: None → valeur commune des pistes (configurations antérieures) ; des
    #: valeurs divergentes sont refusées à la validation.
    target_size_mb:   int | None = None
    # Passthrough métadonnées dynamiques (HEVC uniquement)
    copy_dv:          bool         = False  # compat legacy : miroir de la vidéo primaire
    copy_hdr10plus:   bool         = False  # compat legacy : miroir de la vidéo primaire
    dovi_profile:     str          = "0"    # compat legacy : miroir de la vidéo primaire
    work_dir:         Path | None  = None   # dossier de travail (passlog, fichiers temp)
    #: Cover TMDB à télécharger juste avant l'encodage : (url, filename).
    #: None → pas de cover TMDB en attente.
    tmdb_cover:       tuple[str, str] | None = None
    #: Autorise une preview CLI à construire la commande même si le dossier de
    #: sortie n'existe pas encore. Ne doit pas être utilisé pour une exécution.
    allow_missing_output_dir: bool = False
    #: Backend de muxage final Matroska (« ffmpeg » | « native » | « auto »).
    #: Défaut ``ffmpeg`` (filet) ; la distinction « champ absent » vs « choix
    #: explicite » est portée par les loaders (réglage global [matroska],
    #: propagation du job conteneur via merge_remux_into_encode_config).
    mux_backend: str = "ffmpeg"
    #: Écrit le NFO après le commit si le réglage global l'autorise. Porté par
    #: la configuration du job (False pour une preview) : jamais par un état
    #: mutable partagé du workflow.
    write_nfo: bool = True
    #: Les previews restent automatiques ; un job GUI peut demander une
    #: décision explicite sur le résultat du contrôle final.
    allow_validation_override: bool = True

    # -- champs ajoutés en fin (appels positionnels historiques inchangés) --
    #: Ligne de sortie de chaque sous-titre (``TrackEntry.entry_id``, même ordre que ``subtitle_tracks``) ; vide :
    #: lignes anonymes.
    subtitle_entry_ids: list[str] = field(default_factory=list)
    #: Alias de ligne (chemin de l'alias → fichier d'origine), posés au lancement (``line_aliases``) : les tags de
    #: piste du fichier d'origine suivent aussi ses lignes aliasées.
    line_origins: dict[str, str] = field(default_factory=dict)
    #: Flux inspectés au moment de la sélection (``"chemin|index"`` → (PID MPEG-TS ou None, codec)) : une playlist
    #: préparée les confronte à son inventaire du lancement.
    inspected_streams: dict[str, tuple[int | None, str]] = field(default_factory=dict)
    #: Artefacts P7 substitués à leur playlist (``bluray_p7.substitute``) : sur la chronologie de lecture de la
    #: playlist, jamais recalés sur leur propre départ à l'assemblage natif (comme au remux).
    playlist_timeline_sources: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.video_tracks and self.video is not None:
            primary = self.video
            if not primary.copy_dv and self.copy_dv:
                primary.copy_dv = self.copy_dv
            if not primary.copy_hdr10plus and self.copy_hdr10plus:
                primary.copy_hdr10plus = self.copy_hdr10plus
            if primary.dovi_profile == "0" and self.dovi_profile != "0":
                primary.dovi_profile = self.dovi_profile
            self.video_tracks = [primary]
        elif self.video_tracks and self.video is None:
            self.video = self.video_tracks[0]

        if self.video is None:
            raise ValueError("EncodeConfig nécessite au moins une piste vidéo.")

        # La première piste reste l'accesseur de compatibilité pour l'ancien code.
        self.video = self.video_tracks[0]
        self.copy_dv = bool(self.video.copy_dv)
        self.copy_hdr10plus = bool(self.video.copy_hdr10plus)
        self.dovi_profile = str(self.video.dovi_profile or "0")


@dataclass
class EncodePreset:
    """Profil d'encodage sauvegardable en JSON."""
    name:                       str  = "Nouveau profil"
    description:                str  = ""
    codec:                      str  = "libx265"
    quality_mode:               str  = QualityMode.CRF.value
    rate_control:               str  = ""
    crf:                        int  = 18
    cq:                         int  = 26
    bitrate_kbps:               int  = 5000
    target_size_mb:             int  = 4000
    preset:                     str  = "slow"
    extra_params:               str  = ""
    bit_depth:                 str | None = None
    force_8bit:                 bool = False
    force_10bit:                bool = False
    resize:                     VideoResizeSettings = field(default_factory=VideoResizeSettings)
    crop:                       VideoCropSettings = field(default_factory=VideoCropSettings)
    filters:                    VideoFilterSettings = field(default_factory=VideoFilterSettings)
    interpolation:              FrameInterpolationSettings = field(default_factory=FrameInterpolationSettings)
    restoration:                RestoreSettings = field(default_factory=RestoreSettings)
    sharpness:                  SharpnessSettings = field(default_factory=lambda: SharpnessSettings(automatic=True))
    enhance:                    bool = False
    enhance_faces:              bool = False
    inject_hdr_meta:            bool = False
    fel_device: str = "auto"
    fel_precision: str = "exact"  # Profils antérieurs : Lent (recommandé).
    fel_hdr10plus: str = "recompute"  # Profils antérieurs : HDR10+ recalculé (recommandé).
    bake_dovi_fel:              bool | None = None  # Même défaut désactivé pour les anciens profils.
    generate_hdr10plus:         bool = False  # Intention : effective seulement sur une source Dolby Vision.
    master_display:             str  = ""
    max_cll:                    str  = ""
    tonemap_to_sdr:             bool = False
    tonemap_algorithm:          str  = "hable"
    default_audio_codec:        str  = "copy"
    default_audio_bitrate_kbps: int  = 384

    def __post_init__(self) -> None:
        self.bit_depth = migrate_bit_depth(self.bit_depth, self.force_8bit, self.force_10bit)
        self.resize = VideoResizeSettings.from_value(self.resize)
        self.crop = VideoCropSettings.from_value(self.crop)
        self.filters = VideoFilterSettings.from_value(self.filters)
        self.interpolation = FrameInterpolationSettings.from_value(self.interpolation)
        self.restoration = RestoreSettings.from_value(self.restoration)
        self.sharpness = SharpnessSettings.from_value(self.sharpness)
        from core.fel.devices import device_choice, precision_choice
        self.fel_device = device_choice(self.fel_device)
        self.fel_precision = precision_choice(self.fel_precision)
        self.fel_hdr10plus = fel_hdr10plus_choice(self.fel_hdr10plus)
        # Ancien preset logique NVENC « safe » (retiré de l'interface) → p5, son équivalent.
        if self.preset == "safe" and self.codec.endswith("_nvenc"):
            self.preset = "p5"

    def to_video_settings(self) -> VideoEncodeSettings:
        return VideoEncodeSettings(
            codec=self.codec,
            quality_mode=QualityMode(self.quality_mode),
            rate_control=self.rate_control,
            crf=self.crf,
            cq=self.cq,
            bitrate_kbps=self.bitrate_kbps,
            target_size_mb=self.target_size_mb,
            preset=self.preset,
            extra_params=self.extra_params,
            bit_depth=self.bit_depth,
            resize=self.resize,
            crop=self.crop,
            filters=self.filters,
            interpolation=self.interpolation,
            restoration=self.restoration,
            sharpness=self.sharpness,
            enhance=self.enhance is True,
            enhance_faces=self.enhance_faces is True,
            inject_hdr_meta=self.inject_hdr_meta,
            bake_dovi_fel=self.bake_dovi_fel,
            fel_device=self.fel_device,
            fel_precision=self.fel_precision,
            fel_hdr10plus=self.fel_hdr10plus,
            generate_hdr10plus=self.generate_hdr10plus,
            master_display=self.master_display,
            max_cll=self.max_cll,
            tonemap_to_sdr=self.tonemap_to_sdr,
            tonemap_algorithm=self.tonemap_algorithm,
        )

    def to_json_dict(self) -> dict:
        data = asdict(self)
        data.pop("force_8bit")
        data.pop("force_10bit")
        return data


# =============================================================================
# Exception
# =============================================================================

class EncodeError(RuntimeError):
    """Erreur levée lors de la validation ou de l'exécution d'un encodage."""
