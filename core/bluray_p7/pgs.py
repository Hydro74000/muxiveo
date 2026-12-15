"""Oracle PGS par décodage : chronologie affichée d'une piste de sous-titres image (HDMV PG).

Décodeur indépendant de FFmpeg : segments (PCS, WDS, PDS, ODS, END), état d'époque (objets, palettes, fenêtres),
objets RLE décodés et composés. Chaque jeu d'affichage donne l'image affichée à son instant (empreinte des objets
placés, recadrés et passés par la palette), le rendu « sous-titres forcés uniquement » et le bit forcé de chaque
objet. La chronologie retient les seuls changements effectifs : un jeu qui ne change pas l'affichage (chargement
d'objets ou de palettes) ne termine pas la présentation. Toute structure invalide (segment tronqué, jeu incomplet,
segment orphelin, objet ou palette absent, RLE incohérent) lève :class:`PgsDecodeError`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import re
from typing import Iterable, Iterator

import numpy as np

PCS, WDS, PDS, ODS, END = 0x16, 0x17, 0x14, 0x15, 0x80
EPOCH_START, ACQUISITION_POINT = 0x80, 0x40
_EMPTY = hashlib.blake2b(b"", digest_size=16).digest()
#: Bornes du décodeur (allocations) : plan graphique, objets d'une composition, fenêtres, objet RLE.
MAX_PLANE = (3840, 2160)
MAX_OBJECTS = 64
MAX_WINDOWS = 64
MAX_OBJECT_BYTES = 16 * 1024 * 1024


class PgsDecodeError(ValueError):
    """Flux PGS non décodable proprement : la sortie qui le porte est refusée."""


class PgsMissingResource(PgsDecodeError):
    """Jeu bien formé qui réclame une ressource absente de l'état (objet, fenêtre, palette ou entrée définie
    ailleurs) : dépendance perdue, et non défaut du jeu lui-même."""


def split_segments(payload: bytes) -> list[bytes]:
    """Segments d'un bloc Matroska ou d'un PES (type, longueur sur 2 octets, données) ; reste incohérent : erreur."""
    segments: list[bytes] = []
    offset = 0
    while offset < len(payload):
        if offset + 3 > len(payload):
            raise PgsDecodeError("segment PGS tronqué")
        size = int.from_bytes(payload[offset + 1:offset + 3], "big")
        end = offset + 3 + size
        if end > len(payload):
            raise PgsDecodeError("segment PGS tronqué")
        segments.append(payload[offset:end])
        offset = end
    return segments


@dataclass(frozen=True)
class Change:
    """Affichage à partir de ``time`` : empreinte de l'image, du rendu « forcés uniquement », bits forcés."""

    time: int
    image: bytes
    forced: bytes
    forced_flags: tuple[tuple[int, bool], ...]

    @property
    def empty(self) -> bool:
        return self.image == _EMPTY and not self.forced_flags


@dataclass
class PgsMemo:
    """Résultats de décodage partagés entre les lectures d'une même piste (référence, essai, fichier écrit) : objets
    RLE déjà validés et rendus déjà composés, par empreinte de **toutes** leurs entrées ; seules des empreintes sont
    gardées, jamais les images."""

    valid: set[bytes] = field(default_factory=set)
    renders: dict[bytes, tuple[bytes, bytes]] = field(default_factory=dict)


@dataclass
class _Object:
    width: int
    height: int
    key: bytes
    rle: bytes
    pixels: np.ndarray | None = None

    @property
    def indices(self) -> np.ndarray:
        if self.pixels is None:
            self.pixels = decode_rle(self.rle, self.width, self.height)
        return self.pixels


@dataclass
class PgsDecoder:
    """État d'une époque PGS ; :meth:`display_set` décode un jeu complet (PCS … END)."""

    objects: dict[int, _Object] = field(default_factory=dict)
    palettes: dict[int, np.ndarray] = field(default_factory=dict)
    windows: dict[int, tuple[int, int, int, int]] = field(default_factory=dict)
    _fragments: dict[int, tuple[int, int, int, bytearray]] = field(default_factory=dict)
    composition: list[tuple[int, int, bool, int, int, tuple[int, int, int, int] | None]] = field(default_factory=list)
    palette_id: int = 0
    plane: tuple[int, int] = (0, 0)
    memo: PgsMemo = field(default_factory=PgsMemo)
    #: Entrées définies de chaque palette (``strict_palette`` : reprise après un jeu perdu).
    defined: dict[int, np.ndarray] = field(default_factory=dict)
    #: Toute entrée de palette utilisée par un objet composé doit avoir été définie dans l'état reconstruit.
    strict_palette: bool = False

    def display_set(self, time: int, segments: list[bytes]) -> Change:
        if not segments or segments[0][0] != PCS or segments[-1][0] != END:
            raise PgsDecodeError("jeu d'affichage PGS incomplet (PCS … END)")
        if any(segment[0] in (PCS, END) for segment in segments[1:-1]):
            raise PgsDecodeError("jeu d'affichage PGS mal formé")
        pcs = segments[0][3:]
        if len(pcs) < 11:
            raise PgsDecodeError("PCS tronqué")
        width, height = int.from_bytes(pcs[0:2], "big"), int.from_bytes(pcs[2:4], "big")
        if not (0 < width <= MAX_PLANE[0] and 0 < height <= MAX_PLANE[1]):
            raise PgsDecodeError(f"plan graphique PGS hors bornes ({width} × {height})")
        if segments[-1][3:]:
            raise PgsDecodeError("segment END PGS non vide")
        state, palette_update, palette_id, count = pcs[7], bool(pcs[8] & 0x80), pcs[9], pcs[10]
        if count > MAX_OBJECTS:
            raise PgsDecodeError("composition PGS de trop nombreux objets")
        self.plane = (width, height)
        if state & EPOCH_START:
            self.objects.clear()
            self.palettes.clear()
            self.defined.clear()
            self.windows.clear()
        objects: list[tuple[int, int, bool, int, int, tuple[int, int, int, int] | None]] = []
        position = 11
        for _ in range(count):
            if position + 8 > len(pcs):
                raise PgsDecodeError("objet de composition tronqué")
            object_id = int.from_bytes(pcs[position:position + 2], "big")
            window_id, flags = pcs[position + 2], pcs[position + 3]
            x = int.from_bytes(pcs[position + 4:position + 6], "big")
            y = int.from_bytes(pcs[position + 6:position + 8], "big")
            position += 8
            crop = None
            if flags & 0x80:
                if position + 8 > len(pcs):
                    raise PgsDecodeError("recadrage d'objet tronqué")
                crop = tuple(int.from_bytes(pcs[position + 2 * k:position + 2 * k + 2], "big") for k in range(4))
                position += 8
            objects.append((object_id, window_id, bool(flags & 0x40), x, y, crop))  # type: ignore[arg-type]
        if position != len(pcs):
            raise PgsDecodeError("PCS PGS de longueur incohérente avec ses objets")
        for segment in segments[1:-1]:
            kind, data = segment[0], segment[3:]
            if kind == WDS:
                self._windows(data)
            elif kind == PDS:
                self._palette(data)
            elif kind == ODS:
                self._object(data)
            else:
                raise PgsDecodeError(f"segment PGS inconnu 0x{kind:02x}")
        if self._fragments:
            raise PgsDecodeError("objet PGS fragmenté non terminé dans son jeu")
        if palette_update:
            objects = self.composition
        self.composition = objects
        self.palette_id = palette_id
        return self._render(time)

    def _windows(self, data: bytes) -> None:
        if not data or len(data) != 1 + 9 * data[0] or data[0] > MAX_WINDOWS:
            raise PgsDecodeError("WDS tronqué ou mal formé")
        for index in range(data[0]):
            base = 1 + 9 * index
            values = [int.from_bytes(data[base + 1 + 2 * k:base + 3 + 2 * k], "big") for k in range(4)]
            self.windows[data[base]] = (values[0], values[1], values[2], values[3])

    def _palette(self, data: bytes) -> None:
        if len(data) < 2 or (len(data) - 2) % 5:
            raise PgsDecodeError("PDS mal formé")
        table = self.palettes.get(data[0])
        table = np.zeros((256, 4), dtype=np.uint8) if table is None else table.copy()
        entries = np.frombuffer(data[2:], dtype=np.uint8).reshape(-1, 5)
        table[entries[:, 0]] = entries[:, 1:]
        self.palettes[data[0]] = table
        defined = self.defined.get(data[0])
        defined = np.zeros(256, dtype=bool) if defined is None else defined.copy()
        defined[entries[:, 0]] = True
        self.defined[data[0]] = defined

    def _object(self, data: bytes) -> None:
        if len(data) < 4:
            raise PgsDecodeError("ODS tronqué")
        object_id, sequence = int.from_bytes(data[:2], "big"), data[3]
        if sequence & 0x80:
            if len(data) < 11:
                raise PgsDecodeError("ODS tronqué")
            length = int.from_bytes(data[4:7], "big")
            width, height = int.from_bytes(data[7:9], "big"), int.from_bytes(data[9:11], "big")
            if not (0 < width <= MAX_PLANE[0] and 0 < height <= MAX_PLANE[1]) or length > MAX_OBJECT_BYTES:
                raise PgsDecodeError("objet PGS hors bornes")
            self._fragments[object_id] = (length, width, height, bytearray(data[11:]))
        else:
            if object_id not in self._fragments:
                raise PgsMissingResource("suite d'objet PGS sans début")
            self._fragments[object_id][3].extend(data[4:])
            if len(self._fragments[object_id][3]) > MAX_OBJECT_BYTES:
                raise PgsDecodeError("objet PGS hors bornes")
        if sequence & 0x40:
            length, width, height, rle = self._fragments.pop(object_id)
            if len(rle) != length - 4:
                raise PgsDecodeError("longueur d'objet PGS incohérente")
            data = bytes(rle)
            key = hashlib.blake2b(width.to_bytes(2, "big") + height.to_bytes(2, "big") + data, digest_size=16).digest()
            found = _Object(width, height, key, data)
            if key not in self.memo.valid:
                found.pixels = decode_rle(data, width, height)
                self.memo.valid.add(key)
            self.objects[object_id] = found

    def _render(self, time: int) -> Change:
        """Plan graphique composé : objets recadrés, placés et limités à leur fenêtre, passés par la palette ;
        empreinte de la zone visible (pixels transparents ramenés à zéro), rendu « forcés uniquement » à part."""
        if not self.composition:
            return Change(time, _EMPTY, _EMPTY, ())
        palette = self.palettes.get(self.palette_id)
        if palette is None:
            raise PgsMissingResource("palette PGS de la composition absente")
        width, height = self.plane
        inputs = hashlib.blake2b(width.to_bytes(4, "big") + height.to_bytes(4, "big") + palette.tobytes(),
                                 digest_size=16)
        flags: list[tuple[int, bool]] = []
        for object_id, window_id, is_forced, x, y, crop in self.composition:
            found, window = self.objects.get(object_id), self.windows.get(window_id)
            if found is None or window is None:
                raise PgsMissingResource("objet ou fenêtre PGS de la composition absent")
            if crop is not None and (crop[0] + crop[2] > found.width or crop[1] + crop[3] > found.height):
                raise PgsDecodeError("recadrage d'objet PGS hors de l'objet")
            if self.strict_palette:  # entrées réellement rendues : intersection objet ∩ fenêtre ∩ plan
                pixels = found.indices if crop is None else \
                    found.indices[crop[1]:crop[1] + crop[3], crop[0]:crop[0] + crop[2]]
                wx, wy, ww, wh = window
                left, top = max(x, wx), max(y, wy)
                right = min(x + pixels.shape[1], wx + ww, width)
                bottom = min(y + pixels.shape[0], wy + wh, height)
                shown = pixels[top - y:bottom - y, left - x:right - x] if right > left and bottom > top else None
                defined = self.defined.get(self.palette_id, np.zeros(256, dtype=bool))
                if shown is not None and not defined[np.unique(shown)].all():
                    raise PgsMissingResource("entrée de palette PGS non définie dans l'état reconstruit")
            flags.append((object_id, is_forced))
            inputs.update(found.key + bytes([is_forced, crop is not None]))
            for value in (x, y, *window, *(crop or (0, 0, 0, 0))):
                inputs.update(value.to_bytes(2, "big"))
        key = inputs.digest()
        if key not in self.memo.renders:
            placed: list[tuple[bool, int, int, np.ndarray]] = []
            for object_id, window_id, is_forced, x, y, crop in self.composition:
                pixels = self.objects[object_id].indices
                if crop is not None:
                    pixels = pixels[crop[1]:crop[1] + crop[3], crop[0]:crop[0] + crop[2]]
                wx, wy, ww, wh = self.windows[window_id]
                left, top = max(x, wx), max(y, wy)
                right = min(x + pixels.shape[1], wx + ww, width)
                bottom = min(y + pixels.shape[0], wy + wh, height)
                if right > left and bottom > top:
                    placed.append((is_forced, left, top, palette[pixels[top - y:bottom - y, left - x:right - x]]))
            self.memo.renders[key] = _plane_digest(placed, False), _plane_digest(placed, True)
        image, forced = self.memo.renders[key]
        return Change(time, image, forced, tuple(flags))


def _plane_digest(placed: list[tuple[bool, int, int, np.ndarray]], forced_only: bool) -> bytes:
    """Empreinte de la zone visible du plan composé (boîte englobante des pixels non transparents)."""
    items = [item for item in placed if item[0] or not forced_only]
    if not items:
        return _EMPTY
    left = min(item[1] for item in items)
    top = min(item[2] for item in items)
    right = max(item[1] + item[3].shape[1] for item in items)
    bottom = max(item[2] + item[3].shape[0] for item in items)
    region = np.zeros((bottom - top, right - left, 4), dtype=np.uint8)
    for _forced, x, y, rendered in items:
        region[y - top:y - top + rendered.shape[0], x - left:x - left + rendered.shape[1]] = rendered
    region[region[..., 3] == 0] = 0
    visible = region[..., 3] != 0
    rows, columns = np.flatnonzero(visible.any(axis=1)), np.flatnonzero(visible.any(axis=0))
    if not rows.size:
        return _EMPTY
    crop = region[rows[0]:rows[-1] + 1, columns[0]:columns[-1] + 1]
    digest = hashlib.blake2b(digest_size=16)
    for value in (left + int(columns[0]), top + int(rows[0]), crop.shape[1], crop.shape[0]):
        digest.update(value.to_bytes(4, "big"))
    digest.update(np.ascontiguousarray(crop).tobytes())
    return digest.digest()


#: Jeton RLE HDMV : pixels isolés, fin de ligne, ou répétition (longueur sur 6 ou 14 bits, couleur facultative).
_RLE = re.compile(rb"([\x01-\xff]+)|\x00(?:(\x00)|([\x01-\x3f])|([\x40-\x7f].)|([\x80-\xbf].)|([\xc0-\xff]..))", re.DOTALL)


#: Décodage vectorisé : RLE au-delà de cette taille, ou chaîne de nuls plus longue que ce nombre de pas (lignes
#: transparentes d'une largeur multiple de 256), confiés à la lecture jeton par jeton (mémoire et temps bornés).
_VECTOR_MAX_BYTES = 2 * 1024 * 1024
_VECTOR_MAX_CHAIN_STEPS = 4096
#: Mémoire de travail par octet de RLE du décodage vectorisé : pointe mesurée sur les flux les plus défavorables
#: (littéraux seuls, nuls denses, répétitions vides : ≤ 27 octets ; phases jamais simultanées), majorée du double.
_VECTOR_WORK_BYTES = 60
#: Mémoire de travail de la lecture jeton par jeton (sortie préallouée) : objets de correspondance, constante.
_TOKEN_WORK_BYTES = 64 * 1024


def decode_rle_cost(size: int, width: int, height: int) -> int:
    """Octets à réserver pour décoder un RLE de ``size`` octets en objet ``width`` × ``height`` : indices de sortie et
    mémoire de travail du décodage (vectorisé, sinon jeton par jeton)."""
    work = _VECTOR_WORK_BYTES * size if size <= _VECTOR_MAX_BYTES else _TOKEN_WORK_BYTES
    return width * height + max(work, _TOKEN_WORK_BYTES)


def decode_rle(data: bytes, width: int, height: int) -> np.ndarray:
    """Objet PGS (RLE HDMV) → indices de palette ; toute répétition vide (« 00 00 » ou longueur nulle) termine la ligne,
    comme ``pgssubdec`` ; chaque ligne doit faire exactement ``width`` pixels et rien ne suit la dernière (objet refusé
    sinon, là où ``pgssubdec`` décale ou ignore).

    Décodage vectorisé : seuls les octets nuls ouvrent un échappement (2 à 4 octets selon l'octet suivant) ; un nul
    sans autre nul dans les 3 octets qui le précèdent ouvre toujours un jeton, et chaque échappement mène au premier nul
    qui le suit : les débuts de jetons se déduisent chaîne par chaîne, toutes les chaînes à la fois. Mêmes indices et
    mêmes erreurs, dans le même ordre, que la lecture jeton par jeton (:func:`_decode_rle_tokens`), reprise au-delà des
    bornes du décodage vectorisé. Chaque phase rend ses tableaux avant la suivante (mémoire : :func:`decode_rle_cost`).
    """
    size = len(data)
    if size > _VECTOR_MAX_BYTES:
        return _decode_rle_tokens(data, width, height)
    buf = np.frombuffer(data, dtype=np.uint8)
    escapes = _escape_starts(buf)
    if escapes is None:
        return _decode_rle_tokens(data, width, height)
    starts, lengths = escapes
    del escapes
    truncated = bool(starts.size) and int(starts[-1]) + int(lengths[-1]) > size
    covered = np.zeros(size + 3, dtype=bool)
    covered[starts + 1] = True
    covered[starts[lengths >= 3] + 2] = True
    covered[starts[lengths == 4] + 3] = True
    del starts, lengths
    np.logical_not(covered, out=covered)
    positions = np.flatnonzero(covered[:size])
    del covered
    if truncated:  # échappement final hors des données : dernier jeton
        positions = positions[:-1]
    color, count, eol = _tokens(buf, positions)
    tokens_count = int(positions.size)
    del positions
    # Contrôles ligne par ligne, dans l'ordre de la lecture jeton par jeton : ligne qui déborde (ou au-delà de la
    # hauteur), puis fin de ligne de longueur fausse, puis échappement tronqué, puis objet incomplet.
    ends = np.flatnonzero(eol)
    del eol
    total = np.cumsum(count)
    lines = int(ends.size)
    tail = int(total[-1] - (total[ends[-1]] if lines else 0)) if tokens_count else 0
    sums = np.append(np.diff(total[ends], prepend=0), tail)
    del total
    tokens = np.append(np.diff(ends, prepend=-1) - 1, tokens_count - (int(ends[-1]) + 1 if lines else 0))
    overflow = (sums > width) | ((np.arange(lines + 1) >= height) & (tokens > 0))
    bad_line = np.append(sums[:-1] != width, False)
    failures = np.flatnonzero(overflow | bad_line)
    if failures.size:
        raise PgsDecodeError("RLE PGS hors de l'objet" if overflow[failures[0]]
                             else "ligne RLE PGS de longueur incohérente")
    if truncated:
        raise PgsDecodeError("RLE PGS tronqué")
    if lines != height or tail:
        raise PgsDecodeError("objet RLE PGS incomplet")
    del ends, sums, tokens, overflow, bad_line, failures
    return np.repeat(color, count).reshape(height, width)  # fins de ligne : zéro pixel


def _escape_starts(buf: np.ndarray) -> tuple[np.ndarray, np.ndarray] | None:
    """Positions et longueurs des échappements qui ouvrent un jeton ; ``None`` : chaîne de nuls trop longue."""
    zeros = np.flatnonzero(buf == 0)
    if not zeros.size:
        return zeros, np.zeros(0, dtype=np.uint8)
    index = zeros + 1
    np.minimum(index, buf.size - 1, out=index)  # nul final : longueur 2, hors des données
    second = buf[index]
    del index
    lengths = np.full(zeros.size, 2, dtype=np.uint8)
    lengths[second >= 0x40] = 3
    lengths[second >= 0xC0] = 4
    del second
    follow = zeros + lengths
    follow = np.searchsorted(zeros, follow)  # premier nul après l'échappement
    head = np.ones(zeros.size, dtype=bool)
    head[1:] = np.diff(zeros) > 3
    valid = head.copy()
    frontier = follow[head]
    steps = 0
    while frontier.size:
        frontier = frontier[frontier < zeros.size]
        frontier = frontier[~head[frontier]]
        valid[frontier] = True
        frontier = follow[frontier]
        steps += 1
        if steps > _VECTOR_MAX_CHAIN_STEPS:
            return None
    del follow, head, frontier
    return zeros[valid], lengths[valid]


def _tokens(buf: np.ndarray, positions: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Jetons aux positions données : couleur, nombre de pixels, fin de ligne (toute répétition vide, comme
    ``pgssubdec``)."""
    padded = np.zeros(buf.size + 4, dtype=np.uint8)
    padded[:buf.size] = buf
    color = padded[positions]
    escape = np.flatnonzero(color == 0)
    index = positions[escape]
    index += 1
    code = padded[index]
    eol = np.zeros(positions.size, dtype=bool)
    count = np.ones(positions.size, dtype=np.int64)
    count[escape] = code & 0x3F
    index += 1  # octet suivant le code : poids faible de la longueur, ou couleur
    long_run = (code & 0x40) != 0
    colored = (code & 0x80) != 0
    del code
    runs = count[escape[long_run]]
    runs <<= 8
    runs |= padded[index[long_run]]
    count[escape[long_run]] = runs
    del runs
    eol[escape] = count[escape] == 0
    index[long_run & colored] += 1  # longueur sur 14 bits : couleur un octet plus loin
    color[escape[colored]] = padded[index[colored]]
    return color, count, eol


def _decode_rle_tokens(data: bytes, width: int, height: int) -> np.ndarray:
    """Lecture jeton par jeton dans une sortie préallouée (référence du décodage vectorisé, et repli au-delà de ses
    bornes) : chaque répétition est contrôlée avant d'être écrite."""
    source = np.frombuffer(data, dtype=np.uint8)
    out = np.empty(width * height, dtype=np.uint8)
    position = column = lines = 0
    for token in _RLE.finditer(data):
        start = token.start()
        if start != position:
            raise PgsDecodeError("RLE PGS tronqué")
        position = token.end()
        kind = token.lastindex or 0
        if kind == 1:
            run, color = position - start, -1
        elif kind == 2:
            run, color = 0, 0
        elif kind == 3:
            run, color = data[start + 1], 0
        elif kind == 4:
            run, color = ((data[start + 1] & 0x3F) << 8) | data[start + 2], 0
        elif kind == 5:
            run, color = data[start + 1] & 0x3F, data[start + 2]
        else:
            run, color = ((data[start + 1] & 0x3F) << 8) | data[start + 2], data[start + 3]
        if not run:  # répétition vide, « 00 00 » ou non : fin de ligne (pgssubdec)
            if column != width:
                raise PgsDecodeError("ligne RLE PGS de longueur incohérente")
            lines += 1
            column = 0
            continue
        if column + run > width or lines >= height:
            raise PgsDecodeError("RLE PGS hors de l'objet")
        offset = lines * width + column
        out[offset:offset + run] = source[start:position] if color < 0 else color
        column += run
    if position != len(data):
        raise PgsDecodeError("RLE PGS tronqué")
    if lines != height or column:
        raise PgsDecodeError("objet RLE PGS incomplet")
    return out.reshape(height, width)


def group_display_sets(segments: Iterable[tuple[int, bytes]]) -> Iterator[tuple[int, list[bytes]]]:
    """Segments datés (un par PES, à la source) → jeux d'affichage (instant du PCS, segments) ; orphelin : erreur."""
    current: list[bytes] | None = None
    time = 0
    for stamp, segment in segments:
        if not segment:
            raise PgsDecodeError("segment PGS vide")
        if segment[0] == PCS:
            if current is not None:
                raise PgsDecodeError("jeu d'affichage PGS sans END")
            current, time = [segment], stamp
        elif current is None:
            raise PgsDecodeError("segment PGS orphelin (sans PCS)")
        else:
            current.append(segment)
            if segment[0] == END:
                yield time, current
                current = None
    if current is not None:
        raise PgsDecodeError("dernier jeu d'affichage PGS sans END")


def _display(change: Change) -> tuple[bytes, bytes, tuple[tuple[int, bool], ...]]:
    return change.image, change.forced, change.forced_flags


class Chronology:
    """Chronologie affichée d'une piste, construite jeu par jeu : seuls les changements effectifs sont gardés."""

    def __init__(self, memo: PgsMemo | None = None, *, strict_palette: bool = False) -> None:
        self._decoder = PgsDecoder(memo=memo or PgsMemo(), strict_palette=strict_palette)
        self._shown = Change(0, _EMPTY, _EMPTY, ())
        self._pending_end: int | None = None
        self.changes: list[Change] = []

    @property
    def empty(self) -> bool:
        """Écran vide après le dernier jeu ajouté."""
        return self._shown.empty

    def set_strict_palette(self, strict: bool) -> None:
        """Exige (reprise après un jeu perdu) ou non que chaque entrée de palette utilisée soit définie."""
        self._decoder.strict_palette = strict

    def forget(self, segments: list[bytes]) -> None:
        """Jeu écarté : ressources qu'il (re)définissait (entrées de palette, objets, fenêtres) retirées de l'état,
        jusqu'à leur prochaine définition acceptée — jamais d'ancienne valeur réutilisée à leur place."""
        decoder = self._decoder
        for segment in segments:
            kind, data = segment[0], segment[3:]
            if kind == PDS and len(data) >= 2:
                defined = decoder.defined.get(data[0])
                if defined is not None:
                    defined = defined.copy()
                    defined[[entry[0] for entry in (data[2 + 5 * k:7 + 5 * k] for k in range((len(data) - 2) // 5))]] \
                        = False
                    decoder.defined[data[0]] = defined
            elif kind == ODS and len(data) >= 2:
                decoder.objects.pop(int.from_bytes(data[:2], "big"), None)
                decoder._fragments.pop(int.from_bytes(data[:2], "big"), None)
            elif kind == WDS and data:
                for index in range(min(data[0], (len(data) - 1) // 9)):
                    decoder.windows.pop(data[1 + 9 * index], None)

    def trial_copy(self) -> "Chronology":
        """Copie indépendante de l'état (essai d'un jeu sans toucher à l'original) ; caches partagés."""
        import copy

        memo = self._decoder.memo
        return copy.deepcopy(self, {id(memo): memo})

    def add(self, time: int, segments: list[bytes], duration: int | None = None) -> None:
        """Jeu d'affichage à ``time`` ; ``duration`` : durée explicite (bloc Matroska), dont l'échéance efface
        l'affichage tant qu'aucun jeu ne le **change** avant (un jeu sans effet visible la conserve)."""
        if self._pending_end is not None and self._pending_end <= time:
            self._shown = Change(self._pending_end, _EMPTY, _EMPTY, ())
            self.changes.append(self._shown)
            self._pending_end = None
        change = self._decoder.display_set(time, segments)
        if _display(change) != _display(self._shown):
            self._shown = change
            self.changes.append(change)
            self._pending_end = time + duration if duration is not None else None
        elif duration is not None:
            self._pending_end = time + duration

    def state_at(self, time: int) -> tuple[bool, int | None]:
        """Affichage à ``time`` (postérieur au dernier jeu ajouté) : image visible, et son échéance Matroska encore à
        venir (``None`` : jusqu'au prochain jeu)."""
        if self._pending_end is not None and self._pending_end <= time:
            return False, None
        return not self._shown.empty, self._pending_end

    def finish(self, *, start: int | None = None, end: int | None = None) -> list[Change]:
        """Changements ; ``end`` : effacement final (``OUT``), rien au-delà ; ``start`` : état antérieur ramené à cet
        instant (affichage hérité d'avant ``IN``)."""
        changes = list(self.changes)
        if self._pending_end is not None:
            changes.append(Change(self._pending_end, _EMPTY, _EMPTY, ()))
        if end is not None:
            changes = [change for change in changes if change.time < end]
            if changes and not changes[-1].empty:
                changes.append(Change(end, _EMPTY, _EMPTY, ()))
        if start is not None:
            changes = [Change(max(change.time, start), change.image, change.forced, change.forced_flags)
                       for change in changes]
        return normalized(changes)


def normalized(changes: Iterable[Change]) -> list[Change]:
    """Un seul changement par instant (le dernier), aucun changement sans effet, pas d'effacement initial."""
    by_time: list[Change] = []
    for change in changes:
        if by_time and by_time[-1].time == change.time:
            by_time[-1] = change
        else:
            by_time.append(change)
    found: list[Change] = []
    for change in by_time:
        if (_display(found[-1]) != _display(change)) if found else not change.empty:
            found.append(change)
    return found


def chronology(sets: Iterable[tuple[int, list[bytes]]], *, end: int | None = None, start: int | None = None,
               durations: Iterable[int | None] | None = None) -> list[Change]:
    """Chronologie d'une suite de jeux (voir :class:`Chronology`)."""
    built = Chronology()
    duration_iter = iter(durations) if durations is not None else None
    for time, segments in sets:
        built.add(time, segments, next(duration_iter, None) if duration_iter is not None else None)
    return built.finish(start=start, end=end)


def starts_epoch(segments: list[bytes]) -> bool:
    """Jeu en début d'époque : le décodeur repart de zéro, rien d'antérieur ne lui sert."""
    return len(segments[0]) > 10 and bool(segments[0][10] & EPOCH_START)


def refreshes(segments: list[bytes]) -> bool:
    """Jeu décodable seul en principe (début d'époque ou point d'acquisition)."""
    return len(segments[0]) > 10 and bool(segments[0][10] & (EPOCH_START | ACQUISITION_POINT))


def compare(expected: list[Change], actual: list[Change], *, label: str) -> None:
    """Chronologies égales (instants, images, rendu forcé, bits forcés), sinon :class:`PgsDecodeError`."""
    for rank, (left, right) in enumerate(zip(expected, actual)):
        if left != right:
            raise PgsDecodeError(
                f"{label} : changement {rank} de l'affichage PGS différent (attendu à {left.time}, écrit à "
                f"{right.time})")
    if len(expected) != len(actual):
        raise PgsDecodeError(f"{label} : {len(actual)} changements de l'affichage PGS pour {len(expected)} attendus")
