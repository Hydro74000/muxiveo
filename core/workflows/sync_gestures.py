"""Gestes de la frise du Synchro Studio : déplacements en sortie (ms) → calibration, sans Qt.

Chaque geste part de la calibration d'avant le geste et s'arrête à sa butée ; règles :
`internal-docs/projects/2026-12-19-plan-retouche-repliques.md`.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum

from core.workflows.sync_calibration import SyncCalibration, SyncJunction

_SAME_INSTANT_MS = 1e-3
# Début de piste gardé devant une coupe quand une réplique antérieure à la source y est placée.
_KEPT_HEAD_MS = 1.0


class JunctionHandle(Enum):
    """Partie saisie d'une jonction."""
    BLANK_START = "blank_start"
    BLANK_END = "blank_end"
    CUT_START = "cut_start"
    CUT_END = "cut_end"
    # Corps d'un blanc ou d'une coupe : la jonction entière, durées gardées.
    BODY = "body"


@dataclass(frozen=True)
class GestureResult:
    calibration: SyncCalibration
    # Déplacement obtenu : plus court que celui demandé quand une butée est atteinte.
    applied_ms: float
    # Rangs des répliques que le blanc ajouté coupe en deux.
    split_cues: tuple[int, ...] = ()
    # Le départ de toute la piste est déplacé, faute de jonction possible.
    moves_start: bool = False


def drag_junction(calibration: SyncCalibration, junction: SyncJunction, handle: JunctionHandle,
                  delta_ms: float) -> GestureResult:
    """Poignée ou corps d'une jonction déplacés de ``delta_ms`` en sortie, bornés par les jonctions voisines."""
    donor, removed, silence = junction.donor_ms, junction.removed_ms, junction.silence_ms
    ratio = calibration.stretch_ratio
    if handle is JunctionHandle.BLANK_END:
        applied = max(delta_ms, -silence)
        return GestureResult(calibration.with_junction(junction, silence_ms=silence + applied), applied)
    if junction.before is None or handle is JunctionHandle.BLANK_START and removed:
        # Début de la piste, ou bord commun avec une coupe : seule la poignée gauche de la coupe le déplace.
        return GestureResult(calibration, 0.0)
    ranges = {played.index: played for played in calibration.played_ranges()}
    lowest = (ranges[junction.before].donor_start_ms - donor) * ratio
    highest = (ranges[junction.after].donor_stop_ms - donor - removed) * ratio
    if handle is JunctionHandle.CUT_END:
        applied = min(max(delta_ms, -removed * ratio), highest)
        return GestureResult(
            calibration.with_junction(junction, removed_ms=max(0.0, removed + applied / ratio)), applied)
    if handle is JunctionHandle.BLANK_START:
        applied = max(min(delta_ms, silence, highest), lowest)
        return GestureResult(calibration.with_junction(
            junction, donor_ms=donor + applied / ratio, silence_ms=silence - applied), applied)
    if handle is JunctionHandle.CUT_START:
        applied = max(min(delta_ms, removed * ratio), lowest)
        return GestureResult(calibration.with_junction(
            junction, donor_ms=donor + applied / ratio, removed_ms=max(0.0, removed - applied / ratio)), applied)
    applied = max(min(delta_ms, highest), lowest)
    return GestureResult(calibration.with_junction(junction, donor_ms=donor + applied / ratio), applied)


def slide_cue(calibration: SyncCalibration, cues: Sequence[tuple[float, float]], index: int,
              delta_ms: float) -> GestureResult:
    """Réplique ``index`` déplacée de ``delta_ms`` en sortie avec tout ce qui la suit ; ``cues`` : (début, fin) sur la
    cible. À droite, le blanc qui la précède s'élargit ; à gauche, les blancs libres sont consommés puis la cible est
    coupée juste avant elle, sans jamais mordre sur la réplique précédente."""
    placed = {}
    for rank, (start, stop) in enumerate(cues):
        pieces = [(a, b) for a, b, _source in calibration.source_intervals(start, stop)]
        if pieces:
            placed[rank] = pieces[0][0], pieces[-1][1]
    if index not in placed:
        raise ValueError("Réplique absente de la sortie.")
    cue_ms = placed[index][0]
    junctions = calibration.junctions()
    if cue_ms < junctions[0].silence_ms - _SAME_INSTANT_MS:
        # Antérieure au départ de sa source : aucune jonction possible avant elle, toute la piste se déplace.
        applied = max(delta_ms, -min(start for start, _stop in placed.values()))
        return GestureResult(calibration.with_junction(junctions[0], silence_ms=junctions[0].silence_ms + applied),
                             applied, moves_start=True)
    earlier = {rank: span for rank, span in placed.items() if span[0] < cue_ms - _SAME_INSTANT_MS}
    free_from = max((stop for _start, stop in earlier.values()), default=0.0)
    ends = [junction.output_ms + junction.silence_ms for junction in junctions]
    # Jonctions de l'intervalle libre, début de la piste compris, jusqu'à la réplique elle-même.
    free = [position for position, junction in enumerate(junctions)
            if junction.output_ms >= free_from - _SAME_INSTANT_MS and ends[position] <= cue_ms + _SAME_INSTANT_MS]
    if delta_ms >= 0:
        touching = [position for position, end in enumerate(ends) if abs(end - cue_ms) <= _SAME_INSTANT_MS]
        if chosen := free[-1:] or touching[-1:]:
            junction = junctions[chosen[0]]
        else:
            junction = calibration.junction_at(cue_ms)
        at = junction.output_ms
        split = tuple(rank for rank, (start, stop) in earlier.items()
                      if start < at - _SAME_INSTANT_MS and stop > at + _SAME_INSTANT_MS) if delta_ms else ()
        return GestureResult(calibration.with_junction(junction, silence_ms=junction.silence_ms + delta_ms), delta_ms,
                             split, moves_start=junction.before is None)
    wanted, result = -delta_ms, calibration
    head_ms = junctions[0].silence_ms
    if any(start < head_ms - _SAME_INSTANT_MS for start, _stop in earlier.values()):
        free_from = max(free_from, head_ms + _KEPT_HEAD_MS)
    # Cible jouée sans réplique entre la dernière jonction libre et la réplique : coupée une fois les blancs épuisés.
    playable = max(0.0, cue_ms - (ends[free[-1]] if free else free_from))
    blanks = sum(junctions[position].silence_ms for position in free)
    cut = min(playable, max(0.0, wanted - blanks))
    if cut > 0:
        created = result.junction_at(cue_ms - cut)
        result = result.with_junction(created, removed_ms=cut / result.stretch_ratio)
    left = min(wanted, blanks)
    for position in reversed(free):
        taken = min(left, junctions[position].silence_ms)
        if taken > 0:
            current = result.junctions()[position]
            result = result.with_junction(current, silence_ms=max(0.0, current.silence_ms - taken))
            left -= taken
    return GestureResult(result, -(cut + min(wanted, blanks)))


def add_zone(calibration: SyncCalibration, start_ms: float, end_ms: float, *, blank: bool) -> SyncCalibration:
    """Blanc inséré à ``start_ms`` (dans un blanc : il s'allonge) ou coupe de la sortie entre les deux instants, blancs
    traversés compris ; bornes en sortie."""
    if not end_ms > start_ms >= 0:
        raise ValueError("La fin de la section doit suivre son début.")
    if blank:
        inside = [junction for junction in calibration.junctions() if junction.silence_ms > 0
                  and junction.output_ms <= start_ms <= junction.output_ms + junction.silence_ms]
        junction = inside[0] if inside else calibration.junction_at(start_ms)
        return calibration.with_junction(junction, silence_ms=junction.silence_ms + end_ms - start_ms)
    result = calibration
    ranges = calibration.played_ranges()
    blanks = [(junction.output_ms, junction.output_ms + junction.silence_ms) for junction in calibration.junctions()]
    # De la fin vers le début : ce qui reste à retirer n'a pas encore bougé.
    for played, (blank_start, blank_end) in zip(reversed(ranges), reversed(blanks)):
        left, right = max(start_ms, played.output_start_ms), min(end_ms, played.output_stop_ms)
        if right > left:
            result = result.with_junction(result.junction_at(left), removed_ms=(right - left) / result.stretch_ratio)
        taken = min(end_ms, blank_end) - max(start_ms, blank_start)
        if taken > 0:
            junction = min(result.junctions(), key=lambda item: abs(item.output_ms - blank_start))
            result = result.with_junction(junction, silence_ms=max(0.0, junction.silence_ms - taken))
    return result
