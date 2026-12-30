"""Décodage des couches BL / EL : garantie demandée, niveau effectif d'un résultat, relance sans décodage GPU.

``g0`` : décodage processeur. ``g1`` : décodeur GPU vérifié au départ (2 × 48 images par couche). ``g1+`` (captures) :
en plus, chaque demande comparée au décodage processeur. ``unknown`` : ancien résultat, ou extension qui ne le dit pas.
"""
from __future__ import annotations

import json
import os
from collections.abc import Iterable

from core.i18n import translate_text

UNKNOWN, G1, G1_PLUS, G0 = "unknown", "g1", "g1+", "g0"
#: Du moins au plus sûr.
LEVELS = (UNKNOWN, G1, G1_PLUS, G0)


def supports_decode_policy(engine: object) -> bool:
    """Garantie de décodage choisie et échec nommé (plugin ≥ 0.7.0, capacité ``decode_guarantees``)."""
    capabilities = getattr(engine, "capabilities", None)
    return isinstance(capabilities, dict) and {G0, G1, G1_PLUS} <= set(capabilities.get("decode_guarantees") or [])


def required_level(level: str) -> str:
    """Garantie à appliquer : ``MVO_FEL_DECODE=cpu`` (diagnostic) impose le décodage processeur partout."""
    return G0 if os.environ.get("MVO_FEL_DECODE", "").strip().lower() == "cpu" else level


def effective_request(engine: object, level: str) -> str:
    """Garantie demandée à ce plugin : sans comparaison des captures, ``g1+`` devient ``g0``."""
    level = required_level(level)
    return G0 if level == G1_PLUS and not supports_decode_policy(engine) else level


def render_device(engine: object, device: str | None, level: str) -> str | None:
    """Moteur de rendu : une extension antérieure ne décode sur processeur qu'avec un rendu processeur."""
    return "cpu" if level == G0 and not supports_decode_policy(engine) else device


def checked_level(value: object) -> str:
    return value if isinstance(value, str) and value in LEVELS else UNKNOWN


def satisfies(level: str, required: str) -> bool:
    """Un résultat de ce niveau convient-il ? ``g1`` admet les anciens résultats, ``g1+`` et ``g0`` jamais."""
    return required == G1 or LEVELS.index(checked_level(level)) >= LEVELS.index(required)


def result_level(statistics: str, backend: str) -> str:
    """Niveau d'un résultat neuf : annoncé par le plugin, sinon déduit du compte rendu des versions antérieures
    (leur sonde pouvait réutiliser un verdict : décodage GPU = inconnu)."""
    try:
        level = checked_level(json.loads(statistics).get("decode_level"))
    except (ValueError, AttributeError):
        level = UNKNOWN
    if level != UNKNOWN:
        return level
    return G0 if backend.startswith("cpu") or "décodage CPU" in backend else UNKNOWN


def level_label(level: str) -> str:
    return {G0: translate_text("décodage processeur"),
            G1_PLUS: translate_text("décodage GPU, chaque image comparée au processeur"),
            G1: translate_text("décodage GPU vérifié au départ")}.get(level, translate_text("décodage non précisé"))


def level_counts(levels: Iterable[str]) -> dict[str, int]:
    """Décompte par niveau, du moins au plus sûr (le premier est le plus faible présent)."""
    found = [checked_level(level) for level in levels]
    return {level: found.count(level) for level in LEVELS if level in found}


def relaunch_message(error: object) -> str:
    return translate_text("Décodage GPU interrompu ({error}) : reprise complète avec le décodage processeur, FEL conservé.",
                          error=str(error))
