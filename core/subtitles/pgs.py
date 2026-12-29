"""Sous-titres PGS (piste Matroska ou ``.sup``) → états d'écran datés, selon les règles de ``pgssubdec``.

État d'écran = intervalle où l'image visible ne change pas ; clé = empreinte des pixels visibles
(:mod:`core.subtitles.pixel_hash`). Décodage et rendu sous :class:`~core.subtitles.budget.DecodeBudget`.
Instants bruts en ns ; axe source : :func:`state_cues`.
"""
from __future__ import annotations

import hashlib
import math
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeVar

import numpy as np

from core.bluray_p7.pgs import END, EPOCH_START, ODS, PCS, PDS, WDS, PgsDecodeError, decode_rle, decode_rle_cost

from . import pixel_hash
from .budget import (
    GROUP_DURATION_ONLY, READER_COPIES, BlockReserves, BoundedWarnings, BudgetCache, BudgetExceeded, DecodeBudget,
    warnings_tuple,
)
from .cues import LAST_CUE_DEFAULT_MS, SubtitleCue, SubtitleSyncError, to_source_axis, track_timestamp_scale
from .signature import ImageSignature, image_signature

if TYPE_CHECKING:
    from core.matroska.reader import MatroskaReader, MatroskaTrack

_T = TypeVar("_T")

#: Plan graphique et objet : dimensions maximales acceptées (aucune allocation au-delà).
MAX_DIMENSION = 4096
#: Objets de composition lus dans un PCS (``MAX_OBJECT_REFS`` de ``pgssubdec``).
MAX_COMPOSITION_OBJECTS = 2
#: Objets et palettes d'une époque (``MAX_EPOCH_OBJECTS``, ``MAX_EPOCH_PALETTES`` de ``pgssubdec``).
MAX_EPOCH_OBJECTS = 64
MAX_EPOCH_PALETTES = 8
PGS_CODEC_ID = "S_HDMV/PGS"
_KNOWN_SEGMENTS = (PCS, WDS, PDS, ODS, END)
_SUP_HEADER = b"PG"
#: Mémoire de travail des couleurs d'une palette (tableaux de 256 entrées au plus), réservée pour la clé et le rendu.
_PALETTE_WORK_BYTES = 64 * 1024
#: Conversion Y'CbCr → RGB de ``pgssubdec`` (libavutil/colorspace.h) : virgule fixe sur ``_SCALEBITS`` bits.
_SCALEBITS = 10
_ONE_HALF = 1 << (_SCALEBITS - 1)


def _fix(value: float) -> int:
    """``FIX`` de libavutil : coefficient en virgule fixe, arrondi au plus proche."""
    return int(value * (1 << _SCALEBITS) + 0.5)


def _matrix(r_cr: float, g_cb: float, g_cr: float, b_cb: float) -> tuple[tuple[int, ...], ...]:
    """Apports de Cr et Cb (``YUV_TO_RGB1_CCIR``) par valeur d'octet : rouge (Cr), vert (Cb, demi compris), vert
    (Cr), bleu (Cb)."""
    return (tuple(_fix(r_cr) * (value - 128) + _ONE_HALF for value in range(256)),
            tuple(_ONE_HALF - _fix(g_cb) * (value - 128) for value in range(256)),
            tuple(-_fix(g_cr) * (value - 128) for value in range(256)),
            tuple(_fix(b_cb) * (value - 128) + _ONE_HALF for value in range(256)))


#: Apport de Y (``YUV_TO_RGB2_CCIR``), matrices BT.601 et BT.709, écrêtage de ``ff_crop_tab`` (décalage de 1024).
_LUMA = tuple((value - 16) * _fix(255.0 / 219.0) for value in range(256))
_BT601 = _matrix(1.40200 * 255.0 / 224.0, 0.34414 * 255.0 / 224.0, 0.71414 * 255.0 / 224.0, 1.77200 * 255.0 / 224.0)
_BT709 = _matrix(1.5747 * 255.0 / 224.0, 0.1873 * 255.0 / 224.0, 0.4682 * 255.0 / 224.0, 1.8556 * 255.0 / 224.0)
_CROP = bytes(min(255, max(0, value - 1024)) for value in range(2 * 1024 + 256))

#: Entrée non définie telle qu'un décodeur neuf la rend : noir transparent (couleur comprise, que le passage en 4:2:0
#: d'un rendu mêle aux pixels voisins).
UNDEFINED_ENTRY = bytes((16, 128, 128, 0))

INCOMPLETE_STATE_WARNING = "PGS : image incomplète à {time} (objet invalide ou non vérifié, ou ressource absente)."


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
        """État de composition du PCS, deux bits de poids fort (0x80 début d'époque, 0x40 point d'acquisition,
        0 normal)."""
        pcs = self.segments[0]
        return pcs[10] & 0xC0 if len(pcs) > 10 else 0


@dataclass(frozen=True)
class PgsObject:
    """Objet complet (fragments réunis) : RLE non décodé, empreinte, jeu qui l'a terminé."""

    object_id: int
    version: int
    width: int
    height: int
    rle: bytes = field(repr=False)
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
    #: Objet de chaque placement (``None`` : absent, invalide ou inutilisable dans ce plan ou ce recadrage ; gardé
    #: mais non vérifié si son décodage a été refusé par le budget : ``complete`` faux).
    objects: tuple[PgsObject | None, ...]
    #: Placement qui montre au moins un pixel opaque (ou non vérifié faute de budget).
    visible: tuple[bool, ...]
    #: 256 entrées RGBA converties à leur définition (BT.709 si le plan de leur jeu dépasse 576 lignes, BT.601 sinon),
    #: transparentes et non définies à zéro ; ``None`` : palette absente.
    palette: bytes | None
    display_sets: tuple[int, ...]
    dependencies: tuple[int, ...]
    complete: bool
    #: Clé de l'image présentée (même image ⇒ même clé) ; placements qui se chevauchent : clé prudente.
    key: str
    #: Lignes (haut, bas exclu) des pixels non transparents, relevées avec la clé ; ``None`` : non vérifiées.
    ink_rows: tuple[int, int] | None = None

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
        """``top`` si les pixels non transparents (alpha > 0) occupent la moitié haute du plan, ``bottom`` sinon ;
        la signature (:func:`state_signature`) juge sur alpha ≥ 128."""
        if self.ink_rows is not None:
            top, bottom = self.ink_rows
        else:
            box = self.bounds()
            if box is None:
                return "bottom"
            top, bottom = box[1], box[3]
        return "top" if (top + bottom) / 2 < self.plane[1] / 2 else "bottom"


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
    """Segments découpés dans chaque bloc, datés par le bloc qui contient leur premier octet ; seul un segment à cheval
    sur deux blocs est recopié en attente (``temporary`` : ses octets, débités le temps de l'attente)."""

    pending: bytearray = field(default_factory=bytearray)
    pending_time: tuple[int, int | None] = (0, None)
    warnings: list[str] = field(default_factory=list)
    temporary: Callable[[int], None] = field(default=lambda _size: None, repr=False)

    def _wait(self, chunk: memoryview) -> None:
        self.temporary(len(chunk))
        self.pending.extend(chunk)

    def _drop(self) -> None:
        size = len(self.pending)
        self.pending = bytearray()
        self.temporary(-size)

    def feed(self, time_ns: int, duration_ns: int | None, payload: bytes) -> Iterator[tuple[int, int | None, bytes]]:
        view = memoryview(payload)
        offset = 0
        if self.pending:  # segment à cheval : complété par le début du bloc
            if len(self.pending) < 3:
                offset = min(3 - len(self.pending), len(view))
                self._wait(view[:offset])
            if len(self.pending) >= 3:
                missing = 3 + int.from_bytes(self.pending[1:3], "big") - len(self.pending)
                take = min(missing, len(view) - offset)
                self._wait(view[offset:offset + take])
                offset += take
                if take == missing:
                    segment = bytes(self.pending)
                    self._drop()
                    yield (*self.pending_time, segment)
            if self.pending:
                return
        while offset + 3 <= len(view):
            size = int.from_bytes(view[offset + 1:offset + 3], "big")
            if offset + 3 + size > len(view):
                break
            yield time_ns, duration_ns, bytes(view[offset:offset + 3 + size])
            offset += 3 + size
        if offset < len(view):
            self.pending_time = (time_ns, duration_ns)
            self._wait(view[offset:])

    def close(self) -> None:
        if self.pending:
            self.warnings.append(f"PGS : segment tronqué en fin de piste ({len(self.pending)} octets ignorés).")
            self._drop()


def _group(segments: Iterable[tuple[int, int | None, bytes]], warnings: list[str],
           on_kept: Callable[[int], None] | None = None) -> list[PgsDisplaySet]:
    """Segments datés → jeux d'affichage (PCS … END) ; segments orphelins ou inconnus écartés avec avertissement ;
    ``on_kept`` : octets de chaque segment gardé, débités quand il l'est."""
    kept = on_kept or _ignore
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
            kept(len(segment) + _KEPT_OVERHEAD)
            current, stamp = [segment], (time_ns, duration_ns)
        elif current is None:
            orphans += 1
        else:
            kept(len(segment) + _KEPT_OVERHEAD)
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
    #: Jeu qui a rendu invalide chaque objet ``None`` (provenance de son absence).
    invalidated: dict[int, int] = field(default_factory=dict)
    #: Table RGBA × 256 (chaque entrée convertie à sa définition), jeu qui a défini chaque entrée (−1 : non définie),
    #: entrées (Y, Cr, Cb, alpha) telles que définies et matrice de chacune (1 : BT.709).
    palettes: dict[int, tuple[bytes, tuple[int, ...], bytes, bytes]] = field(default_factory=dict)
    windows: dict[int, tuple[tuple[int, int, int, int], int]] = field(default_factory=dict)
    fragments: dict[int, _Fragment] = field(default_factory=dict)
    composition: tuple[_Composition, ...] = ()
    composition_set: int = -1
    partial: bool = False  # composition tronquée
    palette_id: int = 0
    plane: tuple[int, int] = (0, 0)
    start_set: int = -1
    #: Dernier jeu qui a purgé objets et palettes (état de composition non normal).
    purge_set: int = -1
    #: Jeu qui a fait entrer chaque objet et chaque palette dans les tables de l'époque.
    object_entries: dict[int, int] = field(default_factory=dict)
    palette_entries: dict[int, int] = field(default_factory=dict)
    #: Objet ou palette refusé, table pleine : jeux qui occupaient la table et jeu du refus.
    #: Objet refusé, table pleine : jeu du refus ; jeux qui occupaient la table (stables jusqu'à la purge), partagés.
    refused_objects: dict[int, int] = field(default_factory=dict)
    full_table: frozenset[int] = frozenset()
    refused_palettes: dict[int, frozenset[int]] = field(default_factory=dict)
    #: Tampons de l'époque (fragments, objets non affichés, table des refus, copie de conversion), débités à leur
    #: arrivée et rendus au remplacement ou à la purge ; ``settle`` : objet gardé par un état, devenu durable.
    temporary: Callable[[int], None] = field(default=lambda _size: None, repr=False)
    settle: Callable[[int], None] = field(default=lambda _size: None, repr=False)
    held_fragments: dict[int, int] = field(default_factory=dict)
    held_objects: dict[int, int] = field(default_factory=dict)


def _hold(epoch: _Epoch, table: dict[int, int], object_id: int, size: int) -> None:
    """Débit de ``object_id`` dans ``table`` porté à ``size`` octets (dépassement : exception du compteur)."""
    delta = size - table.get(object_id, 0)
    if delta:
        epoch.temporary(delta)
    if size:
        table[object_id] = size
    else:
        table.pop(object_id, None)


def _release_held(epoch: _Epoch) -> None:
    """Débits de l'époque rendus (purge, fin de lecture) : fragments, objets non gardés par un état, table des refus."""
    for table in (epoch.held_fragments, epoch.held_objects):
        for object_id in list(table):
            _hold(epoch, table, object_id, 0)
    refused = len(epoch.refused_objects)
    if refused:
        epoch.refused_objects.clear()  # lâchée avant que son débit soit rendu
        epoch.temporary(-_REFUSED_BYTES * refused)


def _u16(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset:offset + 2], "big")


def pcs_readable(display_set: PgsDisplaySet) -> bool:
    """PCS appliqué par la machine d'époque : en-tête complet, plan dans les bornes (sinon jeu ignoré)."""
    pcs = display_set.segments[0][3:]
    return len(pcs) >= 11 and 0 < _u16(pcs, 0) <= MAX_DIMENSION and 0 < _u16(pcs, 2) <= MAX_DIMENSION


def _apply(epoch: _Epoch, display_set: PgsDisplaySet, warnings: list[str]) -> bool:
    """Jeu d'affichage appliqué à l'état d'époque ; ``False`` : PCS illisible, jeu ignoré (rien n'a changé)."""
    index = display_set.index
    pcs = display_set.segments[0][3:]
    if len(pcs) < 11:
        warnings.append(f"PGS : PCS tronqué (jeu {index}), jeu ignoré.")
        return False
    width, height = _u16(pcs, 0), _u16(pcs, 2)
    if not pcs_readable(display_set):
        warnings.append(f"PGS : plan graphique hors bornes ({width} × {height}, jeu {index}), jeu ignoré.")
        return False
    state, palette_id, count = display_set.composition_state, pcs[9], pcs[10]
    if state & EPOCH_START:
        epoch.windows.clear()
        epoch.start_set = index
    if state:  # tout état non normal : objets et palettes repris de zéro (pgssubdec)
        epoch.objects.clear()  # lâchés avant que leurs débits soient rendus
        epoch.fragments.clear()
        _release_held(epoch)
        epoch.invalidated.clear()
        epoch.palettes.clear()
        epoch.object_entries.clear()
        epoch.palette_entries.clear()
        epoch.full_table = frozenset()
        epoch.refused_palettes.clear()
        epoch.purge_set = index
    epoch.plane = (width, height)
    if count > MAX_COMPOSITION_OBJECTS:
        warnings.append(f"PGS : {count} objets de composition annoncés (jeu {index}), "
                        f"{MAX_COMPOSITION_OBJECTS} retenus (pgssubdec).")
        count = MAX_COMPOSITION_OBJECTS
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
        if x > width or y > height:  # pgssubdec : placement ramené à l'origine du plan
            warnings.append(f"PGS : objet {object_id} placé hors du plan en ({x}, {y}) (jeu {index}), ramené en "
                            "(0, 0) (pgssubdec).")
            x = y = 0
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
        _invalid(epoch, object_id, index, warnings, f"PGS : objet {object_id} fragmenté non terminé (jeu {index}).")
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
    if previous is None:
        if len(epoch.palettes) >= MAX_EPOCH_PALETTES:
            epoch.refused_palettes[data[0]] = frozenset(epoch.palette_entries.values()) | {index}
            warnings.append(f"PGS : palette {data[0]} au-delà de {MAX_EPOCH_PALETTES} palettes dans l'époque (jeu "
                            f"{index}), segment ignoré (pgssubdec).")
            return
        epoch.palette_entries[data[0]] = index
    # Après une purge, pgssubdec peut retrouver d'anciennes entrées dans l'emplacement réutilisé : non reproduit.
    table = bytearray(previous[0] if previous is not None else bytes(1024))
    sources = list(previous[1]) if previous is not None else [-1] * 256
    raw = bytearray(previous[2] if previous is not None else UNDEFINED_ENTRY * 256)
    matrices = bytearray(previous[3] if previous is not None else bytes(256))
    bt709 = not 0 < epoch.plane[1] <= 576  # hauteur du jeu (pgssubdec : inconnue = BT.709)
    for offset in range(2, len(data), 5):  # entrée répétée : la dernière (pgssubdec), convertie à sa définition
        entry = data[offset]
        table[4 * entry:4 * entry + 4] = entry_rgba(data[offset + 1], data[offset + 2], data[offset + 3],
                                                    data[offset + 4], bt709)
        sources[entry] = index
        raw[4 * entry:4 * entry + 4] = data[offset + 1:offset + 5]
        matrices[entry] = bt709
    epoch.palettes[data[0]] = (bytes(table), tuple(sources), bytes(raw), bytes(matrices))


def _invalid(epoch: _Epoch, object_id: int, index: int, warnings: list[str], message: str) -> None:
    """Objet écarté par le jeu ``index`` : assemblage en cours purgé, objet invalide, avertissement."""
    epoch.fragments.pop(object_id, None)
    epoch.objects[object_id] = None  # lâchés avant que leurs débits soient rendus
    _hold(epoch, epoch.held_fragments, object_id, 0)
    _hold(epoch, epoch.held_objects, object_id, 0)
    epoch.invalidated[object_id] = index
    warnings.append(message)


def _known(epoch: _Epoch, object_id: int) -> bool:
    """Objet présent dans la table de l'époque : complet, invalide ou en cours d'assemblage."""
    return object_id in epoch.objects or object_id in epoch.fragments


def _admitted(epoch: _Epoch, object_id: int, index: int, warnings: list[str]) -> bool:
    """Objet déjà connu de l'époque, ou place pour un nouveau (entrée notée) ; au-delà de :data:`MAX_EPOCH_OBJECTS`,
    segment ignoré avec avertissement (``pgssubdec``), jeux occupant la table notés."""
    if _known(epoch, object_id):
        return True
    if len(epoch.objects.keys() | epoch.fragments.keys()) < MAX_EPOCH_OBJECTS:
        epoch.object_entries[object_id] = index
        return True
    if not epoch.full_table:
        epoch.full_table = frozenset(epoch.object_entries.values())
    if object_id not in epoch.refused_objects:
        epoch.temporary(_REFUSED_BYTES)
    epoch.refused_objects[object_id] = index
    warnings.append(f"PGS : objet {object_id} au-delà de {MAX_EPOCH_OBJECTS} objets dans l'époque (jeu {index}), "
                    "segment ignoré (pgssubdec).")
    return False


def _object(epoch: _Epoch, data: bytes, index: int, warnings: list[str]) -> None:
    if len(data) <= 4:  # refusé par pgssubdec avant la table : aucune entrée prise (objet déjà connu : plus sûr)
        message = f"PGS : ODS tronqué (jeu {index})."
        if len(data) >= 2 and _known(epoch, _u16(data, 0)):
            _invalid(epoch, _u16(data, 0), index, warnings, message)
        else:
            warnings.append(message)
        return
    object_id, version, sequence = _u16(data, 0), data[2], data[3]
    if not _admitted(epoch, object_id, index, warnings):
        return
    if sequence & 0x80:
        if object_id in epoch.fragments:
            warnings.append(f"PGS : objet {object_id} recommencé avant sa fin (jeu {index}), assemblage abandonné.")
            epoch.fragments.pop(object_id)
            _hold(epoch, epoch.held_fragments, object_id, 0)
        if len(data) <= 11:  # en-tête sans octet de RLE : refusé par pgssubdec, entrée déjà prise
            _invalid(epoch, object_id, index, warnings, f"PGS : ODS tronqué (jeu {index}).")
            return
        length = int.from_bytes(data[4:7], "big")
        width, height = _u16(data, 7), _u16(data, 9)
        plane_w, plane_h = epoch.plane
        if not (0 < width <= min(MAX_DIMENSION, plane_w) and 0 < height <= min(MAX_DIMENSION, plane_h)):
            _invalid(epoch, object_id, index, warnings,
                     f"PGS : objet {object_id} de {width} × {height} hors du plan (jeu {index}).")
            return
        if length < 4 or len(data) - 11 > length - 4:
            _invalid(epoch, object_id, index, warnings,
                     f"PGS : longueur de l'objet {object_id} incohérente (jeu {index}).")
            return
        _hold(epoch, epoch.held_fragments, object_id, len(data) - 11 + _KEPT_OVERHEAD)
        epoch.fragments[object_id] = _Fragment(version, length - 4, width, height, bytearray(data[11:]))
    else:
        fragment = epoch.fragments.get(object_id)
        if fragment is None:
            _invalid(epoch, object_id, index, warnings, f"PGS : suite de l'objet {object_id} sans début (jeu {index}).")
            return
        if version != fragment.version:
            del fragment  # lâché avant que son débit soit rendu
            _invalid(epoch, object_id, index, warnings,
                     f"PGS : suite de l'objet {object_id} d'une autre version (jeu {index}).")
            return
        if len(fragment.rle) + len(data) - 4 > fragment.size:
            del fragment
            _invalid(epoch, object_id, index, warnings,
                     f"PGS : longueur de l'objet {object_id} incohérente (jeu {index}).")
            return
        _hold(epoch, epoch.held_fragments, object_id, epoch.held_fragments.get(object_id, 0) + len(data) - 4)
        fragment.rle.extend(data[4:])
    if sequence & 0x40 and object_id in epoch.fragments:
        fragment = epoch.fragments.pop(object_id)
        if len(fragment.rle) != fragment.size:
            del fragment
            _invalid(epoch, object_id, index, warnings,
                     f"PGS : longueur de l'objet {object_id} incohérente (jeu {index}).")
            return
        epoch.temporary(fragment.size)  # copie le temps de la conversion
        try:
            payload = bytes(fragment.rle)
            del fragment.rle[:]
        finally:
            epoch.temporary(-fragment.size)
        digest = hashlib.sha256(fragment.width.to_bytes(2, "big") + fragment.height.to_bytes(2, "big"))
        digest.update(payload)
        # L'objet assemblé remplace l'objet précédent (lâché avant que son débit soit rendu) et reprend le débit de
        # son fragment.
        previous = epoch.held_objects.pop(object_id, 0)
        epoch.objects[object_id] = PgsObject(object_id, fragment.version, fragment.width, fragment.height, payload,
                                             digest.digest()[:16], index)
        epoch.held_objects[object_id] = epoch.held_fragments.pop(object_id, 0)
        if previous:
            epoch.temporary(-previous)
        epoch.invalidated.pop(object_id, None)


#: Octets comptés en plus de chaque charge, segment, état, placement et référence gardés (objets Python autour).
_KEPT_OVERHEAD = 128
_STATE_BYTES = 512
_PLACEMENT_BYTES = 256
_REF_BYTES = 40
_REFUSED_BYTES = 128


def _ignore(_size: int) -> None:
    return None


# ── Clé de l'image présentée ────────────────────────────────────────────────────────────────────────────────────
#: Zones décodées gardées d'un jeu à l'autre (sommes de position et lignes par index), et RLE illisibles.
_ZONE_CACHE_SIZE = 1024
_MASK64 = (1 << 64) - 1

_Rect = tuple[int, int, int, int]  # x, y, largeur, hauteur dans l'objet


@dataclass
class _Zone:
    """Zone visible d'un objet à sa place dans le plan : index présents, sommes de position et lignes extrêmes de
    chacun (:func:`core.subtitles.pixel_hash.index_sums`)."""

    indices: np.ndarray
    sums: np.ndarray
    lines: np.ndarray


class _PixelKeys:
    """Empreintes des pixels montrés par chaque placement, décodées sous budget ; zones gardées (LRU) d'un jeu à
    l'autre : un objet n'est décodé qu'une fois par zone et par place, quelle que soit la palette."""

    def __init__(self, budget: DecodeBudget) -> None:
        self.budget = budget
        self.zones: BudgetCache[tuple[bytes, int, int, int, int, int, int], _Zone] = BudgetCache(
            budget, _ZONE_CACHE_SIZE, lambda zone: zone.indices.nbytes + zone.sums.nbytes + zone.lines.nbytes)
        #: RLE illisible, par objet (l'objet entier est décodé et validé avant d'en extraire une zone).
        self.errors: BudgetCache[bytes, str] = BudgetCache(budget, _ZONE_CACHE_SIZE, len)
        self.refused = 0
        self.reported: set[bytes] = set()

    def close(self) -> None:
        """Caches rendus au budget (fin de lecture)."""
        self.zones.clear()
        self.errors.clear()

    def placement(self, found: PgsObject, rect: _Rect, origin: tuple[int, int], colours: np.ndarray,
                  forced: bool) -> tuple[str, bytes, tuple[int, int] | None]:
        """Zone ``rect`` de l'objet montrée en ``origin`` du plan : ``("hidden", b"", None)`` aucun pixel opaque ;
        ``("shown", empreinte additive, lignes (haut, bas exclu) des pixels opaques)`` ; ``("error", message, None)``
        RLE illisible ; ``("refused", b"", None)`` décodage refusé par le budget."""
        error = self.errors.get(found.key)
        if error is not None:
            return "error", error.encode(), None
        key = (found.key, *rect, *origin)
        zone = self.zones.get(key)
        if zone is None:
            try:
                with self.budget.reserve(decode_rle_cost(len(found.rle), found.width, found.height)
                                         + pixel_hash.INDEX_WORK_BYTES):
                    try:
                        indices = decode_rle(found.rle, found.width, found.height)
                    except PgsDecodeError as exc:
                        self.errors.put(found.key, str(exc))
                        return "error", str(exc).encode(), None
                    x, y, width, height = rect
                    present, sums, lines = pixel_hash.index_sums(indices[y:y + height, x:x + width], *origin)
                    del indices
                    shown = np.flatnonzero(present)
                    zone = _Zone(shown.astype(np.uint8), sums[:, shown].copy(), lines[:, shown].copy())
                    del sums, lines, shown
            except BudgetExceeded:
                self.refused += 1
                return "refused", b"", None
            self.zones.put(key, zone)
        used = colours[zone.indices]
        opaque = used != 0
        if not opaque.any():
            return "hidden", b"", None
        rows = (int(zone.lines[0][opaque].min()), int(zone.lines[1][opaque].max()) + 1)
        return "shown", pixel_hash.index_contribution(zone.sums, used, forced).astype("<u8").tobytes(), rows


@dataclass
class _Snapshot:
    placements: tuple[PgsPlacement, ...]
    objects: tuple[PgsObject | None, ...]
    visible: tuple[bool, ...]
    palette: bytes | None
    dependencies: frozenset[int]
    complete: bool
    key: str
    ink_rows: tuple[int, int] | None


def _usable(plane: tuple[int, int], found: PgsObject | None,
            crop: tuple[int, int, int, int] | None) -> PgsObject | None:
    """Objet affichable dans ce plan avec ce recadrage, sinon ``None``."""
    if found is None or found.width > plane[0] or found.height > plane[1]:
        return None
    if crop is not None and (crop[2] == 0 or crop[3] == 0 or crop[0] + crop[2] > found.width
                             or crop[1] + crop[3] > found.height):
        return None
    return found


def _overlap(first: tuple[int, int, int, int], second: tuple[int, int, int, int]) -> bool:
    """Deux zones (gauche, haut, droite, bas) qui se recouvrent."""
    return first[0] < second[2] and second[0] < first[2] and first[1] < second[3] and second[1] < first[3]


def _snapshot(epoch: _Epoch, pixels: _PixelKeys, warnings: list[str], index: int) -> _Snapshot:
    """Image composée de l'époque : placements, objets utilisables, visibilité, palette, dépendances, clé, lignes des
    pixels opaques. Travail de palette (couleurs, poids des empreintes) réservé pour tout le jeu ; refusé, comme le
    décodage d'un objet : placement réputé visible, non vérifié, état incomplet."""
    plane = epoch.plane
    dependencies = {value for value in (epoch.start_set, epoch.purge_set, epoch.composition_set) if value >= 0}
    complete = not epoch.partial
    palette_entry = epoch.palettes.get(epoch.palette_id)
    palette = palette_entry[0] if palette_entry is not None else None
    if palette_entry is not None:  # jeu qui l'a admise (même sans entrée définie) et provenance de chaque entrée
        dependencies.add(epoch.palette_entries[epoch.palette_id])
        dependencies.update(value for value in palette_entry[1] if value >= 0)
    elif epoch.composition:
        complete = False
        dependencies.update(epoch.refused_palettes.get(epoch.palette_id, ()))
    placements: list[PgsPlacement] = []
    objects: list[PgsObject | None] = []
    visible: list[bool] = []
    parts: list[bytes] = []
    drawn: list[tuple[int, int, int, int]] = []  # zones des placements montrés
    ink: list[tuple[int, int]] = []  # lignes des pixels opaques de chaque placement montré
    verified = True
    with ExitStack() as held:
        colours: np.ndarray | None = None
        if palette is not None and epoch.composition:
            try:
                held.enter_context(pixels.budget.reserve(_PALETTE_WORK_BYTES))
                colours = np.frombuffer(palette, dtype="<u4").copy()  # RGBA, transparentes nulles
            except BudgetExceeded:
                colours = None
        opaque = colours is None or bool(colours.any())
        for object_id, window_id, forced, x, y, crop in epoch.composition:
            window_entry = epoch.windows.get(window_id)
            found = epoch.objects.get(object_id)
            if window_entry is not None:
                dependencies.add(window_entry[1])
            else:
                complete = False
            if found is not None:
                dependencies.add(found.set_index)
            elif object_id in epoch.invalidated:
                dependencies.add(epoch.invalidated[object_id])
            else:
                if object_id in epoch.refused_objects:
                    dependencies.update(epoch.full_table)
                    dependencies.add(epoch.refused_objects[object_id])
            usable = _usable(plane, found, crop)
            placement = PgsPlacement(object_id, window_entry[0] if window_entry is not None else None, forced, x, y,
                                     crop)
            box = _visible_box(plane, placement, usable)
            shows = False
            missing = b"?" + b"".join(value.to_bytes(2, "big") for value in (object_id, x, y)) + bytes([forced])
            if usable is None or palette is None:
                complete = False
                parts.append(missing + (usable.key if usable is not None else b""))
            elif box is not None and opaque:  # palette sans entrée opaque : rien à montrer, sans décodage
                rect = (box[0] - x + (crop[0] if crop else 0), box[1] - y + (crop[1] if crop else 0),
                        box[2] - box[0], box[3] - box[1])
                shape = b"".join(value.to_bytes(2, "big") for value in box) + bytes([forced])
                rows: tuple[int, int] | None = None
                if colours is None:
                    status, value = "refused", b""
                    pixels.refused += 1
                else:
                    status, value, rows = pixels.placement(usable, rect, (box[0], box[1]), colours, forced)
                if status == "error":
                    complete = False
                    parts.append(missing + usable.key)
                    if usable.key not in pixels.reported:
                        pixels.reported.add(usable.key)
                        warnings.append(f"PGS : objet {object_id} illisible ({value.decode()}, jeu {index}).")
                    usable = None
                elif status == "refused":  # non vérifié : réputé montré, état incomplet (ni fusionné, ni régénéré)
                    shows = True
                    complete = verified = False
                    parts.append(b"#" + shape + rect[0].to_bytes(2, "big") + rect[1].to_bytes(2, "big") + usable.key
                                 + palette)
                    drawn.append(box)
                elif status == "shown" and rows is not None:
                    shows = True
                    parts.append(b"=" + value)
                    drawn.append(box)
                    ink.append(rows)
            placements.append(placement)
            objects.append(usable)
            visible.append(shows)
    if not any(_overlap(first, second) for rank, first in enumerate(drawn) for second in drawn[rank + 1:]):
        # placements disjoints : empreintes additives sommées (image indépendante de son découpage et de l'ordre ;
        # entiers Python modulo 2⁶⁴, aucun tableau hors réservation)
        total = [0] * pixel_hash.LANES
        for part in parts:
            if part[:1] == b"=":
                for lane in range(pixel_hash.LANES):
                    total[lane] += int.from_bytes(part[1 + 8 * lane:9 + 8 * lane], "little")
        parts = sorted(part for part in parts if part[:1] != b"=")
        if any(value & _MASK64 for value in total):
            parts.insert(0, b"=" + b"".join((value & _MASK64).to_bytes(8, "little") for value in total))
    key = ""
    if parts or not complete:
        digest = hashlib.blake2b((b"!" if not complete else b"=") + plane[0].to_bytes(2, "big")
                                 + plane[1].to_bytes(2, "big"), digest_size=16)
        for part in parts:
            digest.update(len(part).to_bytes(4, "big") + part)
        key = digest.hexdigest()
    ink_rows = (min(top for top, _ in ink), max(bottom for _, bottom in ink)) if verified and ink else None
    return _Snapshot(tuple(placements), tuple(objects), tuple(visible), palette, frozenset(dependencies), complete,
                     key, ink_rows)


def _state(snapshot: _Snapshot, plane: tuple[int, int], start_ns: int, end_ns: int | None,
           display_sets: tuple[int, ...], dependencies: Iterable[int]) -> PgsScreenState:
    return PgsScreenState(start_ns, end_ns, plane, snapshot.placements, snapshot.objects, snapshot.visible,
                          snapshot.palette, display_sets, tuple(sorted(dependencies)), snapshot.complete,
                          snapshot.key, snapshot.ink_rows)


@dataclass
class _OpenState:
    snapshot: _Snapshot
    plane: tuple[int, int]
    start_ns: int
    display_sets: tuple[int, ...]
    dependencies: set[int]


def screen_states(display_sets: Iterable[PgsDisplaySet], warnings: list[str] | None = None, *,
                  budget: DecodeBudget | None = None, on_kept: Callable[[int], None] | None = None,
                  on_temporary: Callable[[int], None] | None = None, on_settle: Callable[[int], None] | None = None,
                  check: Callable[[], None] | None = None) -> list[PgsScreenState]:
    """États d'écran d'une suite de jeux (triés par instant, ordre du fichier à instant égal) ; ``budget`` : index des
    objets montrés décodés pour la clé de l'image (une fois par objet et par zone) ; ``on_kept`` : octets gardés
    (états, palettes) ; ``on_temporary`` : tampons de l'époque ; ``on_settle`` : tampon devenu gardé (objet
    affiché) ; ``check`` : annulation, à chaque jeu. Erreur : débits laissés au propriétaire de la lecture."""
    warnings = warnings if warnings is not None else []
    kept, temporary = on_kept or _ignore, on_temporary or _ignore

    def settle(size: int) -> None:
        temporary(-size)
        kept(size)

    pixels = _PixelKeys(budget or DecodeBudget())
    try:
        epoch = _Epoch(temporary=temporary, settle=on_settle or settle)
        states = _screen_states_of(display_sets, warnings, pixels, kept, check, epoch)
        epoch.objects.clear()  # lâchés avant que leurs débits soient rendus
        epoch.fragments.clear()
        _release_held(epoch)
        return states
    finally:
        pixels.close()


def _screen_states_of(display_sets: Iterable[PgsDisplaySet], warnings: list[str], pixels: _PixelKeys,
                      on_kept: Callable[[int], None], check: Callable[[], None] | None,
                      epoch: _Epoch) -> list[PgsScreenState]:
    states: list[PgsScreenState] = []
    current: _OpenState | None = None
    pending_end: int | None = None
    persisted: set[int] = set()  # objets et palettes déjà débités (vivants : gardés par un état)

    def keep(snapshot: _Snapshot, references: int) -> None:
        """Débit durable d'un état dès son ouverture : forfaits, références, objets et palette gardés pour la première
        fois (un objet de l'époque passe au débit durable avant tout remplacement)."""
        on_kept(_STATE_BYTES + _PLACEMENT_BYTES * len(snapshot.placements) + _REF_BYTES * references)
        for found in snapshot.objects:
            if found is not None and id(found) not in persisted:
                persisted.add(id(found))
                if epoch.objects.get(found.object_id) is found and found.object_id in epoch.held_objects:
                    epoch.settle(epoch.held_objects.pop(found.object_id))  # tampon de l'époque devenu durable
                else:  # déjà remplacé dans l'époque (débit rendu) : débité de nouveau
                    on_kept(len(found.rle) + _KEPT_OVERHEAD)
        if snapshot.palette is not None and id(snapshot.palette) not in persisted:
            on_kept(len(snapshot.palette) + _KEPT_OVERHEAD)
            persisted.add(id(snapshot.palette))

    def close(end_ns: int | None) -> None:
        nonlocal current
        if current is not None:
            states.append(_state(current.snapshot, current.plane, current.start_ns, end_ns, current.display_sets,
                                 current.dependencies))
            current = None

    snapshot: _Snapshot | None = None
    for display_set in sorted(display_sets, key=lambda item: (item.time_ns, item.index)):
        snapshot = None  # instantané précédent lâché : ses objets peuvent être rendus par le jeu suivant
        if check is not None:
            check()
        time_ns = display_set.time_ns
        if current is not None and pending_end is not None and pending_end < time_ns:
            close(pending_end)  # échéance atteinte avant ce jeu ; à l'instant exact, il peut encore la prolonger
            pending_end = None
        if not _apply(epoch, display_set, warnings) or not display_set.complete:
            continue  # PCS illisible, ou jeu sans END (segments appliqués, jamais présenté) : l'écran ne change pas
        snapshot = _snapshot(epoch, pixels, warnings, display_set.index)
        # Échéance de la dernière présentation acceptée : sa durée, sinon jusqu'au changement suivant.
        expires = None if display_set.duration_ns is None else time_ns + display_set.duration_ns
        if (current is not None and snapshot.complete and current.snapshot.complete
                and snapshot.key == current.snapshot.key):
            on_kept(_REF_BYTES * (1 + len(snapshot.dependencies - current.dependencies)))
            current.display_sets = (*current.display_sets, display_set.index)
            current.dependencies |= snapshot.dependencies
            pending_end = expires
            continue
        close(time_ns)
        pending_end = None
        if snapshot.key:
            if not snapshot.complete:
                warnings.append(INCOMPLETE_STATE_WARNING.format(time=f"{time_ns / 1e9:.3f} s"))
            keep(snapshot, 1 + len(snapshot.dependencies))
            current = _OpenState(snapshot, epoch.plane, time_ns, (display_set.index,), set(snapshot.dependencies))
            pending_end = expires
    close(pending_end)
    if pixels.refused:
        warnings.append(f"PGS : {pixels.refused} objet(s) montré(s) sans décodage (budget refusé) : visibilité non "
                        "vérifiée, états marqués incomplets.")
    return states


def track_from_segments(segments: Iterable[tuple[int, int | None, bytes]], warnings: list[str] | None = None, *,
                        budget: DecodeBudget | None = None, on_kept: Callable[[int], None] | None = None,
                        on_temporary: Callable[[int], None] | None = None,
                        on_settle: Callable[[int], None] | None = None,
                        check: Callable[[], None] | None = None) -> PgsTrack:
    """Piste PGS depuis des segments datés (instant ns, durée ns, segment) ; ``on_kept`` / ``on_temporary`` /
    ``on_settle`` / ``check`` : voir :func:`screen_states` (annulation vérifiée aussi à chaque segment)."""
    warnings = warnings if warnings is not None else BoundedWarnings()
    sets = _group(_checked(segments, check), warnings, on_kept)
    return _track(sets, warnings, budget, on_kept, on_temporary, on_settle, check)


def _checked(items: Iterable[_T], check: Callable[[], None] | None) -> Iterator[_T]:
    for item in items:
        if check is not None:
            check()
        yield item


def _track(sets: list[PgsDisplaySet], warnings: list[str], budget: DecodeBudget | None,
           on_kept: Callable[[int], None] | None, on_temporary: Callable[[int], None] | None,
           on_settle: Callable[[int], None] | None, check: Callable[[], None] | None) -> PgsTrack:
    states = screen_states(sets, warnings, budget=budget, on_kept=on_kept, on_temporary=on_temporary,
                           on_settle=on_settle, check=check)
    return PgsTrack(tuple(sets), tuple(states), warnings_tuple(warnings))


def track_from_blocks(blocks: Iterable[tuple[int, int | None, bytes]], *,
                      budget: DecodeBudget | None = None, on_kept: Callable[[int], None] | None = None,
                      on_temporary: Callable[[int], None] | None = None,
                      on_settle: Callable[[int], None] | None = None,
                      check: Callable[[], None] | None = None) -> PgsTrack:
    """Piste PGS depuis des blocs Matroska décodés (instant ns, ``BlockDuration`` ns, charge ; débitée par son
    lecteur) ; ``on_temporary`` : segment à cheval en attente ; segments gardés débités par :func:`_group`."""
    stream = _SegmentStream(temporary=on_temporary or _ignore)

    def segments() -> Iterator[tuple[int, int | None, bytes]]:
        for time_ns, duration_ns, payload in blocks:
            yield from stream.feed(time_ns, duration_ns, payload)
            del payload  # lâchée avant la demande du bloc suivant
        stream.close()

    warnings: list[str] = BoundedWarnings()
    track = track_from_segments(segments(), warnings, budget=budget, on_kept=on_kept, on_temporary=on_temporary,
                                on_settle=on_settle, check=check)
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
             budget: DecodeBudget | None = None, on_kept: Callable[[int], None] | None = None,
             on_temporary: Callable[[int], None] | None = None,
             on_settle: Callable[[int], None] | None = None) -> PgsTrack:
    """Piste PGS d'un fichier ``.sup`` ou d'un Matroska (piste au rang ``stream_index`` du TrackEntry, blocs décodés
    de leurs ContentEncodings ; encodage non pris en charge : refus explicite) ; ``on_kept`` : octets gardés."""
    path = Path(path)

    def check() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise SubtitleSyncError("Lecture annulée.")

    if path.suffix.lower() == ".sup":
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise PgsReadError(f"Lecture de {path.name} impossible ({exc}).") from exc
        # Fichier entier lu le temps du regroupement seulement (débit temporaire, sinon réservé sur le budget fourni) ;
        # segments gardés débités par :func:`_group`, états construits après.
        warnings: list[str] = BoundedWarnings()
        if on_temporary is not None:
            on_temporary(size)  # erreur : débit laissé au propriétaire de la lecture
        with budget.reserve(size) if budget is not None and on_temporary is None else nullcontext():
            sets = _sup_sets(path, size, warnings, on_kept, check)
        if on_temporary is not None:
            on_temporary(-size)
        return _track(sets, warnings, budget, on_kept, on_temporary, on_settle, check)
    from core.matroska.reader import MatroskaReader, read_buffer_bytes

    try:
        reader = MatroskaReader(path)
        reader.on_cluster = check
        metadata = READER_COPIES * reader.tracks_bytes()
        if on_temporary is not None:
            on_temporary(metadata)  # TrackEntry matérialisées (CodecPrivate, entrées brutes), le temps de la lecture
        tracks = reader.tracks()
    except (OSError, ValueError) as exc:
        raise PgsReadError(f"Matroska illisible ({exc}).") from exc
    if not 0 <= stream_index < len(tracks) or tracks[stream_index].codec_id != PGS_CODEC_ID:
        raise PgsReadError(f"Piste {stream_index} : pas de sous-titres PGS.")
    buffers = read_buffer_bytes(path)
    if on_temporary is not None:
        on_temporary(buffers)  # fenêtres du lecteur, rendues à l'épuisement des blocs (erreur : au propriétaire)
    track = track_from_reader(reader, tracks[stream_index], on_cluster=check, budget=budget, on_kept=on_kept,
                              on_temporary=on_temporary, on_settle=on_settle, buffers=buffers)
    if on_temporary is not None:
        on_temporary(-metadata)
    return track


def _sup_sets(path: Path, size: int, warnings: list[str], on_kept: Callable[[int], None] | None,
              check: Callable[[], None] | None) -> list[PgsDisplaySet]:
    """Jeux d'un ``.sup`` lu à sa taille annoncée (fichier modifié : refus) ; le fichier n'est plus tenu au retour."""
    try:
        with path.open("rb") as handle:
            data = handle.read(size + 1)
    except OSError as exc:
        raise PgsReadError(f"Lecture de {path.name} impossible ({exc}).") from exc
    if len(data) != size:
        raise PgsReadError(f"{path.name} modifié pendant la lecture.")
    return _group(_checked(sup_segments(data), check), warnings, on_kept)


def track_from_reader(reader: MatroskaReader, track: MatroskaTrack, *, on_cluster: Callable[[], None] | None = None,
                      budget: DecodeBudget | None = None,
                      on_kept: Callable[[int], None] | None = None,
                      on_temporary: Callable[[int], None] | None = None,
                      on_settle: Callable[[int], None] | None = None, buffers: int = 0) -> PgsTrack:
    """Piste PGS lue par ``reader`` (fichier ou flux) ; charges copiées (jamais une vue sur la lecture) ;
    ``on_kept`` / ``on_temporary`` : voir :func:`track_from_blocks` ; ``on_cluster`` : annulation. ``TrackTimestampScale``
    autre que 1 : refus (instants des blocs calculés sans elle)."""
    from core.matroska.content_encoding import ContentEncodingError, track_encodings

    if abs(track_timestamp_scale(track.raw_entry) - 1.0) > 1e-9:
        raise PgsReadError("Sous-titres PGS : TrackTimestampScale non pris en charge par la lecture native.")
    try:
        encodings = track_encodings(track)
    except ContentEncodingError as exc:
        raise PgsReadError(f"Sous-titres PGS : encodage de la piste non pris en charge ({exc}).") from exc

    temporary = on_temporary or _ignore
    reserves = BlockReserves(temporary)

    def blocks() -> Iterator[tuple[int, int | None, bytes]]:
        for block in reader.blocks(track_numbers={track.number}, on_cluster=on_cluster,
                                   before_payload=reserves.before, group_values=GROUP_DURATION_ONLY):
            if block.lace_index == 0:
                reserves.arrived()
            time_ns = block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000
            duration_ns = block.duration_ns if block.duration_ns is not None else (
                None if block.duration_ms is None else block.duration_ms * 1_000_000)
            bound = max(encodings.frame_bound(len(block.payload)), len(block.payload))
            temporary(bound)  # sortie du décodage de cette frame, avant toute décompression
            try:
                payload = bytes(encodings.decode_frame(block.payload))
            except ContentEncodingError as exc:
                raise PgsReadError(f"Sous-titres PGS : bloc illisible ({exc}).") from exc
            del block
            size = len(payload)
            temporary(size - bound)  # ramené à la charge décodée
            yield time_ns, duration_ns, payload
            del payload  # lâchée par le découpage et ici : rendue avant la demande de la frame suivante
            temporary(-size)
        reserves.close()
        if buffers:
            temporary(-buffers)  # tampons du lecteur lâchés avec lui : rendus avant la construction des états

    try:
        return track_from_blocks(blocks(), budget=budget, on_kept=on_kept, on_temporary=on_temporary,
                                 on_settle=on_settle, check=on_cluster)
    except (OSError, ValueError) as exc:
        raise PgsReadError(f"Blocs PGS illisibles ({exc}).") from exc


@dataclass(frozen=True)
class PgsComposition:
    """Composition d'un jeu présenté telle que la machine d'époque la résout, sans décodage : placements, objet de
    chacun (``None`` : absent ou inutilisable), palette (RGBA convertie, entrées d'origine), complétude."""

    plane: tuple[int, int]
    placements: tuple[PgsPlacement, ...]
    objects: tuple[PgsObject | None, ...]
    palette: bytes | None
    #: Entrées (Y, Cr, Cb, alpha) × 256 telles que définies, non définies à :data:`UNDEFINED_ENTRY`.
    palette_ycbcr: bytes | None
    #: Matrice de conversion de chaque entrée à sa définition (1 : BT.709), couleur des transparentes comprise.
    palette_bt709: bytes | None
    complete: bool


def compositions(display_sets: Iterable[PgsDisplaySet], *,
                 check: Callable[[], None] | None = None) -> Iterator[tuple[PgsDisplaySet, PgsComposition]]:
    """Composition de chaque jeu présenté, dans l'ordre (instant, rang) : machine d'époque rejouée sans décodage ni
    fusion (deux présentations de même image restent distinctes)."""
    epoch = _Epoch()
    warnings: list[str] = []
    for display_set in sorted(display_sets, key=lambda item: (item.time_ns, item.index)):
        if check is not None:
            check()
        applied = _apply(epoch, display_set, warnings)
        warnings.clear()
        if not applied or not display_set.complete:
            continue
        entry = epoch.palettes.get(epoch.palette_id)
        complete = not epoch.partial and (entry is not None or not epoch.composition)
        placements: list[PgsPlacement] = []
        objects: list[PgsObject | None] = []
        for object_id, window_id, forced, x, y, crop in epoch.composition:
            window = epoch.windows.get(window_id)
            found = _usable(epoch.plane, epoch.objects.get(object_id), crop)
            complete = complete and window is not None and found is not None
            placements.append(PgsPlacement(object_id, window[0] if window is not None else None, forced, x, y, crop))
            objects.append(found)
        yield display_set, PgsComposition(epoch.plane, tuple(placements), tuple(objects),
                                          entry[0] if entry is not None else None,
                                          entry[2] if entry is not None else None,
                                          entry[3] if entry is not None else None, complete)


class ScreenState(Protocol):
    """État d'écran d'une piste image (PGS, VobSub) tel que le lisent les répliques."""

    @property
    def start_ns(self) -> int: ...

    @property
    def end_ns(self) -> int | None: ...

    @property
    def key(self) -> str: ...

    @property
    def forced(self) -> bool: ...

    @property
    def position(self) -> str: ...

    @property
    def complete(self) -> bool: ...


def state_cues(track: PgsTrack, *, origin_ns: int = 0, track_key: str = "",
               observation_end_ms: float | None = None) -> list[SubtitleCue]:
    """États d'écran → répliques sur l'axe source (ms) : :func:`screen_state_cues`."""
    return screen_state_cues(track.states, origin_ns=origin_ns, track_key=track_key,
                             observation_end_ms=observation_end_ms)


def screen_state_cues(states: Iterable[ScreenState], *, origin_ns: int = 0, track_key: str = "",
                      observation_end_ms: float | None = None) -> list[SubtitleCue]:
    """États d'écran → répliques sur l'axe source (ms), texte vide, ``image`` = clé de l'état. Fin d'observation
    finie d'un état ouvert : ``observation_end_ms`` (durée de la piste ou du média, sur l'axe source) si elle suit son
    début, sinon début + 5 s ; l'état lui-même reste ouvert."""
    cues: list[SubtitleCue] = []
    for rank, state in enumerate(states):
        start_ms = to_source_axis(state.start_ns, origin_ns)
        if state.end_ns is not None:
            stop_ms = to_source_axis(state.end_ns, origin_ns)
        elif observation_end_ms is not None and math.isfinite(observation_end_ms) and observation_end_ms > start_ms:
            stop_ms = observation_end_ms
        else:
            stop_ms = start_ms + LAST_CUE_DEFAULT_MS
        cues.append(SubtitleCue(start_ms, stop_ms, cue_id=(track_key, rank), position=state.position,
                                forced=state.forced, image=state.key, complete=state.complete))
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
    """Palette (Y, Cr, Cb, alpha) × 256 à plage limitée (1 024 octets exactement, sinon ``ValueError``) → RGBA 8 bits,
    arithmétique de ``pgssubdec`` ; BT.709 au-delà de 576 lignes (ou hauteur inconnue), BT.601 sinon ; entrée
    transparente : (0, 0, 0, 0)."""
    if len(entries) != 1024:
        raise ValueError(f"palette de {len(entries)} octets, 1 024 attendus (256 entrées Y, Cr, Cb, alpha)")
    bt709 = not 0 < plane_height <= 576
    converted = b"".join(entry_rgba(entries[offset], entries[offset + 1], entries[offset + 2], entries[offset + 3],
                                    bt709) for offset in range(0, 1024, 4))
    return np.frombuffer(converted, dtype=np.uint8).reshape(256, 4).copy()


def entry_rgba(luma: int, cr: int, cb: int, alpha: int, bt709: bool) -> bytes:
    """Entrée (Y, Cr, Cb, alpha) → RGBA en entiers (``YUV_TO_RGB1_CCIR[_BT709]`` + ``YUV_TO_RGB2_CCIR``, décalage
    arithmétique comme en C) ; transparente : noir transparent."""
    if not alpha:
        return bytes(4)
    red, green_cb, green_cr, blue = _BT709 if bt709 else _BT601
    base = _LUMA[luma] + 1024 * (1 << _SCALEBITS)
    return bytes((_CROP[(base + red[cr]) >> _SCALEBITS], _CROP[(base + green_cb[cb] + green_cr[cr]) >> _SCALEBITS],
                  _CROP[(base + blue[cb]) >> _SCALEBITS], alpha))


def entry_ycbcr(rgba: bytes, bt709: bool) -> tuple[bytes, bool]:
    """Entrée (Y, Cr, Cb, alpha) qui redonne ``rgba`` par :func:`entry_rgba` : exacte si elle existe (recherche sur
    toutes les valeurs, écrêtage compris), sinon la plus proche du voisinage de l'inverse ; ``True`` si exacte."""
    red, green, blue, alpha = rgba
    if not alpha:
        return UNDEFINED_ENTRY, red == green == blue == 0
    kr, kb = (0.2126, 0.0722) if bt709 else (0.299, 0.114)
    luma = kr * red + (1 - kr - kb) * green + kb * blue
    centre = (16 + 219 * luma / 255, 128 + 224 * (red - luma) / (2 * (1 - kr)) / 255,
              128 + 224 * (blue - luma) / (2 * (1 - kb)) / 255)
    red_cr, green_cb, green_cr, blue_cb = (np.array(table, dtype=np.int64) for table in (_BT709 if bt709 else _BT601))
    crop = np.frombuffer(_CROP, dtype=np.uint8)
    values = np.arange(256)
    for code in sorted(range(256), key=lambda value: abs(value - centre[0])):
        base = _LUMA[code] + 1024 * (1 << _SCALEBITS)
        crs = values[crop[(base + red_cr) >> _SCALEBITS] == red]
        cbs = values[crop[(base + blue_cb) >> _SCALEBITS] == blue]
        if not len(crs) or not len(cbs):
            continue
        greens = crop[(base + green_cb[cbs][None, :] + green_cr[crs][:, None]) >> _SCALEBITS] == green
        if greens.any():
            rows, columns = np.nonzero(greens)
            best = int(np.argmin(np.abs(crs[rows] - centre[1]) + np.abs(cbs[columns] - centre[2])))
            return bytes((code, int(crs[rows[best]]), int(cbs[columns[best]]), alpha)), True
    nearest, error = bytes(4), math.inf
    for dy in range(-2, 3):
        for dr in range(-2, 3):
            for db in range(-2, 3):
                code, cr, cb = (min(255, max(0, round(base) + delta)) for base, delta in zip(centre, (dy, dr, db)))
                found = entry_rgba(code, cr, cb, alpha, bt709)
                gap = sum((first - second) ** 2 for first, second in zip(found[:3], rgba[:3]))
                if gap < error:
                    nearest, error = bytes((code, cr, cb, alpha)), gap
    return nearest, False


@contextmanager
def rendered(state: PgsScreenState, *, budget: DecodeBudget | None = None) -> Iterator[RenderedState]:
    """Image RGBA de la zone visible, chaque tampon réservé sur ``budget`` avant allocation ; objet refusé : écarté
    avec avertissement (image partielle, sans empreinte) ; image refusée : ``rgba`` ``None``."""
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
        table = np.frombuffer(state.palette, dtype=np.uint8).reshape(256, 4)  # RGBA converti à la définition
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
    """Empreinte de l'image de l'état (rendu et calcul sous le même budget, image libérée aussitôt) ; ``None`` pour un
    état incomplet (son rendu reste possible, pour l'aperçu), si rien n'est rendu ou si le rendu est partiel (objet
    refusé par le budget ou illisible)."""
    if not state.complete:
        return None
    budget = budget or DecodeBudget()
    with rendered(state, budget=budget) as image:
        if image.rgba is None or image.warnings:
            return None
        return image_signature(image.rgba, image.x, image.y, state.plane, budget=budget)


__all__ = [
    "INCOMPLETE_STATE_WARNING", "MAX_COMPOSITION_OBJECTS", "MAX_DIMENSION", "MAX_EPOCH_OBJECTS", "MAX_EPOCH_PALETTES",
    "PGS_CODEC_ID", "PgsComposition", "PgsDisplaySet", "PgsObject", "PgsPlacement", "PgsReadError", "PgsScreenState",
    "PgsTrack", "RenderedState", "ScreenState", "UNDEFINED_ENTRY", "compositions", "entry_rgba", "entry_ycbcr",
    "palette_rgba", "pcs_readable", "read_pgs", "rendered", "screen_state_cues", "screen_states", "state_cues",
    "state_signature", "sup_segments", "track_from_blocks", "track_from_segments",
]
