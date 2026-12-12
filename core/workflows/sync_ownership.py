"""Synchro propre des pistes et application des mesures (lot A3 du plan Synchro Studio sous-titres).

Marqueur explicite ``TrackEntry.sync_own`` : ``user`` (mesure, studio, saisie : constante, 0 ms compris) ou
``protected`` (protection automatique d'une piste non éligible à une mesure, ex. sous-titre image). Marqueur
présent : la piste garde sa synchro propre partout (muxage, préparation physique, session, job exact, Hybrid) ;
absent (anciens jobs et sessions) : règle historique de chaque lecteur.

Une mesure transporte sa nature (:class:`MeasuredSync`) jusqu'à son application : mesurée sur l'audio, elle
synchronise la source ; mesurée sur un sous-titre, elle ne déplace que les sous-titres de la source donneuse
(synchro propre des pistes éligibles ; sous-titre image : décalage conteneur forcé si la mesure est constante,
sinon position conservée et protégée).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from dataclasses import replace

from core.jobs.constants import SYNC_OWN_VALUES
from core.workflows.common.sync_rewrite import REWRITE_SUBTITLE_CODECS, normalized_rewrite_codec
from core.workflows.sync_calibration import SyncCalibration, SyncSegment

SYNC_OWN_USER = "user"
SYNC_OWN_PROTECTED = "protected"
SYNC_REWRITE_MODE_OFFSET = "offset"

__all__ = ["SYNC_OWN_VALUES"]

NOT_ELIGIBLE_MESSAGE = "sous-titre bitmap non pris en charge par la synchro automatique"
PROTECTED_WARNING = ("Sous-titre image #{track} de {source} non recalé : coupes ou cadence (position conservée, "
                     "synchro propre protégée).")


def subtitle_sync_eligible(track: Any) -> bool:
    """Sous-titre recalable par une mesure de sous-titres (phase A : codecs texte de la réécriture)."""
    if getattr(track, "track_type", "") != "subtitle":
        return False
    codec = getattr(track, "orig_codec", "") or getattr(track, "codec", "")
    return normalized_rewrite_codec(codec) in REWRITE_SUBTITLE_CODECS


@dataclass(frozen=True)
class MeasuredSync:
    """Mesure transportée jusqu'à son application : ``kind`` = piste mesurée (``audio`` | ``subtitle``),
    ``measured_track`` = piste désignée (elle reçoit toujours la mesure)."""

    calibration: SyncCalibration
    kind: str
    measured_track: Any = None

    @property
    def on_subtitle(self) -> bool:
        return self.kind == "subtitle"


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
    inherited: Callable[[Any], Mapping[str, Any] | None] = lambda _track: None,
    warn: Callable[[str], None] = lambda _message: None,
    source_name: str = "",
) -> list[Any]:
    """Mesure faite sur un sous-titre, appliquée aux sous-titres d'une source donneuse (jobs et Hybrid) :
    synchro propre (``user``) des sous-titres éligibles, quel que soit ``sync_subtitles`` ; sous-titre image :
    mesure constante → décalage conteneur forcé, sinon position conservée (``protected``) et avertissement.
    Synchros propres ``user`` des pistes voisines jamais écrasées ; la piste désignée reçoit toujours la mesure.
    ``inherited`` : calibration héritée de la source par une piste (position conservée). Rend les pistes
    déplacées."""
    calibration = measured.calibration
    constant = len(calibration.segments) == 1 and calibration.active_cadence is None
    moved: list[Any] = []
    for track in tracks:
        if getattr(track, "track_type", "") != "subtitle":
            continue
        designated = track is measured.measured_track
        if getattr(track, "sync_own", "") == SYNC_OWN_USER and not designated:
            continue
        if subtitle_sync_eligible(track):
            own_track_payload(track, calibration)
            moved.append(track)
        elif constant:
            own_track_payload(track, calibration)
            track.sync_rewrite_mode = SYNC_REWRITE_MODE_OFFSET
            moved.append(track)
        else:
            position = track_position(track, inherited(track))
            own_track_payload(track, position, SYNC_OWN_PROTECTED)
            warn(PROTECTED_WARNING.format(track=getattr(track, "mkv_tid", "?"), source=source_name))
    return moved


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
    return replace(calibration, segments=tuple(SyncSegment(segment.start_ms, segment.shift_ms + delta_ms)
                                               for segment in calibration.segments))


@dataclass(frozen=True)
class StudioResult:
    """Résultat du Synchro Studio porté jusqu'à son enregistrement : ``action`` = ``manual`` (édition) ou
    ``measurement`` (synchro automatique) ; ``scope`` = nature de la piste mesurée (``audio`` | ``subtitle``)."""

    calibration: SyncCalibration
    action: str = "manual"
    scope: str = "audio"

    @property
    def subtitle_measurement(self) -> bool:
        return self.action == "measurement" and self.scope == "subtitle"
