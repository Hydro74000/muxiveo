"""Décision de synchro du panneau Conteneur, sans Qt.

Le panneau capture son état (:class:`SyncPanelState`), :func:`decide` rejoue ses règles sur une copie et rend l'état,
les positions de sortie et les effets à produire ; un aperçu appelle :func:`decide` sans rien appliquer.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from core.i18n import translate_text
from core.subtitles.cue_edits import CueEdits
from core.workflows.common.sync_rewrite import sync_rewrite_forced_offset
from core.workflows.remux_models import TrackEntry
from core.workflows.sync_calibration import (
    NEGLIGIBLE_SYNC_MS,
    SyncCalibration,
    cadence_method_pitch,
    compose_calibrations,
    effective_calibration,
    invert_calibration,
    projected_calibration,
)
from core.workflows.sync_links import SyncLink, follows_track, is_negligible, propagate, same_applied_sync
from core.workflows.sync_ownership import (
    PROTECTED_WARNING,
    SYNC_OWN_PROTECTED,
    SYNC_OWN_USER,
    SYNC_REWRITE_MODE_OFFSET,
    StudioResult,
    moves_subtitle,
    own_track_payload,
    subtitle_sync_eligible,
)

#: Calibration des chapitres avant un changement : l'actuelle (après le changement), comme l'appelant historique.
CURRENT = object()

KIND_MANUAL = "manual"
KIND_REVIEW = "review"
ORIGIN_MANUAL = "manual"
ORIGIN_MEASUREMENT = "measurement"

#: Référence d'une mesure retirée entre-temps, sans équivalente (``SyncOutcome.orphan``).
ORPHAN_MEASURE_WARNING = "Piste de référence retirée pendant l'analyse : résultat écarté, synchro inchangée."

_EMPTY: Mapping[str, Any] = MappingProxyType({})


def _empty() -> Mapping[str, Any]:
    """Défaut d'un champ de correspondance figée (un défaut partagé non hachable est refusé avant Python 3.12)."""
    return MappingProxyType({})


def track_sync_active(entry: TrackEntry) -> bool:
    """Synchro appliquée à une piste : décalage de départ, ou coupures / cadence même sans décalage."""
    return int(entry.time_shift_ms or 0) != 0 or effective_calibration(
        entry.sync_calibration, entry.track_type) is not None


def track_calibration(entry: TrackEntry) -> SyncCalibration:
    """Synchro appliquée à une piste : sa calibration (propre ou héritée), sinon son décalage ; axe de la piste."""
    return (projected_calibration(entry.sync_calibration, entry.track_type)
            or SyncCalibration.linear(int(entry.time_shift_ms or 0))).on_axis(entry.axis_lead_ms)


def type_inherits_source_sync(entry: TrackEntry, sync_subtitles: Any) -> bool:
    """L'audio suit sa source ; un sous-titre la suit seulement en miroir."""
    return entry.is_audio or (entry.is_subtitle and sync_subtitles == "mirror")


def snapshot_track(entry: TrackEntry) -> TrackEntry:
    """Copie d'une piste détachée de l'original, calibration imbriquée comprise."""
    copied = copy.copy(entry)
    copied.sync_calibration = copy.deepcopy(entry.sync_calibration)
    return copied


def _method_chosen(calibration: SyncCalibration) -> bool:
    """Méthode de conversion choisie (hors « auto ») sur une synchro qui convertit l'audio ; réduite à un décalage
    (vitesses réciproques, hauteur ×1), sa méthode n'a pas d'objet."""
    return calibration.converts_audio and (calibration.cadence_audio_method or "auto") != "auto"


def _keep_frozen_segments(fresh: SyncCalibration, frozen: SyncCalibration,
                          before: SyncCalibration, resolved: SyncCalibration) -> SyncCalibration:
    """Décision de hauteur portée sur la calibration figée à la saisie (piste ou source détachée) : segments et vitesse
    figés conservés. Vitesse inchangée depuis : hauteur de la recomposition avec la référence (`fresh`) ; référence
    accélérée ou ralentie depuis : seule la hauteur de la conversion propre (`before`, tranchée par `resolved`) est
    ajoutée à la calibration figée."""
    same_speed = (
        (fresh.active_cadence is None and frozen.active_cadence is None)
        or (fresh.active_cadence is not None and frozen.active_cadence is not None
            and abs(fresh.active_cadence.time_stretch_ratio - frozen.active_cadence.time_stretch_ratio) < 1e-9)
    )
    if same_speed:
        return replace(fresh, segments=frozen.segments)
    method = resolved.cadence_audio_method
    pitch = frozen.audio_pitch_factor * cadence_method_pitch(before.active_cadence, method)
    return replace(
        frozen, cadence_audio_method=method, cadence_pitch_analysis=resolved.cadence_pitch_analysis,
        cadence_method_auto=True,
        cadence_pitch_factor=pitch / cadence_method_pitch(frozen.active_cadence, method),
    )


def _decided_relative(resolved: SyncCalibration) -> SyncCalibration:
    """Synchro relative tranchée par l'analyse (face à l'audio d'origine de la référence) : sa hauteur est celle de la
    méthode retenue, sans reste d'une position recomposée."""
    return replace(resolved, cadence_method_auto=True, cadence_pitch_factor=1.0)


# =============================================================================
# État, action, effets, décision
# =============================================================================

@dataclass(frozen=True)
class SyncPanelState:
    """État de synchro du panneau Conteneur, figé : pistes (copies, ordre du tableau), sources (ordre = index),
    calibrations et décalages de source, liens de source et de piste, synchros propres et automatiques, sous-titres
    image placés par la politique d'une mesure sous-titre, mémoire des références, refus de conversion, références
    retirées que suit encore un lien."""

    tracks: tuple[TrackEntry, ...] = ()
    sources: tuple[str, ...] = ()
    source_labels: Mapping[str, str] = field(default_factory=_empty)
    #: Nom de fichier de chaque source (journal du studio).
    source_names: Mapping[str, str] = field(default_factory=_empty)
    #: ``sync_calibrations`` des options (clé : index de source).
    calibrations: Mapping[str, Any] = field(default_factory=_empty)
    source_offsets_ms: Mapping[str, int] = field(default_factory=_empty)
    sync_mode: str = ""
    #: Valeur brute de ``sync_subtitles`` (``mirror`` par défaut).
    sync_subtitles: Any = "mirror"
    links: Mapping[str, SyncLink] = field(default_factory=_empty)
    track_links: Mapping[str, SyncLink] = field(default_factory=_empty)
    own_ids: Set[str] = frozenset()
    auto_ids: Set[str] = frozenset()
    policy_offset_ids: Set[str] = frozenset()
    subtitle_sources: Set[str] = frozenset()
    chapter_cancelled_ids: Set[str] = frozenset()
    cadence_declined_ids: Set[str] = frozenset()
    source_reference_ids: Mapping[str, str] = field(default_factory=_empty)
    last_reference_ids: Mapping[str, str] = field(default_factory=_empty)
    removed_reference_tracks: Mapping[str, TrackEntry] = field(default_factory=_empty)
    #: Référence retirée (variante) → pistes équivalentes, pour une mesure faite face à elle.
    removed_reference_equivalents: Mapping[str, Sequence[str]] = field(default_factory=_empty)
    #: Miroirs physiques déjà suivis par les synchros liées (``SyncView.mirror_offsets`` du dernier suivi).
    followed_mirrors: Mapping[str, int | None] = field(default_factory=_empty)
    #: Dernière synchro audio mesurée : piste → (référence, validée par la vérification rapide).
    audio_results: Mapping[str, tuple[str, bool]] = field(default_factory=_empty)
    #: Portées (source, ou ``track:<piste>``) dont la méthode de conversion est en cours d'analyse.
    cadence_scopes: Set[str] = frozenset()

    def track(self, entry_id: str) -> TrackEntry | None:
        return next((track for track in self.tracks if track.entry_id == entry_id), None)

    def frozen(self) -> SyncPanelState:
        """Copie figée : conteneurs en lecture seule, pistes (retirées comprises) et calibrations imbriquées détachées
        de l'état d'origine."""
        def frozen_map(values: Mapping[str, Any]) -> Mapping[str, Any]:
            return MappingProxyType(dict(values))

        return replace(
            self,
            tracks=tuple(snapshot_track(track) for track in self.tracks), sources=tuple(self.sources),
            source_labels=frozen_map(self.source_labels), source_names=frozen_map(self.source_names),
            calibrations=frozen_map(copy.deepcopy(dict(self.calibrations))),
            source_offsets_ms=frozen_map(self.source_offsets_ms),
            links=frozen_map(self.links), track_links=frozen_map(self.track_links),
            own_ids=frozenset(self.own_ids), auto_ids=frozenset(self.auto_ids),
            policy_offset_ids=frozenset(self.policy_offset_ids), subtitle_sources=frozenset(self.subtitle_sources),
            chapter_cancelled_ids=frozenset(self.chapter_cancelled_ids),
            cadence_declined_ids=frozenset(self.cadence_declined_ids),
            source_reference_ids=frozen_map(self.source_reference_ids),
            last_reference_ids=frozen_map(self.last_reference_ids),
            removed_reference_tracks=frozen_map(
                {entry_id: snapshot_track(track) for entry_id, track in self.removed_reference_tracks.items()}),
            removed_reference_equivalents=frozen_map(
                {entry_id: tuple(others) for entry_id, others in self.removed_reference_equivalents.items()}),
            followed_mirrors=frozen_map(self.followed_mirrors), audio_results=frozen_map(self.audio_results),
            cadence_scopes=frozenset(self.cadence_scopes),
        )


@dataclass(frozen=True)
class StudioAction:
    """Synchro validée pour la piste ``entry_id`` face à ``reference_id`` (``studio_action``, ``measured_action``).

    ``studio`` : piste désignée dans le Synchro Studio ouvert à la main (sa synchro propre est gardée) ; faux : mesure ou
    proposition du clic droit (une mesure audio vaut pour toute la source, une piste à synchro propre la rejoint).
    ``kind`` : ``manual`` (réglage inchangé face à ``shown`` → positions existantes) ou ``review`` (proposition à
    relire : appliquée même inchangée). ``origin`` : ``manual`` (calibration réglée à la main : aucun seuil de décalage
    négligeable) ou ``measurement`` (calibration d'une mesure : seuil, toujours appliquée). ``scope`` : nature de la
    mesure (``audio`` | ``subtitle``), qui règle la politique des sous-titres image de la source (vide : type de la
    cible). ``cadence_declined`` : conversion proposée décochée dans le studio (``None`` : aucun studio).
    ``quick_validated`` : synchro du studio validée par la seule vérification rapide. ``edits``,
    ``corrections`` : retouches des répliques et textes relus de la piste désignée (``None`` : non édités), appliqués à
    part : jamais une synchro.
    """

    entry_id: str
    measured: SyncCalibration
    reference_id: str = ""
    shown: SyncCalibration | None = None
    kind: str = KIND_MANUAL
    origin: str = ORIGIN_MANUAL
    scope: str = ""
    cadence_declined: bool | None = None
    confidence: float = 1.0
    studio: bool = True
    quick_validated: bool = False
    edits: CueEdits | None = None
    corrections: tuple[tuple[str, str], ...] | None = None


def studio_action(entry_id: str, result: StudioResult, *, reference_id: str = "", shown: SyncCalibration | None = None,
                  proposal: bool = False, cadence_declined: bool | None = None,
                  quick_validated: bool = False) -> StudioAction:
    """Action d'un Synchro Studio ouvert à la main, la même pour l'aperçu et la validation : provenance et nature du
    résultat conservées ; ``proposal`` : zones à relire encore affichées."""
    return StudioAction(
        entry_id=entry_id, measured=result.calibration, reference_id=reference_id, shown=shown,
        kind=KIND_REVIEW if proposal else KIND_MANUAL,
        origin=ORIGIN_MEASUREMENT if result.action == ORIGIN_MEASUREMENT else ORIGIN_MANUAL, scope=result.scope,
        cadence_declined=cadence_declined, confidence=float(result.calibration.confidence),
        quick_validated=quick_validated, edits=result.edits, corrections=result.corrections,
    )


def measured_action(entry_id: str, result: StudioResult, *, reference_id: str, confidence: float,
                    cadence_declined: bool | None = None) -> StudioAction:
    """Action d'une mesure du clic droit, ou de sa proposition relue dans le studio (``action`` ``manual`` si elle y a
    été retouchée) : la même pour l'aperçu et la validation."""
    return StudioAction(
        entry_id=entry_id, measured=result.calibration, reference_id=reference_id, kind=KIND_REVIEW,
        origin=ORIGIN_MEASUREMENT if result.action == ORIGIN_MEASUREMENT else ORIGIN_MANUAL, scope=result.scope,
        cadence_declined=cadence_declined, confidence=float(confidence), studio=False, edits=result.edits,
        corrections=result.corrections,
    )


@dataclass(frozen=True)
class LogEffect:
    level: str
    message: str


@dataclass(frozen=True)
class ChapterEffect:
    """Chapitres de la source ``source_index`` à recaler (décalage et calibration avant / après le changement)."""

    source_index: int | None
    old_offset_ms: int
    new_offset_ms: int
    old_calibration: SyncCalibration | None
    new_calibration: SyncCalibration | None


@dataclass(frozen=True)
class ForgetAnalysesEffect:
    """Analyses de hauteur d'une synchro abandonnées : ``scope`` = source, ou ``track:<piste>`` ; vide : toutes."""

    scope: str


@dataclass(frozen=True)
class FreezeReferenceEffect:
    """Analyses de hauteur en cours de ``scope`` : position de leur référence figée à ``position`` (référence retirée
    d'une source qui s'en détache)."""

    scope: str
    position: SyncCalibration


@dataclass(frozen=True)
class CadenceEffect:
    """Méthode de conversion « auto » à trancher : analyse de ``entry_id`` face à ``reference_id``, sinon face à la
    première des ``alternatives`` qui la permet."""

    entry_id: str
    reference_id: str
    relative: SyncCalibration | None = None
    alternatives: tuple[str, ...] = ()


@dataclass(frozen=True)
class EnteredOffsetEffect:
    """Décalage saisi sans conversion de cadence : avertir si la cadence vidéo de la source de la piste diffère de celle
    de la vidéo de sortie."""

    entry_id: str


@dataclass(frozen=True)
class ReferenceEffect:
    """Référence mémorisée pour une piste (session à sauvegarder)."""

    entry_id: str


SyncEffect = (LogEffect | ChapterEffect | ForgetAnalysesEffect | FreezeReferenceEffect | CadenceEffect
              | EnteredOffsetEffect | ReferenceEffect)


@dataclass(frozen=True)
class SyncOutcome:
    """Issue d'une action : ``route`` = ``unchanged`` (règle neutre), ``edits`` (retouches des répliques seules),
    ``track`` (référence du même fichier), ``own``
    (synchro propre), ``source`` (synchro de la source), vide (cible absente, ou ``orphan`` : référence retirée sans
    équivalente, mesure écartée). ``reference_id`` : référence effective, équivalente d'une piste retirée comprise."""

    route: str = ""
    applied: bool = False
    negligible: bool = False
    calibration: SyncCalibration | None = None
    file_id: str = ""
    reference_id: str = ""
    orphan: bool = False


@dataclass(frozen=True)
class SyncPositions:
    """Positions de sortie : ``target`` (C), ``reference`` (P_ref, après une éventuelle libération de boucle),
    ``tracks`` (chaque piste audio et sous-titre), ``audio`` (C_Y)."""

    target: SyncCalibration | None
    reference: SyncCalibration | None
    tracks: Mapping[str, SyncCalibration]
    audio: Mapping[str, SyncCalibration]


@dataclass(frozen=True)
class SyncDecision:
    state: SyncPanelState
    effects: tuple[SyncEffect, ...] = ()
    positions: SyncPositions | None = None
    outcome: SyncOutcome = field(default_factory=SyncOutcome)
    #: Tableau des pistes et boutons d'annulation à rafraîchir ; aperçu et signaux du panneau à reconstruire.
    refresh_tracks: bool = False
    refresh_preview: bool = False
    #: Miroirs physiques suivis par la décision (``None`` : suivi laissé au panneau, à son prochain rafraîchissement).
    followed_mirrors: Mapping[str, int | None] | None = None


# =============================================================================
# Lecture
# =============================================================================

class SyncView:
    """Règles de lecture de l'état (positions, dépendances) ; ne modifie jamais ses conteneurs."""

    def __init__(self, state: SyncPanelState) -> None:
        self.tracks: Sequence[TrackEntry] = state.tracks
        self.sources: Sequence[str] = state.sources
        self.source_labels = state.source_labels
        self.source_names = state.source_names
        self.calibrations: Mapping[str, Any] = state.calibrations
        self.source_offsets_ms: Mapping[str, int] = state.source_offsets_ms
        self.sync_mode = str(state.sync_mode or "")
        self.sync_subtitles = state.sync_subtitles
        self.links: Mapping[str, SyncLink] = state.links
        self.track_links: Mapping[str, SyncLink] = state.track_links
        self.own_ids: Set[str] = state.own_ids
        self.auto_ids: Set[str] = state.auto_ids
        self.policy_offset_ids: Set[str] = state.policy_offset_ids
        self.subtitle_sources: Set[str] = state.subtitle_sources
        self.chapter_cancelled_ids: Set[str] = state.chapter_cancelled_ids
        self.cadence_declined_ids: Set[str] = state.cadence_declined_ids
        self.source_reference_ids: Mapping[str, str] = state.source_reference_ids
        self.last_reference_ids: Mapping[str, str] = state.last_reference_ids
        self.removed_reference_tracks: Mapping[str, TrackEntry] = state.removed_reference_tracks
        self.removed_reference_equivalents: Mapping[str, Sequence[str]] = state.removed_reference_equivalents
        self.followed_mirrors: Mapping[str, int | None] = state.followed_mirrors
        self.audio_results: Mapping[str, tuple[str, bool]] = state.audio_results
        self.cadence_scopes: Set[str] = state.cadence_scopes

    # ----- pistes et sources ---------------------------------------------------------------------------------------

    def track(self, entry_id: str) -> TrackEntry | None:
        return next((track for track in self.tracks if track.entry_id == entry_id), None)

    def tracks_by_id(self) -> dict[str, TrackEntry]:
        return {track.entry_id: track for track in self.tracks}

    def type_inherits(self, entry: TrackEntry) -> bool:
        return type_inherits_source_sync(entry, self.sync_subtitles)

    def inherits(self, entry: TrackEntry) -> bool:
        """L'audio suit la source ; les sous-titres la suivent seulement en miroir ; une synchro propre l'en détache."""
        if entry.entry_id in self.own_ids:
            return False
        return self.type_inherits(entry)

    def source_index(self, file_id: str) -> int | None:
        for index, source_id in enumerate(self.sources):
            if source_id == file_id:
                return index
        return None

    def source_label(self, file_id: str) -> str:
        return self.source_labels.get(file_id, file_id)

    def file_has_shifted_timeline_tracks(self, file_id: str) -> bool:
        if not file_id:
            return False
        return any(
            entry.file_id == file_id
            and entry.track_type in {"audio", "subtitle"}
            and int(entry.time_shift_ms or 0) != 0
            # Synchro propre (piste recalée, sous-titre hors miroir) : la source n'en dépend pas.
            and self.inherits(entry)
            for entry in self.tracks
        )

    def source_audio_track(self, file_id: str) -> TrackEntry | None:
        """Première piste audio qui suit la synchro de la source (porte ses analyses de hauteur)."""
        return next((track for track in self.tracks
                     if track.file_id == file_id and track.track_type == "audio" and self.inherits(track)), None)

    def source_last_reference(self, file_id: str) -> TrackEntry | None:
        """Dernière référence audio de la synchro de la source (synchro sans lien), sinon celle choisie pour une piste
        qui la suit."""
        remembered = self.track(self.source_reference_ids.get(file_id, ""))
        if remembered is not None and remembered.file_id != file_id and remembered.is_audio:
            return remembered
        for track in self.tracks:
            if track.file_id == file_id and track.is_audio and self.inherits(track):
                reference = self.track(self.last_reference_ids.get(track.entry_id, ""))
                if reference is not None and reference.file_id != file_id and reference.is_audio:
                    return reference
        return None

    def own_cadence_references(self, entry: TrackEntry) -> list[TrackEntry]:
        """Références audio possibles pour trancher la conversion d'une synchro propre : dernière référence de la piste,
        sinon celles de sa source (piste détachée qui en a gardé la conversion)."""
        link = self.links.get(entry.file_id)
        candidates = (
            self.track(self.last_reference_ids.get(entry.entry_id, "")),
            self.track(link.reference_entry_id) if link is not None else None,
            self.source_last_reference(entry.file_id),
        )
        return [reference for reference in candidates if reference is not None and reference.is_audio]

    # ----- calibrations ----------------------------------------------------------------------------------------------

    def source_calibration(self, file_id: str) -> SyncCalibration:
        """Synchro appliquée à une source : calibration à coupures ou cadence, sinon son décalage."""
        source_index = self.source_index(file_id)
        stored = projected_calibration(self.calibrations.get(str(source_index))) if source_index is not None else None
        return stored or SyncCalibration.linear(int(self.source_offsets_ms.get(file_id, 0) or 0))

    def chapter_offset_ms(self, source_index: int | None) -> int:
        if source_index is None or source_index < 0 or source_index >= len(self.sources):
            return 0
        source_id = self.sources[source_index]
        if source_id in self.chapter_cancelled_ids:
            return 0
        return int(self.source_offsets_ms.get(source_id, 0) or 0)

    def chapter_calibration(self, source_index: int | None) -> SyncCalibration | None:
        """Chronologie des chapitres, y compris le décalage porté par un plan physique importé."""
        if source_index is None or source_index < 0 or source_index >= len(self.sources):
            return None
        if self.sources[source_index] in self.chapter_cancelled_ids:
            return None
        calibration = projected_calibration(self.calibrations.get(str(source_index)), "chapter")
        if calibration is not None and (calibration.changes_timeline or calibration.segments[0].shift_ms):
            return calibration
        return None

    def output_calibration(self, entry: TrackEntry) -> SyncCalibration:
        """Position d'une piste dans la sortie, comme la route la place : sous-titre placé par le miroir de la
        préparation physique (héritier sans décalage, calibration héritée sans effet sur un sous-titre, hors mode
        « offset ») → décalage des audios de sortie (cochés) qui suivent sa source ; sinon sa calibration ou son
        décalage (``track_sync_payload``)."""
        if (self.sync_mode == "physical" and str(self.sync_subtitles or "mirror") == "mirror"
                and entry.is_subtitle and self.inherits(entry) and not entry.time_shift_ms
                and not moves_subtitle(entry.sync_calibration) and not sync_rewrite_forced_offset(entry)):
            audio = next((track for track in self.tracks
                          if track.file_id == entry.file_id and track.is_audio and track.enabled
                          and self.inherits(track)), None)
            if audio is not None:
                return SyncCalibration.linear(int(audio.time_shift_ms or 0))
        return track_calibration(entry)

    def reference_calibration(self, link: SyncLink) -> SyncCalibration:
        """Position de la piste de référence dans la sortie (celle de sa source si elle n'est plus chargée)."""
        entry = self.track(link.reference_entry_id)
        return self.output_calibration(entry) if entry is not None else self.source_calibration(link.reference_file_id)

    def reference_position(self, reference: TrackEntry) -> SyncCalibration:
        """Position de sortie d'une référence : la sienne si elle est chargée, sinon celle de sa source (retirée)."""
        return (self.output_calibration(reference) if self.track(reference.entry_id) is not None
                else self.source_calibration(reference.file_id))

    def mirror_offsets(self) -> dict[str, int | None]:
        """Décalage porté par le miroir physique de chaque source (premier audio de sortie qui la suit ; None : aucun
        audio de sortie) ; vide hors mode physique en miroir."""
        if self.sync_mode != "physical" or str(self.sync_subtitles or "mirror") != "mirror":
            return {}
        offsets: dict[str, int | None] = {source_id: None for source_id in self.sources}
        for track in self.tracks:
            if (track.is_audio and track.enabled and offsets.get(track.file_id, 0) is None
                    and self.inherits(track)):
                offsets[track.file_id] = int(track.time_shift_ms or 0)
        return offsets

    def changed_mirrors(self) -> set[str]:
        """Sources dont le miroir physique a changé depuis le dernier suivi."""
        return {file_id for file_id, offset in self.mirror_offsets().items()
                if file_id in self.followed_mirrors and self.followed_mirrors[file_id] != offset}

    # ----- dépendances -----------------------------------------------------------------------------------------------

    def link_depth(self, file_id: str) -> int:
        """Nombre de liens entre sources au-dessus de ``file_id`` (0 : source sans lien)."""
        depth, seen = 0, {file_id}
        link = self.links.get(file_id)
        while link is not None and link.reference_file_id not in seen:
            seen.add(link.reference_file_id)
            depth += 1
            link = self.links.get(link.reference_file_id)
        return depth

    def track_depends_on(self, entry: TrackEntry, file_id: str = "", *, entry_id: str = "") -> bool:
        """La position de la piste découle-t-elle, même indirectement, de la synchro de la source `file_id`, ou de
        la position de la piste `entry_id` ?"""
        return self.dependency_hops(entry, file_id, entry_id=entry_id) is not None

    def dependency_hops(self, entry: TrackEntry, file_id: str = "", *, entry_id: str = "") -> int | None:
        """Nombre de liens entre sources traversés pour que la position de la piste dépende de la
        source `file_id` ou de la piste `entry_id` ; `None` : aucune dépendance.

        Recalages dans son fichier suivis jusqu'à la piste qui fixe sa position : synchro propre
        indépendante → aucune dépendance ; sinon synchro de sa source, chaîne des liens suivie
        piste par piste (piste de référence retirée : position de sa source, parcours repris de là).
        """
        tracks = self.tracks_by_id()
        seen: set[str] = set()
        current: TrackEntry | None = entry
        current_file = ""
        hops = 0
        while True:
            if current is not None:
                if current.entry_id in seen:
                    return None
                seen.add(current.entry_id)
                root = current
                inner: set[str] = set()
                while (link := self.track_links.get(root.entry_id)) is not None and root.entry_id not in inner:
                    if entry_id and link.reference_entry_id == entry_id:
                        return hops
                    inner.add(root.entry_id)
                    reference = tracks.get(link.reference_entry_id)
                    if reference is None:
                        break
                    root = reference
                if not self.inherits(root):
                    return None
                current_file = root.file_id
            elif f"file:{current_file}" in seen:
                return None
            else:
                seen.add(f"file:{current_file}")
            if file_id and current_file == file_id:
                return hops
            source_link = self.links.get(current_file)
            if source_link is None:
                return None
            hops += 1
            if entry_id and source_link.reference_entry_id == entry_id:
                return hops
            current = tracks.get(source_link.reference_entry_id)
            if current is None:
                current_file = source_link.reference_file_id

    def track_follows_track(self, entry_id: str, other_entry_id: str) -> bool:
        """Le recalage de la piste `entry_id` découle-t-il, même indirectement, de la position de `other_entry_id` ?"""
        seen: set[str] = set()
        link = self.track_links.get(entry_id)
        while link is not None and link.reference_entry_id not in seen:
            if link.reference_entry_id == other_entry_id:
                return True
            seen.add(link.reference_entry_id)
            link = self.track_links.get(link.reference_entry_id)
        return False

    def sync_follows_track(self, file_id: str, entry: TrackEntry) -> bool:
        """La synchro de `file_id` découle-t-elle, même indirectement, de la position de la piste `entry` ?

        Référence recalée dans son fichier à partir de `entry` (liens de piste) comprise.
        """
        if follows_track(self.links, file_id, entry.entry_id):
            return True
        seen: set[str] = set()
        link = self.links.get(file_id)
        while link is not None and link.reference_file_id not in seen:
            if self.track_follows_track(link.reference_entry_id, entry.entry_id):
                return True
            seen.add(link.reference_file_id)
            link = self.links.get(link.reference_file_id)
        return False

    # ----- politique des sous-titres image ---------------------------------------------------------------------------

    def measured_on_subtitle(self, file_id: str) -> bool:
        """Synchro de la source issue d'une mesure faite sur un sous-titre : lien de cette nature, ou synchro conservée
        après la disparition d'un tel lien."""
        link = self.links.get(file_id)
        if link is not None:
            return link.measured_kind == "subtitle"
        return file_id in self.subtitle_sources

    def subtitle_policy_bitmaps(self, file_id: str) -> list[TrackEntry]:
        """Sous-titres image qui suivent une source synchronisée par une mesure faite sur un sous-titre."""
        if not self.measured_on_subtitle(file_id):
            return []
        return [track for track in self.tracks
                if track.file_id == file_id and track.is_subtitle and not subtitle_sync_eligible(track)
                and self.inherits(track)]

    def bitmap_positions(self, file_id: str) -> dict[str, SyncCalibration]:
        """Positions de sortie des sous-titres image qui suivent leur source, avant le changement."""
        return {track.entry_id: self.output_calibration(track) for track in self.subtitle_policy_bitmaps(file_id)}

    def bitmap_cannot_follow_source(self, entry: TrackEntry) -> bool:
        """Sous-titre image d'une source à coupes ou cadence (instants des sous-titres) : il ne peut pas la suivre."""
        return (entry.is_subtitle and not subtitle_sync_eligible(entry) and self.type_inherits(entry)
                and effective_calibration(self.source_calibration(entry.file_id), "subtitle") is not None)

    # ----- synchros relatives (Synchro Studio) -----------------------------------------------------------------------

    def relative_sync_calibration(self, entry: TrackEntry, reference: TrackEntry | None) -> SyncCalibration:
        """Synchro de la piste exprimée face à l'audio d'origine de la référence (affichage du Synchro Studio) :
        positions de sortie (miroir physique compris), comme la validation."""
        current = self.output_calibration(entry)
        inherits = self.inherits(entry)
        if reference is None:
            return current
        if reference.file_id == entry.file_id:
            track_link = self.track_links.get(entry.entry_id)
            if track_link is not None and track_link.reference_entry_id == reference.entry_id:
                return track_link.relative
            if same_applied_sync(current, self.output_calibration(reference)):
                # Même fichier, même synchro appliquée (source, coupures, cadence) : aucun écart.
                return SyncCalibration.linear(0)
        link = self.links.get(entry.file_id) if inherits else None
        if link is not None and link.reference_file_id == reference.file_id and (
            link.reference_entry_id == reference.entry_id
            # Autre piste de la référence, à la même position (non recalée dans son fichier).
            or same_applied_sync(self.reference_calibration(link), self.output_calibration(reference))
        ):
            return link.relative.on_axis(entry.axis_lead_ms)  # mesurée peut-être sur une autre piste de la source
        position = self.output_calibration(reference)
        if effective_calibration(position) is None and not position.segments[0].shift_ms:
            return current
        return compose_calibrations(current, invert_calibration(position))

    def released_track_position(self, entry: TrackEntry) -> SyncCalibration:
        """Position de la piste une fois la synchro de sa source retirée : nulle si elle suit sa
        source, composée le long de ses recalages dans son fichier, inchangée sinon (synchro propre)."""
        tracks = self.tracks_by_id()
        relatives: list[SyncCalibration] = []
        seen: set[str] = set()
        current = entry
        while (link := self.track_links.get(current.entry_id)) is not None and current.entry_id not in seen:
            seen.add(current.entry_id)
            reference = tracks.get(link.reference_entry_id)
            if reference is None:
                break
            relatives.append(link.relative)
            current = reference
        if current.entry_id in self.track_links:
            position = track_calibration(current)
        elif self.inherits(current):
            position = SyncCalibration.linear(0)
        else:
            position = track_calibration(current)
        for relative in reversed(relatives):
            position = compose_calibrations(relative, position)
        return position

    def proposed_sync(self, target: TrackEntry, reference: TrackEntry, measured: SyncCalibration) -> SyncCalibration:
        """Synchro qui sera appliquée pour une mesure face à `reference` (sans rien modifier) :
        position de la référence composée, sauf boucle (sa synchro sera retirée)."""
        if reference.file_id == target.file_id:
            return measured
        # Boucle jugée comme à l'application : sous-titre à synchro propre → dépendance envers la piste elle-même
        # (`apply_track_only_sync`) ; sinon (héritière, audio propre qui rejoint sa source) → envers sa source
        # (`link_measured_sync`).
        inherits = self.inherits(target)
        if target.is_subtitle and not inherits:
            loop = self.track_depends_on(reference, entry_id=target.entry_id)
        else:
            # Audio propre : il rejoint d'abord sa source, une référence calée sur lui dépend alors de cette source.
            loop = self.track_depends_on(reference, target.file_id) or (
                not inherits and self.track_depends_on(reference, entry_id=target.entry_id))
        if loop:
            position = self.released_track_position(reference)
            if effective_calibration(position) is None and not position.segments[0].shift_ms:
                return measured
            return compose_calibrations(measured, position)
        return compose_calibrations(measured, self.reference_position(reference))

    def reference_track(self, reference_id: str) -> TrackEntry | None:
        """Référence chargée, sinon piste retirée que suit encore un lien (position de sa source)."""
        if not reference_id:
            return None
        return self.track(reference_id) or self.removed_reference_tracks.get(reference_id)

    def measured_reference_id(self, entry_id: str, reference_id: str) -> str | None:
        """Référence effective d'une synchro mesurée ou réglée face à ``reference_id``.

        Retirée entre-temps (variante) : la piste de la chaîne des remplacements que suit le lien de la source mesurée
        (même retirée : position de sa source), sinon la première équivalente encore chargée dont la position ne
        découle ni de la source mesurée ni de la piste mesurée (une piste à synchro propre la rejoint) ; None :
        aucune, la synchro (relative à elle) n'a plus de position à laquelle se rapporter.
        """
        tracks = self.tracks_by_id()
        if not reference_id or reference_id in tracks:
            return reference_id
        target = tracks.get(entry_id)
        link = self.links.get(target.file_id) if target is not None else None
        chain: list[str] = []
        queue = list(self.removed_reference_equivalents.get(reference_id, ()))
        seen = {reference_id}
        while queue:
            candidate_id = queue.pop(0)
            if candidate_id in seen:
                continue
            seen.add(candidate_id)
            if candidate_id in tracks:
                chain.append(candidate_id)
            else:
                # Remplaçante retirée à son tour : ses propres équivalentes.
                queue.extend(self.removed_reference_equivalents.get(candidate_id, ()))
        kept = self.removed_reference_tracks.get(link.reference_entry_id) if link is not None else None
        if (link is not None and target is not None and kept is not None and link.reference_entry_id in seen
                and not self.track_depends_on(kept, target.file_id, entry_id=target.entry_id)):
            # Le lien de la source mesurée suit encore une piste retirée de la chaîne (position de sa source) : la
            # mesure s'y rapporte, comme lui.
            return link.reference_entry_id
        if link is not None and link.reference_entry_id in chain:
            # Remplaçante que suit désormais le lien de la source mesurée : retenue d'abord.
            chain.remove(link.reference_entry_id)
            chain.insert(0, link.reference_entry_id)
        return next((
            candidate_id for candidate_id in chain
            if target is None or tracks[candidate_id].file_id == target.file_id
            or not self.track_depends_on(tracks[candidate_id], target.file_id, entry_id=target.entry_id)
        ), None)

    def positions(self, entry_id: str, reference_id: str = "") -> SyncPositions:
        """Positions de sortie de la cible, de la référence (piste retirée : position de sa source) et des pistes."""
        target = self.track(entry_id)
        reference = self.reference_track(reference_id)
        reference_position = self.reference_position(reference) if reference is not None else None
        tracks = {track.entry_id: self.output_calibration(track) for track in self.tracks
                  if track.track_type in {"audio", "subtitle"}}
        return SyncPositions(
            target=tracks.get(entry_id) if target is not None else None,
            reference=reference_position,
            tracks=MappingProxyType(tracks),
            audio=MappingProxyType({track.entry_id: tracks[track.entry_id] for track in self.tracks
                                    if track.track_type == "audio"}),
        )


# =============================================================================
# Machine de décision
# =============================================================================

class SyncMachine(SyncView):
    """Règles d'application d'une synchro, sur une copie de l'état ; effets consignés, jamais exécutés."""

    def __init__(self, state: SyncPanelState) -> None:
        super().__init__(state)
        self.tracks: list[TrackEntry] = [snapshot_track(track) for track in state.tracks]
        self.calibrations: dict[str, Any] = dict(state.calibrations)
        self.source_offsets_ms: dict[str, int] = dict(state.source_offsets_ms)
        self.links: dict[str, SyncLink] = dict(state.links)
        self.track_links: dict[str, SyncLink] = dict(state.track_links)
        self.own_ids: set[str] = set(state.own_ids)
        self.auto_ids: set[str] = set(state.auto_ids)
        self.policy_offset_ids: set[str] = set(state.policy_offset_ids)
        self.subtitle_sources: set[str] = set(state.subtitle_sources)
        self.chapter_cancelled_ids: set[str] = set(state.chapter_cancelled_ids)
        self.cadence_declined_ids: set[str] = set(state.cadence_declined_ids)
        self.source_reference_ids: dict[str, str] = dict(state.source_reference_ids)
        self.last_reference_ids: dict[str, str] = dict(state.last_reference_ids)
        self.audio_results: dict[str, tuple[str, bool]] = dict(state.audio_results)
        self.cadence_scopes: set[str] = set(state.cadence_scopes)
        self._base = state
        self._mirrors_followed = False
        self.effects: list[SyncEffect] = []
        self.refresh_tracks = False
        self.refresh_preview = False
        self.edited = False  # retouches changées : affichage à rafraîchir, aucune synchro à suivre

    # ----- état et décision ------------------------------------------------------------------------------------------

    def working(self, entry: TrackEntry) -> TrackEntry:
        """Copie de travail d'une piste du panneau (piste absente du tableau : elle-même, comme le panneau la
        modifiait)."""
        return self.track(entry.entry_id) or entry

    def resolve(self, entry: TrackEntry | None) -> TrackEntry | None:
        """Copie de travail d'une piste éventuelle (``working``)."""
        return None if entry is None else self.working(entry)

    def state(self) -> SyncPanelState:
        """État obtenu, figé (la machine peut continuer sans le modifier). Mesures audio mémorisées : celles des pistes
        dont la synchro automatique est encore appliquée."""
        return replace(
            self._base, tracks=tuple(self.tracks), calibrations=self.calibrations,
            source_offsets_ms=self.source_offsets_ms, links=self.links, track_links=self.track_links,
            own_ids=self.own_ids, auto_ids=self.auto_ids, policy_offset_ids=self.policy_offset_ids,
            subtitle_sources=self.subtitle_sources, chapter_cancelled_ids=self.chapter_cancelled_ids,
            cadence_declined_ids=self.cadence_declined_ids, source_reference_ids=self.source_reference_ids,
            last_reference_ids=self.last_reference_ids, followed_mirrors=self.followed_mirrors,
            audio_results={entry_id: result for entry_id, result in self.audio_results.items()
                           if entry_id in self.auto_ids},
            cadence_scopes=self.cadence_scopes,
        ).frozen()

    def decision(self, outcome: SyncOutcome | None = None, positions: SyncPositions | None = None) -> SyncDecision:
        return SyncDecision(
            state=self.state(), effects=tuple(self.effects), positions=positions, outcome=outcome or SyncOutcome(),
            refresh_tracks=self.refresh_tracks or self.edited, refresh_preview=self.refresh_preview or self.edited,
            followed_mirrors=MappingProxyType(dict(self.followed_mirrors)) if self._mirrors_followed else None,
        )

    # ----- effets ----------------------------------------------------------------------------------------------------

    def log(self, level: str, message: str) -> None:
        self.effects.append(LogEffect(level, message))

    def forget_source_analyses(self, file_id: str) -> None:
        """Synchro de la source refaite ou retirée : ses analyses de hauteur en cours abandonnées."""
        self.cadence_scopes.discard(file_id)
        self.effects.append(ForgetAnalysesEffect(file_id))

    def forget_track_analyses(self, entry_id: str) -> None:
        """Analyses de hauteur de la synchro propre de la piste abandonnées (lien retiré ou remplacé)."""
        self.cadence_scopes.discard(f"track:{entry_id}")
        self.effects.append(ForgetAnalysesEffect(f"track:{entry_id}"))

    def schedule_cadence(self, entry: TrackEntry, reference: TrackEntry | None,
                         relative: SyncCalibration | None = None) -> None:
        """Méthode « auto » éventuellement à trancher (le panneau lance l'analyse si besoin).

        Référence retirée que suit encore un lien : une piste restante du même flux porte l'analyse (même son), sur la
        synchro relative à la piste retirée."""
        if reference is not None and self.track(reference.entry_id) is None:
            relative = relative or self.relative_sync_calibration(entry, reference)
            reference = self._same_stream_track(reference)
        self.effects.append(CadenceEffect(entry.entry_id, reference.entry_id if reference is not None else "",
                                          relative))

    def _same_stream_track(self, gone: TrackEntry) -> TrackEntry | None:
        """Piste chargée du même flux qu'une piste retirée (piste d'origine d'abord)."""
        return min((track for track in self.tracks if track.file_id == gone.file_id and track.mkv_tid == gone.mkv_tid
                    and track.track_type == gone.track_type), key=lambda track: track.is_new, default=None)

    def schedule_own_cadence(self, entry: TrackEntry) -> None:
        """Synchro propre à conversion « auto » non tranchée : analyse face à sa dernière référence, sinon face à celle
        de sa source."""
        references = self.own_cadence_references(entry) if track_calibration(entry).cadence_method_undecided else []
        if references:
            self.effects.append(CadenceEffect(entry.entry_id, references[0].entry_id,
                                              alternatives=tuple(track.entry_id for track in references[1:])))

    def forget_audio_results(self, file_id: str) -> None:
        """Synchro de la source refaite : les mesures audio mémorisées pour ses pistes ne valent plus."""
        for entry_id in [entry_id for entry_id in self.audio_results
                         if (track := self.track(entry_id)) is not None and track.file_id == file_id]:
            del self.audio_results[entry_id]

    def set_time_shift(self, entry: TrackEntry, offset_ms: int) -> bool:
        """Décalage de la piste dans le tableau (``update_time_shift``) ; faux si elle n'y est pas."""
        live = self.track(entry.entry_id)
        if live is None:
            return False
        live.time_shift_ms = int(offset_ms)
        return True

    def negligible_sync_offset(self, offset_ms: int, calibration: SyncCalibration | None,
                               entry: TrackEntry | None) -> bool:
        """Décalage constant ≤ 5 ms : synchro non appliquée, consigné au journal."""
        if effective_calibration(calibration) is not None:
            # Coupures ou conversion de cadence : la piste doit être réécrite.
            return False
        if abs(int(offset_ms)) > NEGLIGIBLE_SYNC_MS:
            return False
        self.log("INFO", translate_text(
            "Décalage mesuré {offset} ms (≤ {limit} ms) : synchronisation non appliquée, piste #{idx} non modifiée. "
            "Ajuster manuellement dans le Synchro Studio si souhaité.",
            offset=f"{int(offset_ms):+d}", limit=NEGLIGIBLE_SYNC_MS, idx=entry.mkv_tid if entry is not None else "?",
        ))
        return True

    def remember_reference(self, entry: TrackEntry, reference: TrackEntry) -> None:
        """Référence choisie pour la piste : présélectionnée ensuite ; session à sauvegarder si elle change."""
        if self.inherits(entry) and reference.file_id != entry.file_id:
            self.source_reference_ids[entry.file_id] = reference.entry_id
        if self.last_reference_ids.get(entry.entry_id) == reference.entry_id:
            return
        self.last_reference_ids[entry.entry_id] = reference.entry_id
        self.effects.append(ReferenceEffect(entry.entry_id))

    def note_cadence_choice(self, file_id: str, declined: bool, calibration: SyncCalibration) -> None:
        """Studio validé : conversion proposée décochée mémorisée pour la source, plus recochée d'office ; validée avec
        conversion, le refus est oublié."""
        if declined:
            self.cadence_declined_ids.add(file_id)
        elif calibration.cadence_mismatch is not None:
            self.cadence_declined_ids.discard(file_id)

    # ----- synchro des sources ---------------------------------------------------------------------------------------

    def apply_time_shift_to_source_tracks(self, file_id: str, offset_ms: int) -> bool:
        if not file_id:
            return False
        updated = False
        for entry in self.tracks:
            if entry.file_id != file_id or not self.inherits(entry):
                continue
            if self.set_time_shift(entry, int(offset_ms)):
                updated = True
        return updated

    def apply_source_sync_offset(self, file_id: str, offset_ms: int, *, previous_calibration: object = CURRENT) -> bool:
        """Décalage de la source ; ``previous_calibration`` : calibration avant ce changement (chapitres)."""
        if not file_id:
            return False
        offset_ms = int(offset_ms)
        source_index = self.source_index(file_id)
        old_chapter_offset_ms = self.chapter_offset_ms(source_index)
        if offset_ms:
            self.source_offsets_ms[file_id] = offset_ms
        else:
            self.source_offsets_ms.pop(file_id, None)
        self.chapter_cancelled_ids.discard(file_id)
        # Synchro active (`track_sync_active`) : décalage, ou coupes / cadence même au départ à 0 ms.
        stored = self.calibrations.get(str(source_index))
        for track in self.tracks:
            if track.file_id == file_id and self.inherits(track):
                if offset_ms or effective_calibration(stored, track.track_type) is not None:
                    self.auto_ids.add(track.entry_id)
                else:
                    self.auto_ids.discard(track.entry_id)
        updated = self.apply_time_shift_to_source_tracks(file_id, offset_ms)
        current = self.chapter_calibration(source_index)
        old = current if previous_calibration is CURRENT else previous_calibration
        self.effects.append(ChapterEffect(
            source_index, old_chapter_offset_ms, self.chapter_offset_ms(source_index),
            old if isinstance(old, SyncCalibration) else None, current,
        ))
        self.refresh_tracks = True
        return updated or source_index is not None

    def sync_entry_calibrations(self, tracks: Iterable[TrackEntry] | None = None) -> None:
        """Calibration de leur source posée sur les pistes (défaut : toutes) qui la suivent (piste propre : la
        sienne)."""
        for entry in self.tracks if tracks is None else tracks:
            if not self.inherits(entry):
                # Sous-titre hors miroir : sa synchro propre (coupures, cadence) reste la sienne.
                continue
            entry.sync_calibration = self.calibrations.get(str(self.source_index(entry.file_id)))

    def set_source_calibration(self, file_id: str, calibration: SyncCalibration, *, negligible: bool = False) -> bool:
        """Synchro de toute la source : pistes audio / sous-titres et chapitres. `negligible` : non appliquée."""
        if not file_id:
            return False
        source_index = self.source_index(file_id)
        previous = self.chapter_calibration(source_index)
        stored = None if negligible else effective_calibration(calibration)
        # Instants des sous-titres seuls : une correction de hauteur audio sans coupe ni cadence reste un décalage.
        subtitle_constant = stored is None or effective_calibration(stored, "subtitle") is None
        if subtitle_constant:
            self.release_policy_protections(file_id)  # sous-titres image protégés : de nouveau décalés
        # Positions des sous-titres image d'une source mesurée sur un sous-titre, lues avant tout changement.
        kept = {} if subtitle_constant else self.bitmap_positions(file_id)
        if source_index is not None:
            if stored is not None:
                self.calibrations[str(source_index)] = stored.to_dict()
            else:
                self.calibrations.pop(str(source_index), None)
        offset = 0 if negligible else round(calibration.segments[0].shift_ms)
        updated = self.apply_source_sync_offset(file_id, offset, previous_calibration=previous)
        self.sync_entry_calibrations()
        self.apply_bitmap_policy(file_id, kept, constant=subtitle_constant)
        return updated

    def drop_source_link(self, file_id: str) -> SyncLink | None:
        """Lien de la source retiré, sa synchro conservée : la nature de la mesure reste connue."""
        link = self.links.pop(file_id, None)
        if link is not None and link.measured_kind == "subtitle":
            self.subtitle_sources.add(file_id)
        return link

    def release_source_sync(self, file_id: str) -> None:
        """Synchro de la source retirée : plus de lien, ses analyses de hauteur abandonnées, ses
        dépendantes suivent sa position d'origine. Sous-titres image placés par la politique d'une mesure sous-titre
        rendus à la source (protection levée, décalage conteneur forcé retiré)."""
        self.links.pop(file_id, None)
        self.subtitle_sources.discard(file_id)
        self.release_source_policy(file_id)
        self.forget_source_analyses(file_id)
        self.propagate_sync({file_id})

    def detach_linear_source_calibration(self, file_id: str, edited_ids: set[str]) -> bool:
        """Convertit le décalage importé en valeurs par piste avant une saisie individuelle."""
        source_index = self.source_index(file_id)
        key = str(source_index)
        calibration = projected_calibration(self.calibrations.get(key))
        if calibration is None or effective_calibration(calibration) is not None:
            return False
        for track in self.tracks:
            if track.file_id != file_id or not self.inherits(track):
                continue
            applied = projected_calibration(track.sync_calibration) or calibration
            if effective_calibration(applied) is not None:
                continue
            if track.entry_id not in edited_ids:
                track.time_shift_ms = round(applied.segments[0].shift_ms)
            track.sync_calibration = None
        # Les chapitres gardent leur position ; les pistes non éditées gardent leur décalage réel.
        self.source_offsets_ms[file_id] = round(calibration.segments[0].shift_ms)
        self.calibrations.pop(key, None)
        self.refresh_tracks = True
        return True

    # ----- politique des sous-titres image ---------------------------------------------------------------------------

    def release_policy_protections(self, file_id: str) -> None:
        """Lien mesuré sur un sous-titre redevenu constant : les sous-titres image que la politique avait protégés
        (coupes ou cadence) suivent de nouveau leur source (décalage conteneur forcé ensuite)."""
        if not self.measured_on_subtitle(file_id):
            return
        for track in list(self.tracks):
            if (track.file_id == file_id and track.is_subtitle and not subtitle_sync_eligible(track)
                    and track.sync_own == SYNC_OWN_PROTECTED and track.entry_id in self.own_ids
                    and self.type_inherits(track)):
                self.release_track_sync(track, reapply_policy=False)

    def release_source_policy(self, file_id: str) -> None:
        """Synchro de la source annulée : les sous-titres image que la politique d'une mesure sous-titre avait
        protégés la suivent de nouveau, et le décalage conteneur forcé de ceux qui la suivent est retiré."""
        for track in list(self.tracks):
            if (track.file_id == file_id and track.is_subtitle and not subtitle_sync_eligible(track)
                    and track.sync_own == SYNC_OWN_PROTECTED and track.entry_id in self.own_ids
                    and self.type_inherits(track)):
                self.release_track_sync(track, reapply_policy=False)
        for track in self.tracks:
            if (track.file_id == file_id and track.entry_id in self.policy_offset_ids
                    and self.inherits(track)):
                self.policy_offset_ids.discard(track.entry_id)
                track.sync_rewrite_mode = ""

    def release_policy_offsets(self) -> None:
        """Décalages conteneur forcés par la politique d'une mesure sous-titre retirés (annulation de toutes les
        synchros, réinitialisation) : mode de réécriture des pistes rendu à son défaut."""
        for track in self.tracks:
            if track.entry_id in self.policy_offset_ids:
                track.sync_rewrite_mode = ""
        self.policy_offset_ids.clear()

    def apply_bitmap_policy(self, file_id: str, kept: Mapping[str, SyncCalibration], *, constant: bool) -> None:
        """Politique d'une mesure sous-titre (réappliquée à chaque recomposition du lien) : synchro de source constante
        → sous-titres image en décalage conteneur forcé ; à coupes ou cadence → position conservée (synchro propre
        ``protected``) et avertissement. Lien d'une autre nature : décalage forcé posé par cette politique retiré."""
        bitmaps = self.subtitle_policy_bitmaps(file_id)
        if not bitmaps:
            if self.measured_on_subtitle(file_id):
                return  # sous-titres image déjà protégés : position et décalage conteneur forcé gardés
            for track in self.tracks:
                # Seuls les sous-titres image qui suivent de nouveau leur source le perdent : une synchro propre
                # (protégée ou saisie, qu'une mesure audio ne lève pas) garde son décalage conteneur forcé (jamais
                # préparé).
                if (track.file_id == file_id and track.entry_id in self.policy_offset_ids
                        and self.inherits(track)):
                    self.policy_offset_ids.discard(track.entry_id)
                    track.sync_rewrite_mode = ""
            return
        for track in bitmaps:
            # Position constante dans les deux cas : décalage conteneur forcé (jamais de préparation physique d'un
            # sous-titre image, refusée).
            if track.sync_rewrite_mode != SYNC_REWRITE_MODE_OFFSET:
                track.sync_rewrite_mode = SYNC_REWRITE_MODE_OFFSET
                self.policy_offset_ids.add(track.entry_id)
            if constant:
                continue
            position = kept.get(track.entry_id) or SyncCalibration.linear(int(track.time_shift_ms or 0))
            own_track_payload(track, position, SYNC_OWN_PROTECTED)
            self.own_ids.add(track.entry_id)
            self.log("WARN", translate_text(PROTECTED_WARNING, track=track.mkv_tid, source=self.source_label(file_id)))

    def reapply_subtitle_link_policy(self, file_id: str) -> None:
        """Piste revenue à une source synchronisée par une mesure sous-titre : politique de la mesure appliquée aux
        sous-titres image qui la suivent (décalage conteneur forcé, protection si coupes ou cadence). Source qui ne
        l'est plus (synchro annulée pendant que la piste était propre) : décalage forcé d'une ancienne politique
        retiré."""
        constant = effective_calibration(self.source_calibration(file_id), "subtitle") is None
        self.apply_bitmap_policy(file_id, {}, constant=constant)

    # ----- synchros propres et recalages dans le fichier -------------------------------------------------------------

    def forget_track_link(self, entry_id: str) -> bool:
        """Lien de recalage retiré : son analyse de hauteur éventuelle n'est plus attendue par le
        traitement. Retourne vrai s'il existait."""
        removed = self.track_links.pop(entry_id, None) is not None
        self.forget_track_analyses(entry_id)
        return removed

    def link_track_sync(self, entry: TrackEntry, reference: TrackEntry, relative: SyncCalibration) -> None:
        """Recalage d'une piste face à une autre piste de son fichier (Synchro Studio) : synchro propre,
        mémorisée face à sa référence ; la piste suit ensuite sa position, synchro de la source comprise.

        Référence recalée à partir de cette piste (boucle) : son recalage est retiré, le nouveau prime.
        """
        if self.track_follows_track(reference.entry_id, entry.entry_id):
            self.release_track_sync(reference)
            self.log("INFO", translate_text(
                "La piste de référence #{reference} était recalée à partir de la piste #{target} : "
                "son recalage est retiré, le nouveau prime.",
                reference=reference.mkv_tid, target=entry.mkv_tid,
            ))
            # Référence revenue à la synchro de sa source : les sources liées à elle suivent.
            self.propagate_sync(set(), {reference.entry_id})
        if self.type_inherits(entry):
            # Piste qui suivait sa source (audio, sous-titre en miroir) : détachée.
            self.own_ids.add(entry.entry_id)
        entry.sync_own = "user"
        self.forget_track_analyses(entry.entry_id)
        self.track_links[entry.entry_id] = SyncLink(entry.file_id, reference.entry_id, relative)
        # Source liée à cette piste dont dépend désormais la référence : boucle, son lien est abandonné.
        self.break_sync_loops(entry.entry_id)

    def release_track_sync(self, entry: TrackEntry, *, reapply_policy: bool = True) -> None:
        """Synchro propre de la piste retirée : une piste qui suivait sa source la suit de nouveau.

        `reapply_policy` faux : l'appelant applique lui-même la politique d'une mesure sous-titre, sur la synchro de
        source qu'il s'apprête à poser (levée d'une protection, annulation de la source).
        """
        self.forget_track_link(entry.entry_id)
        entry.sync_calibration = None
        entry.sync_own = ""
        offset = 0
        if entry.entry_id in self.own_ids:
            self.own_ids.discard(entry.entry_id)
            self.sync_entry_calibrations([entry])
            offset = round(self.source_calibration(entry.file_id).segments[0].shift_ms)
        self.set_time_shift(entry, offset)
        if self.inherits(entry) and track_sync_active(entry):
            # Elle rejoint une source synchronisée : sa synchro reste annulable.
            self.auto_ids.add(entry.entry_id)
        else:
            self.auto_ids.discard(entry.entry_id)
        self.break_sync_loops(entry.entry_id)
        if reapply_policy and entry.is_subtitle and self.inherits(entry):
            # Sous-titre image revenu à une source mesurée sur un sous-titre : politique de la mesure.
            self.reapply_subtitle_link_policy(entry.file_id)

    def apply_track_only_sync(self, entry: TrackEntry, reference: TrackEntry | None,
                              measured: SyncCalibration, origin: str, *, manual: bool = False) -> bool:
        """Synchro propre (sous-titre hors miroir, synchro importée) : elle ne porte que sur la piste,
        jamais sur les autres pistes de sa source.

        Décalage constant : champ de la piste. Coupures ou cadence : calibration propre à la piste
        (`track_sync_payload`), piste réécrite. Pas de lien : la piste ne suit pas sa référence ;
        les sources synchronisées face à elle suivent sa nouvelle position.
        `manual` : réglage du Synchro Studio, appliqué même sous le seuil d'un décalage négligeable.
        Retourne vrai si une synchro a été appliquée.
        """
        if reference is None or reference.file_id != entry.file_id:
            # Référence d'un autre fichier : la piste ne suit plus une piste de son fichier.
            self.forget_track_link(entry.entry_id)
        released = ""
        if (reference is not None and reference.file_id != entry.file_id
                and self.track_depends_on(reference, entry_id=entry.entry_id)):
            # Référence synchronisée à partir de cette piste (boucle) : sa synchro est retirée, la mesure prime.
            released = reference.file_id
            self.links.pop(released, None)
            self.subtitle_sources.discard(released)
            self.forget_source_analyses(released)
            # Sous-titres image protégés par la politique de son lien : rendus à la source libérée.
            self.release_source_policy(released)
            self.set_source_calibration(released, SyncCalibration.linear(0))
            # Pistes recalées de la source libérée : à jour avant de lire la position de la référence.
            self.follow_track_links()
            self.log("INFO", translate_text(
                "La source de référence « {reference} » était synchronisée à partir de « {target} » : "
                "sa synchro est retirée, la nouvelle mesure prime.",
                reference=self.source_label(released), target=self.source_label(entry.file_id),
            ))
        position = self.reference_position(reference) if reference is not None else SyncCalibration.linear(0)
        calibration = compose_calibrations(measured, position).for_track(entry.track_type)
        stored = effective_calibration(calibration, entry.track_type)
        offset = round(calibration.segments[0].shift_ms)
        if not manual and self.negligible_sync_offset(offset, calibration, entry):
            offset = 0
        imported = entry.entry_id in self.own_ids
        if stored is None:
            # Synchro propre (marqueur `user` ci-dessous) : calibration écrite même constante, 0 ms comprise
            # (sinon une piste importée ou recalée dans son fichier suivrait sa source).
            stored = SyncCalibration.linear(offset)
        entry.sync_calibration = stored.to_dict()
        entry.sync_own = "user"  # position voulue par l'utilisateur (mesure, studio, saisie), 0 ms compris
        rewritten = effective_calibration(stored, entry.track_type) is not None
        if rewritten:
            self.log("WARN", translate_text(
                "{origin} : coupures ou cadence propres à la piste #{idx} (synchro propre) : "
                "piste réécrite, les autres pistes de sa source ne sont pas concernées.",
                origin=origin, idx=entry.mkv_tid,
            ) if imported else translate_text(
                "{origin} : coupures ou cadence propres à la piste #{idx} (sous-titres sans recalage miroir) : "
                "sous-titre réécrit, l'audio de sa source n'est pas concerné.",
                origin=origin, idx=entry.mkv_tid,
            ))
            for line in stored.summary_lines():
                self.log("INFO", f"  • {line}")
        self.set_time_shift(entry, offset)
        applied = bool(offset) or rewritten
        if applied:
            self.auto_ids.add(entry.entry_id)
        else:
            self.auto_ids.discard(entry.entry_id)
        # Piste déplacée seule : sa source ne bouge pas, les sources liées à la piste suivent.
        self.propagate_sync({released} if released else set(), {entry.entry_id})
        self.refresh_tracks = True
        self.refresh_preview = True
        if applied:
            self.log("OK", translate_text(
                "{origin} : décalage {offset} ms appliqué à la piste #{idx} seule (synchro propre).",
                origin=origin, offset=f"{offset:+d}", idx=entry.mkv_tid,
            ) if imported else translate_text(
                "{origin} : décalage {offset} ms appliqué à la piste #{idx} seule (sous-titres sans recalage miroir).",
                origin=origin, offset=f"{offset:+d}", idx=entry.mkv_tid,
            ))
        return applied

    # ----- liens entre sources et propagation ------------------------------------------------------------------------

    def break_sync_loops(self, rejoined: str = "") -> None:
        """Liens de sources devenus circulaires (piste de référence revenue à la synchro de sa source,
        elle-même liée à la cible) : abandonnés, la source garde sa synchro. Les liens les plus proches
        de la piste `rejoined` (celle qui a fermé la boucle) sont examinés d'abord."""
        tracks = self.tracks_by_id()

        def distance(link: SyncLink) -> float:
            """Liens entre sources séparant la référence du lien de la piste modifiée : le plus proche,
            celui qui ferme la boucle, est examiné d'abord."""
            if not rejoined:
                return 0
            if link.reference_entry_id == rejoined:
                return 0
            reference = tracks.get(link.reference_entry_id)
            hops = self.dependency_hops(reference, entry_id=rejoined) if reference is not None else None
            return float("inf") if hops is None else hops

        links = sorted(self.links.items(), key=lambda item: distance(item[1]))
        for file_id, link in links:
            if file_id not in self.links:
                continue
            reference = tracks.get(link.reference_entry_id)
            if reference is not None and self.track_depends_on(reference, file_id):
                self.drop_source_link(file_id)
                self.forget_source_analyses(file_id)
                self.log("INFO", translate_text(
                    "Synchro de « {source} » : sa référence suit désormais cette source (boucle) ; "
                    "la synchro est conservée, elle ne suit plus sa référence.",
                    source=self.source_label(file_id),
                ))

    def settled_reference_calibration(self, link: SyncLink, moved: set[str]) -> SyncCalibration:
        """Position de la référence d'un lien pendant une propagation en cascade : pistes recalées dans leur fichier
        suivies d'abord (une source recalculée dans le même passage déplace ses pistes recalées), jamais une position
        provisoire (une dépendante recalculée deux fois déplacerait des chapitres édités). Pistes déplacées ajoutées à
        ``moved`` : les sources qui les suivent sont recalculées ensuite."""
        if self.track_links:
            moved |= self.follow_track_links()
        return self.reference_calibration(link)

    def follow_track_links(self, *, log: bool = True) -> set[str]:
        """Pistes recalées face à une piste de leur fichier : recalculées d'après la position de leur
        référence, en cascade (réglage manuel : aucun seuil de décalage négligeable).
        Retourne les pistes déplacées ; `log` faux : sans journal (restauration)."""
        tracks = self.tracks_by_id()
        moved: set[str] = set()
        for _ in range(len(self.track_links)):
            changed = False
            for entry_id, link in list(self.track_links.items()):
                entry, reference = tracks.get(entry_id), tracks.get(link.reference_entry_id)
                if entry is None or reference is None:
                    continue
                calibration = compose_calibrations(
                    link.relative, self.output_calibration(reference),
                ).for_track(entry.track_type)
                offset = round(calibration.segments[0].shift_ms)
                # Comme `apply_track_only_sync` : constante gardée (piste annulable, jamais
                # retombée sur la calibration de sa source, même restaurée sans calibration).
                stored = effective_calibration(calibration, entry.track_type) or SyncCalibration.linear(offset)
                if (entry.sync_calibration is not None
                        and same_applied_sync(stored, track_calibration(entry))):
                    continue
                entry.sync_calibration = stored.to_dict()
                self.set_time_shift(entry, offset)
                if offset or effective_calibration(stored, entry.track_type) is not None:
                    self.auto_ids.add(entry.entry_id)
                else:
                    self.auto_ids.discard(entry.entry_id)
                if log:
                    self.log("INFO", translate_text(
                        "Recalage de la piste #{idx} recalculé : elle suit la piste #{reference} ({offset} ms).",
                        idx=entry.mkv_tid, reference=reference.mkv_tid, offset=f"{offset:+d}",
                    ))
                changed = True
                moved.add(entry.entry_id)
            if not changed:
                break
        if moved:
            self.refresh_tracks = True
        return moved

    def follow_moved_tracks(self, entry_ids: set[str]) -> set[str]:
        """Sources liées à une piste déplacée seule (synchro propre, recalage : sa source ne bouge pas) :
        recalculées d'après sa position. Retourne les sources modifiées."""
        recomputed: set[str] = set()
        if not entry_ids:
            return recomputed
        for file_id, link in list(self.links.items()):
            if link.reference_entry_id not in entry_ids:
                continue
            calibration = compose_calibrations(link.relative, self.reference_calibration(link))
            negligible = is_negligible(calibration)
            if same_applied_sync(SyncCalibration.linear(0) if negligible else calibration,
                                 self.source_calibration(file_id)):
                continue
            self.set_source_calibration(file_id, calibration, negligible=negligible)
            self.log("INFO", translate_text(
                "Synchro de « {source} » recalculée : elle suit sa référence « {reference} » ({offset} ms).",
                source=self.source_label(file_id),
                reference=self.source_label(link.reference_file_id),
                offset=f"{0 if negligible else round(calibration.segments[0].shift_ms):+d}",
            ))
            recomputed.add(file_id)
        return recomputed

    def link_measured_sync(self, target_file_id: str, reference: TrackEntry | None,
                           measured: SyncCalibration, measured_kind: str = "audio") -> tuple[SyncCalibration, str]:
        """Synchro de la cible sur la sortie, d'après une mesure faite face à l'audio d'origine de `reference`.

        Référence synchronisée par ailleurs (autre source, décalage saisi) : la cible suit sa
        position dans la sortie. Référence synchronisée à partir de la cible (boucle) : sa synchro
        est retirée, la nouvelle mesure prime ; sa source est retournée pour recalculer ses
        dépendantes. Le lien est mémorisé : la cible suivra les changements de sa référence.
        """
        self.forget_source_analyses(target_file_id)
        # Nouvelle mesure : sa nature remplace celle d'une synchro conservée sans lien.
        self.subtitle_sources.discard(target_file_id)
        if reference is None or not reference.file_id or reference.file_id == target_file_id:
            self.links.pop(target_file_id, None)
            if measured_kind == "subtitle":
                self.subtitle_sources.add(target_file_id)
            return measured, ""
        released = ""
        if self.track_depends_on(reference, target_file_id):
            released = reference.file_id
            self.links.pop(released, None)
            self.subtitle_sources.discard(released)
            self.forget_source_analyses(released)
            # Sous-titres image protégés par la politique de son lien : rendus à la source libérée.
            self.release_source_policy(released)
            self.set_source_calibration(released, SyncCalibration.linear(0))
            # Pistes recalées de la source libérée : à jour avant de lire la position de la référence.
            self.follow_track_links()
            self.log("INFO", translate_text(
                "La source de référence « {reference} » était synchronisée à partir de « {target} » : "
                "sa synchro est retirée, la nouvelle mesure prime.",
                reference=self.source_label(released), target=self.source_label(target_file_id),
            ))
        link = SyncLink(reference.file_id, reference.entry_id, measured, measured_kind)
        self.links[target_file_id] = link
        self.source_reference_ids[target_file_id] = reference.entry_id
        position = self.reference_calibration(link)
        if effective_calibration(position) is not None or position.segments[0].shift_ms:
            self.log("INFO", translate_text(
                "La référence « {reference} » est elle-même synchronisée : la cible suit sa position dans la sortie.",
                reference=self.source_label(reference.file_id),
            ))
        return replace(compose_calibrations(measured, position), quick_check=measured.quick_check), released

    def propagate_sync(self, changed: set[str], moved_tracks: set[str] | None = None) -> bool:
        """Sources synchronisées face à une source modifiée (`changed`) ou à une piste déplacée seule
        (`moved_tracks` : synchro propre, recalage ; sa source n'est pas tenue pour modifiée, elle
        reste recalculable si sa propre référence bouge) : recalculées, elles suivent leur référence.

        Retourne vrai si une synchro a changé.
        """
        pending_files = {file_id for file_id in changed if file_id}
        pending_tracks = set(moved_tracks or ())
        any_change = False
        # Liens entre fichiers sans boucle (`break_sync_loops`, refus à la création) : passes bornées.
        for _ in range(2 * (len(self.links) + len(self.track_links)) + 2):
            settled: set[str] = set()
            updates = propagate(
                self.links, pending_files,
                reference_position=lambda link: self.settled_reference_calibration(link, settled),
                current=self.source_calibration,
                apply=lambda file_id, calibration, negligible: self.set_source_calibration(
                    file_id, calibration, negligible=negligible)) if pending_files else []
            for file_id, reference_file_id, offset in updates:
                self.log("INFO", translate_text(
                    "Synchro de « {source} » recalculée : elle suit sa référence « {reference} » ({offset} ms).",
                    source=self.source_label(file_id),
                    reference=self.source_label(reference_file_id),
                    offset=f"{offset:+d}",
                ))
            # Sources liées aux pistes déplacées seules, puis pistes recalées qui suivent leur référence.
            pending_files = self.follow_moved_tracks(pending_tracks | settled)
            pending_tracks = self.follow_track_links() if self.track_links else set()
            any_change = (any_change or bool(updates) or bool(settled) or bool(pending_files)
                          or bool(pending_tracks))
            if not pending_files and not pending_tracks:
                break
        if any_change:
            self.refresh_tracks = True
        return any_change

    def follow_mirror_changes(self, settled: str = "") -> bool:
        """Miroir physique d'une source modifié (audio de sortie coché ou décoché, un par un, en groupe ou par un
        profil ; audio devenu propre ou revenu à sa source ; synchro changée) : position de sortie de ses sous-titres
        changée, les synchros liées à cette source suivent. ``settled`` : source dont la synchro vient d'être posée
        sur ces positions, jamais recalculée (un réglage manuel de quelques ms y passerait pour négligeable).

        Retourne vrai si une synchro a changé.
        """
        changed = self.changed_mirrors()
        moved = False
        if changed:
            # Une source à la fois : `propagate` ne recalcule pas les sources qu'on lui donne, or une source dont le
            # miroir a changé peut être la cible liée d'une autre (référence et cible recochées ensemble).
            # Références avant leurs dépendantes : une source n'est recalculée qu'une fois, sur l'état final (un
            # recalcul intermédiaire déplacerait des chapitres édités).
            # Pistes recalées dans leur fichier d'abord (une référence de lien peut en être une) : leurs sources
            # sont propagées avec les autres, chaque dépendante calculée sur des références à jour.
            moved_tracks = self.follow_track_links() if self.track_links else set()
            tracks = self.tracks_by_id()
            changed |= {tracks[entry_id].file_id for entry_id in moved_tracks if entry_id in tracks}
            moved = bool(moved_tracks)
            for file_id in sorted(changed, key=lambda file_id: (self.link_depth(file_id), file_id)):
                moved = self.propagate_sync({file_id, settled}) or moved
            if moved:
                self.refresh_tracks = True
        self.followed_mirrors = self.mirror_offsets()
        self._mirrors_followed = True
        return moved

    # ----- variantes, saisies et annulations --------------------------------------------------------------------------

    def adopt_variant_sync(self, variant: TrackEntry, template: TrackEntry | None) -> None:
        """Variante créée d'une piste : même synchro que son modèle, synchro propre et recalage dans le fichier compris
        (sinon elle suivrait sa source en direct, mais plus après une reprise)."""
        if template is None or template.entry_id not in self.own_ids:
            # Modèle qui suit sa source : la variante aussi (un décalage propre rejoué par un profil est explicite,
            # `apply_variant_offsets`, traité après).
            if self.type_inherits(variant):
                self.sync_entry_calibrations([variant])
            return
        self.own_ids.add(variant.entry_id)
        variant.sync_own = template.sync_own or "user"
        if template.entry_id in self.last_reference_ids:
            self.last_reference_ids[variant.entry_id] = self.last_reference_ids[template.entry_id]
        offset = int(variant.time_shift_ms or 0)
        link = None
        if offset != int(template.time_shift_ms or 0):
            # Décalage propre à la variante (règle d'un profil) : synchro propre à ce décalage, sans suivre la référence
            # de son modèle (elle imposerait une autre valeur).
            own = effective_calibration(template.sync_calibration, variant.track_type)
            calibration = own.with_start_offset(offset) if own is not None else SyncCalibration.linear(offset)
            variant.sync_calibration = calibration.to_dict()
        else:
            link = self.track_links.get(template.entry_id)
            if link is not None:
                self.track_links[variant.entry_id] = link
            variant.sync_calibration = copy.deepcopy(template.sync_calibration)
        if offset or effective_calibration(variant.sync_calibration, variant.track_type) is not None:
            self.auto_ids.add(variant.entry_id)
        # Conversion « auto » non tranchée : analyse propre à la variante (celle de son modèle peut être abandonnée
        # avant son résultat).
        if link is None:
            self.schedule_own_cadence(variant)
        elif (reference := self.track(link.reference_entry_id)) is not None:
            self.schedule_cadence(variant, reference)

    def apply_variant_offsets(self, offsets: Mapping[str, int]) -> None:
        """Décalages propres rejoués par un profil (variantes créées ou reprises) : synchro propre, sans lien ni
        calibration commune de la source (qui imposerait un autre décalage)."""
        for track in self.tracks:
            if track.entry_id not in offsets or not self.type_inherits(track):
                continue
            offset = int(offsets[track.entry_id])
            # Variante déjà à synchro propre : sa calibration (constante comprise) ; sinon celle de sa source.
            base = effective_calibration(
                track.sync_calibration if track.entry_id in self.own_ids else self.source_calibration(track.file_id),
                track.track_type)
            self.own_ids.add(track.entry_id)
            track.sync_own = "user"
            self.forget_track_link(track.entry_id)
            track.time_shift_ms = offset
            track.sync_calibration = (base.with_start_offset(offset) if base is not None
                                      else SyncCalibration.linear(offset)).to_dict()
            if offset or base is not None:
                self.auto_ids.add(track.entry_id)

    def _enter_own_offset(self, entry: TrackEntry) -> tuple[bool, bool]:
        """Décalage saisi sur une piste à synchro propre : ni lien ni synchro de source ; ses coupures suivent la
        saisie. Retourne (calibration déplacée, lien retiré)."""
        offset = int(entry.time_shift_ms or 0)
        entry.sync_own = "user"  # position voulue, 0 ms compris
        # Lien éventuel retiré ; une analyse de hauteur en cours est gardée (elle tranche la synchro relative face à la
        # référence ; résultat recomposé au décalage saisi).
        unlinked = self.track_links.pop(entry.entry_id, None) is not None
        if unlinked:
            self.log("INFO", translate_text(
                "Décalage de la piste #{idx} saisi à la main : elle ne suit plus sa piste de référence.",
                idx=entry.mkv_tid,
            ))
        own = projected_calibration(entry.sync_calibration, entry.track_type)
        # Calibration écrite avec le marqueur, même constante.
        entry.sync_calibration = (own.with_start_offset(offset) if own is not None
                                  else SyncCalibration.linear(offset)).to_dict()
        if offset and (own is None or own.cadence_mismatch is None):
            self.effects.append(EnteredOffsetEffect(entry.entry_id))
        return own is not None, unlinked

    def _leave_reference(self, file_id: str, entry: TrackEntry) -> str | None:
        """Décalage saisi sur une source liée : elle ne suit plus sa référence (retournée ; ``None`` sans lien).
        Analyse de hauteur en cours gardée (résultat recomposé au décalage saisi) ; référence du lien retirée (il
        suivait la position de sa source) : position figée au détachement, aucune piste ne la redonnera."""
        link = self.drop_source_link(file_id)
        if link is None:
            return None
        if self.track(link.reference_entry_id) is None and file_id in self.cadence_scopes:
            self.effects.append(FreezeReferenceEffect(file_id, self.reference_calibration(link)))
        self.log("INFO", translate_text(
            "Décalage de la piste #{idx} saisi à la main : la source « {source} » ne suit plus sa référence.",
            idx=entry.mkv_tid, source=self.source_label(file_id),
        ))
        return link.reference_entry_id

    def _enter_source_offset(self, file_id: str, entry: TrackEntry, group: Sequence[TrackEntry]) -> bool:
        """Décalage saisi sur des pistes qui suivent leur source : décalages par piste, ou toute la calibration déplacée
        si elle porte des coupures ou une cadence. Retourne vrai si un décalage importé a été détaché."""
        detached = self.detach_linear_source_calibration(file_id, {track.entry_id for track in group})
        calibration = effective_calibration(entry.sync_calibration)
        offset = int(entry.time_shift_ms or 0)
        ignored = sorted({int(other.time_shift_ms or 0) for other in group} - {offset})
        if calibration is not None and ignored:
            # Calibration commune à la source : une seule valeur peut s'appliquer à ses pistes.
            self._warn_ignored_offsets(file_id, entry, ignored)
        if calibration is not None and round(calibration.segments[0].shift_ms) != offset:
            self.set_source_calibration(file_id, calibration.with_start_offset(offset))
            self.log("INFO", translate_text(
                "Synchro de « {source} » déplacée à {offset} ms : ses coupures et sa cadence sont conservées.",
                source=self.source_label(file_id), offset=f"{offset:+d}",
            ))
        elif offset and (calibration is None or calibration.cadence_mismatch is None):
            self.effects.append(EnteredOffsetEffect(entry.entry_id))
        return detached

    def _warn_ignored_offsets(self, file_id: str, kept: TrackEntry, ignored: Sequence[int]) -> None:
        self.log("WARN", translate_text(
            "Synchro de « {source} » commune à toutes ses pistes (coupures ou cadence) : décalage "
            "{offset} ms de la piste #{idx} retenu, {ignored} ms ignoré(s).",
            source=self.source_label(file_id), offset=f"{int(kept.time_shift_ms or 0):+d}", idx=kept.mkv_tid,
            ignored=", ".join(f"{value:+d}" for value in ignored),
        ))

    def take_entered_offsets(self, entries: Iterable[TrackEntry]) -> bool:
        """Décalages saisis (dialogue d'édition, profil) : ils priment sur le lien de leur source et les dépendantes
        suivent. Retourne vrai si une autre synchro a changé.

        Sous-titre hors miroir : traité seul, ses coupures propres suivent la valeur saisie. Toutes les sources
        concernées sont détachées avant le recalcul : une valeur saisie n'est jamais remplacée par celle déduite d'une
        autre saisie. La synchro d'une source ne porte que sur ses pistes audio et sous-titres : la vidéo n'y touche
        pas.
        """
        grouped: dict[str, list[TrackEntry]] = {}
        moved = links_removed = detached = False
        own: list[TrackEntry] = []
        for entry in entries:
            if entry.track_type not in {"audio", "subtitle"}:
                continue
            if self.inherits(entry):
                grouped.setdefault(entry.file_id, []).append(entry)
                continue
            own.append(entry)
            calibrated, unlinked = self._enter_own_offset(entry)
            moved, links_removed = moved or calibrated, links_removed or unlinked
        # Piste retenue par source : la première piste audio (celle que mesure la synchro), sinon la première.
        changed = {file_id: next((entry for entry in group if entry.is_audio), group[0])
                   for file_id, group in grouped.items()}
        references = {file_id: self._leave_reference(file_id, entry) for file_id, entry in changed.items()}
        links_removed = links_removed or any(reference is not None for reference in references.values())
        for file_id, entry in changed.items():
            detached = self._enter_source_offset(file_id, entry, grouped[file_id]) or detached
        # Pistes à synchro propre déplacées : les sources liées à ces pistes suivent.
        propagated = self.propagate_sync(set(changed), {entry.entry_id for entry in own})
        for file_id in changed:
            # Source à conversion « auto » non tranchée : analyse sur son nouveau décalage.
            if self.source_calibration(file_id).cadence_method_undecided and file_id not in self.cadence_scopes:
                reference = self.track(references[file_id] or "") or self.source_last_reference(file_id)
                target = self.source_audio_track(file_id)
                if reference is not None and target is not None:
                    self.schedule_cadence(target, reference)
        for entry in own:
            # Conversion « auto » non tranchée sans analyse en cours : face à la dernière référence (ou à celle de la
            # source).
            if f"track:{entry.entry_id}" not in self.cadence_scopes:
                self.schedule_own_cadence(entry)
        if links_removed:
            # Lien retiré par la saisie : annulation par piste et annulation globale à jour.
            self.refresh_tracks = True
        return propagated or detached or moved or links_removed

    def cancel_track_sync(self, entry: TrackEntry) -> None:
        """Synchro d'une piste annulée : synchro propre retirée, décalage de la piste seule remis à zéro, ou calibration
        à coupures / cadence de sa source retirée pour toutes ses pistes."""
        if not self.inherits(entry):
            self._cancel_own_sync(entry)
        else:
            source_index = self.source_index(entry.file_id)
            if effective_calibration(self.calibrations.get(str(source_index)) or entry.sync_calibration) is not None:
                self._cancel_source_sync(entry, source_index)
                return
            self._cancel_inherited_offset(entry, source_index)
        self.log("INFO", translate_text("Synchronisation annulée pour la piste #{idx}.", idx=entry.mkv_tid))
        self.refresh_tracks = True
        self.refresh_preview = True

    def _cancel_own_sync(self, entry: TrackEntry) -> None:
        """Synchro propre à la piste : la source n'est pas touchée ; la piste suit de nouveau sa source, sauf un
        sous-titre image d'une source à coupes ou cadence (refusé au lancement) : position 0 ms propre."""
        if self.bitmap_cannot_follow_source(entry):
            self.forget_track_link(entry.entry_id)
            own_track_payload(entry, SyncCalibration.linear(0), SYNC_OWN_USER)
            self.auto_ids.discard(entry.entry_id)
        else:
            self.release_track_sync(entry)
        self.propagate_sync(set(), {entry.entry_id})

    def _cancel_inherited_offset(self, entry: TrackEntry, source_index: int | None) -> None:
        """Décalage constant d'une piste qui suit sa source remis à zéro : ses voisines gardent le leur ; dernière piste
        décalée, la source n'est plus synchronisée."""
        file_id = entry.file_id
        old_offset_ms, old_calibration = self.chapter_offset_ms(source_index), self.chapter_calibration(source_index)
        entry.time_shift_ms = 0
        self.detach_linear_source_calibration(file_id, {entry.entry_id})
        self.calibrations.pop(str(source_index), None)
        entry.sync_calibration = None
        self.auto_ids.discard(entry.entry_id)
        if not self.file_has_shifted_timeline_tracks(file_id):
            self.source_offsets_ms.pop(file_id, None)
            self.release_source_sync(file_id)
            self.chapter_cancelled_ids.discard(file_id)
            self.effects.append(ChapterEffect(
                source_index, old_offset_ms, self.chapter_offset_ms(source_index),
                old_calibration, self.chapter_calibration(source_index),
            ))
        else:
            if file_id in self.cadence_scopes:
                # Conversion commune encore à trancher : la piste annulée en reste hors (synchro propre nulle), sinon le
                # résultat lui rendrait le décalage et la conversion de sa source.
                self.own_ids.add(entry.entry_id)
                entry.sync_own = "user"
                entry.sync_calibration = SyncCalibration.linear(0).to_dict()
            # Les autres pistes de la source restent synchronisées ; celles qui suivent cette piste suivent.
            self.propagate_sync(set(), {entry.entry_id})
        self.sync_entry_calibrations()

    def _cancel_source_sync(self, entry: TrackEntry, source_index: int | None) -> None:
        """Calibration à coupures ou cadence : commune aux pistes de la source, annulée pour toutes.

        Une seule piste ne peut pas la quitter : ses voisines garderaient leur décalage de départ sans leurs coupures,
        sans que rien ne le signale.
        """
        file_id = entry.file_id
        previous = self.chapter_calibration(source_index)
        self.calibrations.pop(str(source_index), None)
        self.release_source_policy(file_id)
        affected = [track for track in self.tracks
                    if track.file_id == file_id and track.track_type in {"audio", "subtitle"} and self.inherits(track)
                    and (int(track.time_shift_ms or 0) != 0 or track.sync_calibration)]
        for track in affected:
            track.sync_calibration = None
        # Conversion annulée : l'analyse de sa méthode « auto » n'est plus attendue (`release_source_sync`).
        self.apply_source_sync_offset(file_id, 0, previous_calibration=previous)
        self.release_source_sync(file_id)
        self.sync_entry_calibrations()
        self.log("INFO", translate_text(
            "Synchronisation annulée pour toute la source « {src} » (pistes {tracks}) : "
            "ses coupures ou sa conversion de cadence valent pour toutes ses pistes.",
            src=self.source_names.get(file_id, file_id),
            tracks=", ".join(f"#{track.mkv_tid}" for track in affected) or f"#{entry.mkv_tid}",
        ))
        self.refresh_tracks = True
        self.refresh_preview = True

    def cancel_chapters(self, source_index: int) -> None:
        """Chapitres de la source rendus à leurs instants d'origine, sa synchro conservée."""
        old_offset_ms, old_calibration = self.chapter_offset_ms(source_index), self.chapter_calibration(source_index)
        self.chapter_cancelled_ids.add(self.sources[source_index])
        self.effects.append(ChapterEffect(source_index, old_offset_ms, 0, old_calibration, None))
        self.log("INFO", translate_text("Synchronisation des chapitres annulée."))
        self.refresh_tracks = True
        self.refresh_preview = True

    def cancel_all(self) -> None:
        """Toutes les synchros annulées (synchros propres, liens, politique des sous-titres image et chapitres
        compris)."""
        chapters = [(index, self.chapter_offset_ms(index), self.chapter_calibration(index))
                    for index in range(len(self.sources))]
        self.release_policy_offsets()
        for entry in self.tracks:
            entry.sync_calibration = None
            entry.sync_own = ""
            entry.time_shift_ms = 0
        for values in (self.source_offsets_ms, self.links, self.track_links, self.audio_results, self.calibrations):
            values.clear()
        for ids in (self.subtitle_sources, self.auto_ids, self.own_ids, self.chapter_cancelled_ids,
                    self.cadence_declined_ids, self.cadence_scopes):
            ids.clear()
        self.effects.append(ForgetAnalysesEffect(""))
        self.effects += [ChapterEffect(index, offset_ms, 0, calibration, None)
                         for index, offset_ms, calibration in chapters if offset_ms or calibration is not None]
        self.log("INFO", translate_text("Toutes les synchronisations ont été annulées."))
        self.refresh_tracks = True
        self.refresh_preview = True

    # ----- méthodes de conversion tranchées ---------------------------------------------------------------------------

    def _cadence_decided(self, message: str) -> None:
        self.log("INFO", message)
        self.refresh_tracks = True
        self.refresh_preview = True

    def resolve_source_cadence(self, file_id: str, reference_id: str, before: SyncCalibration, resolved: SyncCalibration,
                               analysed_id: str = "", *, frozen_reference: SyncCalibration | None = None) -> None:
        """Méthode « auto » de la synchro de la source `file_id` tranchée (analyse de `before` faite sur la piste
        `analysed_id` ; `frozen_reference` : position de sa référence retirée)."""
        reference = self.track(reference_id)
        if reference is None or self.source_index(file_id) is None:
            return
        link = self.links.get(file_id)
        if (link is not None and link.reference_entry_id != reference_id
                and (self.track(link.reference_entry_id) is not None or reference.file_id != link.reference_file_id)):
            # Synchro désormais faite face à une autre référence : cette analyse ne la concerne plus. Référence du lien
            # retirée (il suit la position de sa source) : l'analyse faite sur une piste du même fichier (même flux,
            # reprise de session) vaut pour lui.
            return
        if link is None:
            self._resolve_detached_cadence(file_id, reference, before, resolved, analysed_id, frozen_reference)
            return
        if not link.relative.cadence_method_undecided:
            return
        if link.relative.to_dict() != before.to_dict():
            # Synchro modifiée pendant l'analyse : la fenêtre analysée ne correspond plus ; analyse relancée sur une piste
            # qui suit la source.
            target = self.source_audio_track(file_id)
            if target is not None:
                self.schedule_cadence(target, reference)
            return
        method = resolved.cadence_audio_method
        if method == before.cadence_audio_method:
            return
        link = replace(link, relative=replace(
            link.relative, cadence_audio_method=method, cadence_pitch_analysis=resolved.cadence_pitch_analysis,
            cadence_method_auto=True,
        ))
        self.links[file_id] = link
        # Hauteur de la référence composée à part : la synchro appliquée est recalculée.
        calibration = compose_calibrations(link.relative, self.reference_calibration(link))
        self.set_source_calibration(file_id, calibration, negligible=is_negligible(calibration))
        self.propagate_sync({file_id})
        self._cadence_decided(translate_text("Méthode de conversion de cadence de « {source} » : {method}.",
                                             source=self.source_label(file_id), method=method))

    def _resolve_detached_cadence(self, file_id: str, reference: TrackEntry, before: SyncCalibration,
                                  resolved: SyncCalibration, analysed_id: str,
                                  frozen_reference: SyncCalibration | None) -> None:
        """Méthode « auto » d'une source détachée de sa référence pendant l'analyse (décalage saisi, référence retirée) :
        synchro relative tranchée recomposée avec la position de la référence (celle au retrait, `frozen_reference`, pour
        une référence retirée), au décalage actuel de la source. Ignorée si une méthode a été choisie entre-temps."""
        applied, method = self.source_calibration(file_id), resolved.cadence_audio_method
        if (_method_chosen(applied) or not before.cadence_method_undecided
                or method == before.cadence_audio_method):
            return
        kept: TrackEntry | None = None
        if effective_calibration(applied) is None:
            # Synchro réduite à un décalage (vitesses réciproques, hauteur ×1 en attendant), détachée en décalages par
            # piste à la saisie : décision portée au décalage de la piste analysée (sinon d'une piste qui suit la source).
            analysed = self.track(analysed_id)
            kept = (analysed if analysed is not None and analysed.file_id == file_id and self.inherits(analysed)
                    else self.source_audio_track(file_id))
            if kept is not None:
                applied = SyncCalibration.linear(int(kept.time_shift_ms or 0))
        position = frozen_reference if frozen_reference is not None else self.output_calibration(reference)
        calibration = _keep_frozen_segments(
            compose_calibrations(_decided_relative(resolved), position), applied, before, resolved)
        message = translate_text("Méthode de conversion de cadence de « {source} » : {method}.",
                                 source=self.source_label(file_id), method=method)
        if kept is not None and effective_calibration(calibration) is None:
            # Décision sans conversion : les décalages par piste restent tels quels.
            self.log("INFO", message)
            return
        if kept is not None:
            # Conversion commune à la source : un seul décalage pour toutes ses pistes.
            ignored = sorted({int(track.time_shift_ms or 0) for track in self.tracks
                              if track.file_id == file_id and track.track_type in {"audio", "subtitle"}
                              and self.inherits(track)} - {int(kept.time_shift_ms or 0)})
            if ignored:
                self._warn_ignored_offsets(file_id, kept, ignored)
        self.set_source_calibration(file_id, calibration, negligible=is_negligible(calibration))
        self.propagate_sync({file_id})
        self._cadence_decided(message)

    def resolve_track_cadence(self, entry_id: str, reference_id: str, before: SyncCalibration,
                              resolved: SyncCalibration) -> None:
        """Méthode « auto » d'une synchro propre tranchée : portée par son lien de recalage (et ceux des variantes qui le
        partagent), sinon par la calibration propre de la piste face à sa référence ; la piste (et ce qui la suit)
        recalculée."""
        entry, reference = self.track(entry_id), self.track(reference_id)
        if entry is None or reference is None:
            return
        link = self.track_links.get(entry.entry_id)
        if link is None and self.inherits(entry):
            return  # synchro propre retirée : la piste suit de nouveau sa source
        if link is not None:
            if link.reference_entry_id != reference.entry_id or not link.relative.cadence_method_undecided:
                return  # recalage refait face à une autre piste, ou méthode choisie entre-temps
            if link.relative.to_dict() != before.to_dict():
                self.schedule_cadence(entry, reference)
                return
        elif _method_chosen(track_calibration(entry)) or not before.cadence_method_undecided:
            return  # synchro propre sans lien : méthode choisie entre-temps
        method = resolved.cadence_audio_method
        if method == before.cadence_audio_method:
            return
        # Variantes de la piste analysée (même flux de la même source), créées pendant l'analyse : même résultat.
        variants = [track for track in self.tracks if track is not entry and track.file_id == entry.file_id
                    and track.mkv_tid == entry.mkv_tid]
        moved = {entry.entry_id}
        if link is not None:
            decided = replace(link.relative, cadence_audio_method=method,
                              cadence_pitch_analysis=resolved.cadence_pitch_analysis, cadence_method_auto=True)
            for track in (entry, *variants):
                shared = self.track_links.get(track.entry_id)
                if (shared is not None and shared.reference_entry_id == reference.entry_id
                        and shared.relative.to_dict() == before.to_dict()):
                    self.track_links[track.entry_id] = replace(shared, relative=decided)
                    moved.add(track.entry_id)
        else:
            # Synchro relative tranchée (lien retiré par une saisie, ou calée face à une autre source) : recomposée avec la
            # référence, au décalage actuel de la piste.
            calibration = _keep_frozen_segments(
                compose_calibrations(_decided_relative(resolved),
                                     self.output_calibration(reference)).for_track(entry.track_type),
                track_calibration(entry), before, resolved)
            offset = round(calibration.segments[0].shift_ms)
            stored = (effective_calibration(calibration, entry.track_type) or SyncCalibration.linear(offset)).to_dict()
            previous = entry.sync_calibration
            for track in (entry, *variants):
                if track is entry or (track.entry_id in self.own_ids and track.entry_id not in self.track_links
                                      and track.sync_calibration == previous):
                    track.sync_calibration = copy.deepcopy(stored)
                    track.time_shift_ms = offset
                    moved.add(track.entry_id)
        self.propagate_sync(set(), moved)
        self._cadence_decided(translate_text("Méthode de conversion de cadence de la piste #{idx} : {method}.",
                                             idx=entry.mkv_tid, method=method))

    # ----- actions (Synchro Studio, mesures) -------------------------------------------------------------------------

    def apply_action(self, action: StudioAction) -> SyncOutcome:
        """Synchro validée (studio ou mesure) appliquée selon les règles du panneau ; priorités : référence du même
        fichier (lien de piste, cible recalée seule), puis piste propre, puis miroir (synchro de la source).

        Référence retirée entre-temps : celle qui la remplace (`measured_reference_id`) ; aucune : mesure écartée.
        Retouches des répliques : appliquées à la piste désignée quoi que devienne la synchro ; sans autre modification,
        rien d'autre ne change (ni lien, ni référence mémorisée, ni miroir, ni chapitre).
        """
        if self._take_edits(action) and action.studio and self._unchanged(action):
            kept_id = self.measured_reference_id(action.entry_id, action.reference_id) or ""
            entry, reference = self.track(action.entry_id), self.reference_track(kept_id)
            assert entry is not None
            if self._edits_source(entry, reference):
                self._note_studio_cadence(action, entry, reference)
            return SyncOutcome(route="edits", file_id=entry.file_id, reference_id=kept_id)
        reference_id = self.measured_reference_id(action.entry_id, action.reference_id)
        if reference_id is None:
            self.log("WARN", translate_text(ORPHAN_MEASURE_WARNING))
            return SyncOutcome(orphan=True)
        action = replace(action, reference_id=reference_id, scope=action.scope or self._target_scope(action.entry_id))
        target, reference = self.track(action.entry_id), self.reference_track(reference_id)
        if target is None:
            outcome = SyncOutcome()
        elif (reference is not None and reference.file_id == target.file_id
              and (action.origin == ORIGIN_MEASUREMENT or not action.studio)):
            outcome = self._apply_same_file_measurement(action, target, reference)
        elif action.studio:
            outcome = self._apply_studio(action, target, reference)
        elif action.scope == "subtitle":
            outcome = self._apply_subtitle_measurement(action, target, reference)
        else:
            outcome = self._apply_audio_measurement(action, target, reference)
        return replace(outcome, reference_id=reference_id)

    def _take_edits(self, action: StudioAction) -> bool:
        """Retouches des répliques et textes relus posés sur la piste désignée ; vrai s'ils ont changé."""
        target = self.track(action.entry_id)
        if target is None or not target.is_subtitle:
            return False
        reviewed = self._take_corrections(action, target)
        if action.edits is None:
            return reviewed
        edits = action.edits or None
        if edits == (target.subtitle_edits or None):
            return reviewed
        target.subtitle_edits = edits
        self.edited = True
        self.log("INFO", translate_text("Piste #{idx} : {count} retouche(s) de répliques.", idx=target.mkv_tid,
                                        count=len(edits.groups)) if edits is not None
                 else translate_text("Piste #{idx} : retouches des répliques retirées.", idx=target.mkv_tid))
        return True

    def _take_corrections(self, action: StudioAction, target: TrackEntry) -> bool:
        if action.corrections is None or dict(action.corrections) == target.subtitle_corrections:
            return False
        target.subtitle_corrections = dict(action.corrections)
        self.edited = True
        self.log("INFO", translate_text("Relecture OCR : {count} correction(s) gardée(s) pour la piste #{track}.",
                                        count=len(action.corrections), track=target.mkv_tid))
        return True

    @staticmethod
    def _unchanged(action: StudioAction) -> bool:
        """Studio validé sans modification de la synchro : rien n'est appliqué (une référence à silences ajoutés ne se
        retraverse pas exactement : instants de silence sans audio d'origine). Conversion proposée puis décochée, décalages
        intacts : rien non plus. Mesure, ou proposition à relire : appliquée même inchangée (nature de la mesure,
        politique des sous-titres image)."""
        measured, shown = action.measured, action.shown
        return (action.origin != ORIGIN_MEASUREMENT and action.kind != KIND_REVIEW and shown is not None
                and (measured is shown or (measured.segments == shown.segments
                                           and measured.cadence_mismatch is None and shown.cadence_mismatch is None)))

    def _target_scope(self, entry_id: str) -> str:
        """Nature d'une mesure sans portée : type de la cible."""
        target = self.track(entry_id)
        return "subtitle" if target is not None and target.is_subtitle else "audio"

    def _note_studio_cadence(self, action: StudioAction, entry: TrackEntry, reference: TrackEntry | None) -> None:
        """Refus d'une conversion d'après les vidéos : propre à la synchro de la source (jamais un recalage dans le
        fichier ni une synchro propre de la piste seule)."""
        if (action.cadence_declined is not None and reference is not None and reference.file_id != entry.file_id
                and self.inherits(entry)):
            self.note_cadence_choice(entry.file_id, action.cadence_declined, action.measured)

    def _edits_source(self, entry: TrackEntry, reference: TrackEntry | None) -> bool:
        """Édition d'une piste rendue à la synchro de sa source, dont elle hérite ; jamais si la piste démarre après une
        jonction de cette synchro : elle n'en montre pas tout, la source y perdrait le reste (éditée seule)."""
        link = self.links.get(entry.file_id)
        shown = [projected_calibration(entry.sync_calibration, entry.track_type)]
        if link is not None and reference is not None and link.reference_file_id == reference.file_id:
            shown.append(link.relative)
        return self.inherits(entry) and all(item is None or item.keeps_axis(entry.axis_lead_ms) for item in shown)

    def _apply_studio(self, action: StudioAction, entry: TrackEntry, reference: TrackEntry | None) -> SyncOutcome:
        """Synchro Studio ouvert à la main : la piste désignée garde sa synchro propre ; calibration d'une mesure :
        toujours appliquée (nature de la mesure, politique des sous-titres image), sous le seuil d'une mesure."""
        if reference is not None and self.track(reference.entry_id) is not None:
            self.remember_reference(entry, reference)
        measured = action.measured
        manual = action.origin != ORIGIN_MEASUREMENT
        edited = manual and action.kind != KIND_REVIEW  # mesure ou proposition : vaut pour toute la source
        whole_source = self._edits_source(entry, reference) if edited else self.inherits(entry)
        if whole_source:
            self._note_studio_cadence(action, entry, reference)
        if self._unchanged(action):
            self.log("INFO", translate_text("Synchro Studio : aucune modification, synchro inchangée."))
            return SyncOutcome(route="unchanged", file_id=entry.file_id)
        if reference is not None and reference.file_id == entry.file_id:
            self.link_track_sync(entry, reference, measured)
            applied = self.apply_track_only_sync(entry, reference, measured, "Synchro Studio", manual=True)
            self.audio_results.pop(entry.entry_id, None)
            self.schedule_cadence(entry, reference)
            return SyncOutcome(route="track", applied=applied, file_id=entry.file_id)
        if not whole_source:
            applied = self.apply_track_only_sync(entry, reference, measured, "Synchro Studio", manual=manual)
            self.audio_results.pop(entry.entry_id, None)
            # Synchro relative validée : les vitesses d'une référence convertie s'y annuleraient.
            self.schedule_cadence(entry, reference, measured)
            return SyncOutcome(route="own", applied=applied, file_id=entry.file_id)
        # Synchro réglée face à l'audio d'origine de la référence : même application que les mesures. Cible
        # sous-titre : lien de nature « subtitle » (politique des sous-titres image de la source, lot A3).
        new_calibration, released = self.link_measured_sync(entry.file_id, reference, measured, action.scope)
        new_offset = round(new_calibration.segments[0].shift_ms)
        negligible = not manual and self.negligible_sync_offset(new_offset, new_calibration, entry)
        self.set_source_calibration(entry.file_id, new_calibration, negligible=negligible)
        self.forget_audio_results(entry.file_id)
        if entry.is_audio and reference is not None and entry.entry_id in self.auto_ids:
            self.audio_results[entry.entry_id] = (reference.entry_id, action.quick_validated)
        self.propagate_sync({entry.file_id, released})
        self.refresh_tracks = True
        self.refresh_preview = True
        if negligible:
            return SyncOutcome(route="source", negligible=True, calibration=new_calibration, file_id=entry.file_id)
        mismatch = measured.active_cadence
        if mismatch is not None:
            self.log("INFO", translate_text(
                "Conversion de cadence appliquée : {description} (méthode {method}).",
                description=mismatch.description, method=measured.cadence_audio_method or "auto",
            ))
            self.schedule_cadence(entry, reference)
        affected_count = sum(1 for track in self.tracks
                             if track.file_id == entry.file_id and track.track_type in {"audio", "subtitle"})
        cuts_info = f" ({new_calibration.cuts_count} coupure(s))" if new_calibration.cuts_count else ""
        self.log("OK", translate_text(
            "Synchro Studio : synchronisation appliquée à {count} piste(s) de la source « {src} » ({offset} ms{cuts}).",
            count=affected_count, src=self.source_names.get(entry.file_id, entry.file_id),
            offset=f"{new_offset:+d}", cuts=cuts_info,
        ))
        return SyncOutcome(route="source", applied=True, calibration=new_calibration, file_id=entry.file_id)

    def _apply_same_file_measurement(self, action: StudioAction, target: TrackEntry,
                                     reference: TrackEntry) -> SyncOutcome:
        """Mesure (ou proposition retouchée, sans seuil) face à une piste du même fichier : la cible est recalée seule
        et suit sa référence, que sa source porte aussi (déplacer la source déplacerait la référence avec elle)."""
        if (action.origin == ORIGIN_MEASUREMENT and is_negligible(action.measured)
                and same_applied_sync(self.output_calibration(target), self.output_calibration(reference))):
            # Écart imperceptible entre deux pistes déjà à la même position : rien à recaler.
            self.negligible_sync_offset(round(action.measured.segments[0].shift_ms), action.measured, target)
            return SyncOutcome(route="track", negligible=True, file_id=target.file_id)
        if action.studio:
            self.remember_reference(target, reference)
        self.link_track_sync(target, reference, action.measured)
        origin = ("Synchro Studio" if action.studio
                  else translate_text("Synchronisation des sous-titres") if action.scope == "subtitle"
                  else translate_text("Synchronisation audio"))
        # Seuil déjà jugé, sur l'écart entre les deux pistes (jamais sur la position de sortie).
        applied = self.apply_track_only_sync(target, reference, action.measured, origin, manual=True)
        # La dernière mesure face à une autre source ne vaut plus pour cette piste.
        self.audio_results.pop(target.entry_id, None)
        self.schedule_cadence(target, reference)
        return SyncOutcome(route="track", applied=applied, file_id=target.file_id)

    def _apply_audio_measurement(self, action: StudioAction, target: TrackEntry,
                                 reference: TrackEntry | None) -> SyncOutcome:
        """Mesure audio appliquée : la synchro vaut pour toute la source (une piste à synchro propre la rejoint)."""
        entry_id = target.entry_id
        self._note_studio_cadence(action, target, reference)
        rejoined = entry_id in self.own_ids
        if rejoined:
            # Synchro propre : la mesure vaut pour toute la source, que la piste rejoint.
            self.own_ids.discard(entry_id)
            self.forget_track_link(entry_id)
            self.log("INFO", translate_text(
                "Nouvelle synchro audio de la piste #{idx} : sa synchro propre est remplacée, "
                "elle suit de nouveau sa source.",
                idx=target.mkv_tid,
            ))
        # Référence retirée que le lien suit encore : position de sa source.
        cal_obj, released = self.link_measured_sync(target.file_id, reference, action.measured)
        offset_ms = round(cal_obj.segments[0].shift_ms)
        link = self.links.get(target.file_id)
        # Conversion de la cible elle-même : celle de sa référence, composée, n'y compte pas.
        measured = link.relative if link is not None else cal_obj
        if measured.cadence_mismatch is not None:
            # Nouvelle analyse avec conversion : un refus antérieur dans le studio ne vaut plus.
            self.cadence_declined_ids.discard(target.file_id)
        negligible = (action.origin == ORIGIN_MEASUREMENT
                      and self.negligible_sync_offset(offset_ms, cal_obj, target))
        # Le décalage vaut pour toute la source : un nouveau résultat remplace l'état précédent.
        self.forget_audio_results(target.file_id)
        if negligible:
            offset_ms = 0
        else:
            self.audio_results[entry_id] = (action.reference_id, cal_obj.quick_check)
        if self.set_source_calibration(target.file_id, cal_obj, negligible=negligible) or rejoined:
            self.refresh_tracks = True
            offset_label = f"{int(offset_ms):+d}"
            confidence_label = f"{float(action.confidence):.2f}"
            if negligible:
                pass
            elif len(cal_obj.segments) > 1:
                self.log("OK", translate_text(
                    "Synchronisation audio multi-segments appliquée : {count} coupure(s) détectée(s), départ {offset} ms (confiance {confidence}).",
                    count=len(cal_obj.segments) - 1, offset=offset_label, confidence=confidence_label,
                ))
                for line in cal_obj.summary_lines():
                    self.log("INFO", f"  • {line}")
            elif cal_obj.quick_check:
                self.log("OK", translate_text(
                    "Synchronisation audio appliquée (vérification rapide) : {offset} ms (confiance {confidence}).",
                    offset=offset_label, confidence=confidence_label,
                ))
                self.log("INFO", translate_text(
                    "Analyse continue des pistes possible : Synchro Studio → « Synchro approfondie »."))
            else:
                self.log("OK", translate_text(
                    "Synchronisation audio améliorée appliquée : {offset} ms (confiance {confidence}).",
                    offset=offset_label, confidence=confidence_label,
                ))
            mismatch = cal_obj.cadence_mismatch
            if not negligible and mismatch is not None and effective_calibration(cal_obj) is not None:
                self.log("INFO", translate_text(
                    "Conversion de cadence appliquée : {description} (méthode {method}).",
                    description=mismatch.description, method=cal_obj.cadence_audio_method or "auto",
                ))
            self.propagate_sync({target.file_id, released})
            self.refresh_preview = True
        if not negligible:
            # Relecture validée en « Auto » avant la fin de l'analyse du studio : méthode à trancher.
            self.schedule_cadence(target, reference)
        return SyncOutcome(route="source", applied=not negligible, negligible=negligible, calibration=cal_obj,
                           file_id=target.file_id)

    def _apply_subtitle_measurement(self, action: StudioAction, target: TrackEntry,
                                    reference: TrackEntry | None) -> SyncOutcome:
        """Mesure de sous-titres appliquée : piste propre → elle seule ; miroir → synchro de la source, sous-titres
        image selon la politique d'une mesure sous-titre."""
        manual = action.origin != ORIGIN_MEASUREMENT
        self._note_studio_cadence(action, target, reference)
        if not self.inherits(target):
            applied = self.apply_track_only_sync(target, reference, action.measured.for_track("subtitle"),
                                                 translate_text("Synchronisation des sous-titres"), manual=manual)
            return SyncOutcome(route="own", applied=applied, file_id=target.file_id)
        cal_obj, released = self.link_measured_sync(target.file_id, reference, action.measured, "subtitle")
        self.forget_audio_results(target.file_id)
        offset_ms = round(cal_obj.segments[0].shift_ms)
        negligible = not manual and self.negligible_sync_offset(offset_ms, cal_obj, target)
        if negligible:
            offset_ms = 0
        if self.set_source_calibration(target.file_id, cal_obj, negligible=negligible):
            self.refresh_tracks = True
            offset_label = f"{int(offset_ms):+d}"
            confidence_label = f"{float(action.confidence):.2f}"
            if negligible:
                pass
            elif len(cal_obj.segments) > 1:
                self.log("OK", translate_text(
                    "Synchronisation des sous-titres multi-segments appliquée : {count} coupure(s) détectée(s), départ {offset} ms (confiance {confidence}).",
                    count=len(cal_obj.segments) - 1, offset=offset_label, confidence=confidence_label,
                ))
                for line in cal_obj.summary_lines():
                    self.log("INFO", f"  • {line}")
            else:
                self.log("OK", translate_text(
                    "Synchronisation des sous-titres appliquée : {offset} ms (confiance {confidence}).",
                    offset=offset_label, confidence=confidence_label,
                ))
            self.propagate_sync({target.file_id, released})
            self.refresh_preview = True
        return SyncOutcome(route="source", applied=not negligible, negligible=negligible, calibration=cal_obj,
                           file_id=target.file_id)


def decide(state: SyncPanelState, action: StudioAction) -> SyncDecision:
    """Décision détachée : action appliquée à une copie de ``state`` ; état obtenu, positions de sortie (cible,
    référence, pistes audio) et effets à produire. Aucun effet n'est exécuté : aperçu = validation."""
    machine = SyncMachine(state)
    outcome = machine.apply_action(action)
    if machine.refresh_preview:
        # Suite de toute validation : sources liées à un miroir physique que l'action a déplacé.
        machine.follow_mirror_changes(outcome.file_id if outcome.route == "source" else "")
    return machine.decision(outcome, machine.positions(action.entry_id, outcome.reference_id))
