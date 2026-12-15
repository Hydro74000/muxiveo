"""Empreinte additive des images de sous-titres : sommes par index, contribution d'une palette et somme des couleurs
comparées à une somme de référence calculée pixel par pixel ; lignes extrêmes de chaque index."""
from __future__ import annotations

import numpy as np
import pytest

from core.subtitles import pixel_hash

_MASK = (1 << 64) - 1


def _mix(value: int) -> int:
    """splitmix64 en entiers Python (référence indépendante de numpy)."""
    value = (value + 0x9E3779B97F4A7C15) & _MASK
    value = ((value ^ (value >> 30)) * 0xBF58476D1CE4E5B9) & _MASK
    value = ((value ^ (value >> 27)) * 0x94D049BB133111EB) & _MASK
    return value ^ (value >> 31)


def _reference(part: np.ndarray, colours: list[int], x0: int, y0: int, forced: bool) -> list[int]:
    """Σ g(couleur, forçage) × a(x) × b(y) modulo 2⁶⁴ sur les pixels non transparents, voie par voie."""
    out = []
    for lane in range(pixel_hash.LANES):
        column_seed, line_seed = (int(seeds[lane]) for seeds in (pixel_hash._COLUMN_SEEDS, pixel_hash._LINE_SEEDS))
        colour_seed = int(pixel_hash._COLOUR_SEEDS[lane])
        columns = [_mix((x0 + x) ^ column_seed) for x in range(part.shape[1])]
        weights = [_mix((colour | (int(forced) << 32)) ^ colour_seed) if colour else 0 for colour in colours]
        total = 0
        for row, values in enumerate(part.tolist()):
            line = _mix((y0 + row) ^ line_seed)
            total += line * sum(weights[value] * columns[x] for x, value in enumerate(values) if weights[value])
        out.append(total & _MASK)
    return out


@pytest.fixture(scope="module")
def image() -> np.ndarray:
    """140 000 pixels sur 70 colonnes (trois blocs de lignes), six index répétés ; premier pixel d'un bloc pris au
    hasard (index déduit minoritaire compris)."""
    rng = np.random.default_rng(7)
    part = rng.choice(6, size=(2000, 70), p=[0.55, 0.15, 0.1, 0.1, 0.05, 0.05]).astype(np.uint8)
    rows = pixel_hash.BLOCK // 70
    part[0, 0], part[rows, 0], part[2 * rows, 0] = 4, 0, 5  # index rare en tête de bloc
    part[1500:, :] = np.where(part[1500:, :] == 2, 0, part[1500:, :])  # index 2 absent des dernières lignes
    return part


# index 0 et 3 transparents, 1 et 4 de même couleur
COLOURS = [0, 0xFF00FF00, 0x80112233, 0, 0xFF00FF00, 0x01020304]


@pytest.mark.parametrize("forced", [False, True])
def test_index_contribution_and_colour_sum_equal_the_pixel_by_pixel_sum(image, forced) -> None:
    x0, y0 = 300, 50
    present, sums, lines = pixel_hash.index_sums(image, x0, y0)
    shown = np.flatnonzero(present)
    assert shown.tolist() == [0, 1, 2, 3, 4, 5]
    expected = _reference(image, COLOURS, x0, y0, forced)
    colours = np.array(COLOURS, dtype=np.uint32)
    assert pixel_hash.index_contribution(sums[:, shown], colours[shown], forced).tolist() == expected
    total = [0] * pixel_hash.LANES
    rows = pixel_hash.BLOCK // image.shape[1]
    for start in range(0, image.shape[0], rows):  # même image déjà en couleurs, par blocs de lignes
        block = colours[image[start:start + rows]]
        for lane, value in enumerate(pixel_hash.colour_sum(block, x0, y0 + start, forced).tolist()):
            total[lane] = (total[lane] + value) & _MASK
    assert total == expected


def test_lines_of_each_index_and_independence_from_the_split(image) -> None:
    present, sums, lines = pixel_hash.index_sums(image, 300, 50)
    for index in range(256):
        found = np.flatnonzero((image == index).any(axis=1))
        assert lines[:, index].tolist() == ([50 + found[0], 50 + found[-1]] if found.size else [-1, -1])
    assert lines[1, 2] < 50 + 1500
    left, right = image[:, :33], image[:, 33:]
    _, left_sums, _ = pixel_hash.index_sums(left, 300, 50)
    _, right_sums, _ = pixel_hash.index_sums(right, 333, 50)
    assert np.array_equal(left_sums + right_sums, sums)  # zones disjointes : sommes additives (modulo 2⁶⁴)


def test_a_transparent_image_contributes_nothing() -> None:
    part = np.zeros((3, 5), dtype=np.uint8)
    present, sums, _ = pixel_hash.index_sums(part, 0, 0)
    assert pixel_hash.index_contribution(sums[:, present], np.zeros(1, dtype=np.uint32), True).tolist() == [0, 0]
    assert pixel_hash.colour_sum(np.zeros((3, 5), dtype=np.uint32), 0, 0, False).tolist() == [0, 0]
