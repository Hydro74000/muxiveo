"""Empreinte additive d'une image de sous-titre, indépendante de son découpage.

Empreinte = somme, sur les pixels non transparents, de g(couleur, forçage) × h(x, y) modulo 2⁶⁴, sur deux voies
indépendantes ; h(x, y) = a(x) × b(y) dépend de la position dans le plan, ``g`` de la couleur RGBA (transparente : 0,
aucun apport) et du forçage ; ``a``, ``b`` et ``g`` : mélangeur splitmix64, graines propres à chaque voie. Somme sur les
pixels : même image ⇒ même empreinte quels que soient son découpage en zones disjointes, leur ordre, leurs marges
transparentes, les index ou les tables qui la produisent. Empreinte **non cryptographique** : deux images différentes
peuvent partager une empreinte (la structure additive et séparable admet des collisions construites) ; une collision
accidentelle reste improbable (deux voies de 64 bits), sans garantie chiffrée.

Factorisée par index de palette : les sommes de ``h`` par index d'une zone (:func:`index_sums`, une lecture de ses
pixels, qui relève aussi les lignes extrêmes de chaque index) suffisent pour toute palette
(:func:`index_contribution`) ; image déjà en couleurs : :func:`colour_sum`.
"""
from __future__ import annotations

import numpy as np

LANES = 2
#: Pixels traités à la fois.
BLOCK = 64 * 1024
#: Mémoire de travail de :func:`index_sums` : ``h`` du bloc, valeurs extraites hors de l'index dominant, ligne de
#: chacun de leurs pixels, index convertis en entiers natifs par ``add.at``, ``minimum.at`` ou ``bincount`` (8 octets
#: chacun, jamais plus de trois à la fois), masque et index extraits (1 octet chacun), vecteurs et tables.
INDEX_WORK_BYTES = 32 * BLOCK + 64 * 1024
#: Mémoire de travail de :func:`colour_sum` pour un bloc : ``h``, ``g`` et son temporaire, masque (8 + 16 + 1 octets).
COLOUR_WORK_BYTES = 32 * BLOCK + 64 * 1024

_COLUMN_SEEDS = (np.uint64(0x243F6A8885A308D3), np.uint64(0x13198A2E03707344))
_LINE_SEEDS = (np.uint64(0x452821E638D01377), np.uint64(0xBE5466CF34E90C6C))
_COLOUR_SEEDS = (np.uint64(0xA4093822299F31D0), np.uint64(0x082EFA98EC4E6C89))
_GAMMA = np.uint64(0x9E3779B97F4A7C15)
_M1, _M2 = np.uint64(0xBF58476D1CE4E5B9), np.uint64(0x94D049BB133111EB)
_S30, _S27, _S31, _S32 = (np.uint64(value) for value in (30, 27, 31, 32))
_MASK = (1 << 64) - 1


def _mix(values: np.ndarray) -> np.ndarray:
    """splitmix64 appliqué en place (arithmétique modulo 2⁶⁴)."""
    values += _GAMMA
    values ^= values >> _S30
    values *= _M1
    values ^= values >> _S27
    values *= _M2
    values ^= values >> _S31
    return values


def _positions(x0: int, y0: int, width: int, height: int, lane: int) -> np.ndarray:
    """``h`` des pixels d'un rectangle du plan : a(x) × b(y) modulo 2⁶⁴."""
    columns = _mix(np.arange(x0, x0 + width, dtype=np.uint64) ^ _COLUMN_SEEDS[lane])
    lines = _mix(np.arange(y0, y0 + height, dtype=np.uint64) ^ _LINE_SEEDS[lane])
    return lines[:, None] * columns[None, :]


def index_sums(part: np.ndarray, x0: int, y0: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Image d'index ``part`` (uint8) placée en (x0, y0) : index présents (256 booléens), sommes de ``h`` par index
    (``LANES`` × 256, uint64) et lignes extrêmes de chaque index dans le plan (2 × 256, int64 : première, dernière ;
    −1 si absent), par blocs de lignes ; somme de l'index du premier pixel d'un bloc (le fond, d'ordinaire) = total du
    bloc (a et b séparables : Σa × Σb) moins celle des autres pixels, seuls comptés et accumulés un à un (exact quel
    que soit l'index déduit) ; ses lignes : celles qui ne sont pas entièrement faites des autres."""
    height, width = part.shape
    present = np.zeros(256, dtype=bool)
    sums = np.zeros((LANES, 256), dtype=np.uint64)
    first = np.full(256, height + y0, dtype=np.int64)
    last = np.full(256, -1, dtype=np.int64)
    rows = max(1, BLOCK // max(1, width))
    for start in range(0, height, rows):
        stop = min(start + rows, height)
        block = part[start:stop]
        dominant = int(block[0, 0])
        present[dominant] = True
        others = block != dominant
        indices = block[others]
        if indices.size:
            present |= np.bincount(indices, minlength=256) > 0
        for lane in range(LANES):
            columns = _mix(np.arange(x0, x0 + width, dtype=np.uint64) ^ _COLUMN_SEEDS[lane])
            lines = _mix(np.arange(y0 + start, y0 + stop, dtype=np.uint64) ^ _LINE_SEEDS[lane])
            # entiers Python : arithmétique modulo 2⁶⁴ explicite, sans avertissement de numpy
            total = int(columns.sum(dtype=np.uint64)) * int(lines.sum(dtype=np.uint64))
            if indices.size:
                selected = (lines[:, None] * columns[None, :])[others]
                np.add.at(sums[lane], indices, selected)
                total -= int(selected.sum(dtype=np.uint64))
                del selected
            sums[lane, dominant] = (int(sums[lane, dominant]) + total) & _MASK
        held = np.flatnonzero(~others.all(axis=1))  # lignes du bloc où l'index déduit apparaît (la première au moins)
        first[dominant] = min(int(first[dominant]), y0 + start + int(held[0]))
        last[dominant] = max(int(last[dominant]), y0 + start + int(held[-1]))
        del held
        if indices.size:
            lines_of = np.repeat(np.arange(y0 + start, y0 + stop, dtype=np.int64), others.sum(axis=1))
            np.minimum.at(first, indices, lines_of)
            np.maximum.at(last, indices, lines_of)
            del lines_of
        del others, indices
    first[~present] = -1
    return present, sums, np.stack((first, last))


def colour_weights(colours: np.ndarray, forced: bool) -> np.ndarray:
    """``g`` de couleurs RGBA en entiers de 32 bits (transparentes nulles) : ``LANES`` × n, uint64, nul pour une
    couleur transparente."""
    values = colours.astype(np.uint64)
    if forced:
        values |= np.uint64(1) << _S32
    out = np.empty((LANES, values.size), dtype=np.uint64)
    for lane in range(LANES):
        out[lane] = _mix(values ^ _COLOUR_SEEDS[lane])
    out[:, colours == 0] = 0
    return out


def index_contribution(sums: np.ndarray, colours: np.ndarray, forced: bool) -> np.ndarray:
    """Empreinte (``LANES`` uint64) d'une zone dont ``sums`` (``LANES`` × n) sont les sommes de ``h`` des index de
    couleurs ``colours`` (n entiers RGBA de 32 bits, transparentes nulles)."""
    return (sums * colour_weights(colours, forced)).sum(axis=1, dtype=np.uint64)


def colour_sum(colours: np.ndarray, x0: int, y0: int, forced: bool) -> np.ndarray:
    """Empreinte (``LANES`` uint64) d'une image en couleurs RGBA de 32 bits (transparentes nulles) placée en (x0, y0) ;
    à appeler par blocs de lignes (:data:`COLOUR_WORK_BYTES` par bloc de :data:`BLOCK` pixels)."""
    height, width = colours.shape
    transparent = colours == 0
    out = np.zeros(LANES, dtype=np.uint64)
    for lane in range(LANES):
        mixed = _positions(x0, y0, width, height, lane)
        weights = colours.astype(np.uint64)
        if forced:
            weights |= np.uint64(1) << _S32
        mixed *= _mix(weights ^ _COLOUR_SEEDS[lane])
        del weights
        mixed[transparent] = 0
        out[lane] = mixed.sum(dtype=np.uint64)
        del mixed
    return out


__all__ = ["BLOCK", "COLOUR_WORK_BYTES", "INDEX_WORK_BYTES", "LANES", "colour_sum", "colour_weights",
           "index_contribution", "index_sums"]
