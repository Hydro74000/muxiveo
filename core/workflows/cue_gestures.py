"""Bords d'une réplique saisis sur la frise du Synchro Studio : sortie (ms) → bornes de la réplique sur la cible,
sans Qt et sans toucher la synchro. Règles : `internal-docs/projects/2026-12-19-plan-retouche-repliques.md`.
"""
from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass

from core.workflows.sync_calibration import SyncCalibration

#: Durée minimale en sortie sans vidéo (une image de la vidéo sinon).
MIN_CUE_MS = 40.0
_SAME_INSTANT_MS = 1e-3
Span = tuple[float, float]


@dataclass(frozen=True)
class CueFragment:
    """Morceau d'une réplique joué en sortie. ``starts`` / ``ends`` : bord réel de la réplique, donc saisissable
    (faux : bord créé par la synchro, ou par le début de la sortie)."""

    start_ms: float
    end_ms: float
    starts: bool
    ends: bool
    shift_ms: float
    # Partie de la sortie où joue le segment de ce morceau : un bord n'en sort pas.
    range_ms: Span


@dataclass(frozen=True)
class CueSpan:
    """Bornes obtenues sur la cible et déplacement en sortie, plus court que celui demandé à la butée."""

    start_ms: float
    end_ms: float
    applied_ms: float


def cue_fragments(calibration: SyncCalibration, cue: Span) -> tuple[CueFragment, ...]:
    """Morceaux joués de la réplique ``cue`` (bornes sur la cible), dans l'ordre de la sortie."""
    ratio = calibration.stretch_ratio
    ranges = calibration.output_ranges()
    fragments = []
    for start, end, source in calibration.source_intervals(*cue):
        stop_source = source + (end - start) / ratio
        shift = start - source * ratio
        low, high, index = next(item for item in ranges
                                if end <= item[1] + _SAME_INSTANT_MS and end > item[0] - _SAME_INSTANT_MS
                                or item is ranges[-1])
        if start < low:  # réplique antérieure au départ de sa source : placée avant ce que joue la piste
            low = 0.0
        fragments.append(CueFragment(start, end, abs(source - cue[0]) * ratio <= _SAME_INSTANT_MS,
                                     abs(stop_source - cue[1]) * ratio <= _SAME_INSTANT_MS, shift, (low, high)))
    return tuple(fragments)


def drag_cue_start(calibration: SyncCalibration, cue: Span, others: Iterable[Span], delta_ms: float, *,
                   minimum_ms: float = MIN_CUE_MS) -> CueSpan:
    """Début déplacé de ``delta_ms`` en sortie ; fin et autres répliques (``others``, sur la cible) inchangées."""
    first = _real_fragment(calibration, cue, start=True)
    ratio = calibration.stretch_ratio
    lowest = max(first.range_ms[0], _start_limit(cue, others) * ratio + first.shift_ms) - first.start_ms
    highest = max(0.0, first.end_ms - first.start_ms - minimum_ms)
    applied = min(max(delta_ms, min(lowest, 0.0)), highest)
    return CueSpan(cue[0] + applied / ratio, cue[1], applied)


def drag_cue_end(calibration: SyncCalibration, cue: Span, others: Iterable[Span], delta_ms: float, *,
                 minimum_ms: float = MIN_CUE_MS) -> CueSpan:
    """Fin déplacée de ``delta_ms`` en sortie ; début et autres répliques inchangés."""
    last = _real_fragment(calibration, cue, start=False)
    ratio = calibration.stretch_ratio
    highest = min(last.range_ms[1], _end_limit(cue, others) * ratio + last.shift_ms) - last.end_ms
    lowest = min(0.0, last.start_ms + minimum_ms - last.end_ms)
    applied = max(min(delta_ms, max(highest, 0.0)), lowest)
    return CueSpan(cue[0], cue[1] + applied / ratio, applied)


def drag_cue(calibration: SyncCalibration, cue: Span, others: Iterable[Span], delta_ms: float, *,
             minimum_ms: float = MIN_CUE_MS) -> CueSpan:
    """Réplique seule déplacée de ``delta_ms`` en sortie, durée gardée, entre ses voisines."""
    others = list(others)
    ratio = calibration.stretch_ratio
    first = _real_fragment(calibration, cue, start=True)
    last = _real_fragment(calibration, cue, start=False)
    lowest = max(first.range_ms[0], _start_limit(cue, others) * ratio + first.shift_ms) - first.start_ms
    highest = min(last.range_ms[1], _end_limit(cue, others) * ratio + last.shift_ms) - last.end_ms
    if first is not last:  # coupée par un blanc : chaque bord garde un morceau visible dans sa plage
        lowest = max(lowest, last.range_ms[0] + minimum_ms - last.end_ms)
        highest = min(highest, first.range_ms[1] - minimum_ms - first.start_ms)
    applied = max(min(delta_ms, max(highest, 0.0)), min(lowest, 0.0))
    return CueSpan(cue[0] + applied / ratio, cue[1] + applied / ratio, applied)


def _real_fragment(calibration: SyncCalibration, cue: Span, *, start: bool) -> CueFragment:
    fragments = cue_fragments(calibration, cue)
    found = fragments[0 if start else -1] if fragments else None
    if found is None or not (found.starts if start else found.ends):
        raise ValueError("Bord coupé par la synchro.")
    return found


def _start_limit(cue: Span, others: Iterable[Span]) -> float:
    """Instant avant lequel le début ne recule pas : fin de la réplique précédente ; chevauchement d'origine gardé,
    jamais agrandi. Une réplique contenue dans celle-ci, ou qui la contient (panneau pendant un dialogue), ne la
    retient pas."""
    return max((min(end, cue[0]) for start, end in others if start < cue[0] and end < cue[1]), default=-math.inf)


def _end_limit(cue: Span, others: Iterable[Span]) -> float:
    """Même règle pour la fin : début de la réplique suivante."""
    return min((max(start, cue[1]) for start, end in others if start > cue[0] and end > cue[1]), default=math.inf)
