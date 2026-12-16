"""Sous-titres VobSub (``S_VOBSUB``) : paquets SPU → états d'écran datés, selon les règles de ``dvdsubdec``.

Fin d'un état : STP_DSP > ``BlockDuration`` > ``DefaultDuration`` > paquet suivant. Clé = empreinte des pixels
visibles (:mod:`core.subtitles.pixel_hash`) ; image RGBA à la demande (:func:`rendered`) sous budget.
"""
from __future__ import annotations

import hashlib
import re
from bisect import bisect_left
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from . import pixel_hash
from .budget import (
    GROUP_DURATION_ONLY, READER_COPIES, BlockReserves, BoundedWarnings, BudgetCache, BudgetExceeded, DecodeBudget,
    warnings_tuple,
)
from .cues import SubtitleCue, SubtitleSyncError, track_timestamp_scale
from .pgs import RenderedState, screen_state_cues
from .signature import ImageSignature, image_signature

if TYPE_CHECKING:
    from core.matroska.content_encoding import TrackEncodings
    from core.matroska.reader import MatroskaReader, MatroskaTrack

VOBSUB_CODEC_ID = "S_VOBSUB"
#: Taille maximale d'un paquet SPU (champ de 16 bits ; l'en-tête HD à offsets 32 bits est refusé).
MAX_SPU_SIZE = 65_535
#: Unité des délais de séquence : 1024 / 90 000 s.
SPU_TICK_NS_NUM, SPU_TICK_NS_DEN = 1024 * 1_000_000_000, 90_000
#: Mémoire de travail d'un rendu (listes de répétitions, tables), réservée avec l'image.
_RENDER_WORK_BYTES = 256 * 1024

_FSTA_DSP, _STA_DSP, _STP_DSP, _SET_COLOR, _SET_CONTR, _SET_DAREA, _SET_DSPXA, _CHG_COLCON = range(8)
_CMD_END = 0xFF
_COLCON_END = 0x0FFFFFFF

INCOMPLETE_STATE_WARNING = "VobSub : image incomplète à {time} (CHG_COLCON ou RLE illisible, ou image non vérifiée)."

_Quad = tuple[int, int, int, int]


class VobSubReadError(SubtitleSyncError):
    """Piste VobSub illisible (encodage non pris en charge, piste d'un autre codec)."""


class VobSubDecodeError(ValueError):
    """RLE d'un paquet SPU invalide."""


@dataclass(frozen=True)
class VobSubParams:
    """En-tête de la CodecPrivate (fichier ``.idx`` reformaté) : taille du plan, palette de 16 couleurs RGB."""

    size: tuple[int, int] | None = None
    palette: tuple[int, ...] | None = None


@dataclass(frozen=True)
class ColconBand:
    """Bande de CHG_COLCON : lignes ``first_line`` à ``last_line`` (incluses), colonnes ``(début, couleurs,
    contrastes)`` ; chaque colonne vaut jusqu'à la suivante, la dernière jusqu'au bord droit."""

    first_line: int
    last_line: int
    columns: tuple[tuple[int, _Quad, _Quad], ...]


class ColconBands(tuple[ColconBand, ...]):
    """Bandes de CHG_COLCON (lignes croissantes, disjointes), avec leur empreinte et la présence d'un contraste non
    nul, calculées une fois."""

    digest: bytes
    opaque: bool
    #: Dernière ligne de chaque bande (croissantes) : bandes d'une zone trouvées par dichotomie.
    lasts: tuple[int, ...]

    def __new__(cls, bands: Iterable[ColconBand] = ()) -> ColconBands:
        self = super().__new__(cls, bands)
        digest = hashlib.blake2b(digest_size=16)
        opaque = False
        for band in self:
            digest.update(_words(band.first_line, band.last_line, len(band.columns)))
            for column, colors, contrast in band.columns:
                digest.update(_words(column) + bytes([*colors, *contrast]))
                opaque = opaque or any(contrast)
        self.digest, self.opaque = digest.digest(), opaque
        self.lasts = tuple(band.last_line for band in self)
        return self


NO_BANDS = ColconBands()


@dataclass(frozen=True)
class SpuSequence:
    """Séquence de contrôle : délai (unités SPU), commandes retenues (``None`` : non fixé par la séquence)."""

    delay: int
    start: bool = False
    forced: bool = False
    stop: bool = False
    colors: _Quad | None = None
    contrast: _Quad | None = None
    area: _Quad | None = None
    offsets: tuple[int, int] | None = None
    colcon: ColconBands | None = None
    #: CHG_COLCON présente mais illisible (bandes ignorées).
    colcon_invalid: bool = False


@dataclass(frozen=True)
class VobSubPacket:
    """Paquet SPU lu : instant du bloc, ``BlockDuration``, charge, séquences (vide : paquet ignoré)."""

    index: int
    time_ns: int
    duration_ns: int | None
    payload: bytes = field(repr=False)
    sequences: tuple[SpuSequence, ...]
    #: Paquet ignoré : dernières couleurs et contrastes fixés avant l'erreur (``None`` : non fixés), gardés pour les
    #: paquets suivants comme les registres de ``dvdsubdec``.
    kept_colors: _Quad | None = None
    kept_contrast: _Quad | None = None

    @property
    def pixel_data(self) -> bytes:
        """Données de pixels : de l'en-tête à la première séquence de contrôle."""
        return self.payload[4:_u16(self.payload, 2)]

    @property
    def valid(self) -> bool:
        return bool(self.sequences)


@dataclass(frozen=True)
class VobSubScreenState:
    """Image affichée de ``start_ns`` à ``end_ns`` (``None`` : ouverte jusqu'à la fin de la piste)."""

    start_ns: int
    end_ns: int | None
    plane: tuple[int, int]
    #: Zone (x1, y1, x2, y2), bornes incluses, en coordonnées d'affichage.
    area: _Quad
    #: Adresses des champs haut et bas dans le paquet.
    offsets: tuple[int, int]
    colors: _Quad
    contrast: _Quad
    colcon: ColconBands
    forced: bool
    #: 16 couleurs RGB (0xRRGGBB) de la CodecPrivate ; ``None`` : niveaux de gris de ``dvdsubdec``.
    palette: tuple[int, ...] | None
    #: Paquet qui porte l'image (instant, charge) ; ``packets`` : paquets dont l'état dépend (couleurs reprises).
    packet: int
    payload: bytes = field(repr=False)
    packets: tuple[int, ...] = ()
    complete: bool = True
    key: str = ""
    #: Lignes (haut, bas exclu) des pixels opaques, relevées avec la clé ; ``None`` : non vérifiées.
    ink_rows: tuple[int, int] | None = None

    def bounds(self) -> tuple[int, int, int, int] | None:
        """Boîte (gauche, haut, droite, bas) de la zone dans le plan, sans décoder."""
        left, top = max(self.area[0], 0), max(self.area[1], 0)
        right, bottom = min(self.area[2] + 1, self.plane[0]), min(self.area[3] + 1, self.plane[1])
        return (left, top, right, bottom) if right > left and bottom > top else None

    @property
    def position(self) -> str:
        """``top`` si l'image occupe la moitié haute du plan, ``bottom`` sinon : lignes de ses pixels opaques (marges
        transparentes de la zone sans effet), à défaut zone affichée."""
        if self.ink_rows is not None:
            top, bottom = self.ink_rows
        else:
            box = self.bounds()
            if box is None:
                return "bottom"
            top, bottom = box[1], box[3]
        return "top" if (top + bottom) / 2 < self.plane[1] / 2 else "bottom"


@dataclass(frozen=True)
class VobSubTrack:
    """Piste VobSub lue : paramètres, paquets, états d'écran, avertissements."""

    params: VobSubParams
    packets: tuple[VobSubPacket, ...]
    states: tuple[VobSubScreenState, ...]
    warnings: tuple[str, ...] = ()


# ── CodecPrivate ────────────────────────────────────────────────────────────────────────────────────────────────
_STRTOUL = re.compile(r"[ \t\n\v\f\r]*([+-]?)(?:0[xX](?=[0-9a-fA-F]))?([0-9a-fA-F]+)")
_SEPARATORS = re.compile(r"[, \t\n\v\f\r]*")
_ULONG_MAX = (1 << 64) - 1


def _palette_values(text: str) -> list[int]:
    """Nombres hexadécimaux lus comme ``ff_dvdsub_parse_palette`` (``strtoul``, puis virgules et espaces), seize au
    plus ; s'arrête au premier nombre absent."""
    values: list[int] = []
    position = 0
    while len(values) < 16:
        found = _STRTOUL.match(text, position)
        if found is None:
            break
        digits = found[2].lstrip("0")
        value = int(digits or "0", 16) if len(digits) <= 16 else _ULONG_MAX + 1
        if value > _ULONG_MAX:  # strtoul sature, signe compris
            value = _ULONG_MAX
        elif found[1] == "-":
            value = -value & _ULONG_MAX
        values.append(value & 0xFFFFFF)
        position = _SEPARATORS.match(text, found.end()).end()  # type: ignore[union-attr]
    return values


_LINE = re.compile(r"[^\r\n]+")


def parse_codec_private(data: bytes, warnings: list[str] | None = None) -> VobSubParams:
    """Lignes « size: LxH » et « palette: 16 couleurs RGB hexadécimales » (seules clés lues par ``dvdsubdec``)."""
    warnings = warnings if warnings is not None else []
    size: tuple[int, int] | None = None
    palette: tuple[int, ...] | None = None
    for found_line in _LINE.finditer(data.decode("latin-1")):  # lignes une à une, jamais toutes à la fois
        line = found_line.group().strip()
        if line.startswith("size:"):
            found = re.match(r"\s*(\d+)\s*x\s*(\d+)", line[5:])
            if found:
                width, height = (int(digits.lstrip("0")[:5] or "0") for digits in found.groups())  # > 4 096 : refusé
                if 0 < width <= 4096 and 0 < height <= 4096:
                    size = (width, height)
        elif line.startswith("palette:"):
            values = _palette_values(line[8:])
            if len(values) == 16:
                palette = tuple(values)
            else:
                palette = None
                warnings.append(f"VobSub : palette incomplète ({len(values)} couleurs), niveaux de gris retenus.")
    return VobSubParams(size, palette)


# ── Paquets SPU ─────────────────────────────────────────────────────────────────────────────────────────────────
def _u16(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset:offset + 2], "big")


def _quad(data: bytes, offset: int) -> _Quad:
    """Quatre quartets « e2 e1 / p b » → valeurs des pixels 0, 1, 2, 3."""
    return data[offset + 1] & 0x0F, data[offset + 1] >> 4, data[offset] & 0x0F, data[offset] >> 4


class _Refused(Exception):
    """Paquet ignoré : message d'avertissement, couleurs et contrastes déjà lus (``dvdsubdec`` les garde)."""

    def __init__(self, message: str, colors: _Quad | None = None, contrast: _Quad | None = None) -> None:
        super().__init__(message)
        self.colors, self.contrast = colors, contrast


def _colcon(area: bytes) -> ColconBands | None:
    """Paramètres de CHG_COLCON ; ``None`` si mal formés (fin absente ou suivie de données, bits réservés non nuls,
    colonnes tronquées ou non croissantes, lignes inversées, bandes non croissantes ou qui se chevauchent)."""
    bands: list[ColconBand] = []
    position = 0
    while position + 4 <= len(area):
        word = int.from_bytes(area[position:position + 4], "big")
        position += 4
        if word == _COLCON_END:
            return ColconBands(bands) if position == len(area) else None
        first, count, last = (word >> 16) & 0x0FFF, (word >> 12) & 0x0F, word & 0x0FFF
        if word >> 28 or not count or first > last or position + 6 * count > len(area):
            return None
        if bands and first <= bands[-1].last_line:
            return None
        columns = []
        for _ in range(count):
            column = _u16(area, position)
            if column >> 12:
                return None
            columns.append((column, _quad(area, position + 2), _quad(area, position + 4)))
            position += 6
        if any(later[0] <= earlier[0] for earlier, later in zip(columns, columns[1:])):
            return None
        bands.append(ColconBand(first, last, tuple(columns)))
    return None


def _sequence(data: bytes, position: int, label: str, warnings: list[str]) -> tuple[SpuSequence, int]:
    """Commandes d'une séquence (de ``position`` + 4 à CMD_END) et fin de leur lecture ; commande tronquée ou, la
    séquence lue, adresse de champ hors du paquet : :class:`_Refused` (couleurs et contrastes lus joints)."""
    sequence, outside, end = _commands(data, SpuSequence(_u16(data, position)), position + 4, label, warnings)
    if outside:
        raise _Refused(f"{label} : adresse de champ hors du paquet", sequence.colors, sequence.contrast)
    return sequence, end


def _commands(data: bytes, sequence: SpuSequence, pointer: int, label: str,
              warnings: list[str]) -> tuple[SpuSequence, bool, int]:
    """Commandes d'une séquence ; ``True`` en second si une adresse de champ sort du paquet (contrôlée par
    ``dvdsubdec`` après la séquence) ; fin de la lecture en troisième."""
    size = len(data)
    outside = False
    while pointer < size:
        command = data[pointer]
        pointer += 1
        if command == _CMD_END:
            break
        if command in (_FSTA_DSP, _STA_DSP):
            sequence = replace(sequence, start=True, forced=sequence.forced or command == _FSTA_DSP)
        elif command == _STP_DSP:
            sequence = replace(sequence, stop=True)
        elif command in (_SET_COLOR, _SET_CONTR):
            if pointer + 2 > size:
                raise _Refused(f"{label} : commande tronquée", sequence.colors, sequence.contrast)
            if command == _SET_COLOR:
                sequence = replace(sequence, colors=_quad(data, pointer))
            else:
                sequence = replace(sequence, contrast=_quad(data, pointer))
            pointer += 2
        elif command == _SET_DAREA:
            if pointer + 6 > size:
                raise _Refused(f"{label} : commande tronquée", sequence.colors, sequence.contrast)
            raw = data[pointer:pointer + 6]
            sequence = replace(sequence, area=((raw[0] << 4) | (raw[1] >> 4), (raw[3] << 4) | (raw[4] >> 4),
                                               ((raw[1] & 0x0F) << 8) | raw[2], ((raw[4] & 0x0F) << 8) | raw[5]))
            pointer += 6
        elif command == _SET_DSPXA:
            if pointer + 4 > size:
                raise _Refused(f"{label} : commande tronquée", sequence.colors, sequence.contrast)
            top, bottom = _u16(data, pointer), _u16(data, pointer + 2)
            outside = top >= size or bottom >= size  # dvdsubdec : dernières adresses de la séquence
            sequence = replace(sequence, offsets=(top, bottom))
            pointer += 4
        elif command == _CHG_COLCON:
            length = _u16(data, pointer) if pointer + 2 <= size else 0
            if length < 2 or pointer + length > size:
                raise _Refused(f"{label} : CHG_COLCON hors du paquet", sequence.colors, sequence.contrast)
            bands = _colcon(data[pointer + 2:pointer + length])
            if bands is None:
                warnings.append(f"{label} : CHG_COLCON illisible, ignorée.")
                sequence = replace(sequence, colcon=None, colcon_invalid=True)
            else:
                sequence = replace(sequence, colcon=bands, colcon_invalid=False)
            pointer += length
        else:
            warnings.append(f"{label} : commande 0x{command:02X} inconnue, fin de la séquence.")
            break
    return sequence, outside, pointer


def parse_spu(payload: bytes, label: str, warnings: list[str]) -> tuple[SpuSequence, ...]:
    """Séquences d'un paquet SPU dans l'ordre du paquet ; paquet invalide : ``()`` et avertissement (couleurs et
    contrastes fixés avant l'erreur : :attr:`VobSubPacket.kept_colors`)."""
    return _parse(payload, label, warnings)[0]


def _parse(payload: bytes, label: str, warnings: list[str]) -> tuple[tuple[SpuSequence, ...], _Quad | None,
                                                                       _Quad | None]:
    """Séquences du paquet ; paquet invalide : ``()`` et les dernières couleurs et contrastes fixés avant l'erreur
    (``None`` : non fixés), que ``dvdsubdec`` garde pour les paquets suivants."""
    sequences: list[SpuSequence] = []
    try:
        if len(payload) < 10:  # dvdsubdec : paquet écarté avant toute commande
            raise _Refused(f"{label} : paquet tronqué ({len(payload)} octets)")
        size = _u16(payload, 0)
        if size == 0:
            raise _Refused(f"{label} : paquet SPU HD (adresses 32 bits) non pris en charge")
        if size > len(payload):
            raise _Refused(f"{label} : paquet tronqué ({len(payload)} octets sur {size})")
        data = payload[:size]
        position = _u16(data, 2)
        if position < 4 or position + 4 >= size:  # dvdsubdec : séquence lue si position + 4 < taille
            raise _Refused(f"{label} : séquence de contrôle hors du paquet")
        while True:
            sequence, end = _sequence(data, position, label, warnings)
            sequences.append(sequence)
            following = _u16(data, position + 2)
            if following == position:
                break
            if following < position:
                warnings.append(f"{label} : séquence suivante en arrière, ignorée.")
                break
            if following + 4 >= size:  # dvdsubdec : fin de la lecture, séquences lues gardées
                warnings.append(f"{label} : séquence suivante hors du paquet, ignorée.")
                break
            if following < end:  # dvdsubdec relirait ces commandes : chaque octet lu une fois (coût linéaire)
                warnings.append(f"{label} : séquence suivante dans les commandes de la précédente, ignorée.")
                break
            position = following
        return tuple(sequences), None, None
    except _Refused as exc:
        warnings.append(f"{exc}, paquet ignoré.")
        colors, contrast = _registers(sequences)
        return (), exc.colors if exc.colors is not None else colors, \
            exc.contrast if exc.contrast is not None else contrast


def _registers(sequences: Iterable[SpuSequence], colors: _Quad | None = None,
               contrast: _Quad | None = None) -> tuple[_Quad | None, _Quad | None]:
    """Couleurs et contrastes écrits en dernier dans l'ordre du paquet (registres que ``dvdsubdec`` garde)."""
    for sequence in sequences:
        colors = sequence.colors if sequence.colors is not None else colors
        contrast = sequence.contrast if sequence.contrast is not None else contrast
    return colors, contrast


# ── États d'écran ───────────────────────────────────────────────────────────────────────────────────────────────
def _ticks_ns(ticks: int) -> int:
    return (ticks * SPU_TICK_NS_NUM + SPU_TICK_NS_DEN // 2) // SPU_TICK_NS_DEN


def effective_table(colors: _Quad, contrast: _Quad, palette: tuple[int, ...] | None) -> np.ndarray:
    """Couleurs RGBA (4 × 4, uint8) des valeurs de pixel 0–3 : palette[couleur], alpha = contraste × 17 ; valeur
    transparente : (0, 0, 0, 0) ; sans palette, niveaux de gris de ``dvdsubdec`` (``guess_palette``)."""
    table = np.zeros((4, 4), dtype=np.uint8)
    if palette is not None:
        for value in range(4):
            rgb = palette[colors[value]]
            table[value] = ((rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF, contrast[value] * 17)
    else:
        levels = ((0xFF,), (0x00, 0xFF), (0x00, 0x80, 0xFF), (0x00, 0x55, 0xAA, 0xFF))
        opaque = {colors[value] for value in range(4) if contrast[value]}
        given: dict[int, int] = {}
        for value in range(4):
            if not contrast[value]:
                continue
            if colors[value] not in given:
                given[colors[value]] = (0xFF * levels[len(opaque) - 1][len(given)]) >> 8
            grey = given[colors[value]]
            table[value] = (grey, grey, grey, contrast[value] * 17)
    table[table[:, 3] == 0] = 0
    return table


@dataclass
class _Display:
    """Registres de l'affichage pendant un paquet."""

    shown: bool
    forced: bool
    colors: _Quad
    contrast: _Quad
    area: _Quad | None = None
    offsets: tuple[int, int] | None = None
    colcon: ColconBands = NO_BANDS
    colcon_invalid: bool = False


def _shown_area(display: _Display) -> tuple[_Quad, tuple[int, int]] | None:
    """Zone et adresses de l'image affichée ; ``None`` si rien ne peut être visible (aucune commande de début, zone
    d'une ligne ou moins, sans adresses, tout contraste nul alors que les bandes de CHG_COLCON sont connues)."""
    area, offsets = display.area, display.offsets
    if not display.shown or area is None or offsets is None:
        return None
    if area[2] < area[0] or area[3] <= area[1]:  # zone d'une ligne ou moins : rien (dvdsubdec)
        return None
    if display.colcon_invalid:  # bandes illisibles : visibilité inconnue, état gardé (incomplet)
        return area, offsets
    return (area, offsets) if any(display.contrast) or display.colcon.opaque else None


def _plane(params: VobSubParams, area: _Quad) -> tuple[int, int]:
    """Plan de la CodecPrivate ; à défaut 720 × 480, ou 720 × 576 si la zone dépasse la 480e ligne."""
    if params.size is not None:
        return params.size
    return (720, 576) if area[3] >= 480 else (720, 480)


# ── Clé de l'image affichée ─────────────────────────────────────────────────────────────────────────────────────
#: Mémoire de travail de la clé d'un bloc de :data:`~core.subtitles.pixel_hash.BLOCK` pixels : couleurs du bloc
#: (4 octets par pixel ; l'indexation par tableau ne convertit pas les index, lecture tamponnée), empreinte du bloc.
_PIXEL_WORK_BYTES = 4 * pixel_hash.BLOCK + pixel_hash.COLOUR_WORK_BYTES
#: Mémoire des tables de couleurs d'un état (bandes de CHG_COLCON comprises), par octet du paquet.
_TABLE_WORK_PER_BYTE = 64
#: Octets comptés pour chaque paquet, séquence, état et référence gardés (objets Python autour).
_PACKET_BYTES = 256
_SEQUENCE_BYTES = 256
_STATE_BYTES = 512
_REF_BYTES = 40
#: Bande et colonne de CHG_COLCON gardées (objets Python : bande, tuples de la colonne, couleurs, contrastes).
_BAND_BYTES = 256
_COLUMN_BYTES = 256
#: Résultats gardés d'un paquet à l'autre (empreinte et lignes par image et couleurs), et RLE illisibles.
_KEY_CACHE_SIZE = 1024
_MASK64 = (1 << 64) - 1

_Box = tuple[int, int, int, int]
#: Statut, empreinte (ou message), lignes (haut, bas exclu) des pixels opaques.
_Result = tuple[str, bytes, tuple[int, int] | None]
def _band_map(colcon: ColconBands, box: _Box, part: np.ndarray) -> tuple[np.ndarray, list[tuple[_Quad, _Quad]]]:
    """Index des pixels de ``part`` (zone visible ``box``) avec les bandes : valeur v hors bandes et avant la première
    colonne d'une bande, 4 + 4 × rang + v dans le rang-ième rectangle de bande ; couleurs et contrastes par rang."""
    left, top, right, bottom = box
    mapped = part.astype(np.uint16)
    quads: list[tuple[_Quad, _Quad]] = []
    for rank in range(bisect_left(colcon.lasts, top), len(colcon)):  # bandes triées et disjointes
        band = colcon[rank]
        if band.first_line >= bottom:
            break
        first, last = max(band.first_line, top) - top, min(band.last_line + 1, bottom) - top
        for place, (column, colors, contrast) in enumerate(band.columns):
            stop = band.columns[place + 1][0] if place + 1 < len(band.columns) else right
            start, end = max(column, left) - left, min(stop, right) - left
            if start < end:
                mapped[first:last, start:end] += 4 + 4 * len(quads)
                quads.append((colors, contrast))
    return mapped, quads


def _band_tables(quads: list[tuple[_Quad, _Quad]], palette: tuple[int, ...] | None) -> np.ndarray:
    """Couleurs RGBA (4 × rangs, 4) des rectangles de bandes, dans un seul tableau."""
    table = np.zeros((4 * len(quads), 4), dtype=np.uint8)
    for rank, (colors, contrast) in enumerate(quads):
        table[4 * rank:4 * rank + 4] = effective_table(colors, contrast, palette)
    return table


def _table_u32(colors: _Quad, contrast: _Quad, palette: tuple[int, ...] | None) -> np.ndarray:
    """Couleurs RGBA des valeurs 0–3 en entiers de 32 bits (octets R, G, B, A), transparentes nulles."""
    return effective_table(colors, contrast, palette).view("<u4").ravel()


def _words(*values: int) -> bytes:
    return b"".join(value.to_bytes(2, "big") for value in values)


def _settings(state: VobSubScreenState) -> bytes:
    """Empreinte des réglages de couleur de l'état (couleurs, contrastes, bandes de CHG_COLCON, palette, forçage),
    calculée sans table ni chaîne proportionnelle au paquet."""
    digest = hashlib.blake2b(bytes([*state.colors, *state.contrast, state.forced, state.palette is None]),
                             digest_size=16)
    if state.palette is not None:
        digest.update(b"".join(color.to_bytes(3, "big") for color in state.palette))
    digest.update(state.colcon.digest)
    return digest.digest()


def _colour_key(part: np.ndarray, x0: int, y0: int, table: np.ndarray,
                forced: bool) -> tuple[bytes, tuple[int, int]] | None:
    """Empreinte additive des couleurs affichées de ``part`` placée en (x0, y0), et lignes (haut, bas exclu) de ses
    pixels opaques ; ``None`` si aucun."""
    height, width = part.shape
    rows = max(1, pixel_hash.BLOCK // max(1, width))
    total = [0] * pixel_hash.LANES
    top = bottom = -1
    for start in range(0, height, rows):
        stop = min(start + rows, height)
        block = table[part[start:stop]]
        inked = np.flatnonzero(block.any(axis=1))
        if inked.size:
            top = start + int(inked[0]) if top < 0 else top
            bottom = start + int(inked[-1]) + 1
            for lane, value in enumerate(pixel_hash.colour_sum(block, x0, y0 + start, forced).tolist()):
                total[lane] = (total[lane] + value) & _MASK64
        del block, inked
    if top < 0:
        return None
    return b"".join(value.to_bytes(8, "little") for value in total), (y0 + top, y0 + bottom)


class _PixelKeys:
    """Clés des images des états d'un paquet, index décodés sous budget une fois par zone et adresses, tables de
    couleurs construites état par état sous la même réservation ; résultats gardés (LRU) d'un paquet à l'autre par
    contenu du paquet, zone, adresses, zone visible et réglages de couleur."""

    def __init__(self, budget: DecodeBudget) -> None:
        self.budget = budget
        self.results: BudgetCache[bytes, _Result] = BudgetCache(budget, _KEY_CACHE_SIZE, lambda found: len(found[1]))
        self.errors: BudgetCache[bytes, str] = BudgetCache(budget, _KEY_CACHE_SIZE, len)
        self.refused = 0

    def close(self) -> None:
        """Caches rendus au budget (fin de lecture)."""
        self.results.clear()
        self.errors.clear()

    def keys(self, packet: VobSubPacket, content: bytes, states: list[VobSubScreenState]) -> list[_Result]:
        """Pour chaque état du paquet : ``("hidden", b"", None)`` aucun pixel opaque ; ``("shown", empreinte,
        lignes)`` ; ``("error", message, None)`` RLE illisible ; ``("refused", b"", None)`` décodage refusé par le
        budget."""
        out: list[_Result] = [("refused", b"", None)] * len(states)
        pending: dict[bytes, list[tuple[int, bytes]]] = {}
        for rank, state in enumerate(states):
            geometry = content + _words(*state.area, *state.offsets)
            error = self.errors.get(geometry)
            if error is not None:
                out[rank] = ("error", error.encode(), None)
                continue
            box = state.bounds()
            assert box is not None
            config = hashlib.blake2b(geometry + _words(*box) + _settings(state), digest_size=16).digest()
            found = self.results.get(config)
            if found is not None:
                out[rank] = found
                continue
            pending.setdefault(geometry, []).append((rank, config))
        if pending:
            size = _u16(packet.payload, 0)
            try:
                with self.budget.reserve(4 * size + 64):  # quartets du paquet, partagés par ses zones
                    nibbles = _nibbles(memoryview(packet.payload)[:size])  # vue : aucune copie hors réservation
                    for geometry, group in pending.items():
                        self._decode(packet, nibbles, states, geometry, group, out)
            except BudgetExceeded:
                self.refused += sum(len(group) for group in pending.values())
        return out

    def _decode(self, packet: VobSubPacket, nibbles: bytes, states: list[VobSubScreenState], geometry: bytes,
                group: list[tuple[int, bytes]], out: list[_Result]) -> None:
        """Index d'une zone et de ses adresses décodés une fois pour tous les états qui l'emploient."""
        state = states[group[0][0]]
        width, height = state.area[2] - state.area[0] + 1, state.area[3] - state.area[1] + 1
        size = _u16(packet.payload, 0)
        try:
            banded = any(states[rank].colcon for rank, _config in group)
            with self.budget.reserve(decode_cost(width, height, size) + _PIXEL_WORK_BYTES
                                     + _TABLE_WORK_PER_BYTE * size + (2 * width * height if banded else 0)):
                try:
                    indices = decode_indices(packet.payload, state.area, state.offsets, nibbles)
                except VobSubDecodeError as exc:
                    self.errors.put(geometry, str(exc))
                    for rank, _config in group:
                        out[rank] = ("error", str(exc).encode(), None)
                    return
                box = state.bounds()
                assert box is not None
                left, top, right, bottom = box
                x, y = state.area[0], state.area[1]
                part = indices[top - y:bottom - y, left - x:right - x]
                by_bands: dict[bytes, list[tuple[int, bytes]]] = {}
                for rank, config in group:
                    by_bands.setdefault(states[rank].colcon.digest, []).append((rank, config))
                for members in by_bands.values():  # une carte à la fois, construite une fois par CHG_COLCON
                    colcon = states[members[0][0]].colcon
                    mapped, quads = _band_map(colcon, box, part) if colcon else (part, [])
                    bands = _band_tables(quads, state.palette).view("<u4").ravel()
                    done: dict[bytes, _Result] = {}
                    for rank, config in members:
                        if config not in done:
                            current = states[rank]
                            table = np.concatenate((_table_u32(current.colors, current.contrast, current.palette),
                                                    bands))
                            found = _colour_key(mapped, left, top, table, current.forced)
                            done[config] = ("hidden", b"", None) if found is None else ("shown", found[0], found[1])
                            self.results.put(config, done[config])
                        out[rank] = done[config]
                    del mapped, bands
                del indices, part
        except BudgetExceeded:
            self.refused += len(group)


def screen_states(packets: Iterable[VobSubPacket], params: VobSubParams, warnings: list[str] | None = None, *,
                  default_duration_ns: int | None = None, budget: DecodeBudget | None = None,
                  on_kept: Callable[[int], None] | None = None,
                  check: Callable[[], None] | None = None) -> list[VobSubScreenState]:
    """États d'écran d'une suite de paquets (triés par instant, ordre du fichier à instant égal) ; ``budget`` : index
    des images montrées décodés pour leur clé (une fois par paquet et par zone) ; ``on_kept`` : octets des états à leur
    création ; ``check`` : annulation, à chaque paquet."""
    warnings = warnings if warnings is not None else []
    pixels = _PixelKeys(budget or DecodeBudget())
    try:
        return _screen_states(packets, params, warnings, default_duration_ns, pixels, on_kept, check)
    finally:
        pixels.close()


def _screen_states(packets: Iterable[VobSubPacket], params: VobSubParams, warnings: list[str],
                   default_duration_ns: int | None, pixels: _PixelKeys, on_kept: Callable[[int], None] | None,
                   check: Callable[[], None] | None) -> list[VobSubScreenState]:
    ordered = sorted(packets, key=lambda item: (item.time_ns, item.index))
    upcoming: list[int | None] = [None] * len(ordered)  # instant du prochain paquet valide
    for rank in range(len(ordered) - 1, 0, -1):
        upcoming[rank - 1] = ordered[rank].time_ns if ordered[rank].valid else upcoming[rank]
    colors: _Quad = (0, 0, 0, 0)
    contrast: _Quad = (0, 0, 0, 0)
    color_source = contrast_source = -1
    merger = _Merger(warnings, on_kept)
    reported: set[int] = set()
    for rank, packet in enumerate(ordered):
        if check is not None:
            check()
        if not packet.valid:  # paquet ignoré : couleurs et contrastes fixés avant l'erreur gardés (dvdsubdec)
            if packet.kept_colors is not None:
                colors, color_source = packet.kept_colors, packet.index
            if packet.kept_contrast is not None:
                contrast, contrast_source = packet.kept_contrast, packet.index
            continue
        following = upcoming[rank]
        sequences = packet.sequences
        if any(later.delay < earlier.delay for earlier, later in zip(sequences, sequences[1:])):
            warnings.append(f"VobSub : paquet {packet.index}, délais non croissants : séquences appliquées dans "
                            "l'ordre des délais.")
            sequences = tuple(sorted(sequences, key=lambda item: item.delay))
        has_start = any(sequence.start for sequence in sequences)
        display = _Display(shown=not has_start, forced=False, colors=colors, contrast=contrast)
        span = packet.duration_ns or default_duration_ns or None  # durée nulle = absente (matroskadec)
        span_end = None if span is None else packet.time_ns + span
        last_stop: int | None = None  # affichage fermé par STP_DSP : durée du bloc sans effet avant cet instant
        changes: list[tuple[int, VobSubScreenState | None]] = []
        for position, sequence in enumerate(sequences):
            if sequence.start:
                display.shown, display.forced = True, display.forced or sequence.forced
            if sequence.stop:
                display.shown = False
                last_stop = packet.time_ns + _ticks_ns(sequence.delay)
            if sequence.colors is not None:
                display.colors, color_source = sequence.colors, packet.index
            if sequence.contrast is not None:
                display.contrast, contrast_source = sequence.contrast, packet.index
            if sequence.area is not None:
                display.area = sequence.area
            if sequence.offsets is not None:
                display.offsets = sequence.offsets
            if sequence.colcon is not None:
                display.colcon, display.colcon_invalid = sequence.colcon, False
            elif sequence.colcon_invalid:
                display.colcon, display.colcon_invalid = NO_BANDS, True
            if position + 1 < len(sequences) and sequences[position + 1].delay == sequence.delay:
                continue  # même délai : état après la dernière séquence de ce délai
            time_ns = packet.time_ns + _ticks_ns(sequence.delay)
            state = None
            shown = _shown_area(display)
            if shown is not None:
                area, offsets = shown
                sources = {source for source in (color_source, contrast_source) if source >= 0}
                state = VobSubScreenState(
                    time_ns, None, _plane(params, area), area, offsets, display.colors, display.contrast,
                    display.colcon, display.forced, params.palette, packet.index, packet.payload,
                    tuple(sorted({packet.index} | sources)), not display.colcon_invalid)
            changes.append((time_ns, state))
        # Ordre du paquet, comme dvdsubdec ; aussi après une image illisible (validité connue au seul décodage).
        written_colors, written_contrast = _registers(packet.sequences)
        colors = written_colors if written_colors is not None else colors
        contrast = written_contrast if written_contrast is not None else contrast
        spans: list[VobSubScreenState] = []
        for step, (time_ns, state) in enumerate(changes):
            limit = following
            if span_end is not None and (last_stop is None or time_ns >= last_stop):
                limit = span_end if limit is None else min(limit, span_end)
            if state is None or (limit is not None and time_ns >= limit):
                continue
            end = changes[step + 1][0] if step + 1 < len(changes) else limit
            if limit is not None and end is not None and end > limit:
                end = limit
            if end is not None and end <= time_ns:
                continue
            if state.bounds() is None:  # zone hors du plan : rien d'affiché
                continue
            spans.append(replace(state, end_ns=end))
        if not spans:
            continue
        content = hashlib.sha256(memoryview(packet.payload)[:_u16(packet.payload, 0)]).digest()[:16]  # une fois
        for state, (status, value, ink) in zip(spans, pixels.keys(packet, content, spans)):
            if status == "hidden" and state.complete:  # aucun pixel opaque (bandes connues) : rien d'affiché
                continue
            complete = state.complete and status == "shown"
            if status == "error" and packet.index not in reported:
                reported.add(packet.index)
                warnings.append(f"VobSub : paquet {packet.index} illisible ({value.decode()}).")
            if complete:  # pixels affichés seuls (forçage compris dans l'empreinte) : marges et réglages sans effet
                digest = hashlib.blake2b(b"=" + _words(*state.plane) + value, digest_size=16)
            else:  # image incomplète ou non vérifiée : paquet, zone, adresses et réglages
                digest = hashlib.blake2b(b"!" + _words(*state.plane, *state.area, *state.offsets)
                                         + status.encode() + value + content + _settings(state), digest_size=16)
            merger.add(replace(state, complete=complete, key=digest.hexdigest(), ink_rows=ink if complete else None))
    if pixels.refused:
        warnings.append(f"VobSub : {pixels.refused} image(s) montrée(s) sans décodage (budget refusé) : visibilité "
                        "non vérifiée, états marqués incomplets.")
    return merger.finish()


class _Merger:
    """États contigus complets de même clé réunis au fil de leur production (même image) ; un état incomplet n'est
    jamais réuni, toujours gardé et signalé. Débit : un forfait par état gardé, une référence par paquet."""

    def __init__(self, warnings: list[str], on_kept: Callable[[int], None] | None) -> None:
        self._warnings = warnings
        self._kept = on_kept or (lambda _size: None)
        self._states: list[VobSubScreenState] = []
        self._open: VobSubScreenState | None = None
        self._packets: set[int] = set()

    def add(self, piece: VobSubScreenState) -> None:
        last = self._open
        if (last is not None and last.end_ns == piece.start_ns and last.complete and piece.complete
                and last.key == piece.key):
            added = set(piece.packets) - self._packets
            self._kept(_REF_BYTES * len(added))
            self._open = replace(last, end_ns=piece.end_ns)
            self._packets |= added
            return
        self._close()
        if not piece.complete:
            self._warnings.append(INCOMPLETE_STATE_WARNING.format(time=f"{piece.start_ns / 1e9:.3f} s"))
        packets = set(piece.packets)
        self._kept(_STATE_BYTES + _REF_BYTES * len(packets))
        self._open, self._packets = piece, packets

    def _close(self) -> None:
        if self._open is not None:
            self._states.append(replace(self._open, packets=tuple(sorted(self._packets))))
            self._open = None

    def finish(self) -> list[VobSubScreenState]:
        self._close()
        return self._states


# ── Lecture ─────────────────────────────────────────────────────────────────────────────────────────────────────
def _sequence_bytes(sequence: SpuSequence) -> int:
    bands = sequence.colcon or NO_BANDS
    return _SEQUENCE_BYTES + _BAND_BYTES * len(bands) + _COLUMN_BYTES * sum(len(band.columns) for band in bands)


def track_from_blocks(blocks: Iterable[tuple[int, int | None, bytes]], codec_private: bytes = b"", *,
                      default_duration_ns: int | None = None, budget: DecodeBudget | None = None,
                      on_kept: Callable[[int], None] | None = None,
                      check: Callable[[], None] | None = None,
                      params: VobSubParams | None = None, warnings: list[str] | None = None) -> VobSubTrack:
    """Piste VobSub depuis des blocs Matroska décodés (instant ns, ``BlockDuration`` ns, paquet SPU) ; ``on_kept`` /
    ``check`` : voir :func:`screen_states` (paquets et séquences comptés, annulation à chaque bloc) ; ``params`` :
    paramètres déjà lus (``codec_private`` alors ignorée)."""
    warnings = warnings if warnings is not None else BoundedWarnings()
    params = params if params is not None else parse_codec_private(codec_private, warnings)
    packets = []
    for index, (time_ns, duration_ns, payload) in enumerate(blocks):
        if check is not None:
            check()
        label = f"VobSub : paquet {index} ({time_ns / 1e9:.3f} s)"
        sequences, kept_colors, kept_contrast = _parse(payload, label, warnings)
        if on_kept is not None:
            on_kept(_PACKET_BYTES + sum(_sequence_bytes(sequence) for sequence in sequences))
        packets.append(VobSubPacket(index, time_ns, duration_ns, payload, sequences, kept_colors, kept_contrast))
    states = screen_states(packets, params, warnings, default_duration_ns=default_duration_ns, budget=budget,
                           on_kept=on_kept, check=check)
    return VobSubTrack(params, tuple(packets), tuple(states), warnings_tuple(warnings))


def read_vobsub(path: Path, stream_index: int = 0, *, cancel_event: threading.Event | None = None,
                budget: DecodeBudget | None = None, on_kept: Callable[[int], None] | None = None,
                on_temporary: Callable[[int], None] | None = None,
                on_settle: Callable[[int], None] | None = None) -> VobSubTrack:
    """Piste VobSub d'un Matroska (piste au rang ``stream_index`` du TrackEntry, blocs et CodecPrivate décodés de
    leurs ContentEncodings ; encodage non pris en charge : refus explicite) ; ``on_kept`` : octets gardés."""
    from core.matroska.reader import MatroskaReader, read_buffer_bytes

    def check() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise SubtitleSyncError("Lecture annulée.")

    try:
        reader = MatroskaReader(Path(path))
        reader.on_cluster = check
        metadata = READER_COPIES * reader.tracks_bytes()
        if on_temporary is not None:
            on_temporary(metadata)  # TrackEntry matérialisées (CodecPrivate, entrées brutes), le temps de la lecture
        tracks = reader.tracks()
    except (OSError, ValueError) as exc:
        raise VobSubReadError(f"Matroska illisible ({exc}).") from exc
    if not 0 <= stream_index < len(tracks) or tracks[stream_index].codec_id != VOBSUB_CODEC_ID:
        raise VobSubReadError(f"Piste {stream_index} : pas de sous-titres VobSub.")
    buffers = read_buffer_bytes(Path(path))
    if on_temporary is not None:
        on_temporary(buffers)  # fenêtres du lecteur, rendues à l'épuisement des blocs (erreur : au propriétaire)
    track = track_from_reader(reader, tracks[stream_index], on_cluster=check, budget=budget, on_kept=on_kept,
                              on_temporary=on_temporary, on_settle=on_settle, buffers=buffers)
    if on_temporary is not None:
        on_temporary(-metadata)
    return track


def _private_params(encodings: TrackEncodings, private: bytes, warnings: list[str],
                    temporary: Callable[[int], None]) -> VobSubParams:
    """Paramètres de la CodecPrivate, décodée et lue sous réservation (sortie du décodage, texte) ; les octets décodés
    ne sont plus tenus au retour (erreur : débit laissé au propriétaire de la lecture)."""
    from core.matroska.content_encoding import ContentEncodingError

    bound = encodings.private_bound(len(private))
    reserve = bound + 4 * max(bound, len(private))  # décodée, texte, puis ligne trouvée, épurée, découpée
    temporary(reserve)
    try:
        decoded = encodings.decode_private(private)
    except ContentEncodingError as exc:
        raise VobSubReadError(f"Sous-titres VobSub : encodage de la piste non pris en charge ({exc}).") from exc
    params = parse_codec_private(decoded, warnings)
    del decoded
    temporary(-reserve)
    return params


def track_from_reader(reader: MatroskaReader, track: MatroskaTrack, *, on_cluster: Callable[[], None] | None = None,
                      budget: DecodeBudget | None = None,
                      on_kept: Callable[[int], None] | None = None,
                      on_temporary: Callable[[int], None] | None = None,
                      on_settle: Callable[[int], None] | None = None, buffers: int = 0) -> VobSubTrack:
    """Piste VobSub lue par ``reader`` (fichier ou flux) ; charges copiées (jamais une vue sur la lecture) ;
    ``on_temporary`` : bloc et sorties du décodage débités avant la lecture, ``on_settle`` : charge gardée ;
    ``on_kept`` : paquets et états ; ``on_cluster`` : annulation. ``TrackTimestampScale``
    autre que 1 : refus (instants des blocs calculés sans elle)."""
    from core.matroska.content_encoding import ContentEncodingError, track_encodings

    if abs(track_timestamp_scale(track.raw_entry) - 1.0) > 1e-9:
        raise VobSubReadError("Sous-titres VobSub : TrackTimestampScale non pris en charge par la lecture native.")
    kept, temporary = on_kept or (lambda _size: None), on_temporary or (lambda _size: None)
    try:
        encodings = track_encodings(track)
    except ContentEncodingError as exc:
        raise VobSubReadError(f"Sous-titres VobSub : encodage de la piste non pris en charge ({exc}).") from exc
    warnings: list[str] = BoundedWarnings()
    params = _private_params(encodings, track.codec_private, warnings, temporary)

    undated = 0
    default_ns = track.default_duration_ns or None
    scale = reader.timestamp_scale_ns()
    reserves = BlockReserves(temporary)

    def settle(size: int) -> None:
        temporary(-size)
        kept(size)

    def blocks() -> Iterator[tuple[int, int | None, bytes]]:
        nonlocal undated
        time_ns, ticks, dated = 0, 0, True
        for block in reader.blocks(track_numbers={track.number}, on_cluster=on_cluster,
                                   before_payload=reserves.before, group_values=GROUP_DURATION_ONLY):
            laces, rank = block.lace_count, block.lace_index
            if rank == 0:
                reserves.arrived()
            duration_ns = block.duration_ns if block.duration_ns is not None else (
                None if block.duration_ms is None else block.duration_ms * 1_000_000)
            duration_ns = duration_ns or None  # durée nulle = absente (matroskadec)
            if rank == 0:
                time_ns = block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000
                ticks = (duration_ns or 0) // scale or ((default_ns or 0) * laces + scale // 2) // scale  # av_rescale_q
                dated = True
            if laces > 1:  # matroskadec : durée du bloc répartie en unités Matroska, frame nulle = suite non datée
                if not dated:
                    undated += 1
                    continue
                lace = ticks * (rank + 1) // laces - ticks * rank // laces
                duration_ns = lace * scale or None
                frame_ns = time_ns
                time_ns += lace * scale
                dated = bool(lace)
            else:
                frame_ns = time_ns
            bound = max(encodings.frame_bound(len(block.payload)), len(block.payload))
            temporary(bound)  # sortie du décodage de cette frame, avant toute décompression
            try:
                payload = bytes(encodings.decode_frame(block.payload))
            except ContentEncodingError as exc:
                raise VobSubReadError(f"Sous-titres VobSub : bloc illisible ({exc}).") from exc
            (on_settle or settle)(len(payload))  # charge gardée par son paquet
            temporary(len(payload) - bound)
            yield frame_ns, duration_ns, payload
        reserves.close()
        if buffers:
            temporary(-buffers)  # tampons du lecteur lâchés avec lui : rendus avant la construction des états

    try:
        result = track_from_blocks(blocks(), default_duration_ns=default_ns, budget=budget, on_kept=on_kept,
                                   check=on_cluster, params=params, warnings=warnings)
    except (OSError, ValueError) as exc:
        raise VobSubReadError(f"Blocs VobSub illisibles ({exc}).") from exc
    if undated:
        result = replace(result, warnings=(*result.warnings, f"VobSub : {undated} image(s) lacée(s) non datée(s) "
                                                             "(durée de bloc absente ou trop courte), ignorée(s)."))
    return result


def state_cues(track: VobSubTrack, *, origin_ns: int = 0, track_key: str = "",
               observation_end_ms: float | None = None) -> list[SubtitleCue]:
    """États d'écran → répliques sur l'axe source (ms), règles de :func:`core.subtitles.pgs.state_cues`."""
    return screen_state_cues(track.states, origin_ns=origin_ns, track_key=track_key,
                             observation_end_ms=observation_end_ms)


# ── Rendu ───────────────────────────────────────────────────────────────────────────────────────────────────────
def _nibbles(payload: bytes | memoryview) -> bytes:
    """Quartets du paquet, un par octet, suivis de 4 quartets nuls (lecture au-delà de la fin : zéros)."""
    raw = np.frombuffer(payload, dtype=np.uint8)
    out = np.zeros(2 * raw.size + 4, dtype=np.uint8)
    out[0:2 * raw.size:2] = raw >> 4
    out[1:2 * raw.size:2] = raw & 0x0F
    return out.tobytes()


def decode_field(nibbles: bytes, size: int, start: int, width: int, lines: int) -> tuple[list[int], list[int]]:
    """Lignes d'un champ (RLE 2 bits de ``dvdsubdec``) : valeurs et longueurs des répétitions ; ``size`` : octets du
    paquet (lecture bornée comme ``dvdsubdec``) ; répétition au-delà de la ligne ou données épuisées : erreur."""
    values: list[int] = []
    counts: list[int] = []
    limit = 2 * size
    position = 2 * start
    for _ in range(lines):
        column = 0
        while column < width:
            if position > limit:
                raise VobSubDecodeError("RLE VobSub tronqué")
            code = nibbles[position]
            if code >= 4:
                position += 1
            elif code:
                code = (code << 4) | nibbles[position + 1]
                position += 2
            else:
                code = nibbles[position + 1]
                if code >= 4:
                    code = (code << 4) | nibbles[position + 2]
                    position += 3
                else:
                    code = (code << 8) | (nibbles[position + 2] << 4) | nibbles[position + 3]
                    position += 4
            run = code >> 2
            if not run:
                run = width - column  # fin de ligne
            elif run > width - column:
                raise VobSubDecodeError("RLE VobSub hors de la ligne")
            values.append(code & 3)
            counts.append(run)
            column += run
        position += position & 1  # ligne alignée sur l'octet
    return values, counts


def decode_indices(payload: bytes, area: _Quad, offsets: tuple[int, int], nibbles: bytes | None = None) -> np.ndarray:
    """Valeurs de pixel (0–3) de la zone : champ haut sur les lignes paires, champ bas sur les impaires ;
    ``nibbles`` : quartets du paquet déjà construits (:func:`_nibbles`)."""
    width, height = area[2] - area[0] + 1, area[3] - area[1] + 1
    size = _u16(payload, 0)
    nibbles = _nibbles(memoryview(payload)[:size]) if nibbles is None else nibbles
    out = np.empty((height, width), dtype=np.uint8)
    for parity, (start, lines) in enumerate(((offsets[0], (height + 1) // 2), (offsets[1], height // 2))):
        if start >= size:
            raise VobSubDecodeError("adresse de champ hors du paquet")
        values, counts = decode_field(nibbles, size, start, width, lines)
        out[parity::2] = np.repeat(np.array(values, dtype=np.uint8), counts).reshape(lines, width)
    return out


def field_runs(payload: bytes, area: _Quad, offsets: tuple[int, int]) -> tuple[tuple[list[int], list[int]], ...] | None:
    """Répétitions (valeurs, longueurs) des deux champs, lus comme :func:`decode_indices` sans construire l'image ;
    ``None`` : illisibles."""
    width, height = area[2] - area[0] + 1, area[3] - area[1] + 1
    size = _u16(payload, 0)
    nibbles = _nibbles(memoryview(payload)[:size])
    try:
        return tuple(decode_field(nibbles, size, start, width, lines) if start < size else ([], [])
                     for start, lines in ((offsets[0], (height + 1) // 2), (offsets[1], height // 2)))
    except VobSubDecodeError:
        return None


def decode_cost(width: int, height: int, size: int) -> int:
    """Octets réservés pour décoder les index d'une zone ``width`` × ``height`` d'un paquet de ``size`` octets : index
    et champ décodé (2 par pixel), quartets et répétitions du paquet (au plus une par quartet : listes et tableaux, 64
    par octet), mémoire de travail."""
    return 2 * width * height + 64 * size + _RENDER_WORK_BYTES


def render_cost(state: VobSubScreenState) -> int:
    """Octets réservés pour rendre l'état : décodage des index (:func:`decode_cost`), RGBA et index avec les bandes
    de CHG_COLCON (8 par pixel), tables des bandes."""
    width, height = state.area[2] - state.area[0] + 1, state.area[3] - state.area[1] + 1
    size = _u16(state.payload, 0)
    return decode_cost(width, height, size) + 8 * width * height + _TABLE_WORK_PER_BYTE * size


@contextmanager
def rendered(state: VobSubScreenState, *, budget: DecodeBudget | None = None) -> Iterator[RenderedState]:
    """Image RGBA de la zone visible de l'état (zone ∩ plan), réservée sur ``budget`` avant toute allocation et tant
    que le bloc ``with`` l'utilise ; couleurs de la séquence, puis bandes de CHG_COLCON. RLE invalide ou budget
    refusé : ``rgba`` ``None`` et avertissement."""
    budget = budget or DecodeBudget()
    box = state.bounds()
    if box is None:
        yield RenderedState(0, 0, None)
        return
    left, top, right, bottom = box
    x1, y1 = state.area[0], state.area[1]
    with ExitStack() as held:
        try:
            held.enter_context(budget.reserve(render_cost(state)))
            indices = decode_indices(state.payload, state.area, state.offsets)
        except (BudgetExceeded, VobSubDecodeError) as exc:
            yield RenderedState(left, top, None, (f"VobSub : image non rendue ({exc}).",))
            return
        part = indices[top - y1:bottom - y1, left - x1:right - x1]
        mapped, quads = _band_map(state.colcon, box, part) if state.colcon else (part, [])
        table = np.concatenate((effective_table(state.colors, state.contrast, state.palette),
                                _band_tables(quads, state.palette)))
        rgba = table[mapped]
        del indices, part, mapped, table
        yield RenderedState(left, top, rgba)


def state_signature(state: VobSubScreenState, *, budget: DecodeBudget | None = None) -> ImageSignature | None:
    """Empreinte de l'image de l'état (rendu et calcul sous le même budget, image libérée aussitôt) ; ``None`` pour un
    état incomplet (son rendu reste possible, pour l'aperçu) ou si rien n'est rendu."""
    if not state.complete:
        return None
    budget = budget or DecodeBudget()
    with rendered(state, budget=budget) as image:
        if image.rgba is None or image.warnings:
            return None
        return image_signature(image.rgba, image.x, image.y, state.plane, budget=budget)


__all__ = [
    "ColconBand", "INCOMPLETE_STATE_WARNING", "MAX_SPU_SIZE", "SpuSequence", "VOBSUB_CODEC_ID", "VobSubDecodeError",
    "VobSubPacket", "VobSubParams", "VobSubReadError", "VobSubScreenState", "VobSubTrack", "decode_field",
    "decode_cost", "decode_indices", "effective_table", "parse_codec_private", "parse_spu", "read_vobsub", "render_cost",
    "rendered", "screen_states", "state_cues", "state_signature", "track_from_blocks",
]
