"""Recalage d'une piste PGS sous une calibration : chaque époque recopiée à l'identique (instants translatés) jusqu'au
premier jeu que la recopie ne reproduit pas, la suite de l'époque régénérée en jeux autonomes suivis d'un effacement."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from core.bluray_p7.pgs import END, EPOCH_START, ODS, PCS, PDS, WDS
from core.workflows.sync_calibration import SyncCalibration

from .cues import SubtitleSyncError, to_source_axis
from .pgs import (
    MAX_COMPOSITION_OBJECTS, PgsDisplaySet, PgsObject, PgsPlacement, PgsScreenState, PgsTrack, entry_rgba,
    pcs_readable,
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
    """Piste PGS impossible à recaler sans perte (état incomplet à régénérer)."""


_Window = tuple[int, int, int, int, int]  # identifiant, x, y, largeur, hauteur
_Order = tuple[int, int]  # rang source, puis rang parmi les jeux générés pour lui


@dataclass(eq=False)
class RetimedDisplaySet:
    """Jeu de la piste recalée : instant et ``BlockDuration`` (ns, axe de sortie) ; segments PCS … END construits
    à la demande (recopie : octets d'origine ; jeu régénéré ou effacement : numéro de composition attribué)."""

    time_ns: int
    duration_ns: int | None
    source: PgsDisplaySet | None = None
    state: PgsScreenState | None = None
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
        return self.source is None or (self.source.complete and pcs_readable(self.source))

    def segments(self) -> tuple[bytes, ...]:
        if self.source is not None:
            return self.source.segments
        if self.state is not None:
            return _state_segments(self)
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
    """Fin d'état à reproduire après ``after`` : effacement écrit si aucun jeu présenté ne tombe à cet instant."""

    time_ns: int
    after: RetimedDisplaySet
    order: _Order
    plane: tuple[int, int]
    frame_rate: int
    window_ids: tuple[int, ...]


def retime_pgs(track: PgsTrack, calibration: SyncCalibration, *, origin_ns: int = 0,
               grid_ns: int = DEFAULT_GRID_NS) -> PgsRetime:
    """Piste PGS (instants bruts, origine ``origin_ns`` retirée pour l'axe source) → jeux sur l'axe de sortie de
    ``calibration``. État incomplet à régénérer : :class:`PgsRetimeError`."""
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
        self.counts = [0, 0, 0]  # recopiés, régénérés, sans image
        self.palettes: dict[tuple[int, bool], bytes] = {}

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

    def _single(self, state: PgsScreenState) -> tuple[int, int | None] | None:
        """Morceau unique, non écrêté, de même durée (ouvert ↔ ouvert), sinon ``None``."""
        pieces = self._pieces(state.start_ns, state.end_ns)
        if len(pieces) != 1 or abs(pieces[0][2] - (state.start_ns - self.origin_ns)) > _TOLERANCE_NS:
            return None
        start, end, _origin = pieces[0]
        if (end is None) != (state.end_ns is None):
            return None
        if end is not None and state.end_ns is not None and abs(
                (end - start) - (state.end_ns - state.start_ns)) > _TOLERANCE_NS:
            return None
        return start, end

    # ── Parcours ────────────────────────────────────────────────────────────────────────────────────────────────
    def run(self) -> PgsRetime:
        order = sorted(self.track.display_sets, key=lambda item: (item.time_ns, item.index))
        self.rank = {item.index: rank for rank, item in enumerate(order)}
        self.by_index = {item.index: item for item in order}
        self.opening = {state.display_sets[0]: state for state in self.track.states}
        self.state_of = {index: state for state in self.track.states for index in state.display_sets}
        members = {index for state in self.track.states for index in state.display_sets[1:]}
        # Instants où un jeu présenté termine l'état en cours (sinon : fin par sa BlockDuration).
        self.presented = {item.time_ns for item in order if item.complete and pcs_readable(item)}
        epochs: list[list[PgsDisplaySet]] = []
        for display_set in order:  # début d'époque qui prolonge un état (même image) : même groupe
            if not epochs or (pcs_readable(display_set) and display_set.composition_state & EPOCH_START
                              and display_set.index not in members):
                epochs.append([])
            epochs[-1].append(display_set)
        counts = [self._prefix(sets) for sets in epochs]
        follower_copied = False  # jeu qui suit l'époque (début de la suivante) recopié
        for rank in range(len(epochs) - 1, -1, -1):
            if counts[rank] < len(epochs[rank]) or not follower_copied:
                counts[rank] = self._trim(epochs[rank], counts[rank])
            follower_copied = counts[rank] > 0
        for sets, count in zip(epochs, counts):
            self._epoch(sets, count)
        return self._finish()

    def _add(self, order: _Order, item: RetimedDisplaySet) -> RetimedDisplaySet:
        self.items.append((item.time_ns, order, item))
        return item

    def _epoch(self, sets: list[PgsDisplaySet], count: int) -> None:
        """Préfixe de l'époque reproduit à l'identique (rien de retiré, ordre gardé, instants translatés, durées
        d'origine) : ressources de chaque jeu recopié actives comme dans la source ; suite régénérée."""
        emitted: dict[int, RetimedDisplaySet] = {}
        for display_set in sets[:count]:
            out = self._point(display_set.time_ns)
            assert out is not None
            emitted[display_set.index] = self._add(
                (self.rank[display_set.index], 0), RetimedDisplaySet(out, display_set.duration_ns, source=display_set))
        for display_set in sets:
            state = self.opening.get(display_set.index)
            if state is None:
                continue
            if state.end_ns == state.start_ns:
                self.counts[2] += 1  # remplacé au même instant : jamais visible
            elif display_set.index in emitted:
                self._copied(state, emitted[state.display_sets[-1]])
            else:
                self._regenerate(state)

    def _prefix(self, sets: list[PgsDisplaySet]) -> int:
        """Jeux de tête joués tels quels dont chaque état ouvert est reproduit par la recopie."""
        if not self.copy_allowed:
            return 0
        count = 0
        for display_set in sets:
            if self._point(display_set.time_ns) is None:
                break
            state = self.opening.get(display_set.index)
            if state is not None and state.end_ns != state.start_ns and self._single(state) is None:
                break
            count += 1
        return count

    def _trim(self, sets: list[PgsDisplaySet], count: int) -> int:
        """Préfixe sans état de durée nulle à son bout (son remplaçant, non recopié, le laisserait visible) : coupé
        avant le premier de ceux qui ne sont suivis que de jeux non présentés."""
        cut = rank = count
        while rank:
            display_set = sets[rank - 1]
            state = self.state_of.get(display_set.index)
            if _zero(state):
                cut = rank - 1
            elif state is not None or display_set.complete and pcs_readable(display_set):
                break
            rank -= 1
        return cut

    def _copied(self, state: PgsScreenState, last: RetimedDisplaySet) -> None:
        self.counts[0] += 1
        piece = self._single(state)
        assert piece is not None
        if piece[1] is not None and state.end_ns in self.presented:  # fin due à un jeu : reproduite par un jeu
            closing = self.by_index[state.display_sets[-1]]
            self.ends.append(_End(piece[1], last, (self.rank[closing.index], 1), state.plane, _frame_rate(closing),
                                  _composition_windows(closing)))

    def _regenerate(self, state: PgsScreenState) -> None:
        pieces = [piece for piece in self._pieces(state.start_ns, state.end_ns)
                  if piece[1] is None or self._cell(piece[1]) > self._cell(piece[0])]
        if not pieces:
            self.counts[2] += 1
            return
        if not state.complete:
            raise PgsRetimeError(
                f"PGS : image incomplète à {to_source_axis(state.start_ns, self.origin_ns) / 1000:.3f} s, impossible "
                "à recaler sans perte (coupe, cadence, écrêtage ou ressource perdue).")
        self.counts[1] += 1
        rank = self.rank[state.display_sets[0]]
        frame_rate = _frame_rate(self.by_index[state.display_sets[0]])
        palette = self._palette(state)
        windows = _state_windows(state)
        for number, (start, end, _source) in enumerate(pieces):
            item = self._add((rank, 2 + 2 * number), RetimedDisplaySet(
                start, None if end is None else end - start, state=state, palette=palette, windows=windows,
                plane=state.plane, frame_rate=frame_rate))
            if end is not None:
                self.ends.append(_End(end, item, (rank, 3 + 2 * number), state.plane, frame_rate,
                                      tuple(window[0] for window in windows)))

    def _palette(self, state: PgsScreenState) -> bytes:
        """Entrées du PDS régénéré : celles d'origine, réencodées si la matrice du plan régénéré ne redonne pas les
        couleurs gardées par l'état (entrée définie sous une autre hauteur de plan)."""
        assert state.palette is not None and state.palette_ycbcr is not None
        bt709 = not 0 < state.plane[1] <= 576
        key = (id(state.palette_ycbcr), bt709)
        cached = self.palettes.get(key)
        if cached is not None:
            return cached
        raw = bytearray(state.palette_ycbcr)
        lossy = False
        for entry in range(256):
            target = state.palette[4 * entry:4 * entry + 4]
            luma, cr, cb, alpha = raw[4 * entry:4 * entry + 4]
            if entry_rgba(luma, cr, cb, alpha, bt709) != target:
                found, exact = _reencode(target, bt709)
                raw[4 * entry:4 * entry + 4] = found
                lossy |= not exact
        if lossy:
            self.warnings.append(
                f"PGS : couleurs de l'état à {to_source_axis(state.start_ns, self.origin_ns) / 1000:.3f} s approchées "
                "(palette définie sous une autre hauteur de plan, sans équivalent exact).")
        self.palettes[key] = bytes(raw)
        return self.palettes[key]

    # ── Fin ─────────────────────────────────────────────────────────────────────────────────────────────────────
    def _finish(self) -> PgsRetime:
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
        copied, regenerated, removed = self.counts
        return PgsRetime(tuple(items), copied, regenerated, removed, tuple(self.warnings))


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
        elif item.state is not None:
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


def _kept(state: PgsScreenState) -> list[tuple[PgsPlacement, PgsObject]]:
    """Placements régénérés : tous ceux dont l'objet et la fenêtre existent (``pgssubdec`` montre l'objet entier,
    même hors de sa fenêtre ou de son recadrage)."""
    return [(placement, found) for placement, found in zip(state.placements, state.objects)
            if found is not None and placement.window is not None]


def _state_windows(state: PgsScreenState) -> tuple[_Window, ...]:
    """Fenêtres du jeu régénéré : une par rectangle distinct des placements gardés, numérotées dans l'ordre."""
    rects: list[tuple[int, int, int, int]] = []
    for placement, _found in _kept(state):
        if placement.window is not None and placement.window not in rects:
            rects.append(placement.window)
    return tuple((rank, *rect) for rank, rect in enumerate(rects))


def _reencode(target: bytes, bt709: bool) -> tuple[bytes, bool]:
    """Entrée (Y, Cr, Cb, alpha) qui redonne ``target`` (RGBA) sous la matrice du plan : exacte si elle existe au
    voisinage de l'inverse, sinon la plus proche."""
    red, green, blue, alpha = target
    if not alpha:
        return bytes(4), True
    kr, kb = (0.2126, 0.0722) if bt709 else (0.299, 0.114)
    luma = kr * red + (1 - kr - kb) * green + kb * blue
    centre = (16 + 219 * luma / 255, 128 + 224 * (red - luma) / (2 * (1 - kr)) / 255,
              128 + 224 * (blue - luma) / (2 * (1 - kb)) / 255)
    best, best_error = bytes(4), math.inf
    for dy in range(-2, 3):
        for dr in range(-2, 3):
            for db in range(-2, 3):
                luma_code, cr_code, cb_code = (min(255, max(0, round(base) + delta))
                                               for base, delta in zip(centre, (dy, dr, db)))
                found = entry_rgba(luma_code, cr_code, cb_code, alpha, bt709)
                error = sum((a - b) ** 2 for a, b in zip(found[:3], target[:3]))
                if error < best_error:
                    best, best_error = bytes((luma_code, cr_code, cb_code, alpha)), error
                if not error:
                    return best, True
    return best, False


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


def _state_segments(item: RetimedDisplaySet) -> tuple[bytes, ...]:
    """État complet en jeu autonome : PCS début d'époque, WDS, PDS (256 entrées), ODS fragmentés, END."""
    state = item.state
    assert state is not None and item.palette is not None
    window_ids = {(x, y, w, h): key for key, x, y, w, h in item.windows}
    composition = b""
    objects: dict[int, PgsObject] = {}
    kept = _kept(state)
    for placement, found in kept:
        assert placement.window is not None
        flags = (0x80 if placement.crop is not None else 0) | (0x40 if placement.forced else 0)
        composition += _u16(found.object_id) + bytes([window_ids[placement.window], flags]) + _u16(placement.x,
                                                                                                    placement.y)
        if placement.crop is not None:
            composition += _u16(*placement.crop)
        objects.setdefault(found.object_id, found)
    entries = b"".join(bytes([entry]) + item.palette[4 * entry:4 * entry + 4] for entry in range(256))
    segments = [_pcs(item, EPOCH_START, composition, len(kept)), _wds(item.windows),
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
