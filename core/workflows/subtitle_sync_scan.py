"""Extraction, corrélation et synchronisation temporelle des pistes de sous-titres."""
from __future__ import annotations

import math
import os
import re
import subprocess
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Callable

import numpy as np

from core.bluray import analysis_input_args
from core.subprocess_utils import run_interruptible, subprocess_windows_no_window_kwargs
from core.subtitles.cue_edits import CuePlan
from core.subtitles.cues import (  # noqa: F401  (réexportés : API historique de ce module)
    IMAGE_CODECS,
    IMAGE_FILE_SUFFIXES,
    IMAGE_SUBTITLES_UNSUPPORTED,
    TEXT_FILE_SUFFIXES,
    ImageTrackError,
    SubtitleCue,
    SubtitleCueTrack,
    SubtitleSyncError,
    read_subtitle_cues,
)
from core.workflows.common.audio_timestamps import measured_axis_lead_ms
from core.workflows.subtitle_sync import parse_time, _TIMING
from core.workflows.sync_calibration import SyncCalibration, SyncSegment

if TYPE_CHECKING:
    import threading

    from core.subtitles.match import (
        CadenceOptions,
        ExcludedPairs,
        ImageSignatures,
        SubtitleComparison,
        SubtitleSyncMeasurement,
    )
    from core.ocr.engine import OcrSession
    from core.subtitles.sources import BitmapTrack
    from core.workflows.preparation_cache import PreparationCache

#: Sous-titres image recalables et appariables (PGS, VobSub).
BITMAP_SUBTITLE_CODECS = frozenset({"hdmv_pgs_subtitle", "dvd_subtitle"})


@dataclass(frozen=True)
class SubtitleTrackInfo:
    """Informations de l'inspection d'une piste de sous-titres, passées par l'appelant (aucune sonde de plus) :
    codec, langue (ISO 639-2), nombre d'éléments des statistiques (seul garant des Cues), répliques prévues en sortie
    (retouches, corrections d'une conversion : mesurées à la place de celles du fichier)."""

    codec: str | None = None
    language: str | None = None
    element_count: int | None = None
    plan: CuePlan = CuePlan()

    @classmethod
    def of(cls, track: object, *, element_count: int | None = None) -> SubtitleTrackInfo:
        """Informations d'une piste (``TrackEntry``) : codec d'origine (nom FFprobe, refus immédiat d'un sous-titre
        image), langue (éditée, sinon lue dans le fichier), nombre d'éléments de l'inspection (donné, sinon porté par
        la piste)."""
        languages = (getattr(track, "language", None), getattr(track, "physical_language", None))
        codec = str(getattr(track, "orig_codec", "") or getattr(track, "codec", "") or "").lower() or None
        if element_count is None:
            count = getattr(track, "element_count", None)
            element_count = count if isinstance(count, int) and count > 0 else None
        return cls(codec=codec, language=_known_language(*languages), element_count=element_count,
                   plan=CuePlan.of(track))


def video_cadence_options(reference_fps: str | float | Fraction | None, target_fps: str | float | Fraction | None, *,
                          auto: bool = True) -> CadenceOptions:
    """Rapports à évaluer d'après les vidéos des deux sources : conversion des vidéos (si leurs cadences diffèrent),
    prioritaire si la conversion automatique est active (``auto``), sinon simple candidat."""
    from core.subtitles.match import CadenceOptions
    from core.workflows.cadence import detect_cadence_from_metadata

    video = detect_cadence_from_metadata(reference_fps, target_fps) if reference_fps and target_fps else None
    return CadenceOptions(video=video, video_auto=bool(auto and video is not None))


class StreamSelectionError(SubtitleSyncError):
    """Sélecteur explicite inutilisable pour la mesure (flux absent, de nature inattendue, même flux des deux côtés) :
    refusé avant toute lecture (diagnostic explicite plutôt qu'un échec de FFmpeg ou une mesure sans objet)."""


class StreamProbeError(SubtitleSyncError):
    """Flux désigné que la sonde n'a pas pu établir (FFprobe en échec ou délai dépassé) : l'analyse s'arrête (échec
    d'outil, pas une requête à corriger) plutôt que de lire un flux dont ni l'existence, ni la nature, ni le codec
    ne sont connus."""


class NoEligibleStreamError(SubtitleSyncError):
    """Sélecteur omis : aucun flux du fichier ne convient (requête à corriger, jamais un échec de sonde)."""


class SameStreamError(StreamSelectionError):
    """Référence et cible désignent le même flux d'un même fichier : mesure sans objet."""


def _text_file(path: Path) -> bool:
    from core.subtitles.cues import TEXT_FILE_SUFFIXES

    return Path(path).suffix.lower() in TEXT_FILE_SUFFIXES


def _same_path(first: Path, second: Path) -> bool:
    if Path(first).resolve() == Path(second).resolve():
        return True
    try:
        return Path(first).samefile(Path(second))
    except OSError:
        return False


def same_media_file(first: Path, second: Path) -> bool:
    """Même média des deux côtés : même chemin résolu ou même fichier sur le disque (liens physiques) ; playlist
    Blu-ray : même numéro sur un même disque (principale ou copie ``BACKUP`` : libbluray ouvre le même titre depuis la
    racine, quel que soit le fichier MPLS désigné). Sans sonde."""
    from core.bluray import find_disc_root, is_bluray_playlist, playlist_id_from_path

    playlists = is_bluray_playlist(first), is_bluray_playlist(second)
    if not any(playlists):
        return _same_path(first, second)
    if not all(playlists) or playlist_id_from_path(Path(first)) != playlist_id_from_path(Path(second)):
        return False
    # Le titre est ouvert depuis la racine du disque trouvée à partir du chemin donné (jamais résolu) : un MPLS
    # partagé (lien physique ou symbolique) ne dit rien ; sans racine, même chemin écrit seulement.
    roots = find_disc_root(first), find_disc_root(second)
    if roots[0] is None or roots[1] is None:
        return os.path.normpath(os.path.abspath(first)) == os.path.normpath(os.path.abspath(second))
    return _same_path(roots[0], roots[1])


def _probed_streams(ffprobe: str, path: Path, cancel_event, cache: PreparationCache | None) -> list[dict]:
    """Flux d'un fichier (sonde partagée avec la mesure) ; fichier texte : son flux unique. Sonde impossible :
    :class:`SubtitleSyncError`."""
    from core.subtitles.cues import cached_subtitle_payload

    if _text_file(path):  # lu par les parseurs natifs (sans FFprobe) : codec de son extension
        codec = {".vtt": "webvtt", ".ass": "ass", ".ssa": "ass"}.get(Path(path).suffix.lower(), "subrip")
        return [{"index": 0, "codec_type": "subtitle", "codec_name": codec, "tags": {}}]
    payload = cached_subtitle_payload(Path(path), ffprobe, cancel_event, cache)
    items = payload.get("streams")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _stream_status(ffprobe: str, path: Path, selector: str | int, cancel_event,
                   cache: PreparationCache | None) -> tuple[str, dict | None]:
    """``("found", flux)`` ; ``("missing", None)`` : la sonde du fichier établit qu'aucun flux ne correspond (ou
    refuse le sélecteur) ; ``("ambiguous", None)`` : plusieurs flux ; ``("unknown", None)`` : sondes impossibles (la
    lecture tranche). Sonde générale en échec : sonde sélective seule (index, type et codec). Annulation propagée."""
    from core.subtitles.cues import CANONICAL_INDEX, ffprobe_stream_spec, resolve_subtitle_stream, select_stream_probe

    def cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    spec = str(selector).rstrip("?")
    try:
        items = _probed_streams(ffprobe, path, cancel_event, cache)
    except SubtitleSyncError:
        if cancelled():
            raise
        items = None
    if items is not None:
        index = resolve_subtitle_stream({"streams": items}, spec)
        if index is not None:
            item = next((entry for entry in items if str(entry.get("index")) == str(index)), None)
            return ("found", item) if item is not None else ("missing", None)
        simple = spec[2:] if spec.startswith("0:") else spec
        if re.fullmatch(rf"(s:)?{CANONICAL_INDEX}", simple):
            return "missing", None  # index ou rang de sous-titre hors des flux sondés
        ranked = re.fullmatch(rf"a:({CANONICAL_INDEX})", simple)
        if ranked:  # rang audio (défaut « 0:a:0 » des types auto / audio) : lu dans la sonde partagée
            audio = [entry for entry in items if entry.get("codec_type") == "audio"]
            rank = int(ranked.group(1))
            return ("found", audio[rank]) if rank < len(audio) else ("missing", None)
        if _text_file(path) and simple == "s":
            return "found", items[0]  # « s » / « 0:s » : le flux unique d'un fichier texte
    try:
        answered, found = select_stream_probe(Path(path), ffprobe_stream_spec(spec), ffprobe, cancel_event, cache)
    except SubtitleSyncError:
        if cancelled():
            raise
        return "unknown", None
    except Exception:
        return "unknown", None
    if len(found) > 1:
        return "ambiguous", None
    if items is None:  # sonde générale impossible : seule une réponse de FFprobe prouve l'absence du flux
        return ("found", found[0]) if found else ("missing", None) if answered else ("unknown", None)
    if not found:
        return "missing", None
    item = next((entry for entry in items if str(entry.get("index")) == str(found[0]["index"])), None)
    return ("found", item) if item is not None else ("unknown", None)


def designated_stream(ffprobe: str, path: Path, selector: str | int, *, cancel_event=None,
                      cache: PreparationCache | None = None) -> dict | None:
    """Flux désigné par un sélecteur (simple, sinon spécificateur FFmpeg résolu par la sonde, mémorisée) ; fichier
    texte : son flux unique. Flux absent, sonde impossible ou sélecteur ambigu : ``None``, annulation propagée."""
    return _stream_status(ffprobe, path, selector, cancel_event, cache)[1]


def unusable_selector(selector: str | int | None) -> str | None:
    """Motif du refus d'un sélecteur que FFmpeg lirait autrement que FFprobe, sinon ``None`` : vide, ou premier
    élément numérique non décimal canonique (« 0x8 », « 010 » : ``-map`` y lit un numéro de fichier d'entrée)."""
    from core.subtitles.cues import CANONICAL_INDEX

    if selector is None or isinstance(selector, int):
        return None
    text = str(selector).strip()
    if not text.removesuffix("?").strip():  # « ? » seul : vide une fois normalisé, jamais remplacé par le défaut
        return "Sélecteur de flux vide."
    if text.endswith("??"):
        return f"Sélecteur de flux « {text} » non pris en charge : un seul « ? » final."
    head = text.split(":", 1)[0]
    if head[:1].isdigit() and not re.fullmatch(CANONICAL_INDEX, head.rstrip("?")):
        return f"Sélecteur de flux « {text} » non pris en charge : écrire l'index en décimal (ex. « 0:8 »)."
    return None


def normalized_selector(selector: str | None) -> str | None:
    """Sélecteur tel que FFmpeg et FFprobe le lisent de la même façon : espaces et « ? » final retirés (flux
    obligatoire : absent, la mesure échoue au lieu d'être ignoré ; ``-select_streams`` refuse le « ? »), index nu
    (« 1 ») préfixé de l'entrée (« 0:1 » : ``-map 1`` désigne le fichier d'entrée 1)."""
    from core.subtitles.cues import CANONICAL_INDEX

    if selector is None:
        return None
    text = str(selector).strip().removesuffix("?")
    return f"0:{text}" if re.fullmatch(CANONICAL_INDEX, text) else text


def check_same_selectors(reference: Path, target: Path, stream_ref: str | int | None,
                         stream_target: str | int | None) -> None:
    """Refus sans sonde (:class:`SameStreamError`) d'une mesure d'un fichier face à lui-même quand elle ne peut
    porter que sur un seul flux : fichier texte (flux unique, quels que soient les sélecteurs) ou deux sélecteurs
    égaux une fois normalisés (``0:1`` = ``1?``)."""
    from core.subtitles.cues import ffprobe_stream_spec

    if not same_media_file(reference, target):
        return
    if _text_file(reference):
        raise SameStreamError("La référence et la cible désignent le même flux (fichier texte à piste unique).")
    if stream_ref is not None and stream_target is not None \
            and ffprobe_stream_spec(str(stream_ref)) == ffprobe_stream_spec(str(stream_target)):
        raise SameStreamError("La référence et la cible désignent le même flux.")


def _established_stream(ffprobe: str, path: Path, selector: str | int, cancel_event,
                        cache: PreparationCache | None) -> dict:
    """Flux unique désigné par un sélecteur, établi par la sonde ; absent ou ambigu : refus
    (:class:`StreamSelectionError`), sonde sans réponse : :class:`StreamProbeError`."""
    status, item = _stream_status(ffprobe, path, selector, cancel_event, cache)
    if status == "missing":
        raise StreamSelectionError(f"Aucun flux ne correspond à « {selector} » dans {Path(path).name}.")
    if status == "ambiguous":
        raise StreamSelectionError(f"« {selector} » désigne plusieurs flux de {Path(path).name} : précisez la piste.")
    if status != "found" or item is None:
        raise StreamProbeError(f"Flux « {selector} » de {Path(path).name} non établi : sonde FFprobe impossible.")
    return item


def _subtitle_kind(item: dict) -> str | None:
    """Nature d'un flux sondé éligible à la synchro automatique (``text``, ``image``), sinon ``None``."""
    from core.workflows.sync_ownership import subtitle_kind

    if item.get("codec_type") != "subtitle":
        return None
    return subtitle_kind(str(item.get("codec_name") or ""))


def _eligible_subtitle(item: dict) -> bool:
    """Sous-titre éligible à la synchro automatique : texte (codec de la réécriture texte), PGS ou VobSub."""
    return _subtitle_kind(item) is not None


def _eligible_in_order(items: list[dict], *, kind: str | None = "text") -> list[dict]:
    """Sous-titres éligibles, de la nature ``kind`` d'abord (texte avant image par défaut), ordre du fichier sinon."""
    return sorted((item for item in items if _eligible_subtitle(item)), key=lambda item: _subtitle_kind(item) != kind)


def _require_eligible(item: dict, path: Path) -> None:
    """Sous-titre non éligible (image hors PGS / VobSub, codec hors réécriture ou inconnu) : refus explicite."""
    from core.subtitles.cues import IMAGE_CODECS
    from core.workflows.sync_ownership import NOT_ELIGIBLE_SENTENCE

    codec = str(item.get("codec_name") or "").lower()
    if codec in IMAGE_CODECS and not _eligible_subtitle(item):
        raise StreamSelectionError(NOT_ELIGIBLE_SENTENCE)
    if not _eligible_subtitle(item):
        raise StreamSelectionError(
            f"Sous-titre « {codec or 'codec inconnu'} » ({Path(path).name}) non pris en charge par la synchro "
            "automatique.")


def subtitle_track_stream(ffprobe: str, path: Path, selector: str | None, *, cancel_event=None,
                          cache: PreparationCache | None = None) -> str:
    """Flux de sous-titres lu seul (``subtitle.cues``) : sélecteur omis → premier sous-titre éligible (texte avant
    image) ; donné → flux unique établi par la sonde, sous-titre éligible (sinon :class:`StreamSelectionError`).
    Fichier texte : son flux unique."""
    if selector is None:
        item = next(iter(_eligible_in_order(_probed_streams(ffprobe, path, cancel_event, cache))), None)
        if item is None:
            raise NoEligibleStreamError(f"Aucune piste de sous-titres (texte, PGS, VobSub) dans {Path(path).name}.")
        return f"0:{item['index']}"
    item = _established_stream(ffprobe, path, selector, cancel_event, cache)
    if item.get("codec_type") != "subtitle":
        raise StreamSelectionError(f"Flux « {selector} » de {Path(path).name} : sous-titre attendu.")
    _require_eligible(item, path)
    return selector


def check_explicit_streams(ffprobe: str, reference: Path, target: Path, stream_ref: str | int,
                           stream_target: str | int, *, explicit: tuple[bool, bool] = (True, True),
                           cancel_event=None, cache: PreparationCache | None = None) -> dict[str, dict | None]:
    """Contrôle des flux d'une mesure avant lecture (:class:`StreamSelectionError`).

    Sélecteur **donné** (``explicit``) et, même fichier des deux côtés, flux par défaut : chacun doit désigner un flux
    unique établi par la sonde — absent ou ambigu : refus ; sonde sans réponse : :class:`StreamProbeError` (jamais
    de lecture d'un flux inconnu). Sous-titre donné non éligible à la synchro automatique (image, codec hors
    réécriture texte ou inconnu) : refus. Même fichier : :func:`check_same_selectors`, puis flux distincts. Rend les
    flux établis (``ref`` / ``target`` ; absent : non contrôlé)."""
    check_same_selectors(reference, target, stream_ref, stream_target)
    same_file = same_media_file(reference, target)
    items: dict[str, dict | None] = {}
    for side, path, selector, given in (("ref", reference, stream_ref, explicit[0]),
                                        ("target", target, stream_target, explicit[1])):
        if not (given or same_file):
            continue
        item = _established_stream(ffprobe, path, selector, cancel_event, cache)
        items[side] = item
        if given and item.get("codec_type") == "subtitle":
            _require_eligible(item, path)
    if not same_file:
        return items
    ref_item, target_item = items.get("ref"), items.get("target")
    if ref_item is not None and target_item is not None and str(ref_item.get("index")) == str(target_item.get("index")):
        raise SameStreamError("La référence et la cible désignent le même flux.")
    return items


def default_sync_streams(ffprobe: str, reference: Path, target: Path, stream_ref: str | None,
                         stream_target: str | None, *, cancel_event=None,
                         cache: PreparationCache | None = None) -> tuple[str, str, str]:
    """Flux d'une mesure de sous-titres : ``(référence, cible, nature de la référence)``.

    Cible omise : premier sous-titre **éligible** (texte avant image). Référence omise : premier sous-titre éligible de
    la langue de la cible, sinon premier éligible (à langue égale, de la nature de la cible), sinon premier audio
    (mesure acoustique). Référence et cible dans le même
    fichier : jamais le même flux (:class:`SameStreamError`). Sélecteur donné : conservé tel quel, nature de la
    référence lue dans la sonde (``""`` si elle ne la désigne pas). ``cache`` : sondes partagées avec la mesure (une
    par fichier et sélecteur)."""
    from core.lang_tags import language_key
    from core.subtitles.cues import stream_language

    def streams(path: Path) -> list[dict]:
        return _probed_streams(ffprobe, path, cancel_event, cache)  # sonde impossible : refus

    def designated(path: Path, selector: str) -> dict | None:
        return designated_stream(ffprobe, path, selector, cancel_event=cancel_event, cache=cache)

    def language(path: Path, item: dict | None) -> str:
        # Langue de base (``en-US`` = ``eng``), comme les jobs et Hybrid (:func:`reference_subtitle`) ; playlist :
        # celle de la table STN, comme les lecteurs.
        return (language_key(stream_language(Path(path), item)) or "und") if item is not None else "und"

    same_file = same_media_file(reference, target)
    ref_item = designated(reference, stream_ref) if stream_ref is not None else None
    if stream_target is None:
        excluded = str(ref_item.get("index")) if same_file and ref_item is not None else None
        target_item = next((item for item in _eligible_in_order(streams(target))
                            if str(item.get("index")) != excluded), None)
        if target_item is None:
            raise NoEligibleStreamError(
                f"Aucune autre piste de sous-titres (texte, PGS, VobSub) dans {Path(target).name}."
                if excluded is not None else
                f"Aucune piste de sous-titres (texte, PGS, VobSub) dans {Path(target).name}.")
        stream_target = f"0:{target_item['index']}"
    else:
        target_item = designated(target, stream_target)
        if same_file and ref_item is not None and target_item is not None \
                and str(ref_item.get("index")) == str(target_item.get("index")):
            raise SameStreamError("La référence et la cible désignent le même flux.")
    if stream_ref is not None:
        kind = str(ref_item.get("codec_type") or "") if ref_item is not None else ""
        return stream_ref, stream_target, kind if kind in ("audio", "subtitle") else ""
    target_language = language(target, target_item)
    excluded = str(target_item.get("index")) if same_file and target_item is not None else None
    items = streams(reference)
    target_kind = _subtitle_kind(target_item) if target_item is not None else "text"
    subtitles = [item for item in _eligible_in_order(items, kind=target_kind or "text")
                 if str(item.get("index")) != excluded]
    found = (next((item for item in subtitles
                   if target_language != "und" and language(reference, item) == target_language), None)
             or next(iter(subtitles), None))
    if found is not None:
        return f"0:{found['index']}", stream_target, "subtitle"
    audio = next((item for item in items if item.get("codec_type") == "audio"), None)
    if audio is None:
        raise NoEligibleStreamError(
            f"Aucune piste de référence (sous-titres ou audio) dans {Path(reference).name}.")
    return f"0:{audio['index']}", stream_target, "audio"


def auto_sync_stream(ffprobe: str, path: Path, *, cancel_event=None, cache: PreparationCache | None = None) -> str:
    """Flux d'une analyse ``auto`` au sélecteur omis : fichier de sous-titres autonome (``.sup``, ``.idx``) → son
    premier sous-titre ; média avec audio (ou sonde impossible) → ``0:a:0`` (historique) ; sans audio → premier
    sous-titre éligible (texte avant image), sinon :class:`NoEligibleStreamError`."""
    suffix = Path(path).suffix.lower()
    if suffix in IMAGE_FILE_SUFFIXES:
        return "0:s:0"
    if suffix in TEXT_FILE_SUFFIXES:
        return "0:a:0"  # fichier texte : lu entier par la mesure, sélecteur sans effet (historique)
    try:
        items = _probed_streams(ffprobe, Path(path), cancel_event, cache)
    except SubtitleSyncError:
        if cancel_event is not None and cancel_event.is_set():
            raise
        return "0:a:0"
    if any(item.get("codec_type") == "audio" for item in items):
        return "0:a:0"
    found = next(iter(_eligible_in_order(items)), None)
    if found is None:
        raise NoEligibleStreamError(f"Aucune piste audio ni sous-titre éligible (texte, PGS, VobSub) dans "
                                    f"{Path(path).name}.")
    return f"0:{found['index']}"


def with_cadence_method(calibration: SyncCalibration, method: str | None) -> SyncCalibration:
    """Méthode audio demandée posée sur une calibration à cadence mesurée (« auto » : tranchée plus tard)."""
    if calibration.cadence_mismatch is None or not method:
        return calibration
    return replace(calibration, cadence_audio_method=method, cadence_method_auto=method == "auto")


def review_warning(measurement: SubtitleSyncMeasurement) -> tuple[str, dict]:
    """Avertissement d'une mesure acceptée malgré des jonctions à relire (CLI, jobs, Hybrid) : message listant les
    zones (axe de sortie de la mesure : chronologie de la référence mesurée, avant sa propre synchro, comme les zones
    de l'audio) et champs structurés (code ``sync_unverified``)."""
    from core.workflows.audio_sync import format_sync_ranges

    ranges = measurement.review_ranges_ms()
    message = (f"Synchro de sous-titres : {len(ranges)} jonction(s) sans position sûre ({format_sync_ranges(ranges)}). "
               "Acceptée, à vérifier dans le Synchro Studio.")
    zones = [{"start_ms": round(float(start), 1), "end_ms": round(float(stop), 1)} for start, stop in ranges]
    return message, {"code": "sync_unverified", "kind": "junctions", "zones": zones}


def measurement_warnings(measurement: SubtitleSyncMeasurement) -> list[tuple[str, dict]]:
    """Avertissements d'une mesure à journaliser (CLI, jobs, Hybrid) : jonctions à relire signalées une seule fois,
    par l'avertissement structuré de ``review_warning`` (le message court de la mesure est alors omis)."""
    from core.subtitles.match import REVIEW_JUNCTION_WARNING

    junctions = bool(measurement.review_junctions)
    warnings: list[tuple[str, dict]] = [(warning, {}) for warning in measurement.warnings
                                        if not (junctions and warning == REVIEW_JUNCTION_WARNING)]
    if junctions:
        warnings.append(review_warning(measurement))
    return warnings


class SubtitleSyncReviewRequired(SubtitleSyncError):
    """Mesure de sous-titres dont des jonctions n'ont pas de position sûre, à valider par l'utilisateur
    (refusée par un appelant qui ne la traite pas). ``calibration`` : synchro proposée ; zones à relire sur l'axe de
    sortie (``output_ranges_ms``)."""

    def __init__(self, measurement: SubtitleSyncMeasurement) -> None:
        from core.workflows.audio_sync import format_sync_ranges

        ranges = measurement.review_ranges_ms()
        super().__init__(f"Synchro de sous-titres à relire : {len(ranges)} jonction(s) sans position sûre "
                         f"({format_sync_ranges(ranges)}).")
        self.measurement = measurement
        self.calibration = measurement.calibration
        self.kind = "junctions"
        self._ranges = ranges

    def output_ranges_ms(self) -> tuple[tuple[float, float], ...]:
        return self._ranges


def _observation_end_ms(payload: dict | None) -> float | None:
    """Fin d'observation d'un état ouvert sur l'axe source : durée du média d'après la sonde (``None`` : inconnue)."""
    value = ((payload or {}).get("format") or {}).get("duration")
    try:
        duration = float(value) if value is not None else math.nan
    except (TypeError, ValueError):
        return None
    return duration * 1000.0 if math.isfinite(duration) and duration > 0 else None


def bitmap_cue_track(path: Path, bitmap: BitmapTrack, payload: dict | None = None) -> SubtitleCueTrack:
    """États d'écran d'une piste image → répliques sur l'axe source (texte vide, ``image`` = clé de l'image),
    identifiants comme ceux des pistes texte (fichier # index) ; piste vide : refus explicite."""
    from core.workflows.preparation_cache import file_identity

    identity = file_identity(Path(path))
    base_key = str(identity[0]) if identity else str(path)
    cues = bitmap.cues(track_key=f"{base_key}#{bitmap.stream_index}", observation_end_ms=_observation_end_ms(payload))
    if not cues:
        raise SubtitleSyncError(f"Aucune réplique de sous-titre trouvée dans {Path(path).name}.")
    plane = bitmap.track.states[0].plane if bitmap.track.states else None
    return SubtitleCueTrack("bitmap", bitmap.codec, bitmap.language, plane, tuple(cues), bitmap.reader,
                            tuple(bitmap.track.warnings))


class SubtitleSyncScanner:
    """Scanner de synchronisation de sous-titres (sous-titre vs sous-titre ou sous-titre vs audio)."""

    def __init__(
        self,
        ffmpeg: str = "ffmpeg",
        ffprobe: str = "ffprobe",
        *,
        cancel_event=None,
        ocr: OcrSession | None = None,
    ) -> None:
        """``ocr`` : session OCR (texte des pistes image) ; ``None`` : appariement des images par empreinte."""
        self.ffmpeg = str(ffmpeg)
        self.ffprobe = str(ffprobe)
        self.cancel_event = cancel_event
        self.ocr = ocr

    def _event(self) -> threading.Event | None:
        """Annulation sous la forme attendue par les lecteurs d'images (événement, rappel consulté)."""
        import threading

        from core.workflows.common.sync_rewrite import CallbackEvent

        if self.cancel_event is None or isinstance(self.cancel_event, threading.Event):
            return self.cancel_event
        return CallbackEvent(self.cancel_event.is_set)

    def bitmap_tracks(self, sides: list[tuple[Path, int | str | None]], cache: PreparationCache | None = None,
                      languages: list[str | None] | None = None,
                      ) -> tuple[list[SubtitleCueTrack], ImageSignatures]:
        """Pistes image (PGS, VobSub) lues par le magasin, admises ensemble, et empreintes de leurs images ; session OCR
        présente : texte reconnu ajouté aux répliques (``languages`` : langue de chaque piste, sinon celle du
        fichier)."""
        from core.subtitles.cues import cached_subtitle_payload
        from core.subtitles.sources import bitmap_signatures, load_bitmap_pair, load_bitmap_track

        event = self._event()
        if len(sides) == 2:
            loaded = list(load_bitmap_pair(sides[0], sides[1], cancel_event=event, ffmpeg=self.ffmpeg,
                                           ffprobe=self.ffprobe, cache=cache))
        else:
            loaded = [load_bitmap_track(path, stream, cancel_event=event, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe,
                                        cache=cache) for path, stream in sides]
        tracks: list[SubtitleCueTrack] = []
        signatures: dict = {}
        for number, ((path, _stream), bitmap) in enumerate(zip(sides, loaded)):
            payload = cached_subtitle_payload(Path(path), self.ffprobe, event, cache)
            track = bitmap_cue_track(Path(path), bitmap, payload)
            if self.ocr is not None:
                language = (languages[number] if languages is not None and number < len(languages) else None)
                track = self.with_ocr(track, bitmap, language or bitmap.language)
            tracks.append(track)
            signatures.update(bitmap_signatures(bitmap, cancel_event=event))
        return tracks, signatures

    def with_ocr(self, track: SubtitleCueTrack, bitmap: BitmapTrack, language: str) -> SubtitleCueTrack:
        """Répliques image complétées du texte reconnu ; moteur absent, langue sans modèle ou échec : images seules et
        avertissement (appariement par empreinte)."""
        from core.ocr.engine import OcrError, OcrUnavailable
        from core.subtitles.ocr import recognize_states, with_ocr_text

        assert self.ocr is not None
        try:
            with self.ocr.use:  # un seul appel au moteur à la fois (studio : lecture et appariement concurrents)
                texts = recognize_states(bitmap, self.ocr.engine(), language, cancel=self._cancelled)
        except OcrUnavailable as exc:
            return replace(track, warnings=(*track.warnings, f"OCR inactif ({exc.reason}) : appariement par image."))
        except OcrError as exc:
            return replace(track, warnings=(*track.warnings, f"OCR en échec ({exc}) : appariement par image."))
        return replace(track, cues=tuple(with_ocr_text(track.cues, texts)))

    def _cancelled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def preload_bitmap_pair(self, reference: tuple[Path, int | str | None], target: tuple[Path, int | str | None],
                            cache: PreparationCache | None = None) -> bool:
        """Deux pistes image lues ensemble (lectures simultanées : une passe de disque au lieu de deux sur un même
        fichier) et gardées par le magasin, où leur lecture épinglée les retrouve. Faux si elles ne peuvent être lues
        ensemble (refus du magasin, piste illisible) : chacune sera lue seule et dira son erreur."""
        from core.subtitles.sources import load_bitmap_pair

        try:
            load_bitmap_pair((Path(reference[0]), reference[1]), (Path(target[0]), target[1]),
                             cancel_event=self._event(), ffmpeg=self.ffmpeg, ffprobe=self.ffprobe, cache=cache)
        except SubtitleSyncError:
            return False
        return True

    def bitmap_cues(self, path: Path, stream: int | str | None, cache: PreparationCache | None = None, *,
                    pin: bool = False) -> tuple[SubtitleCueTrack, BitmapTrack]:
        """États d'écran d'une piste image et la piste lue (``pin`` : épinglée dans le magasin, à rendre par
        ``shared_store().unpin(piste.key)``)."""
        from core.subtitles.cues import cached_subtitle_payload
        from core.subtitles.sources import load_bitmap_track
        from core.subtitles.store import shared_store

        event = self._event()
        bitmap = load_bitmap_track(Path(path), stream, pin=pin, cancel_event=event, ffmpeg=self.ffmpeg,
                                   ffprobe=self.ffprobe, cache=cache)
        try:
            payload = cached_subtitle_payload(Path(path), self.ffprobe, event, cache)
            return bitmap_cue_track(Path(path), bitmap, payload), bitmap
        except BaseException:
            if pin and bitmap.key is not None:
                shared_store().unpin(bitmap.key)
            raise

    def is_bitmap(self, path: Path, stream: int | str | None, info: SubtitleTrackInfo | None,
                  cache: PreparationCache | None = None) -> bool:
        """Piste PGS / VobSub : codec de l'inspection, suffixe du fichier, sinon sonde (tout sélecteur : mêmes règles
        que la lecture des répliques ; omis : premier sous-titre)."""
        from core.subtitles.cues import _payload_streams, cached_subtitle_payload
        from core.subtitles.sources import stream_entry

        codec = ((info.codec if info is not None else None) or "").lower()
        if codec:
            return codec in BITMAP_SUBTITLE_CODECS
        suffix = Path(path).suffix.lower()
        if suffix in IMAGE_FILE_SUFFIXES or suffix in TEXT_FILE_SUFFIXES:
            return suffix in IMAGE_FILE_SUFFIXES
        event = self._event()
        try:
            payload = cached_subtitle_payload(Path(path), self.ffprobe, event, cache)
        except SubtitleSyncError:
            if event is not None and event.is_set():
                raise
            return False
        if stream is None:
            entry = next((item for item in _payload_streams(payload) if item.get("codec_type") == "subtitle"), None)
        else:
            entry = stream_entry(Path(path), payload, stream, self.ffprobe, event, cache)
        return str((entry or {}).get("codec_name") or "").lower() in BITMAP_SUBTITLE_CODECS

    def _run(self, command: list[str], *, timeout: float = 60.0, **kwargs) -> subprocess.CompletedProcess:
        return run_interruptible(command, timeout=timeout, error=SubtitleSyncError,
                                 stops=[(self.cancel_event, "Analyse annulée par l'utilisateur.")],
                                 timeout_message="Délai d'analyse dépassé.", **kwargs)

    @staticmethod
    def extract_cues_from_text(text: str, suffix: str = ".srt") -> list[SubtitleCue]:
        suffix = suffix.lower()
        cues: list[SubtitleCue] = []

        if suffix in {".ass", ".ssa"}:
            events = False
            fields: list[str] = []
            for line in text.splitlines():
                if line.startswith("["):
                    events = (line.strip().lower() == "[events]")
                if events and line.lower().startswith("format:"):
                    fields = [f.strip().lower() for f in line.split(":", 1)[1].split(",")]
                elif events and line.lower().startswith("dialogue:"):
                    if "start" in fields and "end" in fields:
                        values = line.split(":", 1)[1].split(",", len(fields) - 1)
                        if len(values) == len(fields):
                            try:
                                a, b = fields.index("start"), fields.index("end")
                                s_ms = parse_time(values[a])
                                e_ms = parse_time(values[b])
                                dialogue = values[-1].strip() if len(values) > 0 else ""
                                # Nettoyer les tags ASS
                                dialogue = re.sub(r"\{[^\}]*\}", "", dialogue).strip()
                                if e_ms > s_ms:
                                    cues.append(SubtitleCue(s_ms, e_ms, dialogue))
                            except (ValueError, IndexError):
                                continue
            return cues

        # Format SRT / WebVTT standard
        blocks = re.split(r"\r?\n\s*\r?\n", text.strip())
        for block in blocks:
            match = _TIMING.search(block)
            if match:
                try:
                    s_ms = parse_time(match["a"])
                    e_ms = parse_time(match["b"])
                    body = block[match.end():].strip()
                    # Retirer les tags HTML basiques (ex. <i>, </b>)
                    body = re.sub(r"<[^>]+>", "", body).strip()
                    if e_ms > s_ms:
                        cues.append(SubtitleCue(s_ms, e_ms, body))
                except (ValueError, IndexError):
                    continue
        return cues

    def extract_cues(self, source_path: Path, stream_index: int | str | None = None, *,
                     codec: str | None = None, element_count: int | None = None,
                     cache: PreparationCache | None = None,
                     warnings: list[str] | None = None,
                     instants: list[tuple[float, str]] | None = None) -> list[SubtitleCue]:
        """Répliques lues nativement (:func:`core.subtitles.cues.read_subtitle_cues`, axe source de la piste) ;
        avertissements de lecture ajoutés à ``warnings``, événements de durée nulle à ``instants``."""
        track = read_subtitle_cues(
            Path(source_path), stream_index, codec=codec, element_count=element_count, ffmpeg=self.ffmpeg,
            ffprobe=self.ffprobe, cancel_event=self.cancel_event, cache=cache, run=self._run,
        )
        if warnings is not None:
            warnings.extend(track.warnings)
        if instants is not None:
            instants.extend(track.instants)
        return list(track.cues)

    def historic_cues(self, source_path: Path, stream_index: int | str | None = None) -> list[SubtitleCue]:
        """Résultat de l'ancien lecteur (``-f srt`` de FFmpeg, ou analyse du fichier autonome) : entrée de la branche
        acoustique et de la corrélation, dont les résultats restent identiques."""
        source_path = Path(source_path)
        if not source_path.exists():
            raise SubtitleSyncError(f"Fichier introuvable : {source_path}")

        suffix = source_path.suffix.lower()
        if suffix in {".srt", ".vtt", ".ass", ".ssa"}:
            try:
                content = source_path.read_text(encoding="utf-8-sig", errors="replace")
                return self.extract_cues_from_text(content, suffix=suffix)
            except Exception as exc:
                raise SubtitleSyncError(f"Erreur de lecture du sous-titre {source_path.name} : {exc}") from exc

        # Extraction par FFmpeg depuis conteneur MKV / MP4 (playlist Blu-ray : ``bluray:``)
        try:
            media_source = analysis_input_args(source_path)
        except ValueError as exc:
            raise SubtitleSyncError(str(exc)) from exc
        from core.subtitles.cues import _ffmpeg_map, ffmpeg_failure

        map_arg = _ffmpeg_map(stream_index)  # sans « ? » final : un flux absent n'est jamais remplacé par un autre
        cmd = [
            self.ffmpeg,
            "-nostdin",
            "-v",
            "error",
            *media_source,
            "-map",
            map_arg,
            "-f",
            "srt",
            "pipe:1",
        ]
        result = self._run(cmd, timeout=45.0, **subprocess_windows_no_window_kwargs())
        if result.returncode != 0:
            err = result.stderr.decode("utf-8", errors="replace") if isinstance(result.stderr, bytes) else str(result.stderr)
            # Sous-titres image (PGS, VobSub, DVB) : aucune réplique texte ; flux sans correspondance : refus.
            raise ffmpeg_failure(err, stream_index, source_path)

        text = result.stdout.decode("utf-8", errors="replace") if isinstance(result.stdout, bytes) else str(result.stdout)
        cues = self.extract_cues_from_text(text, suffix=".srt")
        if not cues:
            raise SubtitleSyncError(f"Aucune réplique de sous-titre trouvée dans {source_path.name}.")
        return cues

    @staticmethod
    def cues_to_activity(cues: list[SubtitleCue], total_ms: float, bin_ms: float = 20.0) -> np.ndarray:
        n_bins = max(1, int(math.ceil(total_ms / bin_ms)))
        arr = np.zeros(n_bins, dtype=np.float32)
        for c in cues:
            s_idx = max(0, min(n_bins - 1, int(round(c.start_ms / bin_ms))))
            e_idx = max(0, min(n_bins - 1, int(round(c.end_ms / bin_ms))))
            if e_idx > s_idx:
                arr[s_idx:e_idx] = 1.0
        return arr

    @staticmethod
    def correlate_cues(
        ref_cues: list[SubtitleCue],
        tgt_cues: list[SubtitleCue],
        *,
        max_offset_ms: float = 30000.0,
        bin_ms: float = 20.0,
    ) -> tuple[float, float]:
        """Corrélation temporelle entre deux listes de répliques.

        Retourne (offset_ms, confiance). L'offset est la valeur à ajouter
        au temps de la cible pour l'aligner avec la référence.
        """
        if not ref_cues or not tgt_cues:
            raise SubtitleSyncError("Sous-titres insuffisants pour la corrélation.")

        max_time_ref = max(c.end_ms for c in ref_cues)
        max_time_tgt = max(c.end_ms for c in tgt_cues)
        total_ms = max(max_time_ref, max_time_tgt) + max_offset_ms + 1000.0

        a = SubtitleSyncScanner.cues_to_activity(ref_cues, total_ms, bin_ms)
        b = SubtitleSyncScanner.cues_to_activity(tgt_cues, total_ms, bin_ms)

        # Retirer la moyenne pour centrer le signal
        a_norm = a - float(np.mean(a))
        b_norm = b - float(np.mean(b))
        n = len(a_norm)
        size = 1 << (2 * n - 1).bit_length()

        fa = np.fft.rfft(a_norm, size)
        fb = np.fft.rfft(b_norm, size)
        corr = np.fft.irfft(fa * np.conj(fb), size)

        limit_bins = max(1, int(round(max_offset_ms / bin_ms)))
        lags = np.arange(-limit_bins, limit_bins + 1)
        pa, pb = np.r_[0, np.cumsum(a_norm * a_norm)], np.r_[0, np.cumsum(b_norm * b_norm)]
        left_a, left_b = np.maximum(lags, 0), np.maximum(-lags, 0)
        count = n - np.abs(lags)
        denom = np.sqrt((pa[left_a + count] - pa[left_a]) * (pb[left_b + count] - pb[left_b]))
        scores = corr[lags % size] / np.maximum(denom, 1e-20)

        best_idx = int(np.argmax(scores))
        best_lag = lags[best_idx]
        confidence = float(scores[best_idx])
        confidence = max(0.0, min(1.0, confidence))

        # L'offset est le décalage à appliquer à la cible
        offset_ms = float(best_lag * bin_ms)
        return offset_ms, confidence

    @staticmethod
    def correlate_audio_and_cues(
        audio_samples: np.ndarray,
        tgt_cues: list[SubtitleCue],
        *,
        sample_rate: int = 16000,
        start_time_ms: float = 0.0,
        max_offset_ms: float = 30000.0,
        bin_ms: float = 20.0,
    ) -> tuple[float, float]:
        """Corrélation de l'énergie vocale audio avec l'activité des sous-titres cibles."""
        if len(audio_samples) < sample_rate * 2 or not tgt_cues:
            raise SubtitleSyncError("Données audio ou sous-titres insuffisantes.")

        # Calcul de l'enveloppe énergétique de l'audio par fenêtres de bin_ms
        samples_per_bin = max(1, int(round(sample_rate * bin_ms / 1000.0)))
        n_bins = len(audio_samples) // samples_per_bin
        if n_bins < 50:
            raise SubtitleSyncError("Extrait audio trop court.")

        audio_trimmed = audio_samples[:n_bins * samples_per_bin]
        energy = np.sqrt(np.mean(audio_trimmed.reshape(n_bins, samples_per_bin) ** 2, axis=1))

        # Cues de la cible ramenées au repère local de l'audio
        local_cues = [
            SubtitleCue(max(0.0, c.start_ms - start_time_ms), max(0.0, c.end_ms - start_time_ms), c.text)
            for c in tgt_cues
        ]
        duration_ms = n_bins * bin_ms
        sub_act = SubtitleSyncScanner.cues_to_activity(local_cues, duration_ms, bin_ms)

        n = min(len(energy), len(sub_act))
        a = energy[:n] - float(np.mean(energy[:n]))
        b = sub_act[:n] - float(np.mean(sub_act[:n]))

        size = 1 << (2 * n - 1).bit_length()
        fa = np.fft.rfft(a, size)
        fb = np.fft.rfft(b, size)
        corr = np.fft.irfft(fa * np.conj(fb), size)

        limit_bins = max(1, int(round(max_offset_ms / bin_ms)))
        limit_bins = min(limit_bins, n // 2)
        lags = np.arange(-limit_bins, limit_bins + 1)
        scores = corr[lags % size]

        best_idx = int(np.argmax(scores))
        best_lag = lags[best_idx]
        offset_ms = float(best_lag * bin_ms)

        denom = np.sqrt(np.sum(a * a) * np.sum(b * b))
        conf = float(scores[best_idx] / max(denom, 1e-12)) if denom > 0 else 0.0
        confidence = max(0.0, min(1.0, conf * 1.5))  # normalisation empirique pour audio/texte
        return offset_ms, confidence

    def historic_scan(
        self,
        reference_source: Path,
        reference_stream_index: int | str = 0,
        target_source: Path = Path("."),
        target_stream_index: int | str = 0,
        *,
        is_ref_sub: bool = True,
        detect_cuts: bool = True,
        log: Callable[[str], None] | None = None,
        target_time_scale: float = 1.0,
    ) -> SyncCalibration:
        """Ancien ``scan`` (corrélation d'activité, ou corrélation acoustique pour une référence audio), inchangé :
        repli de l'appariement et oracle historique.

        `target_time_scale` : allongement des temps de la cible (conversion de cadence appliquée) ;
        répliques comparées sur les temps convertis, débuts de segments rendus dans le temps de la cible.
        """
        _log = log or (lambda _: None)
        _log(f"Extraction des sous-titres cibles ({target_source.name} #{target_stream_index})…")
        tgt_cues = self.historic_cues(target_source, target_stream_index)
        _log(f"{len(tgt_cues)} répliques extraites pour la cible.")
        scale = float(target_time_scale) if target_time_scale and target_time_scale > 0 else 1.0
        if scale != 1.0:
            tgt_cues = [SubtitleCue(cue.start_ms * scale, cue.end_ms * scale, cue.text) for cue in tgt_cues]

        if is_ref_sub:
            _log(f"Extraction des sous-titres de référence ({reference_source.name} #{reference_stream_index})…")
            ref_cues = self.historic_cues(reference_source, reference_stream_index)
            _log(f"{len(ref_cues)} répliques extraites pour la référence.")
            return self.correlation_calibration(ref_cues, tgt_cues, detect_cuts=detect_cuts, log=_log,
                                                scale=scale)[0]
        return self.acoustic_calibration(reference_source, reference_stream_index, tgt_cues, log=_log)[0]

    @classmethod
    def correlation_calibration(cls, ref_cues: list[SubtitleCue], tgt_cues: list[SubtitleCue], *,
                                detect_cuts: bool = True, log: Callable[[str], None] | None = None,
                                scale: float = 1.0) -> tuple[SyncCalibration, float]:
        """Corrélation historique (globale puis fenêtres de 3 min) : calibration et confiance de la corrélation
        globale. ``tgt_cues`` déjà mis à l'échelle de ``scale`` ; débuts de segments rendus dans le temps de la
        cible."""
        _log = log or (lambda _: None)
        # Analyse globale initiale
        offset_ms, confidence = cls.correlate_cues(ref_cues, tgt_cues)
        _log(f"Alignement global : {offset_ms:+.1f} ms (confiance {confidence:.0%})")

        if not detect_cuts:
            return SyncCalibration.linear(round(offset_ms)), confidence

        # Recherche de coupures multi-segments
        max_t = min(max(c.end_ms for c in ref_cues), max(c.end_ms for c in tgt_cues))
        window_ms = 180000.0  # 3 minutes
        step_ms = 120000.0    # pas de 2 minutes
        samples: list[dict] = []

        cur_start = 0.0
        while cur_start + window_ms <= max_t:
            cur_end = cur_start + window_ms
            sub_ref = [c for c in ref_cues if cur_start <= c.start_ms < cur_end]
            sub_tgt = [c for c in tgt_cues if cur_start - 30000.0 <= c.start_ms < cur_end + 30000.0]
            if len(sub_ref) >= 8 and len(sub_tgt) >= 8:
                try:
                    off, conf = cls.correlate_cues(sub_ref, sub_tgt, max_offset_ms=45000.0)
                    if conf >= 0.25:
                        samples.append({
                            "start_ms": cur_start,
                            "end_ms": cur_end,
                            "shift_ms": round(off, 1),
                            "confidence": conf,
                        })
                        _log(f"  Fenêtre {cur_start/1000:.0f}s-{cur_end/1000:.0f}s : {off:+.1f} ms ({conf:.0%})")
                except Exception:  # nosec B110
                    pass
            cur_start += step_ms

        if len(samples) < 2:
            return SyncCalibration.linear(round(offset_ms)), confidence

        spread = max(s["shift_ms"] for s in samples) - min(s["shift_ms"] for s in samples)
        if spread <= 40.0:
            median_offset = float(np.median([s["shift_ms"] for s in samples]))
            return SyncCalibration.linear(round(median_offset)), confidence

        # Construction des segments de coupures
        segments = [SyncSegment(0.0, float(samples[0]["shift_ms"]))]
        for prev_s, next_s in zip(samples, samples[1:]):
            diff = next_s["shift_ms"] - segments[-1].shift_ms
            if abs(diff) > 40.0:
                # Trouver la position de coupure entre les répliques
                cut_pos_ms = (prev_s["end_ms"] + next_s["start_ms"]) / 2.0
                segments.append(SyncSegment(round(cut_pos_ms, 1), float(next_s["shift_ms"])))
                _log(f"  ✂ Coupure détectée à {SyncCalibration.format_timestamp(cut_pos_ms)} -> saut de {diff:+.1f} ms")

        if scale != 1.0:
            # Coupures repérées sur les temps convertis : début de segment dans le temps de la cible.
            segments = [SyncSegment(round(segment.start_ms / scale, 1), segment.shift_ms) for segment in segments]
        return SyncCalibration(tuple(segments), confidence), confidence

    def acoustic_calibration(self, reference_source: Path, reference_stream_index: int | str,
                             tgt_cues: list[SubtitleCue], *, log: Callable[[str], None] | None = None,
                             ) -> tuple[SyncCalibration, float]:
        """Référence audio vs cible sous-titres (corrélation de l'énergie vocale, 5 premières minutes), inchangée :
        calibration constante et confiance de la corrélation."""
        _log = log or (lambda _: None)
        # Référence audio vs cible sous-titres
        _log(f"Extraction audio de référence ({reference_source.name} #{reference_stream_index})…")
        from core.workflows.audio_sync_scan import AudioSyncScanner
        audio_scanner = AudioSyncScanner(self.ffmpeg, self.ffprobe, cancel_event=self.cancel_event)
        from core.workflows.audio_sync import AudioSyncTrack
        ref_track = AudioSyncTrack(reference_source, reference_stream_index)
        # Analyser les premières minutes (ou fenêtres significatives)
        duration_s = min(300.0, audio_scanner.duration(ref_track))
        ref_samples = audio_scanner.samples(ref_track, 0.0, duration_s)
        offset_ms, confidence = self.correlate_audio_and_cues(
            ref_samples,
            tgt_cues,
            sample_rate=16000,
            start_time_ms=0.0,
            max_offset_ms=30000.0,
        )
        _log(f"Alignement audio/sous-titres : {offset_ms:+.1f} ms (confiance {confidence:.0%})")
        return SyncCalibration.linear(round(offset_ms)), confidence

    def measure(
        self,
        reference_source: Path,
        reference_stream_index: int | str | None,
        target_source: Path,
        target_stream_index: int | str | None,
        *,
        reference: SubtitleTrackInfo | None = None,
        target: SubtitleTrackInfo | None = None,
        is_ref_sub: bool = True,
        detect_cuts: bool = True,
        cadence: CadenceOptions | None = None,
        accept_review: bool = True,
        log: Callable[[str], None] | None = None,
        cache: PreparationCache | None = None,
        excluded: ExcludedPairs = (),
    ) -> SubtitleSyncMeasurement:
        """Mesure de la synchro d'une piste de sous-titres (texte, PGS, VobSub).

        Sous-titre ↔ sous-titre : appariement réplique par réplique (:func:`core.subtitles.match.measure_subtitle_sync`,
        répliques lues nativement ; images : états d'écran et empreintes), corrélation historique en repli (lue
        seulement si elle sert ; piste image : activité de ses états). Référence audio :
        corrélation acoustique historique, inchangée (méthode ``acoustic``). ``reference`` / ``target`` : codec, langue
        et nombre d'éléments de l'inspection ; sans eux, la sonde du lecteur (mise en cache) les fournit.
        ``cadence`` : rapports à évaluer (choix explicite, refus, conversion des vidéos) ; référence audio : seule une
        conversion explicite s'applique (temps de la cible convertis avant la corrélation). Jonctions à relire :
        ``accept_review`` faux → :class:`SubtitleSyncReviewRequired`. ``excluded`` : couples écartés dans le Synchro
        Studio (« Ignorer ce couple »).
        """
        from core.subtitles.match import known_pairs, measure_subtitle_sync
        from core.workflows.preparation_cache import PreparationCache

        _log = log or (lambda _: None)
        if cache is None:
            cache = PreparationCache()  # une sonde par fichier pour toute la mesure (référence et cible)
        reference_source, target_source = Path(reference_source), Path(target_source)
        target = target or SubtitleTrackInfo()
        if not is_ref_sub:
            # Branche acoustique inchangée : entrée historique de la cible (piste image : ses états d'écran).
            bitmap = self.is_bitmap(target_source, target_stream_index, target, cache)
            if not bitmap and (target.codec or "").lower() in IMAGE_CODECS:
                raise SubtitleSyncError(IMAGE_SUBTITLES_UNSUPPORTED)
            _log(f"Extraction des sous-titres cibles ({target_source.name} #{target_stream_index})…")
            # Conversion imposée (case du Synchro Studio cochée) : répliques comparées sur ses temps, comme l'ancien
            # ``scan(target_time_scale=…)`` ; aucun rapport n'est déduit d'une corrélation acoustique.
            explicit = cadence.explicit if cadence is not None and not cadence.refused else None
            warnings: list[str] = []
            if bitmap or target.plan:
                track = target.plan.applied(
                    self.bitmap_cues(target_source, target_stream_index, cache)[0] if bitmap
                    else self._text_track(target_source, target_stream_index, target, cache))
                target_cues, warnings = list(track.cues), list(track.warnings) if target.plan else []
            else:
                target_cues = self.historic_cues(target_source, target_stream_index)
            if explicit is not None and explicit.time_stretch_ratio != 1.0:
                scale = float(explicit.time_stretch_ratio)
                target_cues = [SubtitleCue(cue.start_ms * scale, cue.end_ms * scale, cue.text) for cue in target_cues]
            calibration, confidence = self.acoustic_calibration(
                reference_source, 0 if reference_stream_index is None else reference_stream_index, target_cues,
                log=_log)
            if explicit is not None:
                calibration = replace(calibration, cadence_mismatch=explicit)
            measurement = self._on_measured_axis(_unpaired(calibration, "acoustic", confidence), target_source,
                                                 target_stream_index)
            if warnings:
                measurement = replace(measurement, warnings=tuple(dict.fromkeys((*measurement.warnings, *warnings))))
            _log(measurement_summary(measurement))
            return measurement
        reference = reference or SubtitleTrackInfo()
        ref_track, tgt_track, warnings, signatures = self._read_pair(
            reference_source, reference_stream_index, reference, target_source, target_stream_index, target, _log,
            cache)
        ignored = known_pairs(excluded, ref_track.cues, tgt_track.cues)
        if ignored:
            _log(f"{len(ignored)} couple(s) de répliques ignoré(s) dans le Synchro Studio, écarté(s) de la mesure.")
        historic: dict[str, list[SubtitleCue]] = {}

        def fallback(ratio: float) -> tuple[SyncCalibration, float]:
            # Ancien scan sur l'entrée historique (lue une seule fois, au premier repli) ; piste image : activité de
            # ses états d'écran (aucun historique) ; répliques retouchées : celles de la sortie.
            _log("Appariement insuffisant : corrélation historique.")
            if not historic:
                historic["ref"] = (list(ref_track.cues) if ref_track.kind == "bitmap" or reference.plan
                                   else self.historic_cues(reference_source, reference_stream_index))
                historic["tgt"] = (list(tgt_track.cues) if tgt_track.kind == "bitmap" or target.plan
                                   else self.historic_cues(target_source, target_stream_index))
            scaled = [SubtitleCue(cue.start_ms * ratio, cue.end_ms * ratio, cue.text) for cue in historic["tgt"]]
            return self.correlation_calibration(historic["ref"], scaled, detect_cuts=detect_cuts, log=_log,
                                                scale=ratio)

        measurement = measure_subtitle_sync(
            list(ref_track.cues), list(tgt_track.cues),
            reference_language=_known_language(reference.language, ref_track.language),
            target_language=_known_language(target.language, tgt_track.language),
            detect_cuts=detect_cuts, cadence=cadence, fallback=fallback,
            cancel=(self.cancel_event.is_set if self.cancel_event is not None else None), excluded=excluded,
            signatures=signatures,
        )
        measurement = self._on_measured_axis(measurement, target_source, target_stream_index)
        if warnings:
            measurement = replace(measurement, warnings=tuple(dict.fromkeys((*measurement.warnings, *warnings))))
        _log(measurement_summary(measurement))
        if measurement.review_junctions and not accept_review:
            raise SubtitleSyncReviewRequired(measurement)
        return measurement

    def _on_measured_axis(self, measurement: SubtitleSyncMeasurement, source: Path,
                          stream: int | str | None) -> SubtitleSyncMeasurement:
        """Axe de la piste mesurée consigné pour les autres pistes d'un TS (jamais un fichier de sous-titres seul)."""
        if stream is None or source.suffix.lower() in TEXT_FILE_SUFFIXES | IMAGE_FILE_SUFFIXES:
            return measurement
        lead = measured_axis_lead_ms(source, stream, self.ffprobe)
        return measurement if lead is None else replace(measurement, calibration=replace(measurement.calibration,
                                                                                         axis_lead_ms=lead))

    def _text_track(self, path: Path, stream: int | str | None, info: SubtitleTrackInfo,
                    cache: PreparationCache | None) -> SubtitleCueTrack:
        return read_subtitle_cues(path, stream, codec=info.codec, element_count=info.element_count, ffmpeg=self.ffmpeg,
                                  ffprobe=self.ffprobe, cancel_event=self.cancel_event, cache=cache, run=self._run)

    def _read_pair(self, reference_source: Path, reference_stream_index: int | str | None,
                   reference: SubtitleTrackInfo, target_source: Path, target_stream_index: int | str | None,
                   target: SubtitleTrackInfo, log: Callable[[str], None], cache: PreparationCache | None,
                   ) -> tuple[SubtitleCueTrack, SubtitleCueTrack, list[str], ImageSignatures]:
        """Répliques de la référence et de la cible (lecture native, cible d'abord ; pistes image par le magasin,
        admises ensemble), avertissements de lecture et empreintes des images."""
        sides = (("cibles", "la cible", target_source, target_stream_index, target),
                 ("de référence", "la référence", reference_source, reference_stream_index, reference))
        texts: dict[str, SubtitleCueTrack] = {}
        images: list[tuple[str, Path, int | str | None]] = []
        for label, owner, path, stream, info in sides:
            log(f"Lecture des sous-titres {label} ({path.name} #{stream})…")
            try:
                texts[owner] = self._text_track(path, stream, info, cache)
            except ImageTrackError as exc:
                if exc.codec and exc.codec not in BITMAP_SUBTITLE_CODECS:
                    raise
                images.append((owner, path, stream))
            else:
                log(f"{len(texts[owner].cues)} répliques lues pour {owner}.")
        signatures: ImageSignatures = {}
        if images:
            languages = {"la cible": target.language, "la référence": reference.language}
            tracks, signatures = self.bitmap_tracks([(path, stream) for _owner, path, stream in images], cache,
                                                    [languages[owner] for owner, _path, _stream in images])
            for (owner, _path, _stream), track in zip(images, tracks):
                texts[owner] = track
                log(f"{len(track.cues)} images lues pour {owner}.")
        for _label, owner, _path, _stream, info in sides:
            texts[owner] = info.plan.applied(texts[owner])
        warnings = [warning for _label, owner, _path, _stream, _info in sides for warning in texts[owner].warnings]
        return texts["la référence"], texts["la cible"], warnings, signatures

    def compare(
        self,
        reference_source: Path,
        reference_stream_index: int | str | None,
        target_source: Path,
        target_stream_index: int | str | None,
        calibration: SyncCalibration,
        *,
        reference_calibration: SyncCalibration | None = None,
        reference: SubtitleTrackInfo | None = None,
        target: SubtitleTrackInfo | None = None,
        log: Callable[[str], None] | None = None,
        cache: PreparationCache | None = None,
        excluded: ExcludedPairs = (),
    ) -> SubtitleComparison:
        """Couples des deux pistes de sous-titres texte sous des calibrations données, sans mesure
        (:func:`core.subtitles.match.compare_under_calibration`) : « Réapparier » du Synchro Studio,
        ``sync.subtitle_compare`` avec calibration. Mêmes lectures et langues que :meth:`measure` ; ``excluded`` :
        couples écartés dans le studio."""
        from core.subtitles.match import compare_under_calibration
        from core.workflows.preparation_cache import PreparationCache

        _log = log or (lambda _: None)
        if cache is None:
            cache = PreparationCache()
        reference, target = reference or SubtitleTrackInfo(), target or SubtitleTrackInfo()
        for info in (reference, target):
            codec = (info.codec or "").lower()
            if codec in IMAGE_CODECS and codec not in BITMAP_SUBTITLE_CODECS:
                raise SubtitleSyncError(IMAGE_SUBTITLES_UNSUPPORTED)
        ref_track, tgt_track, warnings, signatures = self._read_pair(
            Path(reference_source), reference_stream_index, reference, Path(target_source), target_stream_index,
            target, _log, cache)
        comparison = compare_under_calibration(
            list(ref_track.cues), list(tgt_track.cues), calibration, reference_calibration=reference_calibration,
            reference_language=_known_language(reference.language, ref_track.language),
            target_language=_known_language(target.language, tgt_track.language),
            cancel=(self.cancel_event.is_set if self.cancel_event is not None else None), excluded=excluded,
            signatures=signatures,
        )
        comparison = replace(comparison, warnings=tuple(dict.fromkeys(warnings)))
        _log(f"Appariement sous la calibration : {len(comparison.pairs)} couple(s).")
        return comparison

    def scan(
        self,
        reference_source: Path,
        reference_stream_index: int | str = 0,
        target_source: Path = Path("."),
        target_stream_index: int | str = 0,
        *,
        is_ref_sub: bool = True,
        detect_cuts: bool = True,
        log: Callable[[str], None] | None = None,
        target_time_scale: float = 1.0,
    ) -> SyncCalibration:
        """Adaptateur historique : calibration de :meth:`measure` (sans cadence évaluée, jonctions à relire
        comprises). Avec ``target_time_scale`` (conversion déjà appliquée par l'appelant) : ancien contrat,
        calibration sans cadence sérialisée (:meth:`historic_scan`)."""
        if target_time_scale and target_time_scale > 0 and float(target_time_scale) != 1.0:
            return self.historic_scan(reference_source, reference_stream_index, target_source, target_stream_index,
                                      is_ref_sub=is_ref_sub, detect_cuts=detect_cuts, log=log,
                                      target_time_scale=target_time_scale)
        from core.subtitles.match import CadenceOptions

        return self.measure(reference_source, reference_stream_index, target_source, target_stream_index,
                            is_ref_sub=is_ref_sub, detect_cuts=detect_cuts, log=log,
                            cadence=CadenceOptions(refused=True)).calibration


def _unpaired(calibration: SyncCalibration, method: str, confidence: float,
              warnings: tuple[str, ...] = ()) -> SubtitleSyncMeasurement:
    from core.subtitles.match import SubtitleSyncMeasurement

    return SubtitleSyncMeasurement.unpaired(calibration, method=method, confidence=confidence, warnings=warnings)


def _known_language(*candidates: str | None) -> str | None:
    """Première langue connue (``und`` / vide = inconnue : tranchée par les répliques)."""
    return next((str(value) for value in candidates if value and str(value).lower() not in ("und", "")), None)


def measurement_summary(measurement: SubtitleSyncMeasurement) -> str:
    """Résumé d'une mesure (méthode, décalage, couples, jonctions, cadence, confiance mesurée)."""
    calibration = measurement.calibration
    method = {"text": "texte", "ocr": "texte reconnu", "layout": "mise en page", "image": "image",
              "correlation": "corrélation", "acoustic": "acoustique"}.get(measurement.method, measurement.method)
    parts = [f"Appariement ({method}) : {calibration.segments[0].shift_ms:+.1f} ms"]
    if measurement.pairs:
        parts.append(f"{len(measurement.pairs)} couples")
    if calibration.cuts_count:
        parts.append(f"{calibration.cuts_count} jonction(s)")
    if measurement.cadence is not None:
        parts.append(f"cadence {measurement.cadence.description}")
    parts.append(f"confiance {measurement.confidence:.0%}")
    return ", ".join(parts) + "."

