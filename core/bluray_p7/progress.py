"""Progression de la lecture unique Blu-ray P7 : une ligne par phase, pourcentage pour la barre d'opération.

Format stable (reconnu par l'interface, :func:`progress_label`) : ``Blu-ray P7 (<phase>) : 42%`` ou
``Blu-ray P7 (<phase>) : …`` (phase sans mesure).
"""
from __future__ import annotations

import re
import time
from typing import Callable

#: Phases, dans l'ordre d'une préparation complète.
READING = "lecture du disque"
CHECKS = "contrôles de la lecture"
ASSEMBLY = "assemblage P7"
LAYERS = "couches BL et EL"

#: Rappel de progression : phase, fraction 0–1 ou ``None`` (phase sans mesure, annoncée à son début).
Progress = Callable[[str, "float | None"], None]

_LINE = re.compile(r"^Blu-ray P7 \((?P<phase>[^)]+)\) : (?:(?P<pct>\d{1,3})%|…)$")


def progress_line(phase: str, fraction: float | None) -> str:
    """Ligne de progression d'une phase."""
    if fraction is None:
        return f"Blu-ray P7 ({phase}) : …"
    return f"Blu-ray P7 ({phase}) : {min(100, max(0, int(fraction * 100)))}%"


def progress_label(line: str) -> tuple[str, int | None] | None:
    """(phase, pourcentage ou ``None``) d'une ligne de :func:`progress_line` ; ``None`` pour toute autre ligne."""
    match = _LINE.fullmatch(line.strip())
    if match is None:
        return None
    pct = match.group("pct")
    return match.group("phase"), (int(pct) if pct is not None else None)


def throttled(emit: Callable[[str], None], *, started: Callable[[str], None] | None = None,
              interval: float = 0.25) -> Progress:
    """Rappel qui émet au plus une ligne par ``interval`` secondes et par phase ; un changement de phase est
    toujours transmis (``started`` reçoit alors la phase, pour le journal), un pourcentage identique jamais."""
    state: dict[str, object] = {"phase": None, "time": 0.0, "pct": None}

    def report(phase: str, fraction: float | None) -> None:
        now = time.monotonic()
        pct = None if fraction is None else min(100, max(0, int(fraction * 100)))
        if phase != state["phase"]:
            state["phase"] = phase
            if started is not None:
                started(phase)
        elif pct == state["pct"] or now - float(state["time"]) < interval:  # type: ignore[arg-type]
            return
        state["time"], state["pct"] = now, pct
        emit(progress_line(phase, fraction))

    return report
