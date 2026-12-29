"""Synchro propre des pistes et application des mesures (lot A3 du plan Synchro Studio sous-titres).

Marqueur explicite ``TrackEntry.sync_own`` : ``user`` (mesure, studio, saisie : constante, 0 ms compris) ou
``protected`` (protection automatique d'une piste non éligible à une mesure, ex. sous-titre image). Marqueur
présent : la piste garde sa synchro propre partout (muxage, préparation physique, session, job exact, Hybrid) ;
absent (anciens jobs et sessions) : règle historique de chaque lecteur.

Une mesure transporte sa nature (:class:`MeasuredSync`) jusqu'à son application : mesurée sur l'audio, elle
synchronise la source ; mesurée sur un sous-titre, elle ne déplace que les sous-titres de la source donneuse
(synchro propre des pistes éligibles : texte, PGS, VobSub ; autre sous-titre image : décalage conteneur forcé si la
mesure est constante, sinon position conservée et protégée).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from dataclasses import replace

from core.jobs.constants import SYNC_OWN_VALUES
from core.subtitles.cue_edits import CueEdits
from core.workflows.common.sync_rewrite import (
    BITMAP_REWRITE_SUBTITLE_CODECS,
    REWRITE_SUBTITLE_CODECS,
    normalized_rewrite_codec,
    sync_rewrite_forced_offset,
)
from core.workflows.sync_calibration import SyncCalibration

SYNC_OWN_USER = "user"
SYNC_OWN_PROTECTED = "protected"
SYNC_REWRITE_MODE_OFFSET = "offset"

__all__ = ["SYNC_OWN_VALUES"]

NOT_ELIGIBLE_MESSAGE = "sous-titre image non pris en charge par la synchro automatique (PGS et VobSub seuls)"
NOT_ELIGIBLE_SENTENCE = "Sous-titre image non pris en charge par la synchro automatique (PGS et VobSub seuls)."
PROTECTED_WARNING = ("Sous-titre image #{track} de {source} non recalé : coupes ou cadence (position conservée, "
                     "synchro propre protégée).")


def subtitle_kind(codec: str) -> str | None:
    """Nature d'un sous-titre recalable par une mesure : ``text`` (codecs de la réécriture texte), ``image`` (PGS,
    VobSub), sinon ``None`` (non éligible)."""
    normalized = normalized_rewrite_codec(codec)
    if normalized in REWRITE_SUBTITLE_CODECS:
        return "text"
    return "image" if normalized in BITMAP_REWRITE_SUBTITLE_CODECS else None


def _track_kind(track: Any) -> str | None:
    if getattr(track, "track_type", "") != "subtitle":
        return None
    return subtitle_kind(getattr(track, "orig_codec", "") or getattr(track, "codec", ""))


def subtitle_sync_eligible(track: Any) -> bool:
    """Sous-titre recalable par une mesure de sous-titres : texte, PGS ou VobSub."""
    return _track_kind(track) is not None


def first_eligible_subtitle(tracks: Iterable[Any], *, enabled_first: bool = True) -> Any:
    """Premier sous-titre éligible à une mesure de sous-titres (activé d'abord si ``enabled_first``, texte avant
    image) : choix automatique."""
    eligible = [track for track in tracks if subtitle_sync_eligible(track)]
    eligible.sort(key=lambda track: (enabled_first and not getattr(track, "enabled", True),
                                     _track_kind(track) != "text"))
    return next(iter(eligible), None)


def reference_subtitle(tracks: Iterable[Any], target: Any) -> Any:
    """Référence choisie d'office pour mesurer le sous-titre ``target`` (règle commune des jobs, de ``sync-scan``
    et d'Hybrid) : sous-titre éligible de sa langue, sinon premier éligible ; à langue égale, de la nature de la cible
    (texte, image), puis activé ; jamais la cible elle-même, sinon ``None`` (référence audio, mesure acoustique)."""
    from core.lang_tags import language_key

    wanted = language_key(getattr(target, "language", None) or getattr(target, "physical_language", None))
    kind = _track_kind(target)
    eligible = [track for track in tracks if subtitle_sync_eligible(track) and track is not target]
    eligible.sort(key=lambda track: (not (wanted and language_key(track.language) == wanted),
                                     _track_kind(track) != kind, not getattr(track, "enabled", True)))
    return next(iter(eligible), None)


def ensure_measurable(*tracks: Any) -> None:
    """Sous-titre choisi explicitement pour une mesure : non éligible → diagnostic explicite (jamais de bascule
    silencieuse ni d'échec du lecteur)."""
    for track in tracks:
        if getattr(track, "track_type", "") == "subtitle" and not subtitle_sync_eligible(track):
            raise ValueError(f"Piste #{getattr(track, 'mkv_tid', '?')} : {NOT_ELIGIBLE_MESSAGE}.")


@dataclass(frozen=True)
class MeasuredSync:
    """Mesure transportée jusqu'à son application : ``kind`` = piste mesurée (``audio`` | ``subtitle``),
    ``measured_track`` = piste mesurée ; ``designated`` = cible choisie dans le Synchro Studio : elle reçoit la
    mesure même si sa synchro ``user`` existait (jamais une cible de job) ; ``targets`` = pistes concernées (défaut :
    toutes celles de la source) ; ``reference_track`` : mesure relative à cette piste **brute**, composée avec sa
    position de sortie à l'application (``None`` : calibration déjà placée sur l'axe de sortie)."""

    calibration: SyncCalibration
    kind: str
    measured_track: Any = None
    designated: bool = False
    targets: tuple[Any, ...] | None = None
    reference_track: Any = None

    @property
    def on_subtitle(self) -> bool:
        return self.kind == "subtitle"

    def replaces_user_sync(self, track: Any) -> bool:
        """La mesure remplace la synchro ``user`` de ``track`` : cible désignée seulement."""
        return self.designated and track is self.measured_track


def own_track_payload(track: Any, calibration: SyncCalibration, provenance: str = SYNC_OWN_USER) -> None:
    """Synchro propre écrite dès l'application : calibration de piste (constante comprise) et décalage."""
    track.sync_calibration = calibration.for_track(track.track_type).to_dict()
    track.time_shift_ms = round(calibration.segments[0].shift_ms)
    track.sync_own = provenance


def track_position(track: Any, inherited: Mapping[str, Any] | None) -> SyncCalibration:
    """Position actuelle d'une piste : sa calibration propre, sinon celle héritée de sa source (``inherited``),
    sinon son décalage."""
    if track.sync_calibration is not None:
        return SyncCalibration.from_dict(track.sync_calibration)
    if inherited is not None and not getattr(track, "sync_own", ""):
        return SyncCalibration.from_dict(dict(inherited))
    return SyncCalibration.linear(int(track.time_shift_ms or 0))


def apply_subtitle_measurement(
    measured: MeasuredSync,
    tracks: Iterable[Any],
    *,
    position: Callable[[Any], SyncCalibration] | None = None,
    warn: Callable[[str], None] = lambda _message: None,
    source_name: str = "",
) -> list[Any]:
    """Mesure faite sur un sous-titre, appliquée aux sous-titres d'une source donneuse (jobs et Hybrid) :
    synchro propre (``user``) des sous-titres éligibles (texte, PGS, VobSub), quel que soit ``sync_subtitles`` ;
    autre sous-titre image : mesure constante → décalage conteneur forcé, sinon position conservée (``protected``)
    et avertissement.
    Synchros propres ``user`` des pistes voisines jamais écrasées ; seule une cible désignée (studio) les remplace.
    ``position`` : position actuelle d'une piste dans la sortie (``output_position`` ; défaut : sa calibration ou
    son décalage), lue **avant** toute modification. Rend les pistes déplacées."""
    calibration = measured.calibration
    constant = len(calibration.segments) == 1 and calibration.active_cadence is None
    moved: list[Any] = []
    targets = measured.targets
    tracks = list(tracks)
    current = position or (lambda track: track_position(track, None))
    # Positions conservées lues avant toute modification (une piste recalée peut changer le placement d'une autre).
    kept = {id(track): current(track) for track in tracks
            if getattr(track, "track_type", "") == "subtitle" and not subtitle_sync_eligible(track)}
    for track in tracks:
        if getattr(track, "track_type", "") != "subtitle":
            continue
        if targets is not None and not any(track is target for target in targets):
            continue
        if getattr(track, "sync_own", "") == SYNC_OWN_USER and not measured.replaces_user_sync(track):
            continue
        if subtitle_sync_eligible(track):
            if getattr(track, "sync_own", "") == SYNC_OWN_PROTECTED and sync_rewrite_forced_offset(track):
                track.sync_rewrite_mode = ""  # décalage forcé posé par la protection (jobs de la phase A) : levé avec elle
            own_track_payload(track, calibration)
            moved.append(track)
        elif constant:
            own_track_payload(track, calibration)
            track.sync_rewrite_mode = SYNC_REWRITE_MODE_OFFSET
            moved.append(track)
        else:
            own_track_payload(track, kept[id(track)], SYNC_OWN_PROTECTED)
            if not kept[id(track)].changes_timeline:
                # Position constante : décalage conteneur forcé, jamais de préparation physique (impossible pour
                # cette image), comme la politique du panneau Conteneur.
                track.sync_rewrite_mode = SYNC_REWRITE_MODE_OFFSET
            warn(PROTECTED_WARNING.format(track=getattr(track, "mkv_tid", "?"), source=source_name))
    return moved


def follows_physical_mirror(track: Any, sync_mode: str, sync_subtitles: str) -> bool:
    """Sous-titre placé par le miroir de la préparation physique (sans décalage ni calibration propres ; jamais en
    mode « offset », dont la piste n'est pas préparée)."""
    return (sync_mode == "physical" and sync_subtitles == "mirror" and track.track_type == "subtitle"
            and follows_source(track) and not track.time_shift_ms and track.sync_calibration is None
            and not sync_rewrite_forced_offset(track))


def moves_subtitle(payload: Any) -> bool:
    """Calibration qui déplace un sous-titre : coupes, cadence ou décalage non nul (une hauteur seule n'y compte pas,
    comme ``_planned_calibration`` de la préparation physique)."""
    if payload is None:
        return False
    from core.workflows.sync_calibration import effective_calibration

    try:
        calibration = payload if isinstance(payload, SyncCalibration) else SyncCalibration.from_dict(payload)
    except (TypeError, ValueError):
        return True
    return effective_calibration(calibration, "subtitle") is not None or bool(calibration.segments[0].shift_ms)


def position_config(config: Any) -> Any:
    """Plan dont on lit les positions de sortie : lui-même s'il porte un ordre de pistes, sinon une copie dont les
    pistes de sortie sont les pistes activées (plans de la matrice Hybrid, jobs avant résolution de l'ordre)."""
    if config.track_order:
        return config
    from dataclasses import replace

    order = [(source.file_index, track.mkv_tid, track.entry_id)
             for source in config.sources for track in source.tracks if getattr(track, "enabled", True)]
    return replace(config, track_order=order)


def compose_with_reference(calibration: SyncCalibration, config: Any, reference_track: Any) -> SyncCalibration:
    """Mesure relative à une référence **brute** placée sur l'axe de sortie : composée avec la position de sortie
    de cette référence (``output_position`` sur ``config``) ; inchangée si la référence n'est pas déplacée."""
    from core.workflows.sync_calibration import compose_calibrations

    reference_index = next((index for index, source in enumerate(config.sources)
                            if any(track is reference_track for track in source.tracks)), None)
    if reference_index is None:
        return calibration
    position = output_position(position_config(config), reference_track, reference_index)
    if position.segments[0].shift_ms or len(position.segments) > 1 or position.converts_audio:
        return compose_calibrations(calibration, position)
    return calibration


def output_position(config: Any, track: Any, source_index: int) -> SyncCalibration:
    """Position actuelle d'une piste dans la sortie, décidée par la route elle-même : préparation physique (miroir
    des pistes audio de sortie, mode « offset », calibrations), sinon règle de ``track_sync_payload`` (conteneur,
    aussi pour une piste absente de la sortie : position qu'elle y prendrait par sa calibration)."""
    if getattr(config, "sync_mode", "") == "physical":
        from core.workflows.physical_sync import physical_output_position

        position = physical_output_position(config, track)
        if position is not None:
            return position
    return effective_track_calibration(config, track, source_index).for_track(track.track_type)


def follows_source(track: Any) -> bool:
    """Piste qui peut suivre la synchro de sa source : aucun marqueur de synchro propre."""
    return not getattr(track, "sync_own", "")


def inherits_source_sync(track: Any, sync_subtitles: str) -> bool:
    """Piste qui suit la synchro de sa source : audio, sous-titre en miroir, sans synchro propre marquée."""
    if not follows_source(track):
        return False
    return track.track_type == "audio" or (track.track_type == "subtitle" and sync_subtitles == "mirror")


def effective_track_calibration(config: Any, track: Any, source_index: int) -> SyncCalibration:
    """Position d'une piste dans la sortie, règle de ``track_sync_payload`` (master compris) : calibration de la
    piste, sinon celle de sa source (pistes héritières), sinon son décalage. Calibration complète (hauteur et
    méthode comprises) : la projection sur la piste reste à la charge du lecteur."""
    from core.workflows.remux_mapping import track_sync_payload

    payload = track_sync_payload(config, track, source_index)
    if payload is None:
        return SyncCalibration.linear(int(track.time_shift_ms or 0))
    return SyncCalibration.from_dict(payload)


def is_linear(calibration: SyncCalibration) -> bool:
    """Décalage constant seul (ni coupe, ni cadence, ni hauteur)."""
    return len(calibration.segments) == 1 and not calibration.converts_audio


def shifted(calibration: SyncCalibration, delta_ms: float) -> SyncCalibration:
    """Même calibration décalée de ``delta_ms`` (cadence, méthode et hauteur conservées) : exact, sans
    recomposition (une référence à décalage constant)."""
    if not delta_ms:
        return calibration
    return replace(calibration, segments=tuple(replace(segment, shift_ms=segment.shift_ms + delta_ms)
                                               for segment in calibration.segments))


@dataclass(frozen=True)
class StudioResult:
    """Résultat du Synchro Studio porté jusqu'à son enregistrement : ``action`` = ``manual`` (édition) ou
    ``measurement`` (synchro automatique) ; ``scope`` = nature de la piste mesurée (``audio`` | ``subtitle``) ;
    ``edits``, ``corrections`` = retouches des répliques et textes relus de la conversion de la cible (``None`` : non
    édités), jamais mêlés à la calibration."""

    calibration: SyncCalibration
    action: str = "manual"
    scope: str = "audio"
    edits: CueEdits | None = None
    corrections: tuple[tuple[str, str], ...] | None = None

    @property
    def subtitle_measurement(self) -> bool:
        return self.action == "measurement" and self.scope == "subtitle"
