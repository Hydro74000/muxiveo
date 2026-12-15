"""Sous-titres PGS (HDMV PG) : segments d'une piste Matroska ou d'un fichier ``.sup`` → états d'écran datés.

**Flux de segments** reconstitué d'un bloc à l'autre : un segment par bloc (mapping Matroska), un jeu d'affichage par
bloc (usage courant) ou un segment à cheval sur deux blocs. **Jeu d'affichage** = PCS … END, daté par le bloc (ou
l'en-tête « PG ») de son PCS ; à instant égal, ordre du fichier ; jeu sans END jamais présenté (comme ``pgssubdec``).

**Machine d'époque**, règles de ``pgssubdec`` : tout état de composition non normal (début d'époque, point
d'acquisition, suite d'époque) purge objets et palettes, le début d'époque aussi les fenêtres ; la composition est
toujours celle du PCS (drapeau de mise à jour de palette ignoré) ; palettes complétées entrée par entrée (provenance
gardée), versions d'objets, objets fragmentés (ODS premier / suite / dernier, même version, longueur déclarée jamais
dépassée), recadrage, forcés. PCS illisible (tronqué, plan hors bornes) : jeu ignoré, l'écran ne change pas.

**État d'écran** : intervalle où l'image visible ne change pas. Clé = image présentée sans décodage : zone visible de
chaque objet (fenêtre, recadrage, plan), empreinte de l'objet, forçage, palette réduite aux entrées que l'objet peut
employer (octets de son RLE) et rendue nulle là où elle est transparente ; objet entièrement transparent écarté, écran
sans rien de visible = pas d'état. Objet ou palette changés sous la même géométrie (RLE réencodé, pixels retirés par le
recadrage, entrée changée dont l'octet n'est qu'une longueur du RLE) : empreinte des pixels visibles (indices décodés
sous budget, une fois par état), identiques = même état ; décodage refusé : états distincts. Début = jeu qui compose
l'image ; fin = prochain jeu qui la change, bornée par une ``BlockDuration`` plus courte ; un jeu sans effet visible est
rattaché à l'état en cours (sa durée repousse l'échéance, ses dépendances s'ajoutent) ; dernier état sans fin : ouvert
(``end_ns`` ``None``, fin d'observation finie : :func:`state_cues`). Objet invalide (fragment incomplet ou
contradictoire, dimensions hors du plan courant ou de 4 096 × 4 096, longueur incohérente, recadrage hors de l'objet),
ressource absente ou composition tronquée : état marqué incomplet, avertissement. Dépendances : jeux qui ont défini
l'époque, la composition, chaque entrée de la palette, les fenêtres et les objets affichés.

Aucun pixel n'est décodé à la lecture hors de la comparaison ci-dessus : :func:`rendered` compose l'image RGBA à la
demande, chaque tampon réservé d'abord sous un :class:`~core.subtitles.budget.DecodeBudget`. Couleurs : Y'CbCr à plage
limitée → RGB en BT.709 au-delà de 576 lignes de plan, BT.601 sinon (règle de ``pgssubdec``). Instants bruts en ns
(bloc Matroska ou PTS 90 kHz) ; l'axe source s'obtient en retirant l'origine que FFmpeg retire de l'entrée
(:func:`state_cues`).
"""
from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from core.bluray_p7.pgs import END, EPOCH_START, ODS, PCS, PDS, WDS, PgsDecodeError, decode_rle, decode_rle_cost

from .budget import BudgetExceeded, DecodeBudget
from .cues import LAST_CUE_DEFAULT_MS, SubtitleCue, SubtitleSyncError, to_source_axis
from .signature import ImageSignature, image_signature

#: Plan graphique et objet : dimensions maximales acceptées (aucune allocation au-delà).
MAX_DIMENSION = 4096
PGS_CODEC_ID = "S_HDMV/PGS"
_KNOWN_SEGMENTS = (PCS, WDS, PDS, ODS, END)
_SUP_HEADER = b"PG"
#: Mémoire de travail de la conversion de palette (tableaux de 256 entrées), réservée avec l'image.
_PALETTE_WORK_BYTES = 64 * 1024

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
        """Octet d'état de composition du PCS (0x80 début d'époque, 0x40 point d'acquisition, 0 normal)."""
        pcs = self.segments[0]
        return pcs[10] if len(pcs) > 10 else 0


@dataclass(frozen=True)
class PgsObject:
    """Objet complet (fragments réunis) : RLE non décodé, empreinte, jeu qui l'a terminé, index de palette possibles."""

    object_id: int
    version: int
    width: int
    height: int
    rle: bytes
    key: bytes
    set_index: int
    #: 256 octets 0 / 1 : valeurs présentes dans le RLE, sur-ensemble des index de palette employés par l'objet.
    colors: bytes = field(repr=False, default=b"\x01" * 256)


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
    #: Objet de chaque placement (``None`` : absent, invalide ou inutilisable dans ce plan ou ce recadrage).
    objects: tuple[PgsObject | None, ...]
    #: Placement qui peut montrer quelque chose (objet utilisable, zone visible, entrée employée non transparente).
    visible: tuple[bool, ...]
    #: 256 entrées (Y, Cr, Cb, alpha), entrées non définies à zéro ; ``None`` : palette absente.
    palette: bytes | None
    display_sets: tuple[int, ...]
    dependencies: tuple[int, ...]
    complete: bool
    #: Clé de l'image présentée, identique pour deux états qui affichent la même chose.
    key: str

    @property
    def forced(self) -> bool:
        shown = [placement for placement, visible in zip(self.placements, self.visible) if visible]
        return bool(shown) and all(placement.forced for placement in shown)

    def bounds(self) -> tuple[int, int, int, int] | None:
        """Boîte (gauche, haut, droite, bas) des placements visibles, sans décoder : objet (recadré) ∩ fenêtre ∩
        plan."""
        boxes = [box for box in (_visible_box(self.plane, placement, found)
                                 for placement, found, visible in zip(self.placements, self.objects, self.visible)
                                 if visible) if box is not None]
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
_Composition = tuple[int, int, bool, int, int, tuple[int, int, int, int] | None]


@dataclass
class _Fragment:
    version: int
    size: int  # octets de RLE annoncés (longueur déclarée − 4)
    width: int
    height: int
    rle: bytearray


@dataclass
class _Epoch:
    objects: dict[int, PgsObject | None] = field(default_factory=dict)  # None : objet invalide
    #: Table (Y, Cr, Cb, alpha) × 256 et jeu qui a défini chaque entrée (−1 : non définie).
    palettes: dict[int, tuple[bytes, np.ndarray]] = field(default_factory=dict)
    windows: dict[int, tuple[tuple[int, int, int, int], int]] = field(default_factory=dict)
    fragments: dict[int, _Fragment] = field(default_factory=dict)
    composition: tuple[_Composition, ...] = ()
    composition_set: int = -1
    partial: bool = False  # composition tronquée
    palette_id: int = 0
    plane: tuple[int, int] = (0, 0)
    start_set: int = -1


def _u16(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset:offset + 2], "big")


def _apply(epoch: _Epoch, display_set: PgsDisplaySet, warnings: list[str]) -> bool:
    """Jeu d'affichage appliqué à l'état d'époque ; ``False`` : PCS illisible, jeu ignoré (rien n'a changé)."""
    index = display_set.index
    pcs = display_set.segments[0][3:]
    if len(pcs) < 11:
        warnings.append(f"PGS : PCS tronqué (jeu {index}), jeu ignoré.")
        return False
    width, height = _u16(pcs, 0), _u16(pcs, 2)
    if not (0 < width <= MAX_DIMENSION and 0 < height <= MAX_DIMENSION):
        warnings.append(f"PGS : plan graphique hors bornes ({width} × {height}, jeu {index}), jeu ignoré.")
        return False
    state, palette_id, count = display_set.composition_state, pcs[9], pcs[10]
    if state & EPOCH_START:
        epoch.windows.clear()
        epoch.start_set = index
    if state:  # tout état non normal : objets et palettes repris de zéro (pgssubdec)
        epoch.objects.clear()
        epoch.palettes.clear()
        epoch.fragments.clear()
    epoch.plane = (width, height)
    composition: list[_Composition] = []
    partial = False
    position = 11
    for _ in range(count):
        if position + 8 > len(pcs):
            warnings.append(f"PGS : objet de composition tronqué (jeu {index}).")
            partial = True
            break
        object_id, window_id, flags = _u16(pcs, position), pcs[position + 2], pcs[position + 3]
        x, y = _u16(pcs, position + 4), _u16(pcs, position + 6)
        position += 8
        crop = None
        if flags & 0x80:
            if position + 8 > len(pcs):
                warnings.append(f"PGS : recadrage d'objet tronqué (jeu {index}).")
                partial = True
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
    epoch.composition = tuple(composition)
    epoch.composition_set = index
    epoch.partial = partial
    epoch.palette_id = palette_id
    return True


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
    sources = previous[1].copy() if previous is not None else np.full(256, -1, dtype=np.int32)
    for offset in range(2, len(data), 5):
        entry = data[offset]
        table[4 * entry:4 * entry + 4] = data[offset + 1:offset + 5]
        sources[entry] = index
    epoch.palettes[data[0]] = (bytes(table), sources)


def _invalid(epoch: _Epoch, object_id: int, warnings: list[str], message: str) -> None:
    """Objet écarté : assemblage en cours purgé, objet invalide, avertissement."""
    epoch.fragments.pop(object_id, None)
    epoch.objects[object_id] = None
    warnings.append(message)


def _object(epoch: _Epoch, data: bytes, index: int, warnings: list[str]) -> None:
    if len(data) < 4:
        warnings.append(f"PGS : ODS tronqué (jeu {index}).")
        return
    object_id, version, sequence = _u16(data, 0), data[2], data[3]
    if sequence & 0x80:
        if object_id in epoch.fragments:
            warnings.append(f"PGS : objet {object_id} recommencé avant sa fin (jeu {index}), assemblage abandonné.")
            epoch.fragments.pop(object_id)
        if len(data) < 11:
            _invalid(epoch, object_id, warnings, f"PGS : ODS tronqué (jeu {index}).")
            return
        length = int.from_bytes(data[4:7], "big")
        width, height = _u16(data, 7), _u16(data, 9)
        plane_w, plane_h = epoch.plane
        if not (0 < width <= min(MAX_DIMENSION, plane_w) and 0 < height <= min(MAX_DIMENSION, plane_h)):
            _invalid(epoch, object_id, warnings,
                     f"PGS : objet {object_id} de {width} × {height} hors du plan (jeu {index}).")
            return
        if length < 4 or len(data) - 11 > length - 4:
            _invalid(epoch, object_id, warnings, f"PGS : longueur de l'objet {object_id} incohérente (jeu {index}).")
            return
        epoch.fragments[object_id] = _Fragment(version, length - 4, width, height, bytearray(data[11:]))
    else:
        fragment = epoch.fragments.get(object_id)
        if fragment is None:
            _invalid(epoch, object_id, warnings, f"PGS : suite de l'objet {object_id} sans début (jeu {index}).")
            return
        if version != fragment.version:
            _invalid(epoch, object_id, warnings,
                     f"PGS : suite de l'objet {object_id} d'une autre version (jeu {index}).")
            return
        if len(fragment.rle) + len(data) - 4 > fragment.size:
            _invalid(epoch, object_id, warnings, f"PGS : longueur de l'objet {object_id} incohérente (jeu {index}).")
            return
        fragment.rle.extend(data[4:])
    if sequence & 0x40 and object_id in epoch.fragments:
        fragment = epoch.fragments.pop(object_id)
        if len(fragment.rle) != fragment.size:
            _invalid(epoch, object_id, warnings, f"PGS : longueur de l'objet {object_id} incohérente (jeu {index}).")
            return
        payload = bytes(fragment.rle)
        width, height = fragment.width, fragment.height
        key = hashlib.blake2b(width.to_bytes(2, "big") + height.to_bytes(2, "big") + payload, digest_size=16).digest()
        colors = (np.bincount(np.frombuffer(payload, dtype=np.uint8), minlength=256) > 0).tobytes()
        epoch.objects[object_id] = PgsObject(object_id, fragment.version, width, height, payload, key, index, colors)


@dataclass
class _Snapshot:
    placements: tuple[PgsPlacement, ...]
    objects: tuple[PgsObject | None, ...]
    visible: tuple[bool, ...]
    palette: bytes | None
    dependencies: frozenset[int]
    complete: bool
    key: str
    #: Géométrie de l'image : plan, zone visible de chaque placement montré, décalage dans sa source, forçage.
    geometry: bytes


def _usable(plane: tuple[int, int], found: PgsObject | None,
            crop: tuple[int, int, int, int] | None) -> PgsObject | None:
    """Objet affichable dans ce plan avec ce recadrage, sinon ``None``."""
    if found is None or found.width > plane[0] or found.height > plane[1]:
        return None
    if crop is not None and (crop[2] == 0 or crop[3] == 0 or crop[0] + crop[2] > found.width
                             or crop[1] + crop[3] > found.height):
        return None
    return found


def _snapshot(epoch: _Epoch) -> _Snapshot:
    """Image composée de l'époque : placements, objets utilisables, visibilité, palette, dépendances, clé."""
    plane = epoch.plane
    dependencies = {index for index in (epoch.start_set, epoch.composition_set) if index >= 0}
    complete = not epoch.partial
    palette_entry = epoch.palettes.get(epoch.palette_id)
    palette = palette_entry[0] if palette_entry is not None else None
    table = np.frombuffer(palette, dtype=np.uint8).reshape(256, 4) if palette is not None else None
    if palette_entry is not None:
        sources = palette_entry[1]
        dependencies.update(int(value) for value in np.unique(sources[sources >= 0]))
    elif epoch.composition:
        complete = False
    used = np.zeros(256, dtype=bool)
    placements: list[PgsPlacement] = []
    objects: list[PgsObject | None] = []
    visible: list[bool] = []
    parts: list[bytes] = []
    shapes: list[bytes] = []
    for object_id, window_id, forced, x, y, crop in epoch.composition:
        window_entry = epoch.windows.get(window_id)
        found = epoch.objects.get(object_id)
        if window_entry is not None:
            dependencies.add(window_entry[1])
        else:
            complete = False
        if found is not None:
            dependencies.add(found.set_index)
        usable = _usable(plane, found, crop)
        placement = PgsPlacement(object_id, window_entry[0] if window_entry is not None else None, forced, x, y, crop)
        box = _visible_box(plane, placement, usable)
        shows = False
        if usable is None or table is None:
            complete = False
            parts.append(b"?" + object_id.to_bytes(2, "big") + x.to_bytes(2, "big") + y.to_bytes(2, "big")
                         + bytes([forced]) + (usable.key if usable is not None else b""))
        elif box is not None:
            employed = np.frombuffer(usable.colors, dtype=bool)
            shows = bool((table[employed, 3] > 0).any())
            if shows:
                used |= employed
                source_x = box[0] - x + (crop[0] if crop else 0)
                source_y = box[1] - y + (crop[1] if crop else 0)
                shape = b"".join(value.to_bytes(2, "big") for value in (*box, source_x, source_y)) + bytes([forced])
                shapes.append(shape)
                parts.append(usable.key + shape)
        placements.append(placement)
        objects.append(usable)
        visible.append(shows)
    geometry = b""
    key = ""
    if parts:
        reduced = b"-"
        if table is not None:
            kept = table.copy()
            kept[~used | (kept[:, 3] == 0)] = 0
            reduced = kept.tobytes()
        geometry = plane[0].to_bytes(2, "big") + plane[1].to_bytes(2, "big") + b"".join(shapes)
        key = hashlib.blake2b(geometry + reduced + b"".join(parts), digest_size=16).hexdigest()
    return _Snapshot(tuple(placements), tuple(objects), tuple(visible), palette, frozenset(dependencies), complete,
                     key, geometry)


def _state(snapshot: _Snapshot, plane: tuple[int, int], start_ns: int, end_ns: int | None,
           display_sets: tuple[int, ...], dependencies: Iterable[int]) -> PgsScreenState:
    return PgsScreenState(start_ns, end_ns, plane, snapshot.placements, snapshot.objects, snapshot.visible,
                          snapshot.palette, display_sets, tuple(sorted(dependencies)), snapshot.complete,
                          snapshot.key)


def _visible_digest(snapshot: _Snapshot, plane: tuple[int, int], budget: DecodeBudget) -> bytes | None:
    """Empreinte des pixels montrés, placement par placement : couleur (Y, Cr, Cb, alpha) de chaque pixel visible,
    transparentes nulles, codée par son rang parmi les couleurs distinctes de la palette (liste comprise). À géométrie
    égale, empreintes égales = même image (pixels transparents sans effet sur la composition). Objet non décodable
    sous ``budget`` : ``None`` (images réputées différentes)."""
    if snapshot.palette is None:
        return None
    entries = np.frombuffer(snapshot.palette, dtype=np.uint8).reshape(256, 4).copy()
    entries[entries[:, 3] == 0] = 0
    distinct, rank = np.unique(entries.view(np.uint32).ravel(), return_inverse=True)
    classes = rank.astype(np.uint8)  # au plus 256 couleurs distinctes
    digest = hashlib.blake2b(snapshot.geometry + distinct.tobytes(), digest_size=16)
    for placement, found, shows in zip(snapshot.placements, snapshot.objects, snapshot.visible):
        visible = _visible_box(plane, placement, found)
        if not shows or visible is None or found is None:
            continue
        area = (visible[2] - visible[0]) * (visible[3] - visible[1])
        try:
            with budget.reserve(decode_rle_cost(len(found.rle), found.width, found.height) + area):
                indices = decode_rle(found.rle, found.width, found.height)
                source_x = visible[0] - placement.x + (placement.crop[0] if placement.crop else 0)
                source_y = visible[1] - placement.y + (placement.crop[1] if placement.crop else 0)
                part = indices[source_y:source_y + visible[3] - visible[1],
                               source_x:source_x + visible[2] - visible[0]]
                digest.update(classes[part].tobytes())
                del indices, part
        except (BudgetExceeded, PgsDecodeError):
            return None
    return digest.digest()


@dataclass
class _OpenState:
    snapshot: _Snapshot
    plane: tuple[int, int]
    start_ns: int
    display_sets: tuple[int, ...]
    dependencies: set[int]
    aliases: set[str]
    #: Empreinte visible (:func:`_visible_digest`), calculée au plus une fois, à la première comparaison.
    digest: bytes | None = None
    digested: bool = False


def screen_states(display_sets: Iterable[PgsDisplaySet], warnings: list[str] | None = None, *,
                  budget: DecodeBudget | None = None) -> list[PgsScreenState]:
    """États d'écran d'une suite de jeux (triés par instant, ordre du fichier à instant égal) ; ``budget`` : décodages
    de comparaison quand objets ou palette changent sous la même géométrie (une fois par état)."""
    warnings = warnings if warnings is not None else []
    budget = budget or DecodeBudget()
    epoch = _Epoch()
    states: list[PgsScreenState] = []
    current: _OpenState | None = None
    pending_end: int | None = None

    def close(end_ns: int | None) -> None:
        nonlocal current
        if current is not None:
            states.append(_state(current.snapshot, current.plane, current.start_ns, end_ns, current.display_sets,
                                 current.dependencies))
            current = None

    def unchanged(snapshot: _Snapshot) -> tuple[bool, bytes | None]:
        """Même image que l'état ouvert ; empreinte de ``snapshot`` si elle a été calculée."""
        if current is None or not snapshot.key:
            return False, None
        if snapshot.key in current.aliases:
            return True, None
        previous = current.snapshot
        if not (previous.complete and snapshot.complete and previous.geometry == snapshot.geometry):
            return False, None
        if not current.digested:
            current.digest, current.digested = _visible_digest(previous, current.plane, budget), True
        if current.digest is None:
            return False, None
        digest = _visible_digest(snapshot, epoch.plane, budget)
        return digest == current.digest, digest

    for display_set in sorted(display_sets, key=lambda item: (item.time_ns, item.index)):
        time_ns = display_set.time_ns
        if current is not None and pending_end is not None and pending_end <= time_ns:
            close(pending_end)
            pending_end = None
        if not display_set.complete or not _apply(epoch, display_set, warnings):
            continue  # jeu jamais présenté ou PCS illisible : l'écran ne change pas
        snapshot = _snapshot(epoch)
        same, digest = unchanged(snapshot)
        if same and current is not None:
            current.display_sets = (*current.display_sets, display_set.index)
            current.dependencies |= snapshot.dependencies
            current.aliases.add(snapshot.key)
            if display_set.duration_ns is not None:
                pending_end = time_ns + display_set.duration_ns
            continue
        close(time_ns)
        pending_end = None
        if snapshot.key:
            if not snapshot.complete:
                warnings.append(INCOMPLETE_STATE_WARNING.format(time=f"{time_ns / 1e9:.3f} s"))
            current = _OpenState(snapshot, epoch.plane, time_ns, (display_set.index,), set(snapshot.dependencies),
                                 {snapshot.key}, digest, digest is not None)
            if display_set.duration_ns is not None:
                pending_end = time_ns + display_set.duration_ns
    close(pending_end)
    return states


def track_from_segments(segments: Iterable[tuple[int, int | None, bytes]], warnings: list[str] | None = None, *,
                        budget: DecodeBudget | None = None) -> PgsTrack:
    """Piste PGS depuis des segments datés (instant ns, durée ns, segment)."""
    warnings = warnings if warnings is not None else []
    sets = _group(segments, warnings)
    states = screen_states(sets, warnings, budget=budget)
    return PgsTrack(tuple(sets), tuple(states), tuple(warnings))


def track_from_blocks(blocks: Iterable[tuple[int, int | None, bytes]], *,
                      budget: DecodeBudget | None = None) -> PgsTrack:
    """Piste PGS depuis des blocs Matroska décodés (instant ns, ``BlockDuration`` ns, charge)."""
    stream = _SegmentStream()

    def segments() -> Iterator[tuple[int, int | None, bytes]]:
        for time_ns, duration_ns, payload in blocks:
            yield from stream.feed(time_ns, duration_ns, payload)
        stream.close()

    warnings: list[str] = []
    track = track_from_segments(segments(), warnings, budget=budget)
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


def read_pgs(path: Path, stream_index: int = 0, *, cancel_event: threading.Event | None = None,
             budget: DecodeBudget | None = None) -> PgsTrack:
    """Piste PGS d'un fichier ``.sup`` ou d'un Matroska (piste au rang ``stream_index`` du TrackEntry, blocs décodés
    de leurs ContentEncodings ; encodage non pris en charge : refus explicite)."""
    path = Path(path)
    if path.suffix.lower() == ".sup":
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise PgsReadError(f"Lecture de {path.name} impossible ({exc}).") from exc
        return track_from_segments(sup_segments(data), budget=budget)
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
        return track_from_blocks(blocks(), budget=budget)
    except (OSError, ValueError) as exc:
        raise PgsReadError(f"Blocs PGS illisibles ({exc}).") from exc


def state_cues(track: PgsTrack, *, origin_ns: int = 0, track_key: str = "",
               observation_end_ms: float | None = None) -> list[SubtitleCue]:
    """États d'écran → répliques sur l'axe source (ms), texte vide, ``image`` = clé de l'état. Fin d'observation
    finie d'un état ouvert : ``observation_end_ms`` (durée de la piste ou du média, sur l'axe source) si elle suit son
    début, sinon début + 5 s ; l'état lui-même reste ouvert."""
    cues: list[SubtitleCue] = []
    for rank, state in enumerate(track.states):
        start_ms = to_source_axis(state.start_ns, origin_ns)
        if state.end_ns is not None:
            stop_ms = to_source_axis(state.end_ns, origin_ns)
        elif observation_end_ms is not None and observation_end_ms > start_ms:
            stop_ms = observation_end_ms
        else:
            stop_ms = start_ms + LAST_CUE_DEFAULT_MS
        cues.append(SubtitleCue(start_ms, stop_ms, cue_id=(track_key, rank), position=state.position,
                                forced=state.forced, image=state.key))
    return cues


# ── Rendu ───────────────────────────────────────────────────────────────────────────────────────────────────────
def _visible_box(plane: tuple[int, int], placement: PgsPlacement,
                 found: PgsObject | None) -> tuple[int, int, int, int] | None:
    """Zone visible d'un placement dans le plan : objet (recadré) ∩ fenêtre (plan entier sans fenêtre) ∩ plan ;
    ``None`` si vide, objet absent ou recadrage hors de l'objet."""
    if found is None:
        return None
    crop = placement.crop
    if crop is not None and (crop[0] + crop[2] > found.width or crop[1] + crop[3] > found.height):
        return None
    width, height = (crop[2], crop[3]) if crop else (found.width, found.height)
    wx, wy, ww, wh = placement.window if placement.window is not None else (0, 0, plane[0], plane[1])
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
    """Image RGBA de la zone visible de l'état, réservée sur ``budget`` avant son allocation (avec la conversion de
    palette) et tant que le bloc ``with`` l'utilise ; temporaires de chaque objet (indices, mémoire de travail du
    décodage, couleurs, masque) réservés puis rendus après placement ; pixels transparents d'un objet sans effet sur
    les autres. Objet refusé (budget, RLE invalide) : écarté avec avertissement ; image refusée : ``rgba`` ``None``."""
    budget = budget or DecodeBudget()
    box = state.bounds()
    if box is None or state.palette is None:
        yield RenderedState(0, 0, None)
        return
    left, top, right, bottom = box
    with ExitStack() as held:
        try:
            held.enter_context(budget.reserve(4 * (right - left) * (bottom - top) + _PALETTE_WORK_BYTES))
        except BudgetExceeded as exc:
            yield RenderedState(left, top, None, (f"PGS : image non rendue ({exc}).",))
            return
        region = np.zeros((bottom - top, right - left), dtype=np.uint32)  # pixel RGBA sur 32 bits
        table = palette_rgba(state.palette, state.plane[1])
        alpha = table[:, 3] != 0
        colors = table.view(np.uint32).ravel()
        del table
        warnings: list[str] = []
        for placement, found, shows in zip(state.placements, state.objects, state.visible):
            visible = _visible_box(state.plane, placement, found)
            if not shows or visible is None or found is None:
                continue
            area = (visible[2] - visible[0]) * (visible[3] - visible[1])
            try:
                with budget.reserve(decode_rle_cost(len(found.rle), found.width, found.height) + 5 * area):
                    indices = decode_rle(found.rle, found.width, found.height)
                    if placement.crop is not None:
                        cx, cy, cw, ch = placement.crop
                        indices = indices[cy:cy + ch, cx:cx + cw]
                    part = indices[visible[1] - placement.y:visible[3] - placement.y,
                                   visible[0] - placement.x:visible[2] - placement.x]
                    target = region[visible[1] - top:visible[3] - top, visible[0] - left:visible[2] - left]
                    np.copyto(target, colors[part], where=alpha[part])
                    del indices, part, target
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


__all__ = [
    "INCOMPLETE_STATE_WARNING", "MAX_DIMENSION", "PGS_CODEC_ID", "PgsDisplaySet", "PgsObject", "PgsPlacement",
    "PgsReadError", "PgsScreenState", "PgsTrack", "RenderedState", "palette_rgba", "read_pgs", "rendered",
    "screen_states", "state_cues", "state_signature", "sup_segments", "track_from_blocks", "track_from_segments",
]
