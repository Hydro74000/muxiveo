"""
core/workflows/remux_models.py — Modèles de données pour le remuxage.

Classes publiques :
    TrackEntry           — piste avec état d'inclusion et métadonnées éditables
    SourceInput          — un fichier source avec ses pistes associées
    RemuxConfig          — configuration complète d'un remuxage (multi-source)
    RemuxError           — exception levée par le workflow
    tracks_from_file_info — fabrique une liste de TrackEntry depuis un FileInfo
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from core.bluray_dovi import BluRayDolbyVision
from core.i18n import translate_text
from core.inspector import AttachmentInfo, FileInfo, VideoTrack

if TYPE_CHECKING:
    from core.subtitles.cue_edits import CueEdits


MUX_BACKENDS = frozenset({"auto", "native", "ffmpeg"})

#: Conteneurs dont les TrackEntry portent un FlagEnabled lisible nativement.
_MATROSKA_SOURCE_EXTENSIONS = frozenset({".mkv", ".webm", ".mka", ".mks", ".mk3d"})


def normalize_mux_backend(value: str | None) -> str:
    """Return a stable public backend name, rejecting unknown contracts (absent : ``auto``)."""
    backend = str(value or "auto").strip().lower()
    if backend not in MUX_BACKENDS:
        raise ValueError(
            "mux_backend invalide : attendu 'auto', 'native' ou 'ffmpeg'."
        )
    return backend


# =============================================================================
# Modèle de piste
# =============================================================================

@dataclass
class TrackEntry:
    """
    Représente une piste avec son état d'inclusion et ses métadonnées éditables.

    mkv_tid est l'identifiant de piste (= index ffprobe pour les fichiers MKV).
    file_id est l'identifiant UUID du SourceFile parent (géré par l'UI).
    orig_language / orig_title conservent les valeurs d'origine pour détecter
    les modifications et n'émettre des flags que si nécessaire.
    """

    mkv_tid:      int
    track_type:   str           # "video" | "audio" | "subtitle"
    codec:        str           # libellé court ("HEVC", "TRUEHD", ...)
    display_info: str           # résolution, canaux, flags... — lecture seule
    language:     str           # tag BCP-47 éditable ("fra", "eng", ...)
    title:        str           # titre de piste éditable
    enabled:      bool = True
    file_id:      str  = ""    # UUID du SourceFile parent (usage UI uniquement)
    time_shift_ms: int = 0      # décalage signé appliqué à la piste (ms)
    entry_id:      str = field(default_factory=lambda: uuid4().hex)
    source_entry_id: str = field(default="", repr=False)
    is_new:        bool = field(default=False, repr=False)

    orig_language: str = field(default="", repr=False)
    orig_title:    str = field(default="", repr=False)
    orig_codec:    str = field(default="", repr=False)
    orig_display_info: str = field(default="", repr=False)
    frame_rate:    str = field(default="", repr=False)  # Cadence brute ffprobe (ex: "24000/1001", "25/1")
    encode_plan_codec: str = field(default="", repr=False)
    encode_plan_summary: str = field(default="", repr=False)
    encode_plan_hdr_badges: tuple[str, ...] = field(default_factory=tuple, repr=False)
    encode_plan_modified: bool = field(default=False, repr=False)
    sync_rewrite_label: str = field(default="", repr=False)
    sync_rewrite_mode: str = field(default="", repr=False)  # "" = auto, "offset" = sync standard forcée
    sync_calibration: dict | None = field(default=None, repr=False)
    #: Synchro propre marquée (``core.workflows.sync_ownership``) : ``user`` (mesure, studio, saisie) ou
    #: ``protected`` (protection automatique) ; vide = règle historique de chaque lecteur.
    sync_own: str = field(default="", repr=False)
    #: Sous-titre image converti en texte à la sortie : ``srt`` (OCR, :mod:`core.subtitles.ocr_text`), ``""`` copié.
    subtitle_convert: str = field(default="", repr=False)
    #: Relecture de la conversion OCR : clé d'image → texte (lignes séparées par ``\n`` ; vide : réplique supprimée).
    subtitle_corrections: dict[str, str] = field(default_factory=dict, repr=False)
    #: Retouches des répliques d'un sous-titre (texte, horaires, scission, fusion, suppression), axe source de la piste.
    subtitle_edits: CueEdits | None = field(default=None, repr=False)
    #: Piste d'origine (source, index) d'une piste réécrite par la synchro (artefact
    #: mono-piste) : ses tags et son TrackEntry suivent la piste de sortie.
    rewrite_origin: tuple[Path, int] | None = field(default=None, repr=False)
    #: Décalage (ns) ajouté par l'assemblage natif à une piste lue dans la copie Matroska d'une source à
    #: discontinuités : placée comme le muxage FFmpeg (``remux_backend.placed_like_ffmpeg``) ; état runtime.
    native_shift_ns: int = field(default=0, repr=False)
    #: Avance (ms) du départ de la piste sur celui de son fichier TS, lue à l'inspection (None : axe commun) : axe où
    #: elle lit une calibration mesurée sur une autre piste (``SyncCalibration.on_axis``).
    axis_lead_ms: float | None = field(default=None, repr=False)

    # Flags MKV éditables (transmis à FFmpeg si modifiés)
    flag_enabled:          bool = field(default=True,  repr=False)  # --track-enabled-flag
    flag_default:          bool = field(default=False, repr=False)  # --default-track-flag
    flag_forced:           bool = field(default=False, repr=False)  # --forced-track
    flag_hearing_impaired: bool = field(default=False, repr=False)  # --hearing-impaired-flag
    flag_visual_impaired:  bool = field(default=False, repr=False)  # --visual-impaired-flag
    flag_original:         bool = field(default=False, repr=False)  # --original-flag
    flag_commentary:       bool = field(default=False, repr=False)  # --commentary-flag

    orig_flag_enabled:          bool = field(default=True,  repr=False)
    orig_flag_default:          bool = field(default=False, repr=False)
    orig_flag_forced:           bool = field(default=False, repr=False)
    orig_flag_hearing_impaired: bool = field(default=False, repr=False)
    orig_flag_visual_impaired:  bool = field(default=False, repr=False)
    orig_flag_original:         bool = field(default=False, repr=False)
    orig_flag_commentary:       bool = field(default=False, repr=False)
    has_closed_captions: bool = False
    #: None : copie historique CLI ; l'UI choisit le retrait par défaut après détection.
    remove_closed_captions: bool | None = None
    #: Ligne virtuelle UI, liée à une vidéo ; jamais une piste muxable.
    embedded_caption_parent_id: str = field(default="", repr=False)
    #: (langue, titre) du tableau figés pendant l'application d'un profil depuis l'état courant :
    #: valeurs « source » du profil, même vides. None hors application.
    working_source: tuple[str, str] | None = field(default=None, repr=False)
    #: Langue / titre lus dans le fichier pour une variante (posés au clonage) ; None : valeurs d'origine
    #: (``orig_*``) de la piste, lues dans le fichier. "" = valeur physique vide (aucun repli).
    file_language: str | None = field(default=None, repr=False)
    file_title: str | None = field(default=None, repr=False)
    bluray_dolby_vision: BluRayDolbyVision | None = field(default=None, repr=False)
    bluray_base_only: bool | None = None
    #: PID MPEG-TS lu à l'inspection (``id`` de FFprobe) ; ``None`` hors transport MPEG-TS. Une playlist Blu-ray
    #: préparée le confronte au flux du même index au lancement.
    stream_pid: int | None = field(default=None, repr=False)
    #: Nombre d'éléments d'un sous-titre lu à l'inspection (lecture des répliques par les Cues) ; ``None`` sinon.
    element_count: int | None = field(default=None, repr=False)

    @property
    def physical_language(self) -> str:
        """Langue lue dans le fichier, jamais modifiée par les éditions ni par les règles (variantes comprises)."""
        return self.file_language if self.file_language is not None else self.orig_language

    @property
    def physical_title(self) -> str:
        """Titre lu dans le fichier, jamais modifié par les éditions ni par les règles (variantes comprises)."""
        return self.file_title if self.file_title is not None else self.orig_title

    def __post_init__(self) -> None:
        if not self.orig_codec:
            self.orig_codec = self.codec
        if not self.orig_display_info:
            self.orig_display_info = self.display_info

    #: Libellé de piste désactivée, mis en évidence en rouge dans la colonne Info.
    DISABLED_LABEL = "disabled"

    @property
    def flags_label(self) -> str:
        """Résumé court des flags actifs (pour la colonne Info du tableau)."""
        parts: list[str] = []
        if not self.flag_enabled:
            parts.append(self.DISABLED_LABEL)
        if self.flag_default:
            parts.append("défaut")
        if self.flag_forced:
            parts.append("forcé")
        if self.flag_hearing_impaired:
            parts.append("malent.")
        if self.flag_visual_impaired:
            parts.append("malvoy.")
        if self.flag_original:
            parts.append("orig.")
        if self.flag_commentary:
            parts.append("comm.")
        return "  ·  ".join(parts)

    @property
    def is_audio(self) -> bool:
        return str(self.track_type or "").strip().lower() == "audio"

    @property
    def is_subtitle(self) -> bool:
        return str(self.track_type or "").strip().lower() == "subtitle"

    @property
    def is_video(self) -> bool:
        return str(self.track_type or "").strip().lower() == "video"

    @property
    def cuts_count(self) -> int:
        """Nombre de coupures intermédiaires (> 0 si multi-segments)."""
        if not self.sync_calibration or not isinstance(self.sync_calibration, dict):
            return 0
        segments = self.sync_calibration.get("segments", [])
        return max(0, len(segments) - 1)

    @property
    def cuts_label(self) -> str:
        """Libellé affiché dans le tableau pour signaler les coupures intermédiaires."""
        count = self.cuts_count
        if count <= 0:
            return ""
        if count == 1:
            return "✂ 1 coupure"
        return f"✂ {count} coupures"

    @property
    def full_info_label(self) -> str:
        """Info technique + flags actifs (affichage colonne Info)."""
        parts = [
            p
            for p in (
                "NEW" if self.is_new else "",
                self.display_info,
                translate_text("HDR10 (base seule)") if self.bluray_base_only else "",
                translate_text("FEL/MEL indéterminé") if (
                    self.bluray_dolby_vision is not None
                    and self.bluray_dolby_vision.el_type is None
                    and not self.bluray_base_only
                ) else "",
                self.flags_label,
                self.time_shift_label,
                self.cuts_label,
                self.sync_rewrite_label,
            )
            if p
        ]
        return "  ·  ".join(parts)

    @property
    def time_shift_value_label(self) -> str:
        """Valeur courte du décalage, formatée pour l'UI (ex: +125 ms)."""
        if self.time_shift_ms == 0:
            return ""
        return f"{self.time_shift_ms:+d} ms"

    @property
    def time_shift_label(self) -> str:
        """Libellé court du décalage affiché dans la colonne Info."""
        value = self.time_shift_value_label
        if not value:
            return ""
        return f"Δt {value}"

    @property
    def type_label(self) -> str:
        """Lettre courte pour l'affichage dans le tableau."""
        match self.track_type:
            case "video":
                return "V"
            case "audio":
                return "A"
            case "subtitle":
                return "S"
            case _:
                return "?"

    @property
    def type_long(self) -> str:
        """Libellé long du type de piste."""
        match self.track_type:
            case "video":
                return "Vidéo"
            case "audio":
                return "Audio"
            case "subtitle":
                return "Sous-titre"
            case _:
                return self.track_type


# =============================================================================
# Source d'entrée
# =============================================================================

@dataclass
class SourceInput:
    """
    Un fichier source avec toutes ses pistes (activées ou non).

    file_index est l'indice 0-based de ce fichier dans RemuxConfig.sources ;
    il est utilisé dans --track-order pour référencer les pistes.
    """

    path:                    Path
    file_index:              int                    # 0-based, --track-order
    tracks:                  list[TrackEntry]       # toutes les pistes (enabled ou non)
    # Attachements sélectionnés (vide = aucun).
    # AttachmentInfo.local_index + 1 = numéro d'attachement 1-based.
    # AttachmentInfo.index = stream index ffprobe pour ffmpeg -map.
    selected_attachments:    list[AttachmentInfo]   = field(default_factory=list)
    attachment_count:        int                    = 0   # total dans le fichier source
    copy_tags:               bool                   = False
    #: Indique que ce conteneur expose des chapitres exploitables (>0). Permet
    #: de cibler -map_chapters sur la bonne source quand keep_chapters=True et
    #: que la première source n'en contient pas.
    has_chapters:            bool                   = False
    #: Identité stable de la source d'origine, conservée lors des matérialisations temporaires.
    origin_identity:         str                    = field(default="", repr=False)
    #: Clé stable de flux par piste (index → clé), à la place de l'UID de l'artefact dans l'UID de sortie (pistes de
    #: l'artefact P7 : index du flux dans la playlist, indépendant du rang écrit).
    stream_keys:             dict[int, str]         = field(default_factory=dict, repr=False)
    #: Décalage de toute la source à l'assemblage natif (ms), hors réglages de synchro : chronologie de sortie qui suit
    #: un artefact P7 en avance sur la lecture de sa playlist (comme ``avoid_negative_ts`` de FFmpeg). Suit la source
    #: dans ses intermédiaires (réécriture, synchro physique, variantes).
    timeline_shift_ms:       int                    = field(default=0, repr=False)
    #: Départ (ns) d'un Matroska lu directement par l'assemblage natif, retiré de toutes ses routes et de ses chapitres :
    #: chaque source recalée sur son propre départ, comme le muxage FFmpeg et l'analyse de synchro (sinon une source
    #: étrangère qui démarre après zéro serait décalée de l'écart des départs). Fixé au lancement du remux natif ; 0
    #: pour les autres sources et les artefacts produits (déjà sur la chronologie de sortie).
    native_origin_ns:        int                    = field(default=0, repr=False)


# =============================================================================
# Configuration de remuxage
# =============================================================================

@dataclass
class RemuxConfig:
    """
    Configuration complète d'un remuxage multi-source.

    sources           : liste ordonnée des fichiers source (chacun avec ses pistes).
    track_order       : liste de (file_index, mkv_tid[, entry_id]) dans l'ordre désiré
                        en sortie. ``entry_id`` permet de distinguer deux lignes UI
                        basées sur la même piste source.
                        Seules les pistes présentes dans track_order sont incluses.
    extra_attachments : fichiers externes à attacher en plus (--attach-file).
    """

    sources:             list[SourceInput]
    output:              Path
    track_order:         Sequence[tuple[int, int] | tuple[int, int, str]]
    keep_chapters:       bool          = True
    #: None  → FFmpeg recopie les chapitres des sources (comportement par défaut).
    #: list  → un fichier ffmetadata temporaire est généré depuis ces entrées ;
    #:         les chapitres sources sont ignorés (-map_chapters -1).
    chapter_overrides:   list | None   = None  # list[ChapterEntry] | None
    #: Index 0-based de la source à utiliser pour `-map_chapters` quand
    #: `keep_chapters=True` et qu'aucun override n'est défini. None → fallback
    #: automatique sur la première source dont `has_chapters=True`.
    chapter_source_index: int | None   = None
    extra_attachments:   list          = field(default_factory=list)  # list[Path]
    work_dir:            Path | None   = None
    file_title:          str           = ""      # balise Title du segment de sortie
    #: Balises MKV globales à écrire dans le fichier de sortie via post-traitement FFmpeg.
    #: None  → copie les balises de la première source avec copy_tags=True.
    #: dict  → les balises globales sources sont ignorées et ce dict est écrit.
    #: {}    → supprime les balises globales (-map_metadata:g -1:g).
    tag_overrides:       dict[str, str] | None = None
    #: Cover TMDB à télécharger juste avant le remuxage : (url, filename).
    #: None → pas de cover TMDB en attente.
    tmdb_cover:          tuple[str, str] | None = None
    #: Autorise une preview CLI à construire la commande même si le dossier de
    #: sortie n'existe pas encore. Ne doit pas être utilisé pour une exécution.
    allow_missing_output_dir: bool = False
    #: Backend public du remux. Défaut ``ffmpeg`` (filet pour les constructions
    #: directes) ; la distinction « champ absent » vs « choix explicite » est
    #: portée par les loaders, qui résolvent le réglage global [matroska].
    mux_backend: str = "ffmpeg"
    sync_mode: str = "container"
    sync_subtitles: str = "mirror"
    sync_calibrations: dict[str, dict] = field(default_factory=dict)
    #: Compensation des seules entrées matérialisées (état runtime, absent du contrat JSON).
    input_timestamp_offsets: dict[Path, float] = field(default_factory=dict, repr=False)
    #: Correction (recherche, ``-itsoffset``) des entrées rouvertes en avance, par (source, flux, décalage ms)
    #: (``offset_seek_corrections``) : état runtime.
    offset_seek_corrections: dict[tuple[Path, int, int], tuple[float, float]] = field(default_factory=dict, repr=False)
    #: Avance (ns) de toute la sortie de l'assemblage natif pour garder un sous-titre lu directement antérieur au départ
    #: de sa source (comme ``avoid_negative_ts`` de FFmpeg) : état runtime, fixé une fois les délais résolus.
    native_lead_ns: int = field(default=0, repr=False)
    #: État de synchro du plan Hybrid (``hybrid_matrix.HybridPlanSync``) d'où ses champs de synchro sont projetés :
    #: état runtime, absent du contrat JSON, ignoré s'ils ont changé depuis la projection.
    hybrid_sync: Any = field(default=None, repr=False, compare=False)
    crossfade_ms: int = 80
    clean_nfo: bool = True


# =============================================================================
# Exception
# =============================================================================

class RemuxError(RuntimeError):
    """Erreur levée lors de la validation ou de l'exécution du remuxage."""


class RemuxValidationError(RemuxError):
    """Remux refusé par la validation : un message par écart (``errors``), joints par des retours à la ligne."""

    def __init__(self, errors: list[str] | tuple[str, ...]) -> None:
        self.errors = tuple(errors)
        super().__init__("\n".join(self.errors))


# =============================================================================
# Fabrique depuis FileInfo
# =============================================================================

def _native_enabled_flags(info: FileInfo) -> dict[int, bool]:
    """FlagEnabled par index de piste d'une source Matroska.

    ``ffprobe`` n'expose pas cet élément (aucune disposition ne lui
    correspond) : sans cette lecture, une piste désactivée en source
    apparaîtrait activée dans le panneau. Déjà lu par l'inspection (worker) ;
    relu ici seulement pour un ``FileInfo`` construit autrement.
    """
    known = getattr(info, "track_enabled", None)
    if known is not None:
        return dict(known)
    path = Path(info.path)
    if path.suffix.lower() not in _MATROSKA_SOURCE_EXTENSIONS or not path.is_file():
        return {}
    try:
        from core.matroska.reader import MatroskaReader

        tracks = MatroskaReader(path).tracks()
    except (OSError, ValueError):
        return {}
    return {index: track.flag_enabled for index, track in enumerate(tracks)}


def video_display_info(v: VideoTrack) -> str:
    """Colonne « Info » d'une piste vidéo : définition, HDR (dont FEL / MEL une fois lu), cadence."""
    parts: list[str] = [v.resolution]
    if v.is_hdr:
        parts.append(v.hdr_label)
    if v.frame_rate:
        fr = v.frame_rate
        if "/" in fr:
            try:
                num, den = fr.split("/")
                fps = round(int(num) / int(den), 3)
                fr = f"{fps} fps"
            except (ValueError, ZeroDivisionError):
                pass
        else:
            fr = f"{fr} fps"
        parts.append(fr)
    return "  ".join(parts)


def tracks_from_file_info(info: FileInfo, file_id: str = "") -> list[TrackEntry]:
    """
    Construit la liste des TrackEntry depuis un FileInfo inspecté.

    L'ordre est : pistes vidéo, puis audio, puis sous-titres.
    file_id permet d'associer chaque piste à un SourceFile de l'UI.
    """
    from core.workflows.common.audio_timestamps import stream_axis_lead_ms

    entries: list[TrackEntry] = []
    # FlagEnabled n'est exposé ni par ffprobe ni par ses dispositions : il est
    # lu directement dans le TrackEntry Matroska pour que l'UI montre — et
    # que le mux respecte — l'état réel de la source.
    enabled_by_index = _native_enabled_flags(info)

    def _flags_from_disp(raw: dict, stream_index: int) -> dict:
        disp = raw.get("disposition", {})
        enabled = enabled_by_index.get(int(stream_index), True)
        payload = getattr(info, "ffprobe_json", None)
        try:
            pid: int | None = int(str(raw.get("id")), 0) if raw.get("id") is not None else None
        except ValueError:
            pid = None
        return dict(
            stream_pid            = pid,
            axis_lead_ms          = stream_axis_lead_ms(info.path, payload, int(stream_index)) if payload else None,
            flag_enabled          = enabled,
            flag_default          = bool(disp.get("default",          0)),
            flag_forced           = bool(disp.get("forced",           0)),
            flag_hearing_impaired = bool(disp.get("hearing_impaired", 0)),
            flag_visual_impaired  = bool(disp.get("visual_impaired",  0)),
            flag_original         = bool(disp.get("original",         0)),
            flag_commentary       = bool(disp.get("comment",          0)),
            orig_flag_enabled          = enabled,
            orig_flag_default          = bool(disp.get("default",          0)),
            orig_flag_forced           = bool(disp.get("forced",           0)),
            orig_flag_hearing_impaired = bool(disp.get("hearing_impaired", 0)),
            orig_flag_visual_impaired  = bool(disp.get("visual_impaired",  0)),
            orig_flag_original         = bool(disp.get("original",         0)),
            orig_flag_commentary       = bool(disp.get("comment",          0)),
        )

    pair = getattr(info, "bluray_dolby_vision", None)
    for v in info.video_tracks:
        entries.append(TrackEntry(
            mkv_tid=v.index,
            track_type="video",
            codec=v.codec.upper(),
            display_info=video_display_info(v),
            language=v.language or "",
            title=v.title or "",
            orig_language=v.language or "",
            has_closed_captions=v.has_closed_captions,
            orig_title=v.title or "",
            file_id=file_id,
            frame_rate=v.frame_rate or "",
            bluray_dolby_vision=pair if pair is not None and pair.base_index == v.index else None,
            **_flags_from_disp(v.raw, v.index),
        ))
        if pair is not None and pair.enhancement_index == v.index:
            entries[-1].enabled = False

    for a in info.audio_tracks:
        parts = [a.channels_label]
        if a.bit_rate:
            parts.append(f"{a.bit_rate // 1000} kbps")
        if a.atmos_flag:
            parts.append("Atmos")
        elif a.dtsx_flag:
            parts.append("DTS:X")
        entries.append(TrackEntry(
            mkv_tid=a.index,
            track_type="audio",
            codec=a.codec.upper(),
            display_info="  ".join(parts),
            language=a.language or "",
            title=a.title or "",
            orig_language=a.language or "",
            orig_title=a.title or "",
            file_id=file_id,
            **_flags_from_disp(a.raw, a.index),
        ))

    for s in info.subtitle_tracks:
        disp_flags = _flags_from_disp(s.raw, s.index)
        # SubtitleTrack.forced / .default are the authoritative source;
        # override whatever raw["disposition"] may (or may not) contain.
        disp_flags["flag_forced"]      = s.forced
        disp_flags["orig_flag_forced"] = s.forced
        disp_flags["flag_default"]      = s.default
        disp_flags["orig_flag_default"] = s.default
        display_info = f"{s.element_count} éléments" if s.element_count else ""
        entries.append(TrackEntry(
            mkv_tid=s.index,
            track_type="subtitle",
            codec=s.codec.upper(),
            display_info=display_info,
            language=s.language or "",
            title=s.title or "",
            orig_language=s.language or "",
            orig_title=s.title or "",
            file_id=file_id,
            element_count=s.element_count,
            **disp_flags,
        ))

    return entries


def clone_track_entry(
    entry: TrackEntry,
    *,
    entry_id: str | None = None,
) -> TrackEntry:
    """Clone une piste pour en faire une entrée UI indépendante."""
    source_entry_id = entry.source_entry_id or entry.entry_id
    return replace(
        entry,
        entry_id=entry_id or uuid4().hex,
        source_entry_id=source_entry_id,
        is_new=True,
        # Valeurs du fichier propagées (clone de clone compris) ; orig_* = état au clonage (édition détectée).
        file_language=entry.physical_language,
        file_title=entry.physical_title,
        orig_language=entry.language,
        orig_title=entry.title,
        orig_flag_enabled=entry.flag_enabled,
        orig_flag_default=entry.flag_default,
        orig_flag_forced=entry.flag_forced,
        orig_flag_hearing_impaired=entry.flag_hearing_impaired,
        orig_flag_visual_impaired=entry.flag_visual_impaired,
        orig_flag_original=entry.flag_original,
        orig_flag_commentary=entry.flag_commentary,
    )
