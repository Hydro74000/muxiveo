"""OCR des sous-titres image : lignes de chaque état d'écran (fond noir, marge sur les quatre côtés, hauteur du moteur)
reconnues par lots, corrigées (``ocr_rules``), texte et confiance gardés par image (moteur, modèle, langue, prétraitement,
clé d'image)."""
from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

import numpy as np

from core.ocr.engine import MAX_BATCH, MAX_WIDTH, OcrEngine, OcrLine, OcrUnavailable

from . import pgs, vobsub
from .budget import BudgetExceeded, DecodeBudget
from .cues import CANCELLED_MESSAGE, SubtitleCue, SubtitleSyncError
from .ocr_rules import corrected_lines
from .signature import _lines

#: Version du prétraitement (clé du cache) ; seuil d'opacité de l'encre ; marge noire autour d'une ligne, sur les quatre
#: côtés, sans l'encre des lignes voisines (part de sa hauteur : CER 0,298 → 0,260 % sur le corpus réel du banc B5, sans
#: marge horizontale avant) ; textes gardés en mémoire.
PREPROCESS_VERSION = 3
_OPAQUE = 128
_MARGIN = 0.15
_CACHE_LIMIT = 50_000
_CACHE: OrderedDict[tuple[Any, ...], OcrText] = OrderedDict()
_LOCK = threading.Lock()


@dataclass(frozen=True)
class OcrText:
    """Texte reconnu d'une image : lignes corrigées, confiance (la plus faible des lignes), confiance du caractère le plus
    faible tel que lu, avant correction (signal des répliques douteuses, B14)."""

    lines: tuple[str, ...]
    confidence: float
    weakest: float = 1.0

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def _resized(gray: np.ndarray, height: int) -> np.ndarray:
    """Image redimensionnée à ``height`` lignes, proportions gardées (interpolation bilinéaire)."""
    rows, columns = gray.shape
    width = max(1, round(columns * height / rows))
    y = np.clip((np.arange(height) + 0.5) * rows / height - 0.5, 0, rows - 1)
    x = np.clip((np.arange(width) + 0.5) * columns / width - 0.5, 0, columns - 1)
    y0, x0 = np.floor(y).astype(int), np.floor(x).astype(int)
    y1, x1 = np.minimum(y0 + 1, rows - 1), np.minimum(x0 + 1, columns - 1)
    wy, wx = (y - y0)[:, None], (x - x0)[None, :]
    source = gray.astype(np.float32)
    top = source[y0][:, x0] * (1 - wx) + source[y0][:, x1] * wx
    bottom = source[y1][:, x0] * (1 - wx) + source[y1][:, x1] * wx
    return np.clip(np.rint(top * (1 - wy) + bottom * wy), 0, 255).astype(np.uint8)


def state_lines(rgba: np.ndarray, engine: OcrEngine) -> list[np.ndarray]:
    """Lignes d'une image RGBA prêtes pour le moteur : composées sur fond noir, en niveaux de gris, recadrées sur
    leur encre avec une marge noire sur les quatre côtés (complétée hors de l'image), à la hauteur du moteur, marge
    droite et largeur minimale du moteur ajoutées (noir), largeur bornée."""
    alpha = rgba[..., 3].astype(np.float32) / 255
    gray = (rgba[..., 0] * 0.299 + rgba[..., 1] * 0.587 + rgba[..., 2] * 0.114) * alpha
    mask = rgba[..., 3] >= _OPAQUE
    lines = []
    bands = list(_lines(mask.sum(axis=1)))
    for rank, (top, bottom) in enumerate(bands):
        columns = np.flatnonzero(mask[top:bottom].any(axis=0))
        if not columns.size:
            continue
        first, last = int(columns[0]), int(columns[-1])
        pad = max(1, round((bottom - top) * _MARGIN))
        crop = np.zeros((bottom - top + 2 * pad, last - first + 1 + 2 * pad), dtype=np.float32)
        # Marge recopiée jusqu'à l'encre des lignes voisines seulement (le reste reste noir).
        previous = bands[rank - 1][1] if rank else 0
        following = bands[rank + 1][0] if rank + 1 < len(bands) else gray.shape[0]
        low, high = max(0, previous, top - pad), min(gray.shape[0], following, bottom + pad)
        left, right = max(0, first - pad), min(gray.shape[1], last + 1 + pad)
        crop[low - (top - pad):high - (top - pad), left - (first - pad):right - (first - pad)] = \
            gray[low:high, left:right]
        line = _resized(crop, engine.line_height)
        width = min(MAX_WIDTH, max(engine.min_width, line.shape[1] + engine.right_margin))
        framed = np.zeros((engine.line_height, width), dtype=np.uint8)
        framed[:, :min(line.shape[1], width)] = line[:, :width]
        lines.append(framed)
    return lines


def _cache_key(engine: OcrEngine, model: str, language: str, key: str) -> tuple[Any, ...]:
    return (engine.name, model, language, PREPROCESS_VERSION, engine.line_height, engine.min_width, engine.right_margin,
            key)


def recognize_states(track: Any, engine: OcrEngine, language: str, *, cancel: Callable[[], bool] | None = None,
                     budget: DecodeBudget | None = None) -> dict[str, OcrText]:
    """Texte de chaque image d'une piste lue (``BitmapTrack``) : clé d'image → texte. Langue sans modèle (``und``
    comprise, règle du banc B5) : :class:`OcrUnavailable`. Images déjà reconnues reprises du cache ; rendu refusé par le
    budget : image laissée sans texte."""
    from core.lang_tags import language_key

    language = language_key(language)
    model = engine.model(language) if language else None
    if model is None:
        raise OcrUnavailable(f"langue « {language or 'und'} » sans modèle OCR")
    module = pgs if isinstance(track.track, pgs.PgsTrack) else vobsub
    budget = budget or DecodeBudget()
    found: dict[str, OcrText] = {}
    pending: list[tuple[str, list[np.ndarray]]] = []
    seen: set[str] = set()
    for state in track.track.states:
        if cancel is not None and cancel():
            raise SubtitleSyncError(CANCELLED_MESSAGE)
        key = state.key
        if not key or key in seen:
            continue
        seen.add(key)
        with _LOCK:
            cached = _CACHE.get(_cache_key(engine, model, language, key))
        if cached is not None:
            found[key] = cached
            continue
        try:
            with module.rendered(state, budget=budget) as image:
                lines = state_lines(image.rgba, engine) if image.rgba is not None and not image.warnings else []
        except BudgetExceeded:
            lines = []
        if lines:
            pending.append((key, lines))
    _recognize(pending, engine, model, language, found, cancel)
    return found


def _recognize(pending: list[tuple[str, list[np.ndarray]]], engine: OcrEngine, model: str, language: str,
               found: dict[str, OcrText], cancel: Callable[[], bool] | None) -> None:
    """Lignes reconnues par lots d'au plus :data:`MAX_BATCH`, rendues à leur image et corrigées ensemble."""
    batch: list[np.ndarray] = []
    owners: list[str] = []
    results: dict[str, list[OcrLine]] = {}

    def flush() -> None:
        if not batch:
            return
        if cancel is not None and cancel():
            raise SubtitleSyncError(CANCELLED_MESSAGE)
        for owner, line in zip(owners, engine.recognize(batch, language)):
            results.setdefault(owner, []).append(line)
        batch.clear()
        owners.clear()

    for key, lines in pending:
        for line in lines:
            if len(batch) == MAX_BATCH:
                flush()
            batch.append(line)
            owners.append(key)
    flush()
    for key, _lines_of_key in pending:
        read = [line for line in results.get(key, []) if line.text.strip()]
        text = OcrText(corrected_lines([_stripped(line) for line in read], language),
                       min((float(line.confidence) for line in read), default=0.0),
                       min((float(min(line.char_confidences, default=line.confidence)) for line in read), default=0.0))
        found[key] = text
        with _LOCK:
            _CACHE[_cache_key(engine, model, language, key)] = text
            while len(_CACHE) > _CACHE_LIMIT:
                _CACHE.popitem(last=False)


def _stripped(line: OcrLine) -> tuple[str, Sequence[float]]:
    """Texte sans blanc aux bords et confiance de ses caractères (aucune si le moteur ne la donne pas pour chacun)."""
    text = line.text.strip()
    start = line.text.index(text)
    known = len(line.char_confidences) == len(line.text)
    return text, line.char_confidences[start:start + len(text)] if known else ()


def with_ocr_text(cues: Sequence[SubtitleCue], texts: dict[str, OcrText]) -> list[SubtitleCue]:
    """Répliques image complétées du texte reconnu (clé d'image gardée : vignettes, export) ; image sans texte
    reconnu : inchangée (appariée par image)."""
    out = []
    for cue in cues:
        found = texts.get(cue.image) if cue.image else None
        if found is None or not found.lines:
            out.append(cue)
            continue
        out.append(replace(cue, text=found.text, plain=" ".join(found.lines), lines=found.lines))
    return out


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()


__all__ = ["OcrText", "PREPROCESS_VERSION", "clear_cache", "recognize_states", "state_lines", "with_ocr_text"]
