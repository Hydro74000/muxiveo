"""Recalage d'une piste PGS sous une calibration : chaque époque recopiée à l'identique (instants translatés) jusqu'au
premier jeu que la recopie ne reproduit pas ; chaque présentation suivante régénérée en jeux autonomes (un par morceau)
suivis d'un effacement."""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field

from core.bluray_p7.pgs import END, EPOCH_START, ODS, PCS, PDS, WDS
from core.workflows.sync_calibration import SyncCalibration

from .cues import SubtitleSyncError, to_source_axis
from .pgs import (
    MAX_COMPOSITION_OBJECTS, PgsComposition, PgsDisplaySet, PgsObject, PgsScreenState, PgsTrack, compositions,
    entry_rgba, entry_ycbcr, pcs_readable,
)

#: Grille des instants écrits (Matroska à 1 ms) : morceaux qui s'y annulent écartés, effacement confondu omis.
DEFAULT_GRID_NS = 1_000_000
#: Écart toléré entre la recopie et la projection (arrondis de la calibration en ms flottantes).
_TOLERANCE_NS = 1
#: Charge maximale d'un segment (taille sur 16 bits) : fragments d'ODS.
_SEGMENT_MAX = 0xFFFF
_FIRST_ODS_HEADER = 11
_NEXT_ODS_HEADER = 4


class PgsRetimeError(SubtitleSyncError):
    """Piste PGS impossible à recaler sans perte (composition incomplète à régénérer)."""


_Window = tuple[int, int, int, int, int]  # identifiant, x, y, largeur, hauteur
_Order = tuple[int, int]  # rang source, puis rang parmi les jeux générés pour lui


@dataclass(eq=False)
class RetimedDisplaySet:
    """Jeu de la piste recalée : instant et ``BlockDuration`` (ns, axe de sortie) ; segments PCS … END construits
    à la demande (recopie : octets d'origine ; jeu régénéré ou effacement : numéro de composition attribué)."""

    time_ns: int
    duration_ns: int | None
    source: PgsDisplaySet | None = None
    composition: PgsComposition | None = None
    #: Jeu régénéré : entrées (Y, Cr, Cb, alpha) × 256 écrites dans son PDS.
    palette: bytes | None = None
    #: Jeu régénéré ou effacement : fenêtres écrites (effacement : fenêtres actives de la composition effacée).
    windows: tuple[_Window, ...] = ()
    plane: tuple[int, int] = (0, 0)
    frame_rate: int = 0x10
    composition_number: int = 0
    _window_ids: tuple[int, ...] = field(default=(), repr=False)

    @property
    def copied(self) -> bool:
        return self.source is not None

    @property
    def presents(self) -> bool:
        """Jeu présenté (image ou écran vide) : complet, PCS lisible ; jeu généré toujours."""
        return self.source is None or _presents(self.source)

    def segments(self) -> tuple[bytes, ...]:
        if self.source is not None:
            return self.source.segments
        if self.composition is not None:
            return _composition_segments(self)
        return _clear_segments(self)

    def payload(self) -> bytes:
        return b"".join(self.segments())


@dataclass(frozen=True)
class PgsRetime:
    """Piste recalée : jeux triés par instant ; états recopiés, régénérés, sans image en sortie."""

    display_sets: tuple[RetimedDisplaySet, ...]
    copied_states: int
    regenerated_states: int
    removed_states: int
    warnings: tuple[str, ...] = ()


@dataclass
class _End:
    """Fin à reproduire après ``after`` : effacement écrit si aucun jeu présenté ne tombe à cet instant."""

    time_ns: int
    after: RetimedDisplaySet
    order: _Order
    plane: tuple[int, int]
    frame_rate: int
    window_ids: tuple[int, ...]


def retime_pgs(track: PgsTrack, calibration: SyncCalibration, *, origin_ns: int = 0,
               grid_ns: int = DEFAULT_GRID_NS) -> PgsRetime:
    """Piste PGS (instants bruts, origine ``origin_ns`` retirée pour l'axe source) → jeux sur l'axe de sortie de
    ``calibration``. Composition incomplète à régénérer : :class:`PgsRetimeError`."""
    return _Retimer(track, calibration, origin_ns, grid_ns).run()


class _Retimer:
    def __init__(self, track: PgsTrack, calibration: SyncCalibration, origin_ns: int, grid_ns: int) -> None:
        self.track = track
        self.calibration = calibration
        self.origin_ns = origin_ns
        self.grid_ns = grid_ns
        cadence = calibration.cadence_mismatch
        self.copy_allowed = (cadence.time_stretch_ratio if cadence else 1.0) == 1.0
        self.items: list[tuple[int, _Order, RetimedDisplaySet]] = []
        self.ends: list[_End] = []
        self.warnings: list[str] = []
        self.palettes: dict[tuple[int, int, bool], bytes] = {}
        self.regenerated: set[int] = set()  # états B2 dont une présentation a été régénérée

    # ── Projection ──────────────────────────────────────────────────────────────────────────────────────────────
    def _cell(self, time_ns: int) -> int:
        return (time_ns + self.grid_ns // 2) // self.grid_ns

    def _pieces(self, start_ns: int, end_ns: int | None) -> list[tuple[int, int | None, int]]:
        """Morceaux de sortie (début, fin ou ``None`` si ouverte, début source), en ns."""
        end_ms = math.inf if end_ns is None else to_source_axis(end_ns, self.origin_ns)
        return [(_ns(a), None if math.isinf(b) else _ns(b), _ns(source))
                for a, b, source in self.calibration.source_intervals(to_source_axis(start_ns, self.origin_ns),
                                                                      end_ms)]

    def _point(self, time_ns: int) -> int | None:
        """Instant de sortie d'un instant source joué tel quel (ni coupé, ni écrêté), sinon ``None``."""
        source = time_ns - self.origin_ns
        for start, _end, origin in self._pieces(time_ns, time_ns + 1_000):
            return start if abs(origin - source) <= _TOLERANCE_NS else None
        return None

    def _copyable(self, state: PgsScreenState) -> bool:
        """État reproduit par la recopie : un morceau non écrêté de même durée (ouvert ↔ ouvert), chacun de ses
        jeux joué tel quel avec le même décalage."""
        pieces = self._pieces(state.start_ns, state.end_ns)
        if len(pieces) != 1 or abs(pieces[0][2] - (state.start_ns - self.origin_ns)) > _TOLERANCE_NS:
            return False
        start, end, _origin = pieces[0]
        if (end is None) != (state.end_ns is None):
            return False
        if end is not None and state.end_ns is not None and abs(
                (end - start) - (state.end_ns - state.start_ns)) > _TOLERANCE_NS:
            return False
        shift = start - (state.start_ns - self.origin_ns)
        for index in state.display_sets:
            out = self._point(self.by_index[index].time_ns)
            if out is None or abs(out - (self.by_index[index].time_ns - self.origin_ns) - shift) > _TOLERANCE_NS:
                return False
        return True

    # ── Parcours ────────────────────────────────────────────────────────────────────────────────────────────────
    def run(self) -> PgsRetime:
        order = sorted(self.track.display_sets, key=lambda item: (item.time_ns, item.index))
        self.order = order
        self.rank = {item.index: rank for rank, item in enumerate(order)}
        self.by_index = {item.index: item for item in order}
        self.opening = {state.display_sets[0]: state for state in self.track.states}
        self.state_of = {index: state for state in self.track.states for index in state.display_sets}
        self.presenting = [rank for rank, item in enumerate(order) if _presents(item)]
        # Instants où un jeu présenté termine l'état en cours (sinon : fin par sa BlockDuration).
        self.presented = {order[rank].time_ns for rank in self.presenting}
        groups = self._groups(order)
        counts = [self._prefix(sets) for sets in groups]
        self._settle(groups, counts)
        copied = {item.index for sets, count in zip(groups, counts) for item in sets[:count]}
        shots = {item.index: composition for item, composition in compositions(order)
                 if item.index not in copied}
        for sets, count in zip(groups, counts):
            self._group(sets, count, shots)
        return self._finish(copied)

    def _groups(self, order: list[PgsDisplaySet]) -> list[list[PgsDisplaySet]]:
        """Groupes d'époque : coupés à chaque début d'époque lisible qui ne tombe pas entre le premier et le dernier
        jeu d'un état (B2 fusionne une même image à travers un début d'époque)."""
        covered = [0] * (len(order) + 1)
        for state in self.track.states:
            first, last = self.rank[state.display_sets[0]], self.rank[state.display_sets[-1]]
            if last > first:
                covered[first + 1] += 1
                covered[last + 1] -= 1
        groups: list[list[PgsDisplaySet]] = []
        inside = 0
        for rank, display_set in enumerate(order):
            inside += covered[rank]
            if not groups or (not inside and pcs_readable(display_set)
                              and display_set.composition_state & EPOCH_START):
                groups.append([])
            groups[-1].append(display_set)
        return groups

    def _prefix(self, sets: list[PgsDisplaySet]) -> int:
        """Jeux de tête joués tels quels dont chaque état ouvert est reproduit en entier par la recopie."""
        if not self.copy_allowed:
            return 0
        count = 0
        for display_set in sets:
            if self._point(display_set.time_ns) is None:
                break
            state = self.opening.get(display_set.index)
            if state is not None and not _zero(state) and not self._copyable(state):
                break
            count += 1
        for position, display_set in enumerate(sets[:count]):  # état engagé : tous ses jeux dans le préfixe
            state = self.opening.get(display_set.index)
            if state is not None and any(self.rank[index] > self.rank[sets[count - 1].index]
                                         for index in state.display_sets):
                return position
        return count

    def _settle(self, groups: list[list[PgsDisplaySet]], counts: list[int]) -> None:
        """État de durée nulle recopié seulement si son remplaçant (jeu présenté suivant, toute époque) l'est aussi ;
        sinon le préfixe de son groupe est coupé avant lui (parcours à rebours : chaînes comprises)."""
        where = {item.index: (number, position) for number, sets in enumerate(groups)
                 for position, item in enumerate(sets)}
        for state in sorted((state for state in self.track.states if _zero(state)),
                            key=lambda state: self.rank[state.display_sets[0]], reverse=True):
            number, position = where[state.display_sets[0]]
            if position >= counts[number]:
                continue
            following = bisect.bisect_right(self.presenting, self.rank[state.display_sets[-1]])
            replacer = self.order[self.presenting[following]] if following < len(self.presenting) else None
            if replacer is None or where[replacer.index][1] >= counts[where[replacer.index][0]]:
                counts[number] = position

    def _add(self, order: _Order, item: RetimedDisplaySet) -> RetimedDisplaySet:
        self.items.append((item.time_ns, order, item))
        return item

    def _group(self, sets: list[PgsDisplaySet], count: int, shots: dict[int, PgsComposition]) -> None:
        """Préfixe reproduit à l'identique (ordre source, rien de retiré, instants translatés, durées d'origine) :
        ressources, fusions et jeux transparents comme dans la source ; présentations suivantes régénérées."""
        emitted: dict[int, RetimedDisplaySet] = {}
        for display_set in sets[:count]:
            out = self._point(display_set.time_ns)
            assert out is not None
            emitted[display_set.index] = self._add(
                (self.rank[display_set.index], 0), RetimedDisplaySet(out, display_set.duration_ns, source=display_set))
        for display_set in sets[:count]:
            state = self.opening.get(display_set.index)
            if state is not None and not _zero(state) and state.end_ns in self.presented:
                closing = self.by_index[state.display_sets[-1]]  # fin due à un jeu : reproduite par un jeu
                end = state.end_ns + emitted[display_set.index].time_ns - state.start_ns
                self.ends.append(_End(end, emitted[closing.index], (self.rank[closing.index], 1), state.plane,
                                      _frame_rate(closing), _composition_windows(closing)))
        for display_set in sets[count:]:
            shot = shots.get(display_set.index)
            if shot is not None and shot.placements:  # composition vide : effacement porté par les morceaux
                self._regenerate(display_set, shot)

    def _presentation_end(self, display_set: PgsDisplaySet) -> int | None:
        """Fin d'une présentation : jeu présenté suivant, ou sa BlockDuration si elle expire avant (machine B2)."""
        following = bisect.bisect_right(self.presenting, self.rank[display_set.index])
        upcoming = self.order[self.presenting[following]].time_ns if following < len(self.presenting) else None
        if display_set.duration_ns is not None:
            expiry = display_set.time_ns + display_set.duration_ns
            if upcoming is None or expiry < upcoming:
                return expiry
        return upcoming

    def _regenerate(self, display_set: PgsDisplaySet, shot: PgsComposition) -> None:
        pieces = [piece for piece in self._pieces(display_set.time_ns, self._presentation_end(display_set))
                  if piece[1] is None or self._cell(piece[1]) > self._cell(piece[0])]
        if not pieces:
            return
        if not shot.complete:
            raise PgsRetimeError(
                f"PGS : image incomplète à {to_source_axis(display_set.time_ns, self.origin_ns) / 1000:.3f} s, "
                "impossible à recaler sans perte (coupe, cadence, écrêtage ou ressource perdue).")
        state = self.state_of.get(display_set.index)
        if state is not None:
            self.regenerated.add(id(state))
        rank = self.rank[display_set.index]
        frame_rate = _frame_rate(display_set)
        palette = self._palette(shot, display_set.time_ns)
        windows = _composition_rects(shot)
        for number, (start, end, _source) in enumerate(pieces):
            item = self._add((rank, 2 + 2 * number), RetimedDisplaySet(
                start, None if end is None else end - start, composition=shot, palette=palette, windows=windows,
                plane=shot.plane, frame_rate=frame_rate))
            if end is not None:
                self.ends.append(_End(end, item, (rank, 3 + 2 * number), shot.plane, frame_rate,
                                      tuple(window[0] for window in windows)))

    def _palette(self, shot: PgsComposition, time_ns: int) -> bytes:
        """Entrées du PDS régénéré : celles d'origine, réencodées si la matrice du plan régénéré ne redonne pas les
        couleurs de la composition (entrée définie sous une autre hauteur de plan)."""
        assert shot.palette is not None and shot.palette_ycbcr is not None
        bt709 = not 0 < shot.plane[1] <= 576
        key = (id(shot.palette_ycbcr), id(shot.palette), bt709)
        cached = self.palettes.get(key)
        if cached is not None:
            return cached
        raw = bytearray(shot.palette_ycbcr)
        lossy = False
        for entry in range(256):
            target = shot.palette[4 * entry:4 * entry + 4]
            luma, cr, cb, alpha = raw[4 * entry:4 * entry + 4]
            if entry_rgba(luma, cr, cb, alpha, bt709) != target:
                found, exact = entry_ycbcr(target, bt709)
                raw[4 * entry:4 * entry + 4] = found
                lossy |= not exact
        if lossy:
            self.warnings.append(
                f"PGS : couleurs de l'image à {to_source_axis(time_ns, self.origin_ns) / 1000:.3f} s approchées "
                "(palette définie sous une autre hauteur de plan, sans équivalent exact).")
        self.palettes[key] = bytes(raw)
        return self.palettes[key]

    # ── Fin ─────────────────────────────────────────────────────────────────────────────────────────────────────
    def _finish(self, copied: set[int]) -> PgsRetime:
        self.items.sort(key=lambda entry: (entry[0], entry[1]))
        items = [item for _time, _order, item in self.items]
        position = {id(item): rank for rank, item in enumerate(items)}
        following: list[int | None] = [None] * len(items)
        upcoming: int | None = None
        for rank in range(len(items) - 1, -1, -1):
            following[rank] = upcoming
            if items[rank].presents:
                upcoming = items[rank].time_ns
        for end in self.ends:
            after = following[position[id(end.after)]]
            if after is None or self._cell(after) > self._cell(end.time_ns):
                self.items.append((end.time_ns, end.order, RetimedDisplaySet(
                    end.time_ns, None, plane=end.plane, frame_rate=end.frame_rate, _window_ids=end.window_ids)))
        self.items.sort(key=lambda entry: (entry[0], entry[1]))
        items = [item for _time, _order, item in self.items]
        _resolve_windows(items)
        _number(items)
        counts = [0, 0, 0]  # recopiés, régénérés, sans image
        for state in self.track.states:
            if _zero(state):
                counts[2] += 1
            elif state.display_sets[0] in copied:
                counts[0] += 1
            else:
                counts[1 if id(state) in self.regenerated else 2] += 1
        return PgsRetime(tuple(items), counts[0], counts[1], counts[2], tuple(self.warnings))


def _presents(display_set: PgsDisplaySet) -> bool:
    return display_set.complete and pcs_readable(display_set)


def _zero(state: PgsScreenState | None) -> bool:
    return state is not None and state.end_ns == state.start_ns


def _resolve_windows(items: list[RetimedDisplaySet]) -> None:
    """Fenêtres de chaque effacement écrit : rectangles actifs dans la sortie à son instant (table de l'époque
    écrite, comme la machine d'époque), pour les seules fenêtres de la composition qu'il efface."""
    table: dict[int, tuple[int, int, int, int]] = {}
    for item in items:
        if item.source is not None:
            if pcs_readable(item.source):
                if item.source.composition_state & EPOCH_START:
                    table = {}
                table.update(_windows_of(item.source))
        elif item.composition is not None:
            table = {key: (x, y, w, h) for key, x, y, w, h in item.windows}
        else:
            item.windows = tuple((key, *table[key]) for key in item._window_ids if key in table)


def _number(items: list[RetimedDisplaySet]) -> None:
    """Numéros de composition des jeux générés : distincts du jeu précédent et du jeu recopié suivant."""
    following: list[int | None] = []
    upcoming: int | None = None
    for item in reversed(items):
        following.append(upcoming)
        if item.source is not None:
            upcoming = _composition_number(item.source)
    following.reverse()
    previous = 0
    for item, after in zip(items, following):
        if item.source is not None:
            previous = _composition_number(item.source)
            continue
        value = (previous + 1) & 0xFFFF
        if value == after:
            value = (value + 1) & 0xFFFF
        item.composition_number = previous = value


def _ns(value_ms: float) -> int:
    return math.floor(value_ms * 1_000_000 + 0.5)


def _composition_number(display_set: PgsDisplaySet) -> int:
    pcs = display_set.segments[0]
    return int.from_bytes(pcs[8:10], "big") if len(pcs) >= 10 else 0


def _frame_rate(display_set: PgsDisplaySet) -> int:
    pcs = display_set.segments[0]
    return pcs[7] if len(pcs) > 7 else 0x10


def _composition_windows(display_set: PgsDisplaySet) -> tuple[int, ...]:
    """Fenêtres citées par la composition d'un PCS (objets lus comme la machine d'époque)."""
    pcs = display_set.segments[0][3:]
    ids: list[int] = []
    position = 11
    for _ in range(min(pcs[10], MAX_COMPOSITION_OBJECTS) if len(pcs) > 10 else 0):
        if position + 8 > len(pcs):
            break
        ids.append(pcs[position + 2])
        position += 16 if pcs[position + 3] & 0x80 else 8
    return tuple(dict.fromkeys(ids))


def _windows_of(display_set: PgsDisplaySet) -> dict[int, tuple[int, int, int, int]]:
    """Fenêtres définies par les WDS d'un jeu (WDS mal formé : ignoré, comme la machine d'époque)."""
    windows: dict[int, tuple[int, int, int, int]] = {}
    for segment in display_set.segments[1:]:
        data = segment[3:]
        if segment[0] != WDS or not data or len(data) < 1 + 9 * data[0]:
            continue
        for rank in range(data[0]):
            base = 1 + 9 * rank
            x, y, w, h = (int.from_bytes(data[offset:offset + 2], "big") for offset in range(base + 1, base + 9, 2))
            windows[data[base]] = (x, y, w, h)
    return windows


def _composition_rects(shot: PgsComposition) -> tuple[_Window, ...]:
    """Fenêtres du jeu régénéré : une par rectangle distinct des placements, numérotées dans l'ordre."""
    rects: list[tuple[int, int, int, int]] = []
    for placement in shot.placements:
        if placement.window is not None and placement.window not in rects:
            rects.append(placement.window)
    return tuple((rank, *rect) for rank, rect in enumerate(rects))


def _segment(kind: int, data: bytes) -> bytes:
    return bytes([kind]) + len(data).to_bytes(2, "big") + data


def _u16(*values: int) -> bytes:
    return b"".join(value.to_bytes(2, "big") for value in values)


def _pcs(item: RetimedDisplaySet, state: int, composition: bytes, count: int) -> bytes:
    return _segment(PCS, _u16(*item.plane) + bytes([item.frame_rate]) + _u16(item.composition_number)
                    + bytes([state, 0, 0, count]) + composition)


def _wds(windows: tuple[_Window, ...]) -> bytes:
    return _segment(WDS, bytes([len(windows)]) + b"".join(bytes([key]) + _u16(x, y, w, h)
                                                          for key, x, y, w, h in windows))


def _clear_segments(item: RetimedDisplaySet) -> tuple[bytes, ...]:
    """Effacement : PCS normal sans objet, fenêtres actives de la composition effacée, END."""
    segments = [_pcs(item, 0, b"", 0)]
    if item.windows:
        segments.append(_wds(item.windows))
    return (*segments, _segment(END, b""))


def _composition_segments(item: RetimedDisplaySet) -> tuple[bytes, ...]:
    """Composition complète en jeu autonome : PCS début d'époque (tous ses placements : ``pgssubdec`` dessine
    l'objet entier, même hors fenêtre ou recadrage), WDS, PDS (256 entrées), ODS fragmentés, END."""
    shot = item.composition
    assert shot is not None and item.palette is not None
    window_ids = {(x, y, w, h): key for key, x, y, w, h in item.windows}
    composition = b""
    objects: dict[int, PgsObject] = {}
    for placement, found in zip(shot.placements, shot.objects):
        assert found is not None and placement.window is not None
        flags = (0x80 if placement.crop is not None else 0) | (0x40 if placement.forced else 0)
        composition += _u16(found.object_id) + bytes([window_ids[placement.window], flags]) + _u16(placement.x,
                                                                                                    placement.y)
        if placement.crop is not None:
            composition += _u16(*placement.crop)
        objects.setdefault(found.object_id, found)
    entries = b"".join(bytes([entry]) + item.palette[4 * entry:4 * entry + 4] for entry in range(256))
    segments = [_pcs(item, EPOCH_START, composition, len(shot.placements)), _wds(item.windows),
                _segment(PDS, bytes([0, 0]) + entries)]
    for found in objects.values():
        segments.extend(_ods(found.object_id, found.width, found.height, found.rle))
    segments.append(_segment(END, b""))
    return tuple(segments)


def _ods(object_id: int, width: int, height: int, rle: bytes) -> list[bytes]:
    """ODS d'un objet fragmenté à la taille maximale d'un segment (premier 0x80, dernier 0x40)."""
    first = _SEGMENT_MAX - _FIRST_ODS_HEADER
    chunks = [rle[:first]] + [rle[offset:offset + _SEGMENT_MAX - _NEXT_ODS_HEADER]
                              for offset in range(first, len(rle), _SEGMENT_MAX - _NEXT_ODS_HEADER)]
    out = []
    for rank, chunk in enumerate(chunks):
        sequence = (0x80 if rank == 0 else 0) | (0x40 if rank == len(chunks) - 1 else 0)
        header = _u16(object_id) + bytes([0, sequence])
        if rank == 0:
            header += (len(rle) + 4).to_bytes(3, "big") + _u16(width, height)
        out.append(_segment(ODS, header + chunk))
    return out


__all__ = ["DEFAULT_GRID_NS", "PgsRetime", "PgsRetimeError", "RetimedDisplaySet", "retime_pgs"]
