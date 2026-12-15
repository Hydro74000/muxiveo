"""Sous-titres PGS (HDMV PG) : segments d'une piste Matroska ou d'un fichier ``.sup`` → états d'écran datés.

**Flux de segments** reconstitué d'un bloc à l'autre : un segment par bloc (mapping Matroska), un jeu d'affichage par
bloc (usage courant) ou un segment à cheval sur deux blocs. **Jeu d'affichage** = PCS … END, daté par le bloc (ou
l'en-tête « PG ») de son PCS ; à instant égal, ordre du fichier. **Machine d'époque** : début d'époque (objets,
palettes et fenêtres remis à zéro), point d'acquisition, normal ; mise à jour de palette seule (composition
conservée) ; versions d'objets et de palettes ; objets fragmentés (ODS premier / dernier) ; recadrage ; forcés.

**État d'écran** : intervalle où l'image composée ne change pas. Début = jeu qui la compose ; fin = prochain jeu qui
la change, bornée par une ``BlockDuration`` plus courte ; un jeu sans effet visible est rattaché à l'état en cours
(sa durée repousse l'échéance) ; jeu sans END ignoré, comme par les décodeurs ; dernier état sans fin : ouvert (``end_ns`` ``None``, fin d'observation finie :
:func:`state_cues`). Objet invalide (fragment incomplet, dimensions hors du plan ou de 4 096 × 4 096, longueur
incohérente) ou ressource absente : état marqué incomplet, avertissement. Chaque état garde ses jeux d'origine et ses
dépendances (jeux qui ont défini les objets, la palette, les fenêtres et la composition qu'il affiche).

Aucun pixel n'est décodé à la lecture : :func:`rendered` compose l'image RGBA à la demande, chaque tampon réservé
d'abord sous un :class:`~core.subtitles.budget.DecodeBudget`. Couleurs : Y'CbCr à plage limitée → RGB en BT.709 au-delà
de 576 lignes de plan, BT.601 sinon (règle de ``pgssubdec``). Instants bruts en ns (bloc Matroska ou PTS 90 kHz) ;
l'axe source s'obtient en retirant l'origine que FFmpeg retire de l'entrée (:func:`state_cues`).
"""
from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from core.bluray_p7.pgs import (ACQUISITION_POINT, END, EPOCH_START, ODS, PCS, PDS, WDS, PgsDecodeError, decode_rle,
                                decode_rle_cost)

from .budget import BudgetExceeded, DecodeBudget
from .cues import LAST_CUE_DEFAULT_MS, SubtitleCue, SubtitleSyncError, to_source_axis
from .signature import ImageSignature, image_signature

#: Plan graphique et objet : dimensions maximales acceptées (aucune allocation au-delà).
MAX_DIMENSION = 4096
PGS_CODEC_ID = "S_HDMV/PGS"
_KNOWN_SEGMENTS = (PCS, WDS, PDS, ODS, END)
_SUP_HEADER = b"PG"

INCOMPLETE_STATE_WARNING = "PGS : image incomplète à {time} (objet invalide ou ressource absente)."


class PgsReadError(SubtitleSyncError):
    """Piste PGS illisible (encodage non pris en charge, fichier invalide)."""


@dataclass(frozen=True)
class PgsDisplaySet:
    """Jeu d'affichage tel que lu : instant de son PCS, ``BlockDuration`` de son bloc, segments d'origine."""

    index: int
    time_ns: int
    duration_ns: int | None
    segments: tuple[bytes, ...]
    complete: bool = True  # END présent

    @property
    def composition_state(self) -> int:
        pcs = self.segments[0]
        return pcs[10] if len(pcs) > 10 else 0

    @property
    def palette_update(self) -> bool:
        pcs = self.segments[0]
        return len(pcs) > 11 and bool(pcs[11] & 0x80)


@dataclass(frozen=True)
class PgsObject:
    """Objet complet (fragments réunis) : RLE non décodé, empreinte, jeu qui l'a terminé."""

    object_id: int
    version: int
    width: int
    height: int
    rle: bytes
    key: bytes
    set_index: int


@dataclass(frozen=True)
class PgsPlacement:
    """Objet composé : fenêtre résolue (x, y, largeur, hauteur), position, recadrage, forçage."""

    object_id: int
    window: tuple[int, int, int, int] | None
    forced: bool
    x: int
    y: int
    crop: tuple[int, int, int, int] | None


@dataclass(frozen=True)
class PgsScreenState:
    """Image affichée de ``start_ns`` à ``end_ns`` (``None`` : ouverte jusqu'à la fin de la piste)."""

    start_ns: int
    end_ns: int | None
    plane: tuple[int, int]
    placements: tuple[PgsPlacement, ...]
    #: Objet de chaque placement (``None`` : absent ou invalide).
    objects: tuple[PgsObject | None, ...]
    #: 256 entrées (Y, Cr, Cb, alpha), entrées non définies à zéro ; ``None`` : palette absente.
    palette: bytes | None
    display_sets: tuple[int, ...]
    dependencies: tuple[int, ...]
    complete: bool
    #: Clé de l'image (entrées visibles), identique pour deux états qui affichent la même chose.
    key: str

    @property
    def forced(self) -> bool:
        return bool(self.placements) and all(placement.forced for placement in self.placements)

    def bounds(self) -> tuple[int, int, int, int] | None:
        """Boîte (gauche, haut, droite, bas) des zones visibles possibles, sans décoder : objet (recadré) ∩ fenêtre
        ∩ plan."""
        boxes = [box for box in (_visible_box(self.plane, placement, found)
                                 for placement, found in zip(self.placements, self.objects)) if box is not None]
        if not boxes:
            return None
        return (min(box[0] for box in boxes), min(box[1] for box in boxes),
                max(box[2] for box in boxes), max(box[3] for box in boxes))

    @property
    def position(self) -> str:
        """``top`` si l'image occupe la moitié haute du plan, ``bottom`` sinon."""
        box = self.bounds()
        if box is None:
            return "bottom"
        return "top" if (box[1] + box[3]) / 2 < self.plane[1] / 2 else "bottom"


@dataclass(frozen=True)
class PgsTrack:
    """Piste PGS lue : jeux d'affichage, états d'écran, avertissements."""

    display_sets: tuple[PgsDisplaySet, ...]
    states: tuple[PgsScreenState, ...]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class RenderedState:
    """Image RGBA (non prémultipliée) d'un état, placée à ``(x, y)`` dans le plan ; ``None`` si rien n'est visible."""

    x: int
    y: int
    rgba: np.ndarray | None
    warnings: tuple[str, ...] = ()


# ── Flux de segments ────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class _SegmentStream:
    """Segments reconstitués d'un bloc à l'autre, datés par le bloc qui contient leur premier octet."""

    pending: bytearray = field(default_factory=bytearray)
    pending_time: tuple[int, int | None] = (0, None)
    warnings: list[str] = field(default_factory=list)

    def feed(self, time_ns: int, duration_ns: int | None, payload: bytes) -> Iterator[tuple[int, int | None, bytes]]:
        if not self.pending:
            self.pending_time = (time_ns, duration_ns)
        self.pending.extend(payload)
        offset = 0
        data = self.pending
        while offset + 3 <= len(data):
            size = int.from_bytes(data[offset + 1:offset + 3], "big")
            if offset + 3 + size > len(data):
                break
            yield (*self.pending_time, bytes(data[offset:offset + 3 + size]))
            offset += 3 + size
            self.pending_time = (time_ns, duration_ns)
        del data[:offset]

    def close(self) -> None:
        if self.pending:
            self.warnings.append(f"PGS : segment tronqué en fin de piste ({len(self.pending)} octets ignorés).")
            self.pending.clear()


def _group(segments: Iterable[tuple[int, int | None, bytes]], warnings: list[str]) -> list[PgsDisplaySet]:
    """Segments datés → jeux d'affichage (PCS … END) ; segments orphelins ou inconnus écartés avec avertissement."""
    sets: list[PgsDisplaySet] = []
    current: list[bytes] | None = None
    stamp: tuple[int, int | None] = (0, None)
    orphans = unknown = 0

    def close(complete: bool) -> None:
        nonlocal current
        if current is not None:
            sets.append(PgsDisplaySet(len(sets), stamp[0], stamp[1], tuple(current), complete))
            current = None

    for time_ns, duration_ns, segment in segments:
        kind = segment[0]
        if kind not in _KNOWN_SEGMENTS:
            unknown += 1
            continue
        if kind == PCS:
            if current is not None:
                warnings.append("PGS : jeu d'affichage sans END, clos par le PCS suivant.")
                close(False)
            current, stamp = [segment], (time_ns, duration_ns)
        elif current is None:
            orphans += 1
        else:
            current.append(segment)
            if kind == END:
                close(True)
    if current is not None:
        warnings.append("PGS : dernier jeu d'affichage sans END.")
        close(False)
    if orphans:
        warnings.append(f"PGS : {orphans} segment(s) hors d'un jeu d'affichage ignoré(s).")
    if unknown:
        warnings.append(f"PGS : {unknown} segment(s) de type inconnu ignoré(s).")
    return sets


# ── Machine d'époque ────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class _Epoch:
    objects: dict[int, PgsObject | None] = field(default_factory=dict)  # None : objet invalide
    palettes: dict[int, tuple[bytes, int]] = field(default_factory=dict)  # entrées, jeu de définition
    windows: dict[int, tuple[tuple[int, int, int, int], int]] = field(default_factory=dict)
    fragments: dict[int, tuple[int, int, int, int, bytearray]] = field(default_factory=dict)
    composition: tuple[tuple[int, int, bool, int, int, tuple[int, int, int, int] | None], ...] = ()
    composition_set: int = 0
    palette_id: int = 0
    plane: tuple[int, int] = (0, 0)
    start_set: int = 0


def _u16(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset:offset + 2], "big")


def _apply(epoch: _Epoch, display_set: PgsDisplaySet, warnings: list[str]) -> None:
    """Jeu d'affichage appliqué à l'état d'époque ; structure invalide : avertissement, ressource écartée."""
    index = display_set.index
    pcs = display_set.segments[0][3:]
    if len(pcs) < 11:
        warnings.append(f"PGS : PCS tronqué (jeu {index}) ignoré.")
        return
    width, height = _u16(pcs, 0), _u16(pcs, 2)
    state, palette_update, palette_id, count = pcs[7], bool(pcs[8] & 0x80), pcs[9], pcs[10]
    if not (0 < width <= MAX_DIMENSION and 0 < height <= MAX_DIMENSION):
        warnings.append(f"PGS : plan graphique hors bornes ({width} × {height}, jeu {index}) ignoré.")
        return
    if state & EPOCH_START:
        epoch.objects.clear()
        epoch.palettes.clear()
        epoch.windows.clear()
        epoch.fragments.clear()
        epoch.start_set = index
    epoch.plane = (width, height)
    composition: list[tuple[int, int, bool, int, int, tuple[int, int, int, int] | None]] = []
    position = 11
    for _ in range(count):
        if position + 8 > len(pcs):
            warnings.append(f"PGS : objet de composition tronqué (jeu {index}).")
            break
        object_id, window_id, flags = _u16(pcs, position), pcs[position + 2], pcs[position + 3]
        x, y = _u16(pcs, position + 4), _u16(pcs, position + 6)
        position += 8
        crop = None
        if flags & 0x80:
            if position + 8 > len(pcs):
                warnings.append(f"PGS : recadrage d'objet tronqué (jeu {index}).")
                break
            crop = (_u16(pcs, position), _u16(pcs, position + 2), _u16(pcs, position + 4), _u16(pcs, position + 6))
            position += 8
        composition.append((object_id, window_id, bool(flags & 0x40), x, y, crop))
    for segment in display_set.segments[1:]:
        kind, data = segment[0], segment[3:]
        if kind == WDS:
            _windows(epoch, data, index, warnings)
        elif kind == PDS:
            _palette(epoch, data, index, warnings)
        elif kind == ODS:
            _object(epoch, data, index, warnings)
    for object_id in list(epoch.fragments):  # fragment non terminé dans son jeu : objet invalide
        epoch.fragments.pop(object_id)
        epoch.objects[object_id] = None
        warnings.append(f"PGS : objet {object_id} fragmenté non terminé (jeu {index}).")
    if not palette_update:
        epoch.composition = tuple(composition)
        epoch.composition_set = index
    epoch.palette_id = palette_id


def _windows(epoch: _Epoch, data: bytes, index: int, warnings: list[str]) -> None:
    if not data or len(data) < 1 + 9 * data[0]:
        warnings.append(f"PGS : WDS mal formé (jeu {index}).")
        return
    for rank in range(data[0]):
        base = 1 + 9 * rank
        epoch.windows[data[base]] = ((_u16(data, base + 1), _u16(data, base + 3), _u16(data, base + 5),
                                      _u16(data, base + 7)), index)


def _palette(epoch: _Epoch, data: bytes, index: int, warnings: list[str]) -> None:
    if len(data) < 2 or (len(data) - 2) % 5:
        warnings.append(f"PGS : PDS mal formé (jeu {index}).")
        return
    previous = epoch.palettes.get(data[0])
    table = bytearray(previous[0] if previous is not None else bytes(1024))
    for offset in range(2, len(data), 5):
        entry = data[offset]
        table[4 * entry:4 * entry + 4] = data[offset + 1:offset + 5]
    epoch.palettes[data[0]] = (bytes(table), index)


def _object(epoch: _Epoch, data: bytes, index: int, warnings: list[str]) -> None:
    if len(data) < 4:
        warnings.append(f"PGS : ODS tronqué (jeu {index}).")
        return
    object_id, version, sequence = _u16(data, 0), data[2], data[3]
    if sequence & 0x80:
        if len(data) < 11:
            warnings.append(f"PGS : ODS tronqué (jeu {index}).")
            epoch.objects[object_id] = None
            return
        length = int.from_bytes(data[4:7], "big")
        width, height = _u16(data, 7), _u16(data, 9)
        plane_w, plane_h = epoch.plane
        if not (0 < width <= min(MAX_DIMENSION, plane_w) and 0 < height <= min(MAX_DIMENSION, plane_h)):
            warnings.append(f"PGS : objet {object_id} de {width} × {height} hors du plan (jeu {index}).")
            epoch.fragments.pop(object_id, None)
            epoch.objects[object_id] = None
            return
        epoch.fragments[object_id] = (version, length, width, height, bytearray(data[11:]))
    else:
        fragment = epoch.fragments.get(object_id)
        if fragment is None:
            warnings.append(f"PGS : suite de l'objet {object_id} sans début (jeu {index}).")
            epoch.objects[object_id] = None
            return
        fragment[4].extend(data[4:])
    if sequence & 0x40 and object_id in epoch.fragments:
        version, length, width, height, rle = epoch.fragments.pop(object_id)
        if len(rle) != length - 4:
            warnings.append(f"PGS : longueur de l'objet {object_id} incohérente (jeu {index}).")
            epoch.objects[object_id] = None
            return
        payload = bytes(rle)
        key = hashlib.blake2b(width.to_bytes(2, "big") + height.to_bytes(2, "big") + payload, digest_size=16).digest()
        epoch.objects[object_id] = PgsObject(object_id, version, width, height, payload, key, index)


def _snapshot(epoch: _Epoch) -> tuple[tuple[PgsPlacement, ...], tuple[PgsObject | None, ...], bytes | None,
                                      tuple[int, ...], bool, str]:
    """Image composée de l'époque : placements, objets, palette, dépendances, complétude, clé."""
    placements: list[PgsPlacement] = []
    objects: list[PgsObject | None] = []
    dependencies = {epoch.composition_set, epoch.start_set}
    complete = True
    palette_entry = epoch.palettes.get(epoch.palette_id)
    palette = palette_entry[0] if palette_entry is not None else None
    if palette_entry is not None:
        dependencies.add(palette_entry[1])
    elif epoch.composition:
        complete = False
    digest = hashlib.blake2b(digest_size=16)
    digest.update(epoch.plane[0].to_bytes(2, "big") + epoch.plane[1].to_bytes(2, "big") + (palette or b"-"))
    for object_id, window_id, forced, x, y, crop in epoch.composition:
        window_entry = epoch.windows.get(window_id)
        found = epoch.objects.get(object_id)
        if window_entry is not None:
            dependencies.add(window_entry[1])
        if found is not None:
            dependencies.add(found.set_index)
        if found is None or window_entry is None or (
                crop is not None and (crop[0] + crop[2] > found.width or crop[1] + crop[3] > found.height)):
            complete = False
        window = window_entry[0] if window_entry is not None else None
        placements.append(PgsPlacement(object_id, window, forced, x, y, crop))
        objects.append(found)
        digest.update((found.key if found is not None else b"?" * 16) + bytes([forced, crop is not None]))
        for value in (x, y, *(window or (0, 0, 0, 0)), *(crop or (0, 0, 0, 0))):
            digest.update(value.to_bytes(2, "big"))
    return (tuple(placements), tuple(objects), palette, tuple(sorted(dependencies)), complete,
            digest.hexdigest() if epoch.composition else "")


def screen_states(display_sets: Iterable[PgsDisplaySet], warnings: list[str] | None = None) -> list[PgsScreenState]:
    """États d'écran d'une suite de jeux (triés par instant, ordre du fichier à instant égal)."""
    warnings = warnings if warnings is not None else []
    epoch = _Epoch()
    states: list[PgsScreenState] = []
    current: dict | None = None
    pending_end: int | None = None

    def close(end_ns: int | None) -> None:
        nonlocal current
        if current is not None:
            states.append(PgsScreenState(end_ns=end_ns, **current))
            current = None

    for display_set in sorted(display_sets, key=lambda item: (item.time_ns, item.index)):
        time_ns = display_set.time_ns
        if current is not None and pending_end is not None and pending_end <= time_ns:
            close(pending_end)
            pending_end = None
        if not display_set.complete:  # jeu sans END : jamais présenté par un décodeur (avertissement à la lecture)
            continue
        _apply(epoch, display_set, warnings)
        placements, objects, palette, dependencies, complete, key = _snapshot(epoch)
        if current is not None and key == current["key"]:
            current["display_sets"] = (*current["display_sets"], display_set.index)
            if display_set.duration_ns is not None:
                pending_end = time_ns + display_set.duration_ns
            continue
        close(time_ns)
        pending_end = None
        if key:
            if not complete:
                warnings.append(INCOMPLETE_STATE_WARNING.format(time=f"{time_ns / 1e9:.3f} s"))
            current = {"start_ns": time_ns, "plane": epoch.plane, "placements": placements, "objects": objects,
                       "palette": palette, "display_sets": (display_set.index,), "dependencies": dependencies,
                       "complete": complete, "key": key}
            if display_set.duration_ns is not None:
                pending_end = time_ns + display_set.duration_ns
    close(pending_end)
    return states


def track_from_segments(segments: Iterable[tuple[int, int | None, bytes]],
                        warnings: list[str] | None = None) -> PgsTrack:
    """Piste PGS depuis des segments datés (instant ns, durée ns, segment)."""
    warnings = warnings if warnings is not None else []
    sets = _group(segments, warnings)
    states = screen_states(sets, warnings)
    return PgsTrack(tuple(sets), tuple(states), tuple(warnings))


def track_from_blocks(blocks: Iterable[tuple[int, int | None, bytes]]) -> PgsTrack:
    """Piste PGS depuis des blocs Matroska décodés (instant ns, ``BlockDuration`` ns, charge)."""
    stream = _SegmentStream()

    def segments() -> Iterator[tuple[int, int | None, bytes]]:
        for time_ns, duration_ns, payload in blocks:
            yield from stream.feed(time_ns, duration_ns, payload)
        stream.close()

    warnings: list[str] = []
    track = track_from_segments(segments(), warnings)
    return PgsTrack(track.display_sets, track.states, (*stream.warnings, *track.warnings))


def sup_segments(data: bytes) -> Iterator[tuple[int, int | None, bytes]]:
    """Segments d'un fichier ``.sup`` : en-tête « PG », PTS et DTS 90 kHz, puis segment ; fin incohérente : erreur."""
    offset = 0
    while offset < len(data):
        if data[offset:offset + 2] != _SUP_HEADER:
            raise PgsReadError(f"Fichier .sup invalide à l'octet {offset}.")
        if offset + 13 > len(data):
            raise PgsReadError("Fichier .sup tronqué.")
        pts = int.from_bytes(data[offset + 2:offset + 6], "big")
        size = int.from_bytes(data[offset + 11:offset + 13], "big")
        end = offset + 13 + size
        if end > len(data):
            raise PgsReadError("Fichier .sup tronqué.")
        yield round(pts * 1_000_000_000 / 90_000), None, data[offset + 10:end]
        offset = end


def read_pgs(path: Path, stream_index: int = 0, *, cancel_event: threading.Event | None = None) -> PgsTrack:
    """Piste PGS d'un fichier ``.sup`` ou d'un Matroska (piste au rang ``stream_index`` du TrackEntry, blocs décodés
    de leurs ContentEncodings ; encodage non pris en charge : refus explicite)."""
    path = Path(path)
    if path.suffix.lower() == ".sup":
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise PgsReadError(f"Lecture de {path.name} impossible ({exc}).") from exc
        warnings: list[str] = []
        return track_from_segments(sup_segments(data), warnings)
    from core.matroska.content_encoding import ContentEncodingError, track_encodings
    from core.matroska.reader import MatroskaReader

    def check() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise SubtitleSyncError("Lecture annulée.")

    try:
        reader = MatroskaReader(path)
        reader.on_cluster = check
        tracks = reader.tracks()
    except (OSError, ValueError) as exc:
        raise PgsReadError(f"Matroska illisible ({exc}).") from exc
    if not 0 <= stream_index < len(tracks) or tracks[stream_index].codec_id != PGS_CODEC_ID:
        raise PgsReadError(f"Piste {stream_index} : pas de sous-titres PGS.")
    track = tracks[stream_index]
    try:
        encodings = track_encodings(track)
    except ContentEncodingError as exc:
        raise PgsReadError(f"Sous-titres PGS : encodage de la piste non pris en charge ({exc}).") from exc

    def blocks() -> Iterator[tuple[int, int | None, bytes]]:
        for block in reader.blocks(track_numbers={track.number}, on_cluster=check):
            time_ns = block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000
            duration_ns = block.duration_ns if block.duration_ns is not None else (
                None if block.duration_ms is None else block.duration_ms * 1_000_000)
            try:
                payload = encodings.decode_frame(block.payload)
            except ContentEncodingError as exc:
                raise PgsReadError(f"Sous-titres PGS : bloc illisible ({exc}).") from exc
            yield time_ns, duration_ns, payload

    try:
        return track_from_blocks(blocks())
    except (OSError, ValueError) as exc:
        raise PgsReadError(f"Blocs PGS illisibles ({exc}).") from exc


def state_cues(track: PgsTrack, *, origin_ns: int = 0, track_key: str = "",
               end_ns: int | None = None) -> list[SubtitleCue]:
    """États d'écran → répliques sur l'axe source (ms), texte vide, ``image`` = clé de l'état. Fin d'observation
    finie d'un état ouvert : ``end_ns`` (durée de la piste ou du média) s'il le suit, sinon début + 5 s."""
    cues: list[SubtitleCue] = []
    for rank, state in enumerate(track.states):
        stop = state.end_ns
        if stop is None:
            stop = end_ns if end_ns is not None and end_ns > state.start_ns else \
                state.start_ns + round(LAST_CUE_DEFAULT_MS * 1_000_000)
        cues.append(SubtitleCue(to_source_axis(state.start_ns, origin_ns), to_source_axis(stop, origin_ns),
                                cue_id=(track_key, rank), position=state.position, forced=state.forced,
                                image=state.key))
    return cues


# ── Rendu ───────────────────────────────────────────────────────────────────────────────────────────────────────
def _visible_box(plane: tuple[int, int], placement: PgsPlacement,
                 found: PgsObject | None) -> tuple[int, int, int, int] | None:
    if found is None or placement.window is None:
        return None
    width, height = (placement.crop[2], placement.crop[3]) if placement.crop else (found.width, found.height)
    wx, wy, ww, wh = placement.window
    left, top = max(placement.x, wx, 0), max(placement.y, wy, 0)
    right = min(placement.x + width, wx + ww, plane[0])
    bottom = min(placement.y + height, wy + wh, plane[1])
    return (left, top, right, bottom) if right > left and bottom > top else None


def palette_rgba(entries: bytes, plane_height: int) -> np.ndarray:
    """Palette (Y, Cr, Cb, alpha) à plage limitée → RGBA 8 bits ; BT.709 au-delà de 576 lignes, BT.601 sinon ;
    entrée transparente : (0, 0, 0, 0)."""
    table = np.frombuffer(entries, dtype=np.uint8).reshape(256, 4).astype(np.float32)
    y = (table[:, 0] - 16.0) * (255.0 / 219.0)
    cr = (table[:, 1] - 128.0) * (255.0 / 224.0)
    cb = (table[:, 2] - 128.0) * (255.0 / 224.0)
    if plane_height > 576:
        kr, kb = 0.2126, 0.0722
    else:
        kr, kb = 0.299, 0.114
    kg = 1.0 - kr - kb
    red = y + 2.0 * (1.0 - kr) * cr
    blue = y + 2.0 * (1.0 - kb) * cb
    green = y - (2.0 * kb * (1.0 - kb) / kg) * cb - (2.0 * kr * (1.0 - kr) / kg) * cr
    rgba = np.empty((256, 4), dtype=np.uint8)
    rgba[:, :3] = np.clip(np.rint(np.stack([red, green, blue], axis=1)), 0, 255).astype(np.uint8)
    rgba[:, 3] = table[:, 3].astype(np.uint8)
    rgba[rgba[:, 3] == 0] = 0  # entrées transparentes (ou non définies) : noir transparent
    return rgba


@contextmanager
def rendered(state: PgsScreenState, *, budget: DecodeBudget | None = None) -> Iterator[RenderedState]:
    """Image RGBA de la zone visible de l'état, réservée sur ``budget`` avant son allocation et tant que le bloc
    ``with`` l'utilise ; temporaires de chaque objet (indices, mémoire de travail du décodage, couleurs) réservés puis
    rendus après placement. Objet refusé (budget, RLE invalide) : écarté avec avertissement ; image refusée : ``rgba``
    ``None``."""
    budget = budget or DecodeBudget()
    box = state.bounds()
    if box is None or state.palette is None:
        yield RenderedState(0, 0, None)
        return
    left, top, right, bottom = box
    with ExitStack() as held:
        try:
            held.enter_context(budget.reserve(4 * (right - left) * (bottom - top)))
        except BudgetExceeded as exc:
            yield RenderedState(left, top, None, (f"PGS : image non rendue ({exc}).",))
            return
        region = np.zeros((bottom - top, right - left), dtype=np.uint32)  # pixel RGBA sur 32 bits
        colors = palette_rgba(state.palette, state.plane[1]).view(np.uint32).ravel()
        warnings: list[str] = []
        for placement, found in zip(state.placements, state.objects):
            visible = _visible_box(state.plane, placement, found)
            if visible is None or found is None:
                continue
            try:
                with budget.reserve(decode_rle_cost(len(found.rle), found.width, found.height)
                                    + 4 * (visible[2] - visible[0]) * (visible[3] - visible[1])):
                    indices = decode_rle(found.rle, found.width, found.height)
                    if placement.crop is not None:
                        cx, cy, cw, ch = placement.crop
                        indices = indices[cy:cy + ch, cx:cx + cw]
                    part = indices[visible[1] - placement.y:visible[3] - placement.y,
                                   visible[0] - placement.x:visible[2] - placement.x]
                    region[visible[1] - top:visible[3] - top, visible[0] - left:visible[2] - left] = colors[part]
                    del indices, part
            except (BudgetExceeded, PgsDecodeError) as exc:
                warnings.append(f"PGS : objet {found.object_id} non rendu ({exc}).")
        yield RenderedState(left, top, region.view(np.uint8).reshape(bottom - top, right - left, 4),
                            tuple(warnings))


def state_signature(state: PgsScreenState, *, budget: DecodeBudget | None = None) -> ImageSignature | None:
    """Empreinte de l'image de l'état (rendu et calcul sous le même budget, image libérée aussitôt)."""
    budget = budget or DecodeBudget()
    with rendered(state, budget=budget) as image:
        if image.rgba is None:
            return None
        return image_signature(image.rgba, image.x, image.y, state.plane, budget=budget)


def starts_refresh(display_set: PgsDisplaySet) -> bool:
    """Jeu décodable seul en principe (début d'époque ou point d'acquisition)."""
    return bool(display_set.composition_state & (EPOCH_START | ACQUISITION_POINT))


__all__ = [
    "INCOMPLETE_STATE_WARNING", "MAX_DIMENSION", "PGS_CODEC_ID", "PgsDisplaySet", "PgsObject", "PgsPlacement",
    "PgsReadError", "PgsScreenState", "PgsTrack", "RenderedState", "palette_rgba", "read_pgs", "rendered",
    "screen_states", "starts_refresh", "state_cues", "state_signature", "sup_segments", "track_from_blocks",
    "track_from_segments",
]
