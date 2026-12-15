"""Empreinte d'une image de sous-titre pour l'appariement bitmap (lot B9) : masque d'encre, sans OCR.

Masque = pixels d'opacité ≥ 50 %. Empreinte : boîte de l'encre dans le plan (normalisée), lignes (projection
horizontale du masque, creux d'au moins 2 % de la hauteur de la boîte ou 2 pixels), vignette 16 × 128 (part d'encre de
chaque case, sommes cumulées), position (haut / bas du plan), encre par ligne (part de la ligne couverte).
Similarité : corrélation normalisée des vignettes, pénalisée par les écarts de forme (rapport largeur / hauteur,
nombre de lignes). Les tampons du calcul (masque, bandes de la vignette) sont réservés sur le budget de décodage.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from .budget import BudgetExceeded, DecodeBudget

THUMB_ROWS, THUMB_COLUMNS = 16, 128
_OPAQUE = 128


@dataclass(frozen=True)
class ImageSignature:
    """Empreinte d'une image : ``box`` (x, y, largeur, hauteur) en fractions du plan ; ``lines`` (haut, bas) en
    fractions de la boîte ; ``ink`` : part couverte de chaque ligne ; ``thumb`` : vignette 16 × 128 (0–1)."""

    box: tuple[float, float, float, float]
    lines: tuple[tuple[float, float], ...]
    ink: tuple[float, ...]
    position: str
    thumb: np.ndarray = field(compare=False, repr=False)
    pixels: tuple[int, int] = (0, 0)  # largeur et hauteur de la boîte, en pixels

    @property
    def aspect(self) -> float:
        width, height = self.pixels
        return width / height if height else 0.0


def _lines(rows: np.ndarray) -> list[tuple[int, int]]:
    """Plages de lignes encrées (projection horizontale), creux trop courts comblés."""
    height = len(rows)
    gap = max(2, round(0.02 * height))
    inked = np.flatnonzero(rows > 0)
    if not inked.size:
        return []
    spans: list[list[int]] = [[int(inked[0]), int(inked[0]) + 1]]
    for row in inked[1:]:
        if row - spans[-1][1] < gap:
            spans[-1][1] = int(row) + 1
        else:
            spans.append([int(row), int(row) + 1])
    return [(start, stop) for start, stop in spans]


def _thumb(mask: np.ndarray) -> np.ndarray:
    """Part d'encre de chaque case d'une grille 16 × 128 posée sur le masque : somme de chaque bande de lignes par
    colonne (réduction directe du masque, aucune conversion de l'image entière), puis sommes cumulées des colonnes."""
    height, width = mask.shape
    rows = np.linspace(0, height, THUMB_ROWS + 1)
    columns = np.linspace(0, width, THUMB_COLUMNS + 1)
    r0 = np.floor(rows[:-1]).astype(int)
    r1 = np.minimum(np.maximum(r0 + 1, np.ceil(rows[1:]).astype(int)), height)
    c0 = np.floor(columns[:-1]).astype(int)
    c1 = np.minimum(np.maximum(c0 + 1, np.ceil(columns[1:]).astype(int)), width)
    bands = np.zeros((THUMB_ROWS, width + 1), dtype=np.int64)
    for band, (start, stop) in enumerate(zip(r0.tolist(), r1.tolist())):
        np.cumsum(mask[start:stop].sum(axis=0, dtype=np.int64), out=bands[band, 1:])
    sums = bands[:, c1] - bands[:, c0]
    area = np.outer(r1 - r0, c1 - c0)
    return (sums / np.maximum(area, 1)).astype(np.float32)


#: Mémoire de travail d'une empreinte : par pixel, masque (1 octet) ; par colonne, bandes de la vignette (16 entiers
#: sur 8 octets), somme d'une bande, projection et colonnes encrées ; par ligne, projections, lignes encrées et plages
#: (objets Python) ; part fixe : grille et vignette (16 × 128, entiers et flottants) et leurs temporaires.
_WORK_BYTES_PER_PIXEL = 1
_WORK_BYTES_PER_COLUMN = 16 * 8 + 8 * 3 + 16
_WORK_BYTES_PER_ROW = 160
_WORK_FIXED_BYTES = 128 * 1024


def signature_cost(width: int, height: int) -> int:
    """Octets réservés pour l'empreinte d'une image ``width`` × ``height``."""
    return (_WORK_BYTES_PER_PIXEL * (height + 1) * width + _WORK_BYTES_PER_COLUMN * (width + 1)
            + _WORK_BYTES_PER_ROW * (height + 1) + _WORK_FIXED_BYTES)


def image_signature(rgba: np.ndarray, x: int, y: int, plane: tuple[int, int], *,
                    budget: DecodeBudget | None = None) -> ImageSignature | None:
    """Empreinte d'une image RGBA placée à ``(x, y)`` dans le plan ; ``None`` sans encre ou budget refusé."""
    budget = budget or DecodeBudget()
    height, width = rgba.shape[:2]
    try:
        with budget.reserve(signature_cost(width, height)):
            mask = rgba[..., 3] >= _OPAQUE
            rows, columns = np.flatnonzero(mask.any(axis=1)), np.flatnonzero(mask.any(axis=0))
            if not rows.size:
                return None
            mask = mask[rows[0]:rows[-1] + 1, columns[0]:columns[-1] + 1]
            box_h, box_w = mask.shape
            spans = _lines(mask.sum(axis=1))
            ink = tuple(float(mask[start:stop].mean()) for start, stop in spans)
            thumb = _thumb(mask)
    except BudgetExceeded:
        return None
    left, top = x + int(columns[0]), y + int(rows[0])
    plane_w, plane_h = max(1, plane[0]), max(1, plane[1])
    return ImageSignature(
        box=(left / plane_w, top / plane_h, box_w / plane_w, box_h / plane_h),
        lines=tuple((start / box_h, stop / box_h) for start, stop in spans),
        ink=ink,
        position="top" if top + box_h / 2 < plane_h / 2 else "bottom",
        thumb=thumb,
        pixels=(box_w, box_h),
    )


def similarity(first: ImageSignature, second: ImageSignature) -> float:
    """Ressemblance (0–1) : corrélation normalisée des vignettes, pénalisée par l'écart de rapport largeur / hauteur
    et de nombre de lignes."""
    a = first.thumb.ravel() - first.thumb.mean()
    b = second.thumb.ravel() - second.thumb.mean()
    norm = float(np.linalg.norm(a) * np.linalg.norm(b))
    correlation = max(0.0, float(a @ b) / norm) if norm else (1.0 if first.thumb.shape == second.thumb.shape and
                                                              np.allclose(first.thumb, second.thumb) else 0.0)
    if first.aspect and second.aspect:
        correlation *= math.exp(-abs(math.log(first.aspect / second.aspect)))
    if len(first.lines) != len(second.lines):
        correlation *= 0.6
    return correlation


__all__ = ["ImageSignature", "THUMB_COLUMNS", "THUMB_ROWS", "image_signature", "signature_cost", "similarity"]
