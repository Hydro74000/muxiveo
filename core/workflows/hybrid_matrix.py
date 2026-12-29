"""Matrice d'hybridation multi-sources et plan d'assemblage intelligent.

Permet d'agréger plusieurs dossiers ou fichiers sources (vidéos, pistes audio isolées,
sous-titres externes) pour mixer une saison complète, même lorsque les donneurs
changent d'un épisode à l'autre (relais DVD/HDTV, épisodes manquants tolérés).
"""
from __future__ import annotations

import copy

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, fields, replace
from enum import Enum
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING, Any

from core.i18n import translate_text
from core.lang_tags import Rfc5646LanguageTags, language_key
from core.workflows.preparation_cache import PreparationCache, PreparationContext
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
from core.workflows.common.sync_rewrite import sync_rewrite_forced_offset
from core.workflows.sync_calibration import SyncCalibration, effective_calibration
from core.workflows.sync_ownership import (
    NOT_ELIGIBLE_MESSAGE,
    SYNC_OWN_USER,
    MeasuredSync,
    apply_subtitle_measurement,
    compose_with_reference,
    first_eligible_subtitle,
    follows_physical_mirror,
    is_linear,
    inherits_source_sync,
    output_position,
    own_track_payload,
    position_config,
    reference_subtitle,
)

if TYPE_CHECKING:
    from core.media_info_fetcher import MediaDetails

# Extensions multimédia prises en charge
VIDEO_EXTENSIONS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm"}
AUDIO_EXTENSIONS = {".mka", ".ac3", ".eac3", ".dts", ".dtshd", ".flac", ".aac", ".wav", ".m4a", ".mp3", ".opus"}
SUBTITLE_EXTENSIONS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup"}
ALL_MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS | SUBTITLE_EXTENSIONS

# Expressions rationnelles pour extraire (saison, épisode)
# S01E02, S01.E02, S01 E02 : la saison suit l'épisode même séparé (sinon « E02 » seul = saison 1).
_REGEX_SXX_EXX = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,3})[\s._-]?e(\d{1,3})(?!\d)")
_REGEX_NXN = re.compile(r"(?i)(?<![a-z0-9])(\d{1,2})x(\d{1,3})(?!\d)")
_REGEX_EP_STANDALONE = re.compile(r"(?i)(?<![a-z0-9])(?:ep|e)(\d{1,3})(?!\d)")
_REGEX_ANIME_NUM = re.compile(r"(?i)(?:[-_\s]|\[)(\d{2,3})(?:[-_\s\.]|\])")


def parse_episode_key(path: str | Path) -> tuple[int, int] | None:
    """Détecte le numéro de saison et d'épisode d'un fichier de manière tolérante."""
    name = Path(path).stem

    # 1. Format standard S01E02 ou s1e2
    match = _REGEX_SXX_EXX.search(name)
    if match:
        return int(match.group(1)), int(match.group(2))

    # 2. Format 1x02
    match = _REGEX_NXN.search(name)
    if match:
        return int(match.group(1)), int(match.group(2))

    # 3. Format E02 / EP02 (suppose saison 1 par défaut)
    match = _REGEX_EP_STANDALONE.search(name)
    if match:
        return 1, int(match.group(1))

    # 4. Format Anime numérotation absolue (ex: [Fansub] Titre - 05 [1080p])
    match = _REGEX_ANIME_NUM.search(name)
    if match:
        val = int(match.group(1))
        # Évite d'interpréter 720 ou 1080 comme un épisode
        if val not in {480, 576, 720, 1080, 2160}:
            return 1, val

    return None


class MatchingMode(str, Enum):
    EPISODE = "episode"  # Détection par numéros d'épisodes (SxxExx, 1x01...)
    FUZZY = "fuzzy"      # Détection par similarité de titre et année (films / anthologies)
    ORDER = "order"      # Tri naturel 1-à-1 (ordre alphabétique / numérique)
    MANUAL = "manual"    # Plan personnalisé manuel


_RELEASE_TAGS_REGEX = re.compile(
    r"(?i)\b(2160p|1080p|720p|480p|576p|uhd|4k|remux|bluray|bdrip|dvdrip|dvd|web-dl|webrip|web|hdtv|tvrip|"
    r"hevc|h264|h265|x264|x265|avc|dts-hd|dts|truehd|atmos|ac3|eac3|aac|flac|multi|truefrench|french|"
    r"vff|vfq|vfi|vo|vostfr|vost|subfrench|proper|repack|hdr|hdr10|hdr10plus|dv|dolby|vision|edition|director|cut|"
    r"extended|unrated|theatrical|imax|fr|en|jap)\b"
)
_YEAR_REGEX = re.compile(r"\b(19\d{2}|20\d{2})\b")


def clean_media_title(name: str) -> str:
    """Nettoie un nom de fichier pour isoler le titre et l'année sans les tags de release."""
    s = re.sub(r"\.[a-zA-Z0-9]{2,4}$", "", name)
    s = re.sub(r"[._\-+()\[\]{}]+", " ", s)
    s = _RELEASE_TAGS_REGEX.sub("", s)
    num_map = {
        "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
        "i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6",
        "vii": "7", "viii": "8", "ix": "9", "x": "10",
    }
    words = [num_map.get(w, w) for w in s.casefold().split()]
    return " ".join(words).strip()


def extract_media_year(name: str) -> int | None:
    """Extrait l'année (1920-2099) d'un nom de média si présente."""
    matches = list(_YEAR_REGEX.finditer(name))
    if matches:
        return int(matches[-1].group(1))
    return None


def natural_sort_key(name: str | Path) -> list:
    """Clé de tri naturel prenant en compte les nombres dans les chaînes."""
    text = str(Path(name).name)
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", text)]


def calculate_title_similarity(name1: str, name2: str) -> float:
    """Calcule un score de similarité entre 0.0 et 1.0 entre deux noms de fichiers."""
    import difflib
    c1 = clean_media_title(name1)
    c2 = clean_media_title(name2)
    if not c1 or not c2:
        return 0.0
    if c1 == c2:
        return 1.0

    ratio = difflib.SequenceMatcher(None, c1, c2).ratio()

    # Bonus / malus d'année
    y1 = extract_media_year(name1)
    y2 = extract_media_year(name2)
    if y1 and y2:
        if y1 == y2:
            ratio = min(1.0, ratio + 0.15)
        else:
            ratio = max(0.0, ratio - 0.4)

    # Token overlap bonus (Jaccard)
    t1 = set(c1.split())
    t2 = set(c2.split())
    if t1 and t2:
        jaccard = len(t1 & t2) / len(t1 | t2)
        ratio = 0.5 * ratio + 0.5 * jaccard

    return ratio


class SourceRole(str, Enum):
    MASTER = "master"            # Vidéo de référence, chapitres et VO
    DONOR = "donor"              # Donneur généraliste (audio et/ou sous-titres)
    DONOR_AUDIO = "donor_audio"  # Donneur spécifique pour l'audio (ex: VF)
    DONOR_SUBTITLE = "donor_sub" # Donneur spécifique pour les sous-titres (ex: ST FR)
    AUTO = "auto"                # Détection automatique selon le type de fichier


@dataclass
class MatrixSource:
    """Définition d'une source dans la matrice (dossier ou fichier unique)."""
    source_id: str
    path: Path
    role: SourceRole = SourceRole.AUTO
    label: str = ""
    priority: int = 0  # Priorité plus haute = utilisé en priorité pour un même rôle

    def __post_init__(self):
        self.path = Path(self.path).expanduser().resolve()
        if not self.label:
            self.label = self.path.name or str(self.path)

    @property
    def is_dir(self) -> bool:
        return self.path.is_dir()

    def discover_files(self) -> dict[tuple[int, int], Path]:
        """Retourne un dictionnaire {(saison, episode): chemin} des fichiers compatibles."""
        indexed: dict[tuple[int, int], Path] = {}
        if not self.path.exists():
            return indexed

        if self.path.is_file():
            if self.path.suffix.lower() in ALL_MEDIA_EXTENSIONS:
                key = parse_episode_key(self.path)
                if key:
                    indexed[key] = self.path
            return indexed

        for item in sorted(self.path.iterdir(), key=lambda p: p.name.casefold()):
            if not item.is_file():
                continue
            if item.suffix.lower() not in ALL_MEDIA_EXTENSIONS:
                continue
            key = parse_episode_key(item)
            if key and key not in indexed:
                indexed[key] = item.resolve()

        return indexed

    def discover_all_files(self) -> list[Path]:
        """Retourne tous les fichiers médias compatibles de la source, triés naturellement."""
        if not self.path.exists():
            return []
        if self.path.is_file():
            if self.path.suffix.lower() in ALL_MEDIA_EXTENSIONS:
                return [self.path]
            return []
        files = [p.resolve() for p in self.path.iterdir() if p.is_file() and p.suffix.lower() in ALL_MEDIA_EXTENSIONS]
        return sorted(files, key=natural_sort_key)


@dataclass
class MatrixEpisode:
    """Représente un élément ou épisode assemblé à partir des différentes sources."""
    season: int = 0
    episode: int = 0
    item_key: str = ""
    master_file: Path | None = None
    donor_files: list[tuple[MatrixSource, Path]] = field(default_factory=list)
    calibration: SyncCalibration | None = None
    shift_ms: float = 0.0
    confidence: float = 1.0
    segments_count: int = 1
    cadence_mismatch: Any = None
    status: str = "pending"  # "ready", "partial", "error", "done"
    status_message: str = ""
    # Contexte de nommage déjà résolu : aperçu local sans nouvel appel TMDB.
    naming_context: dict[str, Any] | None = field(default=None, repr=False, compare=False)

    @property
    def key(self) -> tuple[int, int] | str:
        if self.item_key:
            return self.item_key
        return self.season, self.episode

    @property
    def display_name(self) -> str:
        if self.item_key:
            return self.item_key
        if self.season > 0 or self.episode > 0:
            return f"S{self.season:02d}E{self.episode:02d}"
        if self.master_file:
            return self.master_file.stem
        return "Élément"

    @property
    def is_complete(self) -> bool:
        return self.master_file is not None and len(self.donor_files) > 0

    @property
    def all_paths(self) -> list[Path]:
        paths: list[Path] = []
        if self.master_file:
            paths.append(self.master_file)
        for _, path in self.donor_files:
            if path not in paths:
                paths.append(path)
        return paths


@dataclass(frozen=True)
class HybridTrackChoice:
    """Identité d'une piste témoin, indépendante de son index dans les autres épisodes."""

    source_id: str
    track_type: str
    language: str
    codec: str
    title: str
    forced: bool
    hearing_impaired: bool
    commentary: bool
    visual_impaired: bool
    original: bool
    audio_channels: str
    audio_object: str
    occurrence: int = 0

    @classmethod
    def from_track(cls, source_id: str, track: TrackEntry) -> HybridTrackChoice:
        from core.profiles.selectors import track_selector_for_entry
        selector = track_selector_for_entry(track)
        return cls(
            source_id, track.track_type,
            Rfc5646LanguageTags.normalize(track.orig_language) or "",
            (track.orig_codec or track.codec).casefold(),
            track.orig_title.strip().casefold(),
            track.orig_flag_forced, track.orig_flag_hearing_impaired, track.orig_flag_commentary,
            track.orig_flag_visual_impaired, track.orig_flag_original,
            str(selector.get("channels", "")), str(selector.get("audio_object", "")),
        )


def witness_track_choices(source_id: str, tracks: list[TrackEntry]) -> list[HybridTrackChoice]:
    """Conserve aussi la distinction entre pistes identiques d'une même source."""
    counts: dict[HybridTrackChoice, int] = {}
    selected = []
    for track in tracks:
        choice = HybridTrackChoice.from_track(source_id, track)
        occurrence = counts.get(choice, 0)
        counts[choice] = occurrence + 1
        if track.enabled:
            selected.append(replace(choice, occurrence=occurrence))
    return selected


@dataclass
class HybridRecipe:
    """Recette d'assemblage déterminant quelles pistes conserver, synchroniser et ordonner."""
    keep_master_video: bool = True
    keep_master_chapters: bool = True
    keep_master_audio_langs: list[str] = field(default_factory=lambda: ["eng", "jpn", "orig"])
    donor_audio_langs: list[str] = field(default_factory=lambda: ["fre", "fra"])
    donor_sub_langs: list[str] = field(default_factory=lambda: ["fre", "fra"])
    exclude_languages: list[str] = field(default_factory=list)
    # None : sélection par profil/langues ; () : toutes les pistes décochées.
    track_choices: tuple[HybridTrackChoice, ...] | None = None
    #: Langue / titre saisis sur le témoin, appliqués aux pistes retenues avant le profil.
    track_overrides: dict[HybridTrackChoice, dict[str, str]] = field(default_factory=dict)
    #: Variantes audio cochées du témoin (recréées par un profil seulement). Clé JSON facultative.
    witness_variants: int = field(default=0, repr=False)
    #: Pistes décochées du témoin dont une variante cochée dérive : candidates du profil (clonage), jamais sorties.
    #: Clé JSON facultative.
    variant_source_choices: tuple[HybridTrackChoice, ...] = field(default=(), repr=False)
    sync_mode: str = "physical"  # "physical" ou "container"
    sync_subtitles: str = "mirror"  # "mirror" ou "none"
    sync_strategy: str = "auto"  # "auto", "manual" ou "none"
    manual_shift_ms: int = 0
    crossfade_ms: int = 80
    cadence_auto_apply: bool = True
    cadence_audio_method: str = "auto"
    output_tag: str = "Hybrid"

    #: Version du format JSON de la recette (``to_dict`` / ``from_dict``).
    FORMAT = "muxiveo-hybrid-recipe"

    def to_dict(self) -> dict[str, Any]:
        """Recette sérialisable (export du Hybrid Studio, ``hybrid --recipe``)."""
        data: dict[str, Any] = {"format": self.FORMAT, "version": 1}
        for name in ("keep_master_video", "keep_master_chapters", "keep_master_audio_langs", "donor_audio_langs",
                     "donor_sub_langs", "exclude_languages", "sync_mode", "sync_subtitles", "sync_strategy",
                     "manual_shift_ms", "crossfade_ms", "cadence_auto_apply", "cadence_audio_method", "output_tag"):
            value = getattr(self, name)
            data[name] = list(value) if isinstance(value, list) else value
        data["track_choices"] = (None if self.track_choices is None
                                 else [asdict(choice) for choice in self.track_choices])
        data["track_overrides"] = [{"track": asdict(choice), "set": dict(values)}
                                   for choice, values in self.track_overrides.items()]
        # Témoin à variantes seulement : recettes sans variante inchangées (une version antérieure refuse ces clés).
        if self.witness_variants:
            data["witness_variants"] = self.witness_variants
        if self.variant_source_choices:
            data["variant_source_choices"] = [asdict(choice) for choice in self.variant_source_choices]
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HybridRecipe:
        """Recette relue ; champ inconnu ou type invalide → ``ValueError``."""
        if not isinstance(data, Mapping):
            raise ValueError("Recette : objet JSON attendu.")
        if data.get("format", cls.FORMAT) != cls.FORMAT:
            raise ValueError(f"Recette : format {data.get('format')!r} inconnu.")
        recipe = cls()
        lists = {"keep_master_audio_langs", "donor_audio_langs", "donor_sub_langs", "exclude_languages"}
        simple = {"keep_master_video": bool, "keep_master_chapters": bool, "sync_mode": str, "sync_subtitles": str,
                  "sync_strategy": str, "manual_shift_ms": int, "crossfade_ms": int, "cadence_auto_apply": bool,
                  "cadence_audio_method": str, "output_tag": str}
        unknown = sorted(set(data) - lists - set(simple) - {"format", "version", "track_choices", "track_overrides",
                                                             "witness_variants", "variant_source_choices"})
        if unknown:
            raise ValueError("Recette : champ(s) inconnu(s) : " + ", ".join(unknown))
        for name in lists & set(data):
            value = data[name]
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"Recette : {name} attendu liste de langues.")
            setattr(recipe, name, list(value))
        for name, kind in simple.items():
            if name in data:
                value = data[name]
                if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
                    raise ValueError(f"Recette : {name} de type invalide.")
                setattr(recipe, name, value)
        if not 0 <= recipe.crossfade_ms <= 1000:
            raise ValueError("Recette : crossfade_ms attendu entre 0 et 1000 ms.")
        if recipe.sync_mode not in ("physical", "container") or recipe.sync_subtitles not in ("mirror", "none") \
                or recipe.sync_strategy not in ("auto", "manual", "none") \
                or recipe.cadence_audio_method not in ("auto", "atempo", "asetrate"):
            raise ValueError("Recette : mode de synchro, stratégie ou méthode de cadence invalide.")

        def choice(raw: Any) -> HybridTrackChoice:
            if not isinstance(raw, Mapping):
                raise ValueError("Recette : piste attendue sous forme d'objet.")
            try:
                parsed = HybridTrackChoice(**dict(raw))
            except TypeError as exc:
                raise ValueError(f"Recette : piste invalide ({exc}).") from exc
            for item in fields(HybridTrackChoice):  # types réels (le constructeur ne les vérifie pas)
                value = getattr(parsed, item.name)
                expected = {"bool": bool, "int": int}.get(str(item.type), str)
                if (not isinstance(value, expected) or (expected is int and isinstance(value, bool))
                        or (isinstance(value, int) and not isinstance(value, bool) and value < 0)):
                    raise ValueError(f"Recette : piste invalide ({item.name} de type ou de valeur invalide).")
            return parsed

        choices = data.get("track_choices")
        if choices is not None and not isinstance(choices, list):
            raise ValueError("Recette : track_choices attendu liste de pistes ou null.")
        recipe.track_choices = None if choices is None else tuple(choice(item) for item in choices)
        if not isinstance(data.get("track_overrides", []), (list, type(None))):
            raise ValueError("Recette : track_overrides attendu liste.")
        overrides: dict[HybridTrackChoice, dict[str, str]] = {}
        for item in data.get("track_overrides") or ():
            values = item.get("set") if isinstance(item, Mapping) else None
            if not isinstance(values, Mapping) or not set(values) <= {"language", "title"}:
                raise ValueError("Recette : surcharge de piste attendue {track, set: {language, title}}.")
            overrides[choice(item.get("track"))] = {key: str(value) for key, value in values.items()}
        recipe.track_overrides = overrides
        variants = data.get("witness_variants", 0)
        if not isinstance(variants, int) or isinstance(variants, bool) or variants < 0:
            raise ValueError("Recette : witness_variants attendu entier positif ou nul.")
        sources = data.get("variant_source_choices", [])
        if not isinstance(sources, list):
            raise ValueError("Recette : variant_source_choices attendu liste de pistes.")
        recipe.witness_variants = variants
        recipe.variant_source_choices = tuple(choice(item) for item in sources)
        if recipe.variant_source_choices and not recipe.witness_variants:
            raise ValueError("Recette : pistes sources de variantes sans variante (witness_variants).")
        if recipe.witness_variants and not recipe.variant_source_choices:
            # Variantes sans provenance (export d'une version de développement) : la variante serait perdue en
            # silence dès que sa piste d'origine est décochée.
            raise ValueError("Recette : variantes du témoin sans pistes sources (variant_source_choices) ; "
                             "réexporter la recette depuis le Hybrid Studio.")
        return recipe

    @classmethod
    def from_witness_config(cls, remux_config: RemuxConfig, master_index: int = 0) -> HybridRecipe:
        """Déduit automatiquement la recette à partir de la configuration choisie sur un épisode témoin."""
        recipe = cls()
        if not remux_config.sources:
            return recipe

        master_source = remux_config.sources[master_index] if len(remux_config.sources) > master_index else None
        donor_sources = [s for i, s in enumerate(remux_config.sources) if i != master_index]

        recipe.sync_mode = getattr(remux_config, "sync_mode", "physical") or "physical"
        recipe.sync_subtitles = getattr(remux_config, "sync_subtitles", "mirror") or "mirror"
        recipe.crossfade_ms = remux_config.crossfade_ms
        recipe.keep_master_chapters = remux_config.keep_chapters
        # Variantes (clones) : jamais des pistes physiques ; filtrées avant le décompte des pistes identiques.
        recipe.track_choices = tuple(
            choice
            for index, source in enumerate(remux_config.sources)
            for choice in witness_track_choices(
                "master" if index == master_index else f"src_{index + 1}",
                [track for track in source.tracks if not track.is_new],
            )
        )
        recipe.witness_variants = sum(
            1 for source in remux_config.sources for track in source.tracks if track.is_new and track.enabled)
        variant_sources: list[HybridTrackChoice] = []
        for index, source in enumerate(remux_config.sources):
            originals = [track for track in source.tracks if not track.is_new]
            wanted = {track.source_entry_id for track in source.tracks if track.is_new and track.enabled}
            choices = witness_track_choices(
                "master" if index == master_index else f"src_{index + 1}",
                [replace(track, enabled=True) for track in originals],
            )
            # Toute piste d'origine d'une variante cochée, cochée ou non : décochée plus tard dans le Studio, elle
            # reste candidate de clonage (cochée, la sélection la retient simplement).
            variant_sources.extend(
                choice for choice, track in zip(choices, originals) if track.entry_id in wanted
            )
        recipe.variant_source_choices = tuple(variant_sources)
        recipe.cadence_auto_apply = getattr(remux_config, "cadence_auto_apply", True)
        recipe.cadence_audio_method = getattr(remux_config, "cadence_audio_method", "auto") or "auto"

        # Pistes du master retenues
        if master_source:
            recipe.keep_master_video = any(t.track_type == "video" and t.enabled for t in master_source.tracks)
            recipe.keep_master_audio_langs = [
                t.language for t in master_source.tracks if t.track_type == "audio" and t.enabled and t.language
            ]

        # Pistes des donneurs retenues
        recipe.donor_audio_langs = []
        recipe.donor_sub_langs = []
        for donor in donor_sources:
            for t in donor.tracks:
                if t.enabled and t.language:
                    if t.track_type == "audio" and t.language not in recipe.donor_audio_langs:
                        recipe.donor_audio_langs.append(t.language)
                    elif t.track_type == "subtitle" and t.language not in recipe.donor_sub_langs:
                        recipe.donor_sub_langs.append(t.language)

        return recipe


class HybridMatrix:
    """Gestionnaire d'appariement multi-sources pour une saison ou une collection de films."""

    def __init__(self, matching_mode: MatchingMode = MatchingMode.EPISODE) -> None:
        self.sources: list[MatrixSource] = []
        self.recipe: HybridRecipe = HybridRecipe()
        self.matching_mode: MatchingMode = matching_mode

    def add_source(
        self,
        path: str | Path,
        role: SourceRole = SourceRole.AUTO,
        label: str = "",
        priority: int = 0,
    ) -> MatrixSource:
        source_id = f"src_{len(self.sources) + 1}"
        source = MatrixSource(source_id=source_id, path=Path(path), role=role, label=label, priority=priority)
        self.sources.append(source)
        return source

    def clear(self) -> None:
        self.sources.clear()

    def get_all_donor_candidates(self) -> list[tuple[MatrixSource, Path]]:
        """Retourne la liste de tous les fichiers donneurs disponibles dans les sources donneuses."""
        candidates: list[tuple[MatrixSource, Path]] = []
        master_src = next((s for s in self.sources if s.role == SourceRole.MASTER), None)
        donor_srcs = [s for s in self.sources if s != master_src]
        for src in donor_srcs:
            for p in src.discover_all_files():
                candidates.append((src, p))
        return candidates

    def get_all_master_candidates(self) -> list[Path]:
        """Retourne la liste de tous les fichiers master disponibles."""
        master_src = next((s for s in self.sources if s.role == SourceRole.MASTER), None)
        if not master_src and self.sources:
            master_src = self.sources[0]
        if master_src:
            return master_src.discover_all_files()
        return []

    def scan(self) -> list[MatrixEpisode]:
        """Scanne toutes les sources et génère la liste des éléments appariés selon le mode configuré."""
        if not self.sources:
            return []

        # Identifier la source Master (la première marquée MASTER, ou la première source enregistrée)
        master_src = next((s for s in self.sources if s.role == SourceRole.MASTER), None)
        if not master_src:
            master_src = self.sources[0]

        donor_srcs = [s for s in self.sources if s != master_src]

        if self.matching_mode == MatchingMode.FUZZY:
            return self._scan_by_fuzzy(master_src, donor_srcs)
        elif self.matching_mode == MatchingMode.ORDER:
            return self._scan_by_order(master_src, donor_srcs)
        elif self.matching_mode == MatchingMode.MANUAL:
            return self._scan_manual(master_src, donor_srcs)
        else:
            return self._scan_by_episode(master_src, donor_srcs)

    def _scan_by_episode(self, master_src: MatrixSource, donor_srcs: list[MatrixSource]) -> list[MatrixEpisode]:
        """Mode 1 : Appariement tolérant basé sur la numérotation des saisons/épisodes (SxxExx)."""
        master_index = master_src.discover_files()
        donors_indexes: list[tuple[MatrixSource, dict[tuple[int, int], Path]]] = [
            (src, src.discover_files()) for src in donor_srcs
        ]

        all_keys: set[tuple[int, int]] = set(master_index.keys())
        for _, d_index in donors_indexes:
            all_keys.update(d_index.keys())

        episodes: list[MatrixEpisode] = []
        for key in sorted(all_keys):
            season, ep = key
            master_file = master_index.get(key)
            donors_for_ep: list[tuple[MatrixSource, Path]] = []

            sorted_donors = sorted(donors_indexes, key=lambda pair: pair[0].priority, reverse=True)
            for d_src, d_index in sorted_donors:
                if key in d_index:
                    donors_for_ep.append((d_src, d_index[key]))

            if master_file and donors_for_ep:
                status = "ready"
                msg = f"Prêt ({len(donors_for_ep)} donneur{'s' if len(donors_for_ep) > 1 else ''})"
            elif not master_file:
                status = "partial"
                msg = "Fichier master manquant"
            else:
                status = "partial"
                msg = "Donneur manquant"

            episodes.append(
                MatrixEpisode(
                    season=season,
                    episode=ep,
                    master_file=master_file,
                    donor_files=donors_for_ep,
                    status=status,
                    status_message=msg,
                )
            )

        return episodes

    def _scan_by_fuzzy(self, master_src: MatrixSource, donor_srcs: list[MatrixSource]) -> list[MatrixEpisode]:
        """Mode 2 : Appariement intelligent par similarité de titre et année (films / collections)."""
        master_files = master_src.discover_all_files()
        donors_files_by_src: list[tuple[MatrixSource, list[Path]]] = [
            (src, src.discover_all_files()) for src in donor_srcs
        ]

        if not master_files and not any(files for _, files in donors_files_by_src):
            return []

        # Association pour chaque source donneuse indépendamment
        # master_idx -> list of (donor_src, donor_path)
        matched_donors: dict[int, list[tuple[MatrixSource, Path]]] = {i: [] for i in range(len(master_files))}
        unused_donors_by_src: dict[MatrixSource, list[Path]] = {}

        for d_src, d_files in donors_files_by_src:
            if not d_files:
                continue

            scores: list[tuple[float, int, int]] = []
            for m_idx, m_path in enumerate(master_files):
                for d_idx, d_path in enumerate(d_files):
                    score = calculate_title_similarity(m_path.name, d_path.name)
                    scores.append((score, m_idx, d_idx))

            scores.sort(key=lambda item: item[0], reverse=True)
            used_m: set[int] = set()
            used_d: set[int] = set()

            threshold = 0.15 if (len(master_files) == 1 and len(d_files) == 1) else 0.30
            for score, m_idx, d_idx in scores:
                if m_idx not in used_m and d_idx not in used_d:
                    if score >= threshold:
                        used_m.add(m_idx)
                        used_d.add(d_idx)
                        matched_donors[m_idx].append((d_src, d_files[d_idx]))

            unused_d = [d_files[d_idx] for d_idx in range(len(d_files)) if d_idx not in used_d]
            if unused_d:
                unused_donors_by_src[d_src] = unused_d

        episodes: list[MatrixEpisode] = []

        # 1. Éléments avec master
        for m_idx, m_path in enumerate(master_files):
            donors_for_ep = matched_donors.get(m_idx, [])
            if donors_for_ep:
                status = "ready"
                msg = f"Prêt ({len(donors_for_ep)} donneur{'s' if len(donors_for_ep) > 1 else ''})"
            else:
                status = "partial"
                msg = "Donneur manquant"

            parsed = parse_episode_key(m_path)
            season = parsed[0] if parsed else 0
            ep_num = parsed[1] if parsed else 0

            episodes.append(
                MatrixEpisode(
                    season=season,
                    episode=ep_num,
                    item_key=m_path.stem,
                    master_file=m_path,
                    donor_files=donors_for_ep,
                    status=status,
                    status_message=msg,
                )
            )

        # 2. Donneurs orphelins (fichiers donneurs sans master correspondant)
        for d_src, u_files in unused_donors_by_src.items():
            for d_path in u_files:
                parsed = parse_episode_key(d_path)
                season = parsed[0] if parsed else 0
                ep_num = parsed[1] if parsed else 0
                episodes.append(
                    MatrixEpisode(
                        season=season,
                        episode=ep_num,
                        item_key=d_path.stem,
                        master_file=None,
                        donor_files=[(d_src, d_path)],
                        status="partial",
                        status_message="Fichier master manquant",
                    )
                )

        return episodes

    def _scan_by_order(self, master_src: MatrixSource, donor_srcs: list[MatrixSource]) -> list[MatrixEpisode]:
        """Mode 3 : Appariement séquentiel 1-à-1 selon l'ordre naturel des fichiers."""
        master_files = master_src.discover_all_files()
        donors_files_by_src: list[tuple[MatrixSource, list[Path]]] = [
            (src, src.discover_all_files()) for src in donor_srcs
        ]

        max_len = len(master_files)
        for _, d_files in donors_files_by_src:
            max_len = max(max_len, len(d_files))

        if max_len == 0:
            return []

        episodes: list[MatrixEpisode] = []
        for i in range(max_len):
            m_path = master_files[i] if i < len(master_files) else None
            donors_for_ep: list[tuple[MatrixSource, Path]] = []
            for d_src, d_files in donors_files_by_src:
                if i < len(d_files):
                    donors_for_ep.append((d_src, d_files[i]))

            if m_path and donors_for_ep:
                status = "ready"
                msg = f"Prêt ({len(donors_for_ep)} donneur{'s' if len(donors_for_ep) > 1 else ''})"
            elif not m_path:
                status = "partial"
                msg = "Fichier master manquant"
            else:
                status = "partial"
                msg = "Donneur manquant"

            parsed = parse_episode_key(m_path) if m_path else (parse_episode_key(donors_for_ep[0][1]) if donors_for_ep else None)
            season = parsed[0] if parsed else 0
            ep_num = parsed[1] if parsed else 0
            item_key = m_path.stem if m_path else (donors_for_ep[0][1].stem if donors_for_ep else f"Item {i + 1}")

            episodes.append(
                MatrixEpisode(
                    season=season,
                    episode=ep_num,
                    item_key=item_key,
                    master_file=m_path,
                    donor_files=donors_for_ep,
                    status=status,
                    status_message=msg,
                )
            )

        return episodes

    def _scan_manual(self, master_src: MatrixSource, donor_srcs: list[MatrixSource]) -> list[MatrixEpisode]:
        """Mode 4 : Plan personnalisé - initialisé par similarité ou ordre pour être ajusté manuellement."""
        episodes = self._scan_by_fuzzy(master_src, donor_srcs)
        if not episodes:
            episodes = self._scan_by_order(master_src, donor_srcs)
        return episodes


def _extract_source_video_fps(source_input: SourceInput) -> str | float | None:
    for track in source_input.tracks:
        if track.track_type == "video":
            if getattr(track, "frame_rate", ""):
                return track.frame_rate
            if track.display_info:
                match = re.search(r"([\d\.]+)\s*fps", track.display_info, re.I)
                if match:
                    return match.group(1)
    return None


def _resolve_cadence_method(reference, donor, calibration: SyncCalibration, ffmpeg_bin, ffprobe_bin,
                            cancel_event, logger, name: str) -> SyncCalibration:
    """Méthode « auto » d'une conversion de cadence réglée sans mesure : tranchée par la hauteur
    des pistes, sinon atempo."""
    from core.workflows.audio_sync import AudioSyncError
    from core.workflows.audio_sync_scan import AudioSyncScanner

    try:
        return AudioSyncScanner(ffmpeg_bin, ffprobe_bin, cancel_event=cancel_event).resolve_cadence_method(
            reference, donor, calibration, log=lambda msg: logger.emit("info", f"[{name}] {msg}"),
        )
    except (AudioSyncError, KeyError, ValueError) as exc:
        if cancel_event is not None and cancel_event.is_set():
            raise
        logger.emit("warning", f"[{name}] Analyse de hauteur impossible ({exc}) : méthode 'atempo'.")
        return replace(calibration, cadence_audio_method="atempo", cadence_method_auto=True)


def _plan_calibrations(config: RemuxConfig) -> dict[str, SyncCalibration]:
    calibrations: dict[str, SyncCalibration] = {}
    for key, payload in config.sync_calibrations.items():
        try:
            calibrations[key] = SyncCalibration.from_dict(payload)
        except ValueError:
            continue
    return calibrations


def plan_needs_cadence_method(config: RemuxConfig) -> bool:
    """Le plan porte une conversion de cadence dont la méthode « auto » n'est pas tranchée."""
    return any(calibration.cadence_method_undecided for calibration in _plan_calibrations(config).values())


def resolve_plan_cadence_methods(config: RemuxConfig, ffmpeg_bin, ffprobe_bin, cancel_event, logger,
                                 name: str) -> dict[str, SyncCalibration]:
    """Méthodes « auto » non tranchées du plan (studio fermé avant son analyse), par source donneuse :
    hauteur du donneur (piste de la langue du master) face à l'audio du master, sinon atempo.
    Retourne les calibrations à remplacer."""
    from core.workflows.audio_sync import AudioSyncTrack

    master = config.sources[0]
    ref_audio = next((t for t in master.tracks if t.track_type == "audio" and t.enabled), None) \
        or next((t for t in master.tracks if t.track_type == "audio"), None)
    language = _language_key(ref_audio.language) if ref_audio else ""
    resolved: dict[str, SyncCalibration] = {}
    for key, calibration in _plan_calibrations(config).items():
        if not calibration.cadence_method_undecided or not key.isdigit() or not 0 < int(key) < len(config.sources):
            continue
        donor = config.sources[int(key)]
        donor_audio = next((
            t for t in donor.tracks if t.track_type == "audio" and language and _language_key(t.language) == language
        ), None) or next((t for t in donor.tracks if t.track_type == "audio" and t.enabled), None)
        if ref_audio is None or donor_audio is None:
            logger.emit("warning", f"[{name}] Analyse de hauteur impossible (piste audio absente) : méthode 'atempo'.")
            resolved[key] = replace(calibration, cadence_audio_method="atempo", cadence_method_auto=True)
            continue
        resolved[key] = _resolve_cadence_method(
            AudioSyncTrack(master.path, ref_audio.mkv_tid), AudioSyncTrack(donor.path, donor_audio.mkv_tid),
            calibration, ffmpeg_bin, ffprobe_bin, cancel_event, logger, name,
        )
    return resolved


@dataclass
class HybridPlanSync:
    """État de synchro d'un plan Hybrid : calibrations **de source** (donneurs) et synchros **propres** de pistes
    (identité ``(source, entry_id)`` → calibration, provenance), 0 ms comprise. Conservé avec le plan
    (``RemuxConfig.hybrid_sync``, empreinte de sa projection) : le plan est toujours reconstruit depuis cet état
    (``project_plan_sync``), jamais relu depuis sa propre projection ni édité pas à pas."""

    mode: str
    sources: dict[int, SyncCalibration] = field(default_factory=dict)
    tracks: dict[tuple[int, str], tuple[SyncCalibration, str]] = field(default_factory=dict)
    projection: tuple | None = field(default=None, repr=False, compare=False)

    def copy(self) -> HybridPlanSync:
        """Copie modifiable (l'état conservé est partagé par les copies superficielles du plan)."""
        return HybridPlanSync(self.mode, dict(self.sources), dict(self.tracks))


def _sync_fingerprint(config: RemuxConfig) -> tuple:
    """Empreinte des champs de synchro du plan : l'état conservé ne vaut que s'ils n'ont pas changé depuis."""
    import json

    return (config.sync_mode, config.sync_subtitles, json.dumps(config.sync_calibrations, sort_keys=True),
            tuple((index, track.entry_id, track.time_shift_ms, json.dumps(track.sync_calibration, sort_keys=True),
                   track.sync_own) for index, source in enumerate(config.sources) for track in source.tracks))


def _output_positions(config: RemuxConfig) -> dict[tuple[int, str], dict[str, Any]]:
    """Position de sortie de chaque piste audio et sous-titre du plan, lue par la route elle-même
    (``output_position``)."""
    current = position_config(config)
    return {(index, track.entry_id): output_position(current, track, index).to_dict()
            for index, source in enumerate(config.sources) for track in source.tracks
            if track.track_type in {"audio", "subtitle"}}


def _derive_plan_sync(config: RemuxConfig) -> HybridPlanSync:
    """État lu dans un plan qui n'en porte pas (``_derive_plan_sync_rules``), vérifié par sa projection : toute
    piste que la projection placerait ailleurs (miroir physique alimenté par une piste devenue héritière, autre
    donneur, piste absente, synchro propre dont les champs divergent…) est fixée à sa position actuelle, jusqu'à ce
    que la projection ne déplace plus rien. Piste non marquée ainsi fixée : synchro propre **sans** marqueur
    (règle historique : calibration de piste prioritaire), jamais ``user`` — une mesure sur un sous-titre la recale
    toujours ; piste déjà propre : sa provenance est gardée."""
    from core.workflows.sync_links import same_applied_sync

    plan = _derive_plan_sync_rules(config)
    before = _output_positions(config)
    for _ in range(len(before) + 1):
        trial = copy.deepcopy(replace(config, hybrid_sync=None))
        project_plan_sync(trial, plan)
        after = _output_positions(trial)
        changed = [key for key, position in before.items()
                   if key not in after or not same_applied_sync(SyncCalibration.from_dict(after[key]),
                                                                SyncCalibration.from_dict(position))]
        if not changed:
            break
        for key in changed:
            provenance = plan.tracks[key][1] if key in plan.tracks else ""
            plan.tracks[key] = (SyncCalibration.from_dict(before[key]), provenance)
    return plan


def _derive_plan_sync_rules(config: RemuxConfig) -> HybridPlanSync:
    """État lu dans un plan qui n'en porte pas (préparation, plan modifié hors de cet état) : calibration de chaque
    source (la sienne si le plan en porte une ; sinon décalage le plus courant de ses pistes héritières qui le
    portent, activées d'abord ; en physique, celui de l'audio, que suivent les sous-titres en miroir) ; synchros
    propres marquées ; pistes héritières non marquées placées autrement par le muxage (calibration de piste
    différente de celle de la source, décalage différent) → synchro propre, position conservée."""
    from collections import Counter

    plan = HybridPlanSync(config.sync_mode)
    mapped_in = _mapped_tracks(config)
    for index, source in enumerate(config.sources):
        def mapped(track: TrackEntry, source: SourceInput = source) -> bool:
            return mapped_in(source, track)

        payload = config.sync_calibrations.get(str(index))
        source_calibration: SyncCalibration | None = None
        if payload is not None:
            try:
                source_calibration = SyncCalibration.from_dict(payload)
            except ValueError:
                payload = None
        heirs = [track for track in source.tracks if inherits_source_sync(track, config.sync_subtitles)]
        # Sous-titres placés par le miroir de la préparation physique : ils suivent la source sans en porter le
        # décalage (ni vote, ni synchro propre).
        mirrored = [track for track in heirs
                    if follows_physical_mirror(track, config.sync_mode, config.sync_subtitles)]
        if source_calibration is None:
            shifted_heirs = [track for track in heirs if track.sync_calibration is None
                             and not any(track is other for other in mirrored)]
            # Pistes de sortie seules (une piste absente ne place rien) ; toutes si aucune piste de la source n'est
            # muxée. Les autres gardent leur décalage comme synchro propre.
            pool = ([track for track in shifted_heirs if mapped(track)]
                    if any(mapped(track) for track in source.tracks) else shifted_heirs)
            common = Counter(int(track.time_shift_ms or 0) for track in pool).most_common(1)
            if common and common[0][0]:
                source_calibration = SyncCalibration.linear(common[0][0])
        if source_calibration is not None:
            plan.sources[index] = source_calibration
        for track in source.tracks:
            if track.sync_own:
                calibration = (SyncCalibration.from_dict(track.sync_calibration) if track.sync_calibration is not None
                               else SyncCalibration.linear(int(track.time_shift_ms or 0)))
                plan.tracks[(index, track.entry_id)] = (calibration, track.sync_own)
                continue
            if not any(track is heir for heir in heirs) or any(track is other for other in mirrored):
                continue
            # Non marquée : la synchro propre lue garde l'absence de marqueur (règle historique, jamais `user`).
            if track.sync_calibration is not None:
                if payload is None or track.sync_calibration != payload:
                    plan.tracks[(index, track.entry_id)] = (SyncCalibration.from_dict(track.sync_calibration), "")
            elif payload is None:
                shift = int(track.time_shift_ms or 0)
                if shift != (round(source_calibration.segments[0].shift_ms) if source_calibration else 0):
                    plan.tracks[(index, track.entry_id)] = (SyncCalibration.linear(shift), "")
    return plan


def _mapped_tracks(config: RemuxConfig) -> Callable[[SourceInput, TrackEntry], bool]:
    """Pistes de sortie du plan, résolues par le muxage lui-même (``resolve_mapped_tracks`` : identifiants de ligne
    ou couples source / piste) ; sans ordre, les pistes activées (ordre de la matrice)."""
    if config.track_order:
        from core.workflows.remux_mapping import resolve_mapped_tracks
        from core.workflows.remux_models import RemuxError

        try:
            # Identifiants de ligne : le muxage conteneur rend une copie des pistes qu'il décale.
            mapped = {(item.source_file_index, item.track.entry_id) for item in resolve_mapped_tracks(config)}
        except RemuxError:
            mapped = None
        if mapped is not None:
            return lambda source, track: (source.file_index, track.entry_id) in mapped
    return lambda _source, track: bool(track.enabled)


def plan_track_is_own(config: RemuxConfig, source_index: int, track: TrackEntry) -> bool:
    """Piste à synchro propre dans l'état du plan (marquée, ou historique placée autrement que sa source)."""
    return (source_index, track.entry_id) in plan_sync_of(config).tracks


def plan_sync_of(config: RemuxConfig) -> HybridPlanSync:
    """État de synchro d'un plan (copie modifiable) : celui conservé avec le plan si ses champs de synchro n'ont pas
    changé depuis sa projection, sinon lu dans le plan (``_derive_plan_sync``)."""
    stored = config.hybrid_sync
    if isinstance(stored, HybridPlanSync) and stored.projection == _sync_fingerprint(config):
        return stored.copy()
    return _derive_plan_sync(config)


def project_plan_sync(config: RemuxConfig, plan: HybridPlanSync) -> None:
    """Reconstruit tous les champs de synchro du plan depuis ``plan`` (conservé avec lui) : pistes héritières
    d'abord (calibration de leur source), synchros propres ensuite. Mode du plan : celui de l'état (une synchro de
    source à coupures, cadence ou hauteur l'a rendu physique en l'enregistrant) ; en conteneur, une calibration de
    source déjà à coupures (job importé) reste celle du plan et ses pistes ne sont pas réécrites."""
    mode = plan.mode
    config.sync_mode = mode
    physical = mode == "physical"
    config.sync_calibrations = {str(index): calibration.to_dict() for index, calibration in plan.sources.items()
                                if physical or not is_linear(calibration)}
    for index, source in enumerate(config.sources):
        calibration = plan.sources.get(index)
        for track in source.tracks:
            own = plan.tracks.get((index, track.entry_id))
            if own is not None:
                own_track_payload(track, own[0], own[1])
                continue
            track.sync_own = ""
            if not inherits_source_sync(track, config.sync_subtitles):
                continue
            if not physical and calibration is not None and not is_linear(calibration):
                continue  # calibration du plan (réécrite par le backend) : champs de la piste inchangés
            if physical and calibration is not None and not (
                    sync_rewrite_forced_offset(track) and effective_calibration(calibration, track.track_type) is None):
                # Calibration complète de la source (hauteur comprise) : projetée sur la piste à la lecture.
                track.time_shift_ms, track.sync_calibration = 0, calibration.to_dict()
            else:
                # Conteneur, ou piste en mode « offset » sans coupure ni cadence (la préparation physique ne lit
                # alors que son décalage) : décalage constant.
                track.sync_calibration = None
                track.time_shift_ms = round(calibration.segments[0].shift_ms) if calibration is not None else 0
    stored = plan.copy()
    stored.projection = _sync_fingerprint(config)
    config.hybrid_sync = stored


def saved_plan_sync(config: RemuxConfig) -> tuple:
    """Synchro du plan telle quelle (état conservé, champs projetés), à rendre par :func:`restore_plan_sync`."""
    return (config.sync_mode, dict(config.sync_calibrations), config.hybrid_sync,
            {(index, track.entry_id): (track.time_shift_ms, track.sync_calibration, track.sync_own)
             for index, source in enumerate(config.sources) for track in source.tracks})


def restore_plan_sync(config: RemuxConfig, saved: tuple) -> None:
    """Synchro enregistrée par :func:`saved_plan_sync` rendue au plan ; pistes ajoutées depuis : inchangées."""
    config.sync_mode, calibrations, config.hybrid_sync, tracks = saved
    config.sync_calibrations = dict(calibrations)
    for index, source in enumerate(config.sources):
        for track in source.tracks:
            if (fields := tracks.get((index, track.entry_id))) is not None:
                track.time_shift_ms, track.sync_calibration, track.sync_own = fields


def store_plan_calibration(config: RemuxConfig, source_index: int, calibration: SyncCalibration) -> None:
    """Synchro d'une source donneuse du plan : réécriture physique (calibration de la source et de ses pistes)
    ou décalage conteneur de ses pistes audio (et sous-titres en miroir) ; synchros propres conservées."""
    plan = plan_sync_of(config)
    plan.sources[source_index] = calibration
    if calibration.changes_timeline or calibration.converts_audio:
        plan.mode = "physical"  # coupures, cadence ou hauteur : seule la réécriture physique les applique
    project_plan_sync(config, plan)


def store_plan_track_calibration(config: RemuxConfig, source_index: int, track: TrackEntry,
                                 calibration: SyncCalibration, provenance: str = SYNC_OWN_USER) -> None:
    """Synchro propre d'une piste du plan (studio, mesure) : sa source et les autres pistes ne bougent pas."""
    plan = plan_sync_of(config)
    plan.tracks[(source_index, track.entry_id)] = (calibration.for_track(track.track_type), provenance)
    project_plan_sync(config, plan)


def store_plan_measurement(config: RemuxConfig, source_index: int, measured: MeasuredSync,
                           warn: Callable[[str], None] = lambda _message: None) -> None:
    """Mesure appliquée au plan selon sa nature : audio → calibration de la source ; sous-titre → synchros propres
    des sous-titres de la source (``apply_subtitle_measurement``) ajoutées à l'état, calibrations des sources et
    autres pistes inchangées."""
    if not measured.on_subtitle:
        store_plan_calibration(config, source_index, measured.calibration)
        return
    source = config.sources[source_index]
    # Positions de sortie lues sur le plan tel qu'il sera muxé, par la route elle-même, avant toute projection.
    current = position_config(config)
    positions = {id(track): output_position(current, track, source_index)
                 for track in source.tracks if track.track_type == "subtitle"}
    plan = plan_sync_of(config)
    project_plan_sync(config, plan)
    apply_subtitle_measurement(measured, source.tracks, position=lambda track: positions[id(track)], warn=warn,
                               source_name=source.path.name)
    for track in source.tracks:  # champs = état projeté, sauf les pistes que la mesure vient de régler
        if track.track_type == "subtitle" and track.sync_own:
            calibration = (SyncCalibration.from_dict(track.sync_calibration) if track.sync_calibration is not None
                           else SyncCalibration.linear(int(track.time_shift_ms or 0)))
            plan.tracks[(source_index, track.entry_id)] = (calibration, track.sync_own)
    project_plan_sync(config, plan)


def _language_key(language: str | None) -> str:
    """Ramène les codes ISO et BCP 47 à leur langue de base."""
    return language_key(language)


def _language_selected(language: str | None, expected: list[str]) -> bool:
    """Respecte une région explicite ; accepte les recettes ISO 639 sans région."""
    actual = (language or "").strip().casefold()
    actual_key = _language_key(actual)
    if not actual_key:
        return False
    for wanted in expected:
        wanted = wanted.strip().casefold()
        if _language_key(wanted) != actual_key:
            continue
        if "-" in wanted and "-" in actual and wanted != actual:
            continue
        return True
    return False


def _select_matrix_tracks(
    sources: list[SourceInput], episode: MatrixEpisode, recipe: HybridRecipe, *, has_profile: bool,
) -> set[str]:
    """Coche les pistes retenues ; renvoie les pistes candidates seulement pour cloner une variante du témoin."""
    if recipe.witness_variants and not has_profile:
        raise ValueError(
            f"Le modèle témoin contient {recipe.witness_variants} variante(s) audio : seul un profil décisionnel "
            "peut les recréer sur chaque épisode (le modèle ne retient que les pistes du fichier)."
        )
    variant_only: set[str] = set()
    if recipe.track_choices is not None:
        remaining = set(recipe.track_choices)
        variant_sources = set(recipe.variant_source_choices)
        source_ids = ["master", *(source.source_id for source, _ in episode.donor_files)]
        for source_id, source in zip(source_ids, sources):
            # Utiliser les métadonnées d'origine : un profil peut renommer une piste.
            all_choices = witness_track_choices(source_id, [replace(t, enabled=True) for t in source.tracks if not t.is_new])
            originals = iter(all_choices)
            for track in source.tracks:
                choice = next(originals) if not track.is_new else None
                track.enabled = choice in remaining
                if choice is not None and track.enabled:
                    variant_sources.discard(choice)  # recochée dans le modèle : piste retenue, plus seulement source
                if choice is not None and not track.enabled and choice in variant_sources:
                    track.enabled = True  # candidate du profil pour cloner la variante, décochée ensuite
                    variant_sources.remove(choice)
                    variant_only.add(track.entry_id)
                    continue
                if choice is not None and track.enabled:
                    remaining.remove(choice)
                    for name, value in recipe.track_overrides.get(choice, {}).items():
                        setattr(track, name, value)
        remaining |= variant_sources
        if remaining:
            descriptions = ", ".join(f"{c.source_id}/{c.track_type}/{c.language}/{c.title}" for c in sorted(remaining, key=repr))
            raise ValueError(f"Pistes du modèle témoin introuvables pour {episode.display_name} : {descriptions}")
        return variant_only

    master_source = sources[0]
    master_has_preferred_audio = any(
        t.track_type == "audio" and _language_selected(t.language, recipe.keep_master_audio_langs)
        for t in master_source.tracks
    )
    for track in master_source.tracks:
        if track.track_type == "video":
            track.enabled = recipe.keep_master_video
        elif track.track_type == "audio" and not has_profile:
            track.enabled = bool(recipe.keep_master_audio_langs) and (
                _language_selected(track.language, recipe.keep_master_audio_langs) or not master_has_preferred_audio
            )
        elif track.track_type == "subtitle" and not has_profile:
            track.enabled = not _language_selected(track.language, recipe.donor_sub_langs)
        elif has_profile and track.track_type in {"audio", "subtitle"}:
            track.enabled = True

    for donor_source in sources[1:]:
        donor_has_preferred_audio = any(
            t.track_type == "audio" and _language_selected(t.language, recipe.donor_audio_langs)
            for t in donor_source.tracks
        )

        for track in donor_source.tracks:
            if track.track_type == "video":
                track.enabled = False
            elif track.track_type == "audio" and not has_profile:
                track.enabled = bool(recipe.donor_audio_langs) and (
                    _language_selected(track.language, recipe.donor_audio_langs) or not donor_has_preferred_audio
                )
            elif track.track_type == "subtitle" and not has_profile:
                track.enabled = _language_selected(track.language, recipe.donor_sub_langs)
            elif has_profile and track.track_type in {"audio", "subtitle"}:
                track.enabled = True
    return variant_only


class SyncUnavailableError(ValueError):
    """Synchro automatique impossible pour un ou plusieurs donneurs (aucune paire de référence entre master et
    donneur, quels que soient les analyseurs) : épisode refusé, jamais traité avec un décalage nul (décision DB)."""

    def __init__(self, episode: str, donors: list[tuple[int, str]]) -> None:
        self.episode = episode
        self.donors = tuple(donors)
        detail = " ; ".join(translate_text("donneur n° {index} : {reason}", index=index, reason=reason)
                            for index, reason in self.donors)
        super().__init__(translate_text("Synchro impossible ({detail}) : épisode non traité.", detail=detail))


def _sync_unavailable_reason(ref_audio: Any, ref_sub: Any, sync_audio: Any, target_sub: Any,
                             bitmap_only: bool = False) -> str | None:
    """Motif structurel d'une synchro automatique impossible, ``None`` si une paire de référence existe : audio
    master ↔ audio donneur, sinon sous-titre ou audio master ↔ sous-titre donneur. ``bitmap_only`` : le donneur
    n'apporte que des sous-titres non mesurables (image hors PGS / VobSub)."""
    if sync_audio is not None and ref_audio is not None:
        return None
    if target_sub is not None and (ref_sub is not None or ref_audio is not None):
        return None
    if bitmap_only and sync_audio is None:
        return translate_text(NOT_ELIGIBLE_MESSAGE)
    if sync_audio is not None:
        return translate_text("aucune piste audio du master pour caler l'audio du donneur")
    return translate_text("ni sous-titre ni audio du master pour caler les sous-titres du donneur")


def prepare_matrix_episode(
    episode: MatrixEpisode,
    recipe: HybridRecipe,
    output_dir: Path | str,
    config: Any,
    options: Any,
    logger: Any,
    detect_cuts: bool = True,
    drift_threshold_ms: int = 25,
    *,
    calibrate: bool = True,
    cache: PreparationCache | None = None,
    ocr: Any = None,
) -> tuple[RemuxConfig, SyncCalibration | None]:
    """Plan d'un épisode (voir :func:`_prepare_matrix_episode`) ; ``ocr`` : session OCR partagée par la saison,
    sinon une session propre à l'épisode, libérée à sa fin."""
    from core.ocr.engine import ocr_session

    own = ocr_session("auto", enabled=bool(getattr(config, "ocr_enabled", True))) if ocr is None else None
    try:
        return _prepare_matrix_episode(episode, recipe, output_dir, config, options, logger, detect_cuts,
                                       drift_threshold_ms, calibrate=calibrate, cache=cache, ocr=ocr or own)
    finally:
        if own is not None:
            own.close()


def _prepare_matrix_episode(
    episode: MatrixEpisode,
    recipe: HybridRecipe,
    output_dir: Path | str,
    config: Any,
    options: Any,
    logger: Any,
    detect_cuts: bool = True,
    drift_threshold_ms: int = 25,
    *,
    calibrate: bool = True,
    cache: PreparationCache | None = None,
    ocr: Any = None,
) -> tuple[RemuxConfig, SyncCalibration | None]:
    """Construit le plan ; calibrate=False diffère la synchro automatique de la GUI, et l'analyse
    de hauteur d'un décalage manuel à cadence (tranchée avant traitement : `resolve_plan_cadence_methods`).

    ``cache`` (session) évite de relire inspections, sous-titres et réponses
    TMDB déjà obtenus ; la durée de chaque étape est consignée au journal.
    """
    from core.jobs.remux_config import build_remux_config
    from core.jobs.options import CommonOptions
    from core.workflows.audio_sync import AudioSyncTrack
    from core.workflows.audio_sync_scan import AudioSyncScanner, coherent_sync_accepted, quick_check_enabled
    from core.subtitles.match import CadenceOptions
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner, SubtitleTrackInfo, measurement_warnings

    started = time.perf_counter()
    context = PreparationContext(cache=cache, cancel_event=getattr(options, "cancel_event", None))

    if not episode.master_file:
        raise ValueError(f"Épisode {episode.display_name} sans fichier master.")
    if not episode.donor_files:
        raise ValueError(f"Épisode {episode.display_name} sans donneur.")
    if recipe.sync_strategy not in {"auto", "manual", "none"}:
        raise ValueError(f"Stratégie de synchro invalide : {recipe.sync_strategy}")
    if getattr(options, "crossfade_ms", None) is not None:
        recipe = replace(recipe, crossfade_ms=options.crossfade_ms)

    outdir = Path(output_dir).expanduser().resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    out_name = default_matrix_output_name(episode.master_file, recipe.output_tag)
    output_path = outdir / out_name

    source_paths = [str(episode.master_file)] + [str(path) for _, path in episode.donor_files]
    job_payload = {
        "sources": source_paths,
        "output": str(output_path),
        "mux_backend": "native",
        "sync_mode": recipe.sync_mode,
        "sync_subtitles": recipe.sync_subtitles,
        "crossfade_ms": recipe.crossfade_ms,
        "clean_nfo": options.clean_nfo if getattr(options, "clean_nfo", None) is not None else True,
        "chapters": {"source_index": 0} if recipe.keep_master_chapters else False,
        "_allow_missing_output_dir": True,
    }

    # La matrice réalise elle-même la synchro, après la sélection du témoin.
    # Éviter une première analyse implicite dans le constructeur CLI/profil.
    build_options = replace(
        CommonOptions.from_namespace(options), calibration=None, auto_sync=False, auto_sync_all=False,
        sync_mode="container" if recipe.sync_strategy == "none" else recipe.sync_mode,
        sync_subtitles="none" if recipe.sync_strategy == "none" else recipe.sync_subtitles,
        crossfade_ms=recipe.crossfade_ms,
    )
    profile_name = getattr(options, "profile", None)

    selected_ids: set[str] = set()
    variant_only_ids: set[str] = set()

    def select_tracks(sources):
        variant_only_ids.update(_select_matrix_tracks(sources, episode, recipe, has_profile=bool(profile_name)))
        selected_ids.update(t.entry_id for source in sources for t in source.tracks
                            if t.enabled and t.entry_id not in variant_only_ids)

    profile = None
    if profile_name:
        from core.jobs.profile import build_profile_remux_config, load_decision_profile
        snapshot = getattr(options, "profile_snapshot", None)
        profile = copy.deepcopy(snapshot if snapshot is not None else load_decision_profile(
            profile_name, config, base_dir=getattr(options, "base_dir", Path())))
        profile.pop("auto_sync", None)
        profile.pop("sync", None)
        remux_config, report = build_profile_remux_config(
            profile, cli_inputs=source_paths, cli_output=str(output_path),
            config=config, options=build_options, logger=logger, preview=True,
            metadata_job=job_payload, select_tracks=select_tracks, context=context,
        )
        if variant_only_ids:
            # Pistes décochées du témoin, candidates pour cloner leur variante : jamais sorties.
            for source in remux_config.sources:
                for track in source.tracks:
                    if track.entry_id in variant_only_ids:
                        track.enabled = False
            remux_config.track_order = [
                item for item in remux_config.track_order if len(item) < 3 or item[2] not in variant_only_ids]
        logger.emit("info", f"{episode.display_name} : profil {profile.get('name') or profile_name} appliqué "
                    f"sur les pistes candidates ({report.get('applied_rules', 0)} règles, "
                    f"{len(remux_config.track_order)} pistes finales).")
        # Une piste cochée sur le témoin que le profil écarte (aucune règle ne la retient) doit se voir.
        dropped = [(source, track) for source in remux_config.sources for track in source.tracks
                   if recipe.track_choices is not None and track.entry_id in selected_ids and not track.enabled]
        if dropped:
            logger.emit("warning", f"{episode.display_name} : piste(s) cochée(s) dans le modèle mais écartée(s) "
                        f"par le profil : " + ", ".join(
                            f"{source.path.name} #{track.mkv_tid} {track.track_type} {track.language or 'und'}"
                            + (f" « {track.title} »" if track.title else "") for source, track in dropped) + ".")
    else:
        remux_config = build_remux_config(job_payload, config, build_options, logger, select_tracks=select_tracks,
                                          context=context)
    remux_config.keep_chapters = recipe.keep_master_chapters
    remux_config.chapter_source_index = 0
    if recipe.sync_strategy == "none":
        remux_config.sync_mode = "container"
        remux_config.sync_subtitles = "none"

    master_source = remux_config.sources[0]
    ref_audio = next((t for t in master_source.tracks if t.track_type == "audio" and t.enabled), None)
    if ref_audio is None:
        ref_audio = next((t for t in master_source.tracks if t.track_type == "audio"), None)
    # Choix automatiques : sous-titres éligibles à la mesure seulement (texte, puis PGS / VobSub).
    ref_sub = first_eligible_subtitle(master_source.tracks, enabled_first=False)

    # 2. Sources 1..N : Donneurs (Audio VF, Sous-titres)
    calibrations: dict[str, SyncCalibration] = {}
    primary_calibration: SyncCalibration | None = None
    supplied_calibration = None
    if calibrate and recipe.sync_strategy == "auto" and getattr(options, "calibration", None):
        import json
        if len(episode.donor_files) != 1:
            raise ValueError("Un fichier de calibration unique nécessite un seul donneur par épisode.")
        supplied_calibration = SyncCalibration.from_dict(
            json.loads(Path(options.calibration).read_text(encoding="utf-8-sig"))
        )

    ffmpeg_bin = getattr(options, "ffmpeg", None) or config.tool_ffmpeg
    ffprobe_bin = getattr(options, "ffprobe", None) or config.tool_ffprobe
    cancel_event = getattr(options, "cancel_event", None)
    audio_scanner = AudioSyncScanner(
        ffmpeg_bin, ffprobe_bin, cancel_event=cancel_event, quick_check=quick_check_enabled(options, config),
        # Hybrid : synchro cohérente en partie non vérifiée acceptée (avertissement au journal).
        accept_coherent=coherent_sync_accepted(options),
    ) if calibrate and recipe.sync_strategy == "auto" else None
    sub_scanner = (SubtitleSyncScanner(ffmpeg_bin, ffprobe_bin, cancel_event=cancel_event, ocr=ocr)
                   if calibrate and recipe.sync_strategy == "auto" else None)

    unavailable: list[tuple[int, str]] = []
    # Mesures faites sur un sous-titre : appliquées aux seuls sous-titres du donneur, après le choix du mode.
    subtitle_measurements: list[tuple[int, MeasuredSync]] = []
    raw_measurements: list[tuple[int, SyncCalibration, TrackEntry | None, TrackEntry | None]] = []
    for donor_idx, donor_source in enumerate(remux_config.sources[1:], start=1):
        donor_calib: SyncCalibration | None = None
        measured_on_subtitle = False
        measured_reference: TrackEntry | None = None  # référence d'une mesure (relative à elle, brute)
        # Détection de cadence A (métadonnées vidéo entre master et donneur)
        cadence_mismatch = None
        cadence_auto_apply = getattr(recipe, "cadence_auto_apply", True)
        cadence_audio_method = getattr(recipe, "cadence_audio_method", "auto") or "auto"

        # Analyse automatique ou décalage manuel : tous deux suivent la conversion de cadence.
        cadence_needed = audio_scanner is not None or recipe.sync_strategy == "manual"
        m_fps = _extract_source_video_fps(master_source) if cadence_needed else None
        d_fps = _extract_source_video_fps(donor_source) if cadence_needed else None
        if m_fps and d_fps:
            from core.workflows.cadence import detect_cadence_from_metadata
            cadence_mismatch = detect_cadence_from_metadata(m_fps, d_fps)
            if cadence_mismatch:
                logger.emit(
                    "info",
                    f"[{episode.display_name}] Différence de cadence vidéo détectée (Méthode A) : {cadence_mismatch.description}"
                )

        # Calibration du donneur contre le master
        target_audio = next((t for t in donor_source.tracks if t.track_type == "audio" and t.enabled), None)
        reference_language = _language_key(ref_audio.language) if ref_audio else ""
        sync_audio = next((
            t for t in donor_source.tracks
            if t.track_type == "audio" and reference_language and _language_key(t.language) == reference_language
        ), None) or target_audio
        target_sub = first_eligible_subtitle([t for t in donor_source.tracks if t.enabled])
        # Sous-titres non mesurables seuls (aucun audio ni sous-titre éligible de sortie) : à placer quand même.
        bitmap_only = target_audio is None and target_sub is None and any(
            t.track_type == "subtitle" and t.enabled for t in donor_source.tracks)

        if recipe.sync_strategy == "manual":
            shift = int(recipe.manual_shift_ms)
            manual_cadence = cadence_mismatch if cadence_auto_apply else None
            for track in donor_source.tracks:
                track.time_shift_ms = 0
                track.sync_calibration = None
                if manual_cadence is None and track.enabled and (
                        track.track_type == "audio"
                        or (track.track_type == "subtitle" and recipe.sync_subtitles == "mirror")):
                    track.time_shift_ms = shift
            donor_calib = SyncCalibration.linear(shift)
            if manual_cadence is not None:
                # Décalage sur la chronologie convertie : la cadence impose la réécriture physique.
                donor_calib = replace(donor_calib, cadence_mismatch=manual_cadence,
                                      cadence_audio_method=cadence_audio_method,
                                      cadence_method_auto=cadence_audio_method == "auto")
                if calibrate and ref_audio and sync_audio and cadence_audio_method == "auto":
                    donor_calib = _resolve_cadence_method(
                        AudioSyncTrack(master_source.path, ref_audio.mkv_tid),
                        AudioSyncTrack(donor_source.path, sync_audio.mkv_tid),
                        donor_calib, ffmpeg_bin, ffprobe_bin, cancel_event, logger, episode.display_name,
                    )
        elif recipe.sync_strategy == "none":
            for track in donor_source.tracks:
                track.time_shift_ms = 0
                track.sync_calibration = None
        elif supplied_calibration is not None:
            donor_calib = supplied_calibration
        elif not (target_audio or target_sub or bitmap_only):
            continue
        elif calibrate and recipe.sync_strategy == "auto" and (
                reason := _sync_unavailable_reason(ref_audio, ref_sub, sync_audio, target_sub,
                                                   bitmap_only)) is not None:
            # Aucune paire de référence : jamais de décalage nul en silence (préparation sans calibration : vérifiée
            # plus tard, jamais signalée ici).
            unavailable.append((donor_idx, reason))
            continue
        elif sync_audio and ref_audio and audio_scanner is not None:
            logger.emit(
                "info",
                f"[{episode.display_name}] Synchronisation audio donneur #{donor_idx} : "
                f"master #{ref_audio.mkv_tid} ({ref_audio.language}) / "
                f"donneur #{sync_audio.mkv_tid} ({sync_audio.language})…",
            )
            with context.measure("synchro"):
                measured_reference = ref_audio
                donor_calib = audio_scanner.scan(
                    AudioSyncTrack(master_source.path, ref_audio.mkv_tid),
                    AudioSyncTrack(donor_source.path, sync_audio.mkv_tid),
                    detect_cuts=detect_cuts,
                    drift_threshold_ms=drift_threshold_ms,
                    cadence_mismatch=cadence_mismatch if cadence_auto_apply else None,
                    cadence_audio_method=cadence_audio_method,
                    acoustic_cadence=bool(cadence_auto_apply),
                    log=lambda msg: logger.emit("info", f"[{episode.display_name}] {msg}"),
                    warn=lambda msg, **fields: logger.emit("warning", f"[{episode.display_name}] {msg}", **fields),
                )
        elif target_sub and sub_scanner is not None:
            logger.emit("info", f"[{episode.display_name}] Synchronisation sous-titre donneur #{donor_idx}…")
            measured_on_subtitle = True
            # Paire sous-titre ↔ sous-titre éligibles (même langue d'abord, appariement), sinon référence audio
            # (mesure acoustique).
            reference_sub = reference_subtitle(master_source.tracks, target_sub)
            measured_reference = reference_sub or ref_audio
            if measured_reference is not None:
                with context.measure("synchro"):
                    measurement = sub_scanner.measure(
                        master_source.path, measured_reference.mkv_tid,
                        donor_source.path, target_sub.mkv_tid,
                        reference=SubtitleTrackInfo.of(reference_sub) if reference_sub is not None else None,
                        target=SubtitleTrackInfo.of(target_sub),
                        is_ref_sub=reference_sub is not None,
                        detect_cuts=detect_cuts if reference_sub is not None else False,
                        cadence=(CadenceOptions(video=cadence_mismatch,
                                                video_auto=bool(cadence_auto_apply and cadence_mismatch))
                                 if reference_sub is not None else None),
                        accept_review=coherent_sync_accepted(options),
                        log=lambda msg: logger.emit("info", f"[{episode.display_name}] {msg}"),
                        cache=context.cache, excluded=getattr(options, "excluded_cue_pairs", ()),
                    )
                for message, details in measurement_warnings(measurement):
                    logger.emit("warning", f"[{episode.display_name}] {message}", **details)
                donor_calib = measurement.calibration

        if donor_calib:
            raw_measurements.append((donor_idx, donor_calib, measured_reference,
                                     target_sub if measured_on_subtitle else None))

    if unavailable:
        raise SyncUnavailableError(episode.display_name, unavailable)

    # Cadence ou hauteur (synchro chaînée importée) : seule la réécriture les conserve ; mode décidé sur toutes les
    # mesures **avant** de les placer (la position d'une référence du master dépend du mode : miroir physique).
    # « Conversion automatique » ne porte que sur la cadence détectée, jamais sur une calibration fournie.
    if any(raw.converts_audio and on_subtitle is None for _index, raw, _reference, on_subtitle in raw_measurements):
        remux_config.sync_mode = "physical"
    for donor_idx, calibration, reference, measured_sub in raw_measurements:
        if reference is not None:
            # Mesure relative à la référence brute du master : placée sur l'axe de sortie (position de la référence,
            # réglée par un profil par exemple), dans le mode final du plan.
            calibration = compose_with_reference(calibration, remux_config, reference)
        if primary_calibration is None:
            primary_calibration = calibration
        if measured_sub is not None:
            subtitle_measurements.append((donor_idx, MeasuredSync(calibration, "subtitle", measured_sub)))
            continue
        if recipe.sync_strategy == "auto" or calibration.cadence_mismatch is not None or calibration.converts_audio:
            calibrations[str(donor_idx)] = calibration
            if calibration.converts_audio:
                remux_config.sync_mode = "physical"

    # Décider après tous les donneurs : une conversion de cadence peut imposer
    # le mode physique à l'ensemble du plan. En mode conteneur, seuls les
    # décalages des pistes sont exportés, comme dans le constructeur CLI.
    if remux_config.sync_mode == "physical":
        remux_config.sync_calibrations = {key: calibration.to_dict() for key, calibration in calibrations.items()}
    else:
        remux_config.sync_calibrations = {}
        for source_index, calibration in calibrations.items():
            if len(calibration.segments) != 1:
                raise ValueError("Le mode container ne prend pas en charge les coupures multi-segments.")
            for track in remux_config.sources[int(source_index)].tracks:
                if track.enabled and inherits_source_sync(track, recipe.sync_subtitles):
                    track.time_shift_ms = round(calibration.segments[0].shift_ms)
    for measured_index, measured in subtitle_measurements:
        store_plan_measurement(
            remux_config, measured_index, measured,
            warn=lambda message: logger.emit("warning", f"[{episode.display_name}] {message}"),
        )

    # 3. Établir l'ordre des pistes harmonisé
    final_order: list[tuple[int, int, str]] = []
    # Master Video d'abord
    for t in master_source.tracks:
        if t.track_type == "video" and t.enabled:
            final_order.append((0, t.mkv_tid, t.entry_id))

    # Donor Audio
    for d_idx, d_src in enumerate(remux_config.sources[1:], start=1):
        for t in d_src.tracks:
            if t.track_type == "audio" and t.enabled:
                final_order.append((d_idx, t.mkv_tid, t.entry_id))

    # Master Audio
    for t in master_source.tracks:
        if t.track_type == "audio" and t.enabled:
            final_order.append((0, t.mkv_tid, t.entry_id))

    # Donor Subtitles
    for d_idx, d_src in enumerate(remux_config.sources[1:], start=1):
        for t in d_src.tracks:
            if t.track_type == "subtitle" and t.enabled:
                final_order.append((d_idx, t.mkv_tid, t.entry_id))

    # Master Subtitles
    for t in master_source.tracks:
        if t.track_type == "subtitle" and t.enabled:
            final_order.append((0, t.mkv_tid, t.entry_id))

    if profile:
        # Les variantes et les pistes du modèle suivent l'ordre final du profil.
        allowed = set(final_order)
        profile_order = [item for item in remux_config.track_order if item in allowed]
        final_order = profile_order + [item for item in final_order if item not in profile_order]
    if not profile and getattr(options, "auto_forced_subs", False):
        from core.workflows.subtitle_heuristics import forced_first
        final_order = forced_first(final_order, remux_config.sources)
    remux_config.track_order = final_order
    _finalize_matrix_metadata(episode, remux_config, outdir, config, options, logger, profile, final_order, context)
    logger.emit("info", f"{episode.display_name} : plan prêt en {time.perf_counter() - started:.1f} s"
                + (f" ({context.timings.summary()})" if context.timings.values else "") + ".")
    episode.calibration = primary_calibration
    if primary_calibration:
        episode.shift_ms = primary_calibration.segments[0].shift_ms
        episode.segments_count = len(primary_calibration.segments)
        episode.confidence = primary_calibration.confidence
        episode.cadence_mismatch = primary_calibration.cadence_mismatch
    else:
        episode.shift_ms = 0.0
        episode.segments_count = 1
        episode.confidence = 1.0
        episode.cadence_mismatch = None

    return remux_config, primary_calibration


def default_matrix_output_name(source: Path, output_tag: str = "Hybrid") -> str:
    return f"{source.stem}.{output_tag}.mkv"


def matrix_output_context(
    episode: MatrixEpisode, source: Path, *, details: MediaDetails | None = None,
    tracks: list[TrackEntry] | None = None, track_order: list[tuple[int, int, str]] | None = None,
    variables: dict[str, Any] | None = None, group: str = "", output_all: bool = False,
) -> dict[str, Any]:
    """Même contexte pour l'aperçu UI et le nom réel du fichier assemblé."""
    from core.jobs.output_template import build_output_context

    output_variables = dict(variables or {})
    if group:
        output_variables["release_group"] = group
    context = build_output_context(source, details, tracks=tracks, track_order=track_order, variables=output_variables,
                                   output_all=output_all)
    title_match = re.search(r"S\d+E\d+\.(.*?)\.(?:1080p|720p|2160p|WEB|HDTV|AMZN)", source.name, re.I)
    reference_title = re.sub(r"\.(?:REPACK|PROPER)$", "", title_match.group(1), flags=re.I) if title_match else ""
    context.update(season_num=episode.season, episode_num=episode.episode, ref_episode_title=reference_title)
    # Les numéros du plan sont disponibles même sans recherche TMDB.
    if episode.season > 0 and episode.episode > 0:
        context.update(season=f"{episode.season:02d}", episode=f"{episode.episode:02d}",
                       season_episode=f"S{episode.season:02d}E{episode.episode:02d}")
    if group:
        context.update(group=group, release_group=group)
    context.update(__details__=details, __profile_variables__=variables or {})
    return context


def _finalize_matrix_metadata(
    episode: MatrixEpisode, result: RemuxConfig, outdir: Path,
    config: Any, options: Any, logger: Any, profile: dict[str, Any] | None,
    final_order: list[tuple[int, int, str]], preparation: PreparationContext | None = None,
) -> None:
    """Nommer après la sélection finale, avec une seule résolution TMDB par épisode."""
    from core.jobs.output_template import render_output_filename
    from core.jobs.remux_config import merge_tmdb_tag_overrides, resolve_tmdb_metadata
    from core.profiles.decision import profile_output_template, profile_variables

    details = None
    tmdb_id = getattr(options, "auto_tmdb", None)
    if tmdb_id is not None:
        tmdb: dict[str, Any] = {
            "enabled": True, "kind": "tv" if episode.season and episode.episode else "movie",
            "cover": not getattr(options, "no_cover", False),
        }
        if episode.season and episode.episode:
            tmdb.update(season=str(episode.season), episode=str(episode.episode))
        if tmdb_id:
            tmdb["id"] = tmdb_id
        if getattr(options, "tmdb_apikey", None):
            tmdb["api_key"] = options.tmdb_apikey
        preparation = preparation or PreparationContext()
        with preparation.measure("TMDB"):
            title, tags, cover, details = resolve_tmdb_metadata(
                {"tmdb": tmdb}, config, result.sources[0].path, logger,
                response_cache=preparation.cache.tmdb_responses if preparation.cache is not None else None,
            )
        result.file_title = title
        result.tag_overrides = merge_tmdb_tag_overrides(tags, result.tag_overrides, tmdb_wins=True)
        result.tmdb_cover = cover

    tracks = [track for source in result.sources for track in source.tracks]
    variables = profile_variables(profile or {})
    group = getattr(options, "tag", "") or ""
    context = matrix_output_context(
        episode, result.sources[0].path, details=details, tracks=tracks,
        track_order=final_order, variables=variables, group=group,
        output_all=bool(getattr(options, "output_all", False)),
    )
    context.update(__tmdb_id__=str(tmdb_id or ""), __profile__=getattr(options, "profile", "") or "")
    context.update(__profile_version__=getattr(options, "profile_version", None),
                   __profile_template__=profile_output_template(profile or {}))
    episode.naming_context = context
    # Template explicite, sinon celui du profil, sinon nom par défaut.
    template = getattr(options, "output_template", None) or profile_output_template(profile or {})
    if template:
        result.output = outdir / render_output_filename(template, context)
