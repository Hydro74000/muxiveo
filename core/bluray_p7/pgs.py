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
        return self.image == _EMPTY


@dataclass
class _Object:
    width: int
    height: int
    indices: np.ndarray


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
                raise PgsDecodeError("suite d'objet PGS sans début")
            self._fragments[object_id][3].extend(data[4:])
            if len(self._fragments[object_id][3]) > MAX_OBJECT_BYTES:
                raise PgsDecodeError("objet PGS hors bornes")
        if sequence & 0x40:
            length, width, height, rle = self._fragments.pop(object_id)
            if len(rle) != length - 4:
                raise PgsDecodeError("longueur d'objet PGS incohérente")
            self.objects[object_id] = _Object(width, height, decode_rle(bytes(rle), width, height))

    def _render(self, time: int) -> Change:
        """Plan graphique composé : objets recadrés, placés et limités à leur fenêtre, passés par la palette ;
        empreinte de la zone visible (pixels transparents ramenés à zéro), rendu « forcés uniquement » à part."""
        if not self.composition:
            return Change(time, _EMPTY, _EMPTY, ())
        palette = self.palettes.get(self.palette_id)
        if palette is None:
            raise PgsDecodeError("palette PGS de la composition absente")
        width, height = self.plane
        placed: list[tuple[bool, int, int, np.ndarray]] = []
        flags: list[tuple[int, bool]] = []
        for object_id, window_id, is_forced, x, y, crop in self.composition:
            found = self.objects.get(object_id)
            window = self.windows.get(window_id)
            if found is None or window is None:
                raise PgsDecodeError("objet ou fenêtre PGS de la composition absent")
            pixels = found.indices
            if crop is not None:
                cx, cy, cw, ch = crop
                if cx + cw > found.width or cy + ch > found.height:
                    raise PgsDecodeError("recadrage d'objet PGS hors de l'objet")
                pixels = pixels[cy:cy + ch, cx:cx + cw]
            wx, wy, ww, wh = window
            left, top = max(x, wx, 0), max(y, wy, 0)
            right = min(x + pixels.shape[1], wx + ww, width)
            bottom = min(y + pixels.shape[0], wy + wh, height)
            flags.append((object_id, is_forced))
            if right > left and bottom > top:
                placed.append((is_forced, left, top, palette[pixels[top - y:bottom - y, left - x:right - x]]))
        return Change(time, _plane_digest(placed, False), _plane_digest(placed, True), tuple(flags))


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


def decode_rle(data: bytes, width: int, height: int) -> np.ndarray:
    """Objet PGS (RLE HDMV) → indices de palette ; chaque ligne doit faire exactement ``width`` pixels."""
    out = np.zeros((height, width), dtype=np.uint8)
    line = column = 0
    position = 0
    size = len(data)
    while position < size:
        value = data[position]
        position += 1
        if value:
            count, color = 1, value
        else:
            if position >= size:
                raise PgsDecodeError("RLE PGS tronqué")
            flag = data[position]
            position += 1
            if flag == 0:
                if column != width:
                    raise PgsDecodeError("ligne RLE PGS de longueur incohérente")
                line += 1
                column = 0
                continue
            count = flag & 0x3F
            if flag & 0x40:
                if position >= size:
                    raise PgsDecodeError("RLE PGS tronqué")
                count = (count << 8) | data[position]
                position += 1
            color = 0
            if flag & 0x80:
                if position >= size:
                    raise PgsDecodeError("RLE PGS tronqué")
                color = data[position]
                position += 1
        if line >= height or column + count > width:
            raise PgsDecodeError("RLE PGS hors de l'objet")
        if color:
            out[line, column:column + count] = color
        column += count
    if line != height or column:
        raise PgsDecodeError("objet RLE PGS incomplet")
    return out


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


def chronology(sets: Iterable[tuple[int, list[bytes]]], *, end: int | None = None, start: int | None = None,
               durations: Iterable[int | None] | None = None) -> list[Change]:
    """Changements effectifs de l'affichage. ``durations`` : durée explicite de chaque jeu (bloc Matroska) ; son
    échéance efface l'affichage tant qu'aucun jeu ne le **change** avant (un jeu sans effet visible la conserve) ;
    ``end`` : effacement final (``OUT``) ; ``start`` : état antérieur ramené à cet instant (affichage hérité)."""
    decoder = PgsDecoder()
    changes: list[Change] = []
    shown = Change(0, _EMPTY, _EMPTY, ())
    pending_end: int | None = None
    duration_iter = iter(durations) if durations is not None else None
    for time, segments in sets:
        if pending_end is not None and pending_end < time:
            shown = Change(pending_end, _EMPTY, _EMPTY, ())
            _append(changes, shown)
            pending_end = None
        change = decoder.display_set(time, segments)
        duration = next(duration_iter, None) if duration_iter is not None else None
        if _display(change) != _display(shown):
            shown = change
            _append(changes, change)
            pending_end = time + duration if duration is not None else None
        elif duration is not None:
            pending_end = time + duration
    if pending_end is not None and (end is None or pending_end < end):
        _append(changes, Change(pending_end, _EMPTY, _EMPTY, ()))
    if end is not None:
        changes = [change for change in changes if change.time < end]
        if changes and not changes[-1].empty:
            changes.append(Change(end, _EMPTY, _EMPTY, ()))
    if start is not None:
        before = [change for change in changes if change.time <= start]
        after = [change for change in changes if change.time > start]
        changes = after
        if before and not before[-1].empty:
            inherited = before[-1]
            changes = [Change(start, inherited.image, inherited.forced, inherited.forced_flags), *after]
    return changes


def inherited_set(sets: list[tuple[int, list[bytes]]], start: int) -> tuple[int, list[bytes]] | None:
    """Jeu d'affichage autonome qui reproduit seul l'affichage hérité **d'avant** ``start`` (jeux strictement
    antérieurs ; un jeu livré à ``start`` même n'en fait pas partie), ``None`` si cet affichage est vide.

    Le dernier jeu antérieur doit être un début d'époque ou un point d'acquisition qui rend seul le même affichage ;
    :class:`PgsDecodeError` sinon (troncature impossible : refus explicite).
    """
    decoder = PgsDecoder()
    last: tuple[int, list[bytes], Change] | None = None
    for time, segments in sets:
        if time >= start:
            break
        last = (time, segments, decoder.display_set(time, segments))
    if last is None or last[2].empty:
        return None
    time, segments, change = last
    if not segments[0][3:][7] & (EPOCH_START | ACQUISITION_POINT):
        raise PgsDecodeError("affichage hérité d'avant IN bâti sur plusieurs jeux d'affichage")
    try:
        alone = PgsDecoder().display_set(time, segments)
    except PgsDecodeError as exc:
        raise PgsDecodeError("affichage hérité d'avant IN dépendant d'un jeu antérieur") from exc
    if _display(alone) != _display(change):
        raise PgsDecodeError("affichage hérité d'avant IN dépendant d'un jeu antérieur")
    return time, segments


def _append(changes: list[Change], change: Change) -> None:
    if changes and (changes[-1].image, changes[-1].forced, changes[-1].forced_flags) == (
            change.image, change.forced, change.forced_flags):
        return
    if changes and changes[-1].time == change.time:
        changes[-1] = change
        return
    changes.append(change)


def compare(expected: list[Change], actual: list[Change], *, label: str) -> None:
    """Chronologies égales (instants, images, rendu forcé, bits forcés), sinon :class:`PgsDecodeError`."""
    for rank, (left, right) in enumerate(zip(expected, actual)):
        if left != right:
            raise PgsDecodeError(
                f"{label} : changement {rank} de l'affichage PGS différent (attendu à {left.time}, écrit à "
                f"{right.time})")
    if len(expected) != len(actual):
        raise PgsDecodeError(f"{label} : {len(actual)} changements de l'affichage PGS pour {len(expected)} attendus")
