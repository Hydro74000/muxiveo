"""Recalage d'une piste PGS sous une calibration : jeux recopiés (instants seuls) quand la recopie reproduit les
intervalles projetés, sinon chaque morceau d'état régénéré en jeu autonome suivi d'un effacement."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from core.bluray_p7.pgs import END, EPOCH_START, ODS, PCS, PDS, WDS
from core.workflows.sync_calibration import SyncCalibration

from .cues import SubtitleSyncError, to_source_axis
from .pgs import PgsDisplaySet, PgsObject, PgsScreenState, PgsTrack, palette_rgba, pcs_readable

#: Grille des instants de sortie (Matroska à 1 ms ; un ``.sup`` à 90 kHz la contient).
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


@dataclass(frozen=True)
class _Clear:
    plane: tuple[int, int]
    frame_rate: int
    windows: tuple[_Window, ...]


@dataclass(eq=False)
class RetimedDisplaySet:
    """Jeu de la piste recalée : instant et ``BlockDuration`` (ns, axe de sortie) ; segments PCS … END construits
    à la demande (recopie : octets d'origine ; jeu régénéré ou effacement : numéro de composition attribué)."""

    time_ns: int
    duration_ns: int | None
    source: PgsDisplaySet | None = None
    state: PgsScreenState | None = None
    clear: _Clear | None = None
    frame_rate: int = 0x10
    composition_number: int = 0
    _transient: bool = field(default=False, repr=False)  # jeu d'un état de durée nulle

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
            return _state_segments(self.state, self.frame_rate, self.composition_number)
        assert self.clear is not None
        return _clear_segments(self.clear, self.composition_number)

    def payload(self) -> bytes:
        return b"".join(self.segments())


@dataclass(frozen=True)
class PgsRetime:
    """Piste recalée : jeux triés par instant ; états recopiés, régénérés, retirés par la calibration."""

    display_sets: tuple[RetimedDisplaySet, ...]
    copied_states: int
    regenerated_states: int
    removed_states: int
    warnings: tuple[str, ...] = ()


@dataclass
class _Emission:
    item: RetimedDisplaySet
    order: int


def retime_pgs(track: PgsTrack, calibration: SyncCalibration, *, origin_ns: int = 0,
               grid_ns: int = DEFAULT_GRID_NS) -> PgsRetime:
    """Piste PGS (instants bruts, origine ``origin_ns`` retirée pour l'axe source) → jeux sur l'axe de sortie de
    ``calibration``, instants sur la grille ``grid_ns``. État incomplet à régénérer : :class:`PgsRetimeError`."""
    return _Retimer(track, calibration, origin_ns, grid_ns).run()


class _Retimer:
    def __init__(self, track: PgsTrack, calibration: SyncCalibration, origin_ns: int, grid_ns: int) -> None:
        self.track = track
        self.calibration = calibration
        self.origin_ns = origin_ns
        self.grid_ns = grid_ns
        cadence = calibration.cadence_mismatch
        self.copy_allowed = (cadence.time_stretch_ratio if cadence else 1.0) == 1.0
        self.emissions: list[_Emission] = []
        self.ends: list[tuple[int, int, _Clear]] = []  # fin exigée, rang d'émission, effacement à écrire sinon
        self.copied: set[int] = set()
        self.warnings: list[str] = []
        self.counts = [0, 0, 0]  # recopiés, régénérés, retirés
        self.regenerating = False
        self.windows: dict[int, tuple[int, int, int, int]] = {}

    # ── Projection ──────────────────────────────────────────────────────────────────────────────────────────────
    def _grid(self, time_ns: int) -> int:
        return (time_ns + self.grid_ns // 2) // self.grid_ns * self.grid_ns

    def _pieces(self, start_ns: int, end_ns: int | None) -> list[tuple[int, int | None, int]]:
        """Morceaux de sortie (début, fin ou ``None`` si ouverte, début source), en ns non arrondis."""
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

    # ── Parcours ────────────────────────────────────────────────────────────────────────────────────────────────
    def run(self) -> PgsRetime:
        order = sorted(self.track.display_sets, key=lambda item: (item.time_ns, item.index))
        self.rank = {item.index: rank for rank, item in enumerate(order)}
        self.by_index = {item.index: item for item in order}
        # Instants où un jeu présenté termine l'état en cours (sinon : fin par sa BlockDuration).
        self.presented = {item.time_ns for item in order if item.complete and pcs_readable(item)}
        opening = {state.display_sets[0]: state for state in self.track.states}
        members = {index for state in self.track.states for index in state.display_sets[1:]}
        for display_set in order:
            if pcs_readable(display_set) and display_set.composition_state & EPOCH_START:
                self.regenerating = False
                self.windows = {}
            state = opening.get(display_set.index)
            if state is not None:
                self._state(state)
            elif display_set.index not in members:
                self._loose(display_set)
        return self._finish()

    def _take(self, display_set: PgsDisplaySet) -> None:
        """Jeu recopié : dépendance disponible pour la suite, fenêtres de l'époque écrite (effacements ajoutés)."""
        self.copied.add(display_set.index)
        if pcs_readable(display_set):
            self.windows.update(_windows_of(display_set))

    def _emit(self, item: RetimedDisplaySet) -> int:
        self.emissions.append(_Emission(item, len(self.emissions)))
        return len(self.emissions) - 1

    def _loose(self, display_set: PgsDisplaySet) -> None:
        """Effacement ou jeu non présenté : recopié à son instant s'il est joué tel quel (dépendances des suivants)."""
        if not self.copy_allowed or self.regenerating:
            return
        out = self._point(display_set.time_ns)
        if out is None:
            return
        self._emit(RetimedDisplaySet(self._grid(out), display_set.duration_ns, source=display_set))
        self._take(display_set)

    def _state(self, state: PgsScreenState) -> None:
        pieces = [piece for piece in self._pieces(state.start_ns, state.end_ns)
                  if piece[1] is None or self._grid(piece[1]) > self._grid(piece[0])]
        if not pieces:
            self.counts[2] += 1
            if state.end_ns == state.start_ns:  # remplacé au même instant : recopié si le suivant l'est aussi
                self._copy(state, None, transient=True)
            return
        if self._copy(state, pieces):
            self.counts[0] += 1
            return
        if not state.complete:
            raise PgsRetimeError(
                f"PGS : image incomplète à {to_source_axis(state.start_ns, self.origin_ns) / 1000:.3f} s, impossible "
                "à recaler sans perte (coupe, cadence, écrêtage ou dépendance perdue).")
        self.counts[1] += 1
        self.regenerating = True
        self._check_palette(state)
        frame_rate = _frame_rate(self.by_index[state.display_sets[0]])
        windows = _state_windows(state)
        for start, end, _source in pieces:
            first = self._grid(start)
            last = None if end is None else self._grid(end)
            rank = self._emit(RetimedDisplaySet(first, None if last is None else last - first, state=state,
                                                frame_rate=frame_rate))
            if last is not None:
                self.ends.append((last, rank, _Clear(state.plane, frame_rate, windows)))

    def _copy(self, state: PgsScreenState, pieces: list[tuple[int, int | None, int]] | None, *,
              transient: bool = False) -> bool:
        """Jeux de l'état recopiés si la recopie reproduit sa projection (un morceau, même durée, rien d'écrêté) et
        si ses dépendances antérieures ont été recopiées dans l'époque encore intacte."""
        if not self.copy_allowed or self.regenerating:
            return False
        source = state.start_ns - self.origin_ns
        if pieces is None:
            out = self._point(state.start_ns)
            if out is None:
                return False
            shift, end = out - source, None
        else:
            if len(pieces) != 1 or abs(pieces[0][2] - source) > _TOLERANCE_NS:
                return False
            start, end, _origin = pieces[0]
            shift = start - source
            if (end is None) != (state.end_ns is None):
                return False
            if end is not None and state.end_ns is not None and abs(
                    end - (state.end_ns - self.origin_ns + shift)) > _TOLERANCE_NS:
                return False
        opening = self.rank[state.display_sets[0]]
        own = set(state.display_sets)
        if any(self.rank[index] < opening and index not in self.copied and index not in own
               for index in state.dependencies):
            return False
        last = None if end is None or state.end_ns is None else self._grid(state.end_ns - self.origin_ns + shift)
        rank = -1
        for index in state.display_sets:
            display_set = self.by_index[index]
            time_ns = self._grid(display_set.time_ns - self.origin_ns + shift)
            duration = None if last is None or last <= time_ns else last - time_ns
            rank = self._emit(RetimedDisplaySet(time_ns, duration, source=display_set, _transient=transient))
            self._take(display_set)
        if last is not None and state.end_ns in self.presented:  # fin due à un jeu : reproduite par un jeu
            self.ends.append((last, rank, _Clear(state.plane, _frame_rate(self.by_index[state.display_sets[0]]),
                                                 tuple((key, *rect) for key, rect in sorted(self.windows.items())))))
        return True

    def _check_palette(self, state: PgsScreenState) -> None:
        if state.palette_ycbcr is None or state.palette is None:
            return
        if palette_rgba(state.palette_ycbcr, state.plane[1]).tobytes() != state.palette:
            self.warnings.append(
                f"PGS : couleurs de l'état à {to_source_axis(state.start_ns, self.origin_ns) / 1000:.3f} s converties "
                "selon le plan régénéré (palette définie sous une autre hauteur de plan).")

    # ── Fin ─────────────────────────────────────────────────────────────────────────────────────────────────────
    def _finish(self) -> PgsRetime:
        ordered = sorted(self.emissions, key=lambda emission: (emission.item.time_ns, emission.order))
        # Jeu d'un état de durée nulle : gardé seulement si un jeu présenté le remplace au même instant.
        kept: list[_Emission] = []
        following: int | None = None
        for emission in reversed(ordered):
            item = emission.item
            if item._transient and following != item.time_ns:
                continue
            if item.presents:
                following = item.time_ns
            kept.append(emission)
        kept.reverse()
        presented = {emission.item.time_ns for emission in kept if emission.item.presents}
        for time_ns, rank, clear in self.ends:
            if time_ns not in presented:  # aucun jeu présenté à la fin exigée : effacement écrit
                kept.append(_Emission(RetimedDisplaySet(time_ns, None, clear=clear, frame_rate=clear.frame_rate),
                                      rank))
                presented.add(time_ns)
        kept.sort(key=lambda emission: (emission.item.time_ns, emission.order, emission.item.clear is None))
        items = [emission.item for emission in kept]
        _number(items)
        copied, regenerated, removed = self.counts
        return PgsRetime(tuple(items), copied, regenerated, removed, tuple(self.warnings))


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


def _windows_of(display_set: PgsDisplaySet) -> dict[int, tuple[int, int, int, int]]:
    """Fenêtres définies par les WDS d'un jeu (WDS mal formé : ignoré, comme la machine d'époque)."""
    windows: dict[int, tuple[int, int, int, int]] = {}
    for segment in display_set.segments[1:]:
        data = segment[3:]
        if segment[0] != WDS or not data or len(data) < 1 + 9 * data[0]:
            continue
        for rank in range(data[0]):
            base = 1 + 9 * rank
            windows[data[base]] = tuple(int.from_bytes(data[offset:offset + 2], "big")  # type: ignore[assignment]
                                        for offset in range(base + 1, base + 9, 2))
    return windows


def _state_windows(state: PgsScreenState) -> tuple[_Window, ...]:
    """Fenêtres du jeu régénéré : une par rectangle distinct des placements montrés, numérotées dans l'ordre."""
    rects: list[tuple[int, int, int, int]] = []
    for placement, shown in zip(state.placements, state.visible):
        if shown and placement.window is not None and placement.window not in rects:
            rects.append(placement.window)
    return tuple((rank, *rect) for rank, rect in enumerate(rects))


def _segment(kind: int, data: bytes) -> bytes:
    return bytes([kind]) + len(data).to_bytes(2, "big") + data


def _u16(*values: int) -> bytes:
    return b"".join(value.to_bytes(2, "big") for value in values)


def _pcs(plane: tuple[int, int], frame_rate: int, number: int, state: int, composition: bytes, count: int) -> bytes:
    return _segment(PCS, _u16(*plane) + bytes([frame_rate]) + _u16(number) + bytes([state, 0, 0, count])
                    + composition)


def _wds(windows: tuple[_Window, ...]) -> bytes:
    return _segment(WDS, bytes([len(windows)]) + b"".join(bytes([key]) + _u16(x, y, w, h)
                                                          for key, x, y, w, h in windows))


def _clear_segments(clear: _Clear, number: int) -> tuple[bytes, ...]:
    """Effacement : PCS normal sans objet, fenêtres de l'époque, END."""
    segments = [_pcs(clear.plane, clear.frame_rate, number, 0, b"", 0)]
    if clear.windows:
        segments.append(_wds(clear.windows))
    return (*segments, _segment(END, b""))


def _state_segments(state: PgsScreenState, frame_rate: int, number: int) -> tuple[bytes, ...]:
    """État complet en jeu autonome : PCS début d'époque, WDS, PDS (entrées définies), ODS fragmentés, END."""
    windows = _state_windows(state)
    window_ids = {(x, y, w, h): key for key, x, y, w, h in windows}
    composition = b""
    count = 0
    objects: dict[int, PgsObject] = {}
    for placement, found, shown in zip(state.placements, state.objects, state.visible):
        if not shown or found is None or placement.window is None:
            continue
        flags = (0x80 if placement.crop is not None else 0) | (0x40 if placement.forced else 0)
        composition += _u16(found.object_id) + bytes([window_ids[placement.window], flags]) + _u16(placement.x,
                                                                                                    placement.y)
        if placement.crop is not None:
            composition += _u16(*placement.crop)
        count += 1
        objects.setdefault(found.object_id, found)
    raw = state.palette_ycbcr or bytes(1024)
    entries = b"".join(bytes([entry]) + raw[4 * entry:4 * entry + 4] for entry in range(256)
                       if raw[4 * entry:4 * entry + 4] != bytes(4))
    segments = [_pcs(state.plane, frame_rate, number, EPOCH_START, composition, count), _wds(windows),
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
