"""Recalage d'une piste image sous une calibration. PGS : chaque époque recopiée à l'identique (instants translatés)
jusqu'au premier jeu que la recopie ne reproduit pas, présentations suivantes régénérées en jeux autonomes suivis d'un
effacement. VobSub : un paquet SPU autonome par morceau d'état. États retouchés (``spans``) : régénérés à leurs
nouvelles bornes, ou retirés."""
from __future__ import annotations

import bisect
import math
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace

from core.bluray_p7.pgs import END, EPOCH_START, ODS, PCS, PDS, WDS
from core.workflows.sync_calibration import SyncCalibration

from .cues import SubtitleSyncError, to_source_axis
from .budget import BoundedWarnings, warnings_tuple
from .pgs import (
    MAX_COMPOSITION_OBJECTS, PgsComposition, PgsDisplaySet, PgsObject, PgsScreenState, PgsTrack, compositions,
    entry_rgba, entry_ycbcr, pcs_readable,
)
from .vobsub import (
    MAX_SPU_SIZE, SPU_TICK_NS_DEN, SPU_TICK_NS_NUM, ColconBands, VobSubScreenState, VobSubTrack, field_runs,
)

#: Grille des instants écrits (Matroska à 1 ms) : morceaux qui s'y annulent écartés, effacement confondu omis.
DEFAULT_GRID_NS = 1_000_000
#: Écart toléré entre la recopie et la projection (arrondis de la calibration en ms flottantes).
_TOLERANCE_NS = 1
#: Charge maximale d'un segment (taille sur 16 bits) : fragments d'ODS.
_SEGMENT_MAX = 0xFFFF
_FIRST_ODS_HEADER = 11
_NEXT_ODS_HEADER = 4
#: Couleurs réencodées gardées (couleur, matrice cible), vidées au-delà.
_COLOUR_CACHE = 4096


#: Recouvrement laissé entre deux états dont l'un est retouché (retouches arrondies à 1 µs).
_SPAN_TOLERANCE_NS = 1_000
#: Bornes d'un état retouché (ns, instants bruts ; fin ``None`` : ouverte) ; ``None`` : état supprimé.
Span = tuple[int, int | None]


class BitmapRetimeError(SubtitleSyncError):
    """Piste image impossible à recaler sans perte. ``states`` : rangs des états retouchés en cause."""

    def __init__(self, message: str, states: Iterable[int] = ()) -> None:
        super().__init__(message)
        self.states = frozenset(states)


class PgsRetimeError(BitmapRetimeError):
    """Piste PGS impossible à recaler sans perte (image incomplète à régénérer)."""


class _Incomplete(Exception):
    """Image incomplète à régénérer, et son jeu."""

    def __init__(self, message: str, display_set: PgsDisplaySet) -> None:
        super().__init__(message)
        self.display_set = display_set


def edited_spans(states: Sequence[PgsScreenState | VobSubScreenState],
                 asked: Mapping[int, Span | None]) -> dict[int, Span | None]:
    """États à réécrire (rang → bornes) : ceux de ``asked``, et ceux qu'ils recouvrent ou qui les recouvrent, arrêtés
    au début du suivant (une seule image à la fois)."""
    spans = dict(asked)
    live = [(span[0], rank, span[1]) for rank, state in enumerate(states)
            if (span := spans.get(rank, (state.start_ns, state.end_ns))) is not None]
    live.sort(key=lambda item: item[:2])
    for (start, rank, end), (following, other, _end) in zip(live, live[1:]):
        if (rank in asked or other in asked) and (end is None or end > following + _SPAN_TOLERANCE_NS):
            spans[rank] = (start, following) if following > start else None
    return spans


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

    @property
    def has_images(self) -> bool:
        """Au moins une composition avec objet écrite (recopiée ou régénérée, visible ou non pour B2 : pgssubdec
        dessine l'objet entier) ; sinon piste vidée."""
        return any(item.composition is not None
                   or (item.source is not None and item.presents and _object_count(item.source) > 0)
                   for item in self.display_sets)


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
               grid_ns: int = DEFAULT_GRID_NS, check: Callable[[], None] | None = None,
               spans: Mapping[int, Span | None] | None = None) -> PgsRetime:
    """Piste PGS (instants bruts, origine ``origin_ns`` retirée pour l'axe source) → jeux sur l'axe de sortie de
    ``calibration`` ; ``check`` : annulation ; ``spans`` : états retouchés (:func:`edited_spans`). Image incomplète à
    régénérer : :class:`PgsRetimeError`."""
    return _Retimer(track, calibration, origin_ns, grid_ns, check, spans or {}).run()


class _Retimer:
    def __init__(self, track: PgsTrack, calibration: SyncCalibration, origin_ns: int, grid_ns: int,
                 check: Callable[[], None] | None, spans: Mapping[int, Span | None]) -> None:
        self.track = track
        self.spans = {id(track.states[rank]): span for rank, span in spans.items()}
        self.ranks = {id(track.states[rank]): rank for rank in spans}
        self.occupied = sorted((span[0], math.inf if span[1] is None else span[1], rank)
                               for rank, span in spans.items() if span is not None)
        self.calibration = calibration
        self.origin_ns = origin_ns
        self.grid_ns = grid_ns
        self.check = check
        cadence = calibration.cadence_mismatch
        self.copy_allowed = (cadence.time_stretch_ratio if cadence else 1.0) == 1.0
        self.items: list[tuple[int, _Order, RetimedDisplaySet]] = []
        self.ends: list[_End] = []
        self.warnings: list[str] = []
        self.colours: dict[tuple[bytes, bool], tuple[bytes, bool]] = {}
        self.regenerated: set[int] = set()  # états B2 dont une présentation a été régénérée
        self.shots: Iterator[tuple[PgsDisplaySet, PgsComposition]] | None = None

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

    def _single(self, start_ns: int, end_ns: int | None) -> int | None:
        """Décalage d'un intervalle projeté en un seul morceau non écrêté de même durée (ouvert ↔ ouvert)."""
        pieces = self._pieces(start_ns, end_ns)
        if len(pieces) != 1 or abs(pieces[0][2] - (start_ns - self.origin_ns)) > _TOLERANCE_NS:
            return None
        start, end, _origin = pieces[0]
        if (end is None) != (end_ns is None):
            return None
        if end is not None and end_ns is not None and abs((end - start) - (end_ns - start_ns)) > _TOLERANCE_NS:
            return None
        return start - (start_ns - self.origin_ns)

    def _covered(self, display_set: PgsDisplaySet) -> bool:
        """Jeu présenté pendant une image retouchée : écrit, il l'effacerait."""
        return self._covering(display_set) is not None

    def _covering(self, display_set: PgsDisplaySet) -> int | None:
        """Rang de l'image retouchée affichée quand le jeu est présenté."""
        index = bisect.bisect_right(self.occupied, (display_set.time_ns, math.inf, len(self.track.states))) - 1
        if index < 0 or not _presents(display_set) or display_set.time_ns >= self.occupied[index][1]:
            return None
        return self.occupied[index][2]

    def _causes(self, sets: Iterable[PgsDisplaySet]) -> Iterator[int]:
        """États retouchés qui arrêtent la recopie d'une époque sur ces jeux."""
        for display_set in sets:
            state = self.state_of.get(display_set.index)
            cause = self._covering(display_set) if state is None else self.ranks.get(id(state))
            if cause is not None:
                yield cause

    def _copyable(self, state: PgsScreenState) -> bool:
        """État reproduit par la recopie : un morceau non écrêté de même durée, tous ses jeux au même décalage."""
        shift = self._single(state.start_ns, state.end_ns)
        if shift is None:
            return False
        for index in state.display_sets:
            time_ns = self.by_index[index].time_ns
            out = self._point(time_ns)
            if out is None or abs(out - (time_ns - self.origin_ns) - shift) > _TOLERANCE_NS:
                return False
        return True

    # ── Présentations ───────────────────────────────────────────────────────────────────────────────────────────
    def _end(self, display_set: PgsDisplaySet) -> int | None:
        """Fin d'une présentation : jeu présenté suivant, ou sa BlockDuration si elle expire avant (machine B2)."""
        following = bisect.bisect_right(self.presenting, self.rank[display_set.index])
        upcoming = self.order[self.presenting[following]].time_ns if following < len(self.presenting) else None
        if display_set.duration_ns is not None:
            expiry = display_set.time_ns + display_set.duration_ns
            if upcoming is None or expiry < upcoming:
                return expiry
        return upcoming

    def _replacer(self, rank: int) -> PgsDisplaySet | None:
        following = bisect.bisect_right(self.presenting, rank)
        return self.order[self.presenting[following]] if following < len(self.presenting) else None

    def _imaged(self, display_set: PgsDisplaySet) -> bool:
        """Présentation qui compose au moins un objet (visible ou non pour B2 : pgssubdec dessine l'objet entier)."""
        return _presents(display_set) and _object_count(display_set) > 0

    # ── Parcours ────────────────────────────────────────────────────────────────────────────────────────────────
    def run(self) -> PgsRetime:
        order = sorted(self.track.display_sets, key=lambda item: (item.time_ns, item.index))
        self.order = order
        self.rank = {item.index: rank for rank, item in enumerate(order)}
        self.by_index = {item.index: item for item in order}
        self.opening = {state.display_sets[0]: state for state in self.track.states}
        self.state_of = {index: state for state in self.track.states for index in state.display_sets}
        self.presenting = [rank for rank, item in enumerate(order) if _presents(item)]
        # Instants où un jeu présenté termine la présentation en cours (sinon : fin par sa BlockDuration).
        self.presented = {order[rank].time_ns for rank in self.presenting}
        groups = self._groups(order)
        counts = [self._prefix(sets) for sets in groups]
        self._settle(groups, counts)
        copied = {item.index for sets, count in zip(groups, counts) for item in sets[:count]}
        for sets, count in zip(groups, counts):
            if self.check is not None:
                self.check()
            try:
                self._group(sets, count)
            except _Incomplete as exc:
                raise PgsRetimeError(str(exc), self._causes(sets[:sets.index(exc.display_set) + 1])) from None
        return self._finish(copied)

    def _groups(self, order: list[PgsDisplaySet]) -> list[list[PgsDisplaySet]]:
        """Groupes d'époque : coupés à un début d'époque lisible seulement hors de tout état (entre son premier et
        son dernier jeu) et hors de toute présentation encore affichée (ressources chargées pour la suite pendant
        qu'une image du groupe précédent, peut-être régénérée plus loin, reste à l'écran)."""
        covered = [0] * (len(order) + 1)
        for state in self.track.states:
            first, last = self.rank[state.display_sets[0]], self.rank[state.display_sets[-1]]
            if last > first:
                covered[first + 1] += 1
                covered[last + 1] -= 1
        groups: list[list[PgsDisplaySet]] = []
        inside = 0
        shown_until: int | None = -1  # fin de la dernière présentation (``None`` : ouverte)
        for rank, display_set in enumerate(order):
            inside += covered[rank]
            showing = shown_until is None or shown_until > display_set.time_ns
            if not groups or (not inside and not showing and pcs_readable(display_set)
                              and display_set.composition_state & EPOCH_START):
                groups.append([])
            groups[-1].append(display_set)
            if _presents(display_set):
                shown_until = self._end(display_set) if self._imaged(display_set) else display_set.time_ns
        return groups

    def _prefix(self, sets: list[PgsDisplaySet]) -> int:
        """Jeux de tête joués tels quels dont chaque état, et chaque présentation hors état, est reproduit en
        entier par la recopie."""
        if not self.copy_allowed:
            return 0
        count = 0
        for display_set in sets:
            if self._point(display_set.time_ns) is None:
                break
            state = self.state_of.get(display_set.index)
            if state is not None:
                if id(state) in self.spans or (self.opening.get(display_set.index) is state and not _zero(state)
                                               and not self._copyable(state)):
                    break
            elif self._covered(display_set):
                break
            elif self._imaged(display_set):
                end = self._end(display_set)
                if end != display_set.time_ns and self._single(display_set.time_ns, end) is None:
                    break
            count += 1
        for position, display_set in enumerate(sets[:count]):  # état engagé : tous ses jeux dans le préfixe
            state = self.opening.get(display_set.index)
            if state is not None and any(self.rank[index] > self.rank[sets[count - 1].index]
                                         for index in state.display_sets):
                return position
        return count

    def _settle(self, groups: list[list[PgsDisplaySet]], counts: list[int]) -> None:
        """Image de durée nulle (état B2 ou présentation hors état) recopiée seulement si son remplaçant (jeu présenté
        suivant, toute époque) l'est aussi ; sinon le préfixe est coupé avant elle (à rebours : chaînes comprises)."""
        where = {item.index: (number, position) for number, sets in enumerate(groups)
                 for position, item in enumerate(sets)}
        candidates: list[tuple[int, int]] = []  # rang de l'ouverture, rang du dernier jeu
        for state in self.track.states:
            if _zero(state):
                candidates.append((self.rank[state.display_sets[0]], self.rank[state.display_sets[-1]]))
        for rank, display_set in enumerate(self.order):
            if (display_set.index not in self.state_of and self._imaged(display_set)
                    and self._end(display_set) == display_set.time_ns):
                candidates.append((rank, rank))
        for first, last in sorted(candidates, reverse=True):
            number, position = where[self.order[first].index]
            if position >= counts[number]:
                continue
            replacer = self._replacer(last)
            if replacer is None or where[replacer.index][1] >= counts[where[replacer.index][0]]:
                counts[number] = position

    def _add(self, order: _Order, item: RetimedDisplaySet) -> RetimedDisplaySet:
        self.items.append((item.time_ns, order, item))
        return item

    def _group(self, sets: list[PgsDisplaySet], count: int) -> None:
        """Préfixe reproduit à l'identique (ordre source, rien de retiré, instants translatés, durées d'origine) :
        ressources, fusions et jeux transparents comme dans la source ; présentations suivantes régénérées."""
        emitted: dict[int, RetimedDisplaySet] = {}
        for display_set in sets[:count]:
            out = self._point(display_set.time_ns)
            assert out is not None
            emitted[display_set.index] = self._add(
                (self.rank[display_set.index], 0), RetimedDisplaySet(out, display_set.duration_ns, source=display_set))
        for display_set in sets[:count]:
            state = self.state_of.get(display_set.index)
            if state is not None:
                if self.opening.get(display_set.index) is not state or _zero(state):
                    continue
                start, end, closing = state.start_ns, state.end_ns, self.by_index[state.display_sets[-1]]
            elif self._imaged(display_set):
                start, end, closing = display_set.time_ns, self._end(display_set), display_set
            else:
                continue
            if end is not None and end != start and end in self.presented:  # fin due à un jeu : reproduite
                last = emitted[closing.index]  # jamais avant le dernier jeu recopié (décalages tolérés à 1 ns près)
                self.ends.append(_End(max(end + emitted[display_set.index].time_ns - start, last.time_ns), last,
                                      (self.rank[closing.index], 1), _plane(closing), _frame_rate(closing),
                                      _composition_windows(closing)))
        for display_set in sets[count:]:
            if self._imaged(display_set) or (_presents(display_set) and display_set.index in self.state_of):
                self._regenerate(display_set)

    def _shot(self, display_set: PgsDisplaySet) -> PgsComposition:
        """Composition rejouée d'une présentation (rejeu commencé à la première demande, consommé dans l'ordre)."""
        if self.shots is None:
            self.shots = compositions(self.order, check=self.check)
        for item, composition in self.shots:
            if item.index == display_set.index:
                return composition
        raise AssertionError("présentation absente du rejeu")

    def _regenerate(self, display_set: PgsDisplaySet) -> None:
        state = self.state_of.get(display_set.index)
        start_ns, end_ns = display_set.time_ns, self._end(display_set)
        if state is not None and id(state) in self.spans:
            span = self.spans[id(state)]
            if span is None or self.opening.get(display_set.index) is not state:  # une présentation pour tout l'état
                return
            start_ns, end_ns = span
        elif state is None and self._covered(display_set):
            return
        pieces = [piece for piece in self._pieces(start_ns, end_ns)
                  if piece[1] is None or self._cell(piece[1]) > self._cell(piece[0])]
        if not pieces:
            return
        shot = self._shot(display_set)
        if not shot.complete or (state is not None and not state.complete):
            raise _Incomplete(
                f"PGS : image incomplète à {to_source_axis(display_set.time_ns, self.origin_ns) / 1000:.3f} s, "
                "impossible à recaler sans perte (coupe, cadence, écrêtage ou ressource perdue).", display_set)
        if not shot.placements:
            return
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
        """Entrées du PDS régénéré : celles d'origine, réencodées quand la matrice du plan régénéré diffère de
        celle de leur définition (couleur des entrées transparentes comprise : pgssubdec la garde)."""
        assert shot.palette_ycbcr is not None and shot.palette_bt709 is not None
        target = not 0 < shot.plane[1] <= 576
        raw = bytearray(shot.palette_ycbcr)
        lossy = False
        for entry in range(256):
            luma, cr, cb, _alpha = raw[4 * entry:4 * entry + 4]
            source = bool(shot.palette_bt709[entry])
            if source == target:
                continue
            colour = entry_rgba(luma, cr, cb, 255, source)[:3]
            if entry_rgba(luma, cr, cb, 255, target)[:3] == colour:
                continue
            found, exact = self._reencode(colour, target)
            raw[4 * entry:4 * entry + 3] = found
            lossy |= not exact
        if lossy:
            self.warnings.append(
                f"PGS : couleurs de l'image à {to_source_axis(time_ns, self.origin_ns) / 1000:.3f} s approchées "
                "(palette définie sous une autre hauteur de plan, sans équivalent exact).")
        return bytes(raw)

    def _reencode(self, colour: bytes, bt709: bool) -> tuple[bytes, bool]:
        cached = self.colours.get((colour, bt709))
        if cached is None:
            if len(self.colours) >= _COLOUR_CACHE:
                self.colours.clear()
            found, exact = entry_ycbcr(colour + b"\xff", bt709)
            cached = self.colours[(colour, bt709)] = (found[:3], exact)
        return cached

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


def _object_count(display_set: PgsDisplaySet) -> int:
    pcs = display_set.segments[0]
    return pcs[13] if len(pcs) > 13 else 0


def _plane(display_set: PgsDisplaySet) -> tuple[int, int]:
    pcs = display_set.segments[0]
    return int.from_bytes(pcs[3:5], "big"), int.from_bytes(pcs[5:7], "big")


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


# ── VobSub ──────────────────────────────────────────────────────────────────────────────────────────────────────
#: Délai maximal d'une séquence SPU (16 bits) : un morceau plus long est scindé en paquets successifs.
MAX_SPU_TICKS = 0xFFFF


class VobSubRetimeError(BitmapRetimeError):
    """Piste VobSub impossible à recaler sans perte (image incomplète, paquet trop grand)."""


@dataclass(frozen=True)
class RetimedSpuPacket:
    """Paquet SPU de la piste recalée : instant et ``BlockDuration`` (ns, axe de sortie) ; image de ``state``
    affichée dès le début du paquet, arrêtée après ``stop_ticks`` unités SPU (``None`` : jusqu'au paquet suivant ou
    ouverte) ; octets construits à la demande. ``copied`` : paquet d'origine, aux délais près (``delays``)."""

    time_ns: int
    duration_ns: int | None
    state: VobSubScreenState
    stop_ticks: int | None
    copied: bool = False
    #: Paquet recopié aux délais bornés : premier, dernier (``None`` : libre), nombre de séquences lues.
    delays: tuple[int, int | None, int] | None = None

    def payload(self) -> bytes:
        if not self.copied:
            return _spu_payload(self.state, self.stop_ticks)
        return self.state.payload if self.delays is None else _bounded_delays(self.state.payload, *self.delays)


@dataclass(frozen=True)
class VobSubRetime:
    """Piste recalée : paquets triés par instant ; états régénérés, retirés, morceaux trop courts omis."""

    packets: tuple[RetimedSpuPacket, ...]
    regenerated_states: int
    removed_states: int
    omitted_pieces: int
    warnings: tuple[str, ...] = ()


def retime_vobsub(track: VobSubTrack, calibration: SyncCalibration, *, origin_ns: int = 0,
                  grid_ns: int = DEFAULT_GRID_NS, check: Callable[[], None] | None = None,
                  spans: Mapping[int, Span | None] | None = None) -> VobSubRetime:
    """Piste VobSub (instants bruts, origine ``origin_ns`` retirée pour l'axe source) → un paquet autonome par
    morceau d'état (registres explicites, octets d'origine recopiés à leur place) ; début arrondi au-dessus sur
    ``grid_ns``, arrêt au-dessous en unités SPU (jamais au-delà du morceau) ; morceau plus court qu'une unité : omis,
    signalé ; plus long que :data:`MAX_SPU_TICKS` : scindé ; dernier paquet d'un morceau suivi sans écart d'un autre :
    remplacé par lui (aucun arrêt, aucun clignotement). ``spans`` : états retouchés (:func:`edited_spans`). Image
    incomplète : son paquet recopié s'il ne porte qu'elle et n'est que translaté (délais bornés s'il débordait sur ses
    voisines, :func:`_own_delays`), sinon refus."""
    if not 0 < grid_ns < _tick_ns(MAX_SPU_TICKS - 1):
        raise ValueError(f"grille de {grid_ns} ns hors des bornes du recalage VobSub")
    warnings: list[str] = BoundedWarnings()
    pieces: list[tuple[VobSubScreenState, int, int | None, bool]] = []
    regenerated = omitted = 0

    def ceil(time_ns: int) -> int:
        return -(-time_ns // grid_ns) * grid_ns

    spans = spans or {}
    alone = Counter(packet for state in track.states for packet in state.packets)
    states = [state if rank not in spans else replace(state, start_ns=span[0], end_ns=span[1])
              for rank, state in enumerate(track.states) if (span := spans.get(rank, (0, None))) is not None]
    removed = len(track.states) - len(states)
    unchanged = {id(state) for state in track.states}
    for state in sorted(states, key=lambda item: item.start_ns):
        if check is not None:
            check()
        end_ms = math.inf if state.end_ns is None else to_source_axis(state.end_ns, origin_ns)
        start_ms = to_source_axis(state.start_ns, origin_ns)
        intervals = list(calibration.source_intervals(start_ms, end_ms))
        found = [(_ns(a), None if math.isinf(b) else _ns(b)) for a, b, _source in intervals]
        if not found:
            removed += 1
            continue
        if (not state.complete and len(intervals) == 1 and state.packets == (state.packet,) and alone[state.packet] == 1
                and id(state) in unchanged and abs(intervals[0][2] - start_ms) < 1e-3
                and (math.isinf(end_ms) or abs(intervals[0][1] - intervals[0][0] - (end_ms - start_ms)) < 1e-3)):
            lead = track.packets[state.packet].time_ns - state.start_ns
            pieces.append((state, found[0][0] + lead, found[0][1], True))
            regenerated += 1
            continue
        if not state.complete:
            raise VobSubRetimeError(
                f"VobSub : image incomplète à {to_source_axis(state.start_ns, origin_ns) / 1000:.3f} s, impossible à "
                "recaler sans perte.")
        regenerated += 1
        for start_ns, end_ns in found:
            if end_ns is not None and _ticks(end_ns - ceil(start_ns)) < 1:
                omitted += 1
                warnings.append(f"VobSub : morceau de l'image de {to_source_axis(state.start_ns, origin_ns) / 1000:.3f}"
                                f" s placé à {start_ns / 1e9:.3f} s, plus court qu'une unité SPU après arrondi, omis.")
            else:
                pieces.append((state, start_ns, end_ns, False))
    # À rebours : le dernier paquet d'un morceau est remplacé par le suivant si celui-ci commence à sa fin.
    written: list[list[RetimedSpuPacket]] = [[] for _ in pieces]
    for rank in range(len(pieces) - 1, -1, -1):
        if check is not None:
            check()
        state, start_ns, end_ns, copied = pieces[rank]
        first = ceil(start_ns)
        if copied:
            lead, stopped = _own_delays(track, pieces, rank, bool(rank + 1 < len(pieces) and written[rank + 1]))
            first = ceil(start_ns + _tick_ns(lead))
            if end_ns is not None and _ticks(end_ns - first) < 1:
                omitted += 1
                warnings.append(f"VobSub : image incomplète placée à {start_ns / 1e9:.3f} s, plus courte qu'une unité "
                                "SPU après arrondi, omise.")
                continue
            last = lead + _ticks(end_ns - first) if stopped and end_ns is not None else None
            written[rank] = [RetimedSpuPacket(first, None if end_ns is None else end_ns - first, state, None, True,
                                              (lead, last, len(track.packets[state.packet].sequences))
                                              if lead or stopped else None)]
            continue
        if end_ns is None:
            written[rank] = [RetimedSpuPacket(first, None, state, None)]
            continue
        packets: list[RetimedSpuPacket] = []
        while _ticks(end_ns - first) > MAX_SPU_TICKS:  # scindé : chaque fragment remplacé par le suivant
            if check is not None:
                check()
            following_ns = first + _tick_ns(MAX_SPU_TICKS - 1) // grid_ns * grid_ns
            packets.append(RetimedSpuPacket(first, following_ns - first, state, None))
            first = following_ns
        following = (written[rank + 1] if rank + 1 < len(pieces)
                     and abs(pieces[rank + 1][1] - end_ns) <= _TOLERANCE_NS else [])
        if following:
            packets.append(RetimedSpuPacket(first, following[0].time_ns - first, state, None))
        else:
            ticks = _ticks(end_ns - first)
            packets.append(RetimedSpuPacket(first, _tick_ns(ticks), state, ticks))
        written[rank] = packets
    reference: tuple[VobSubScreenState | None, object] = (None, None)  # répétitions de l'état courant seul
    for packets in written:
        for packet in packets:
            if check is not None:
                check()
            if packet.copied:
                continue
            if packet.state is not reference[0]:  # morceaux d'un état consécutifs : répétitions lues une fois
                reference = (packet.state, field_runs(packet.state.payload, packet.state.area, packet.state.offsets))
            _check_fields(packet, reference[1])  # champs lus autrement une fois régénérés : refus avant toute écriture
    return VobSubRetime(tuple(packet for packets in written for packet in packets), regenerated, removed, omitted,
                        warnings_tuple(warnings))


def _own_delays(track: VobSubTrack, pieces: Sequence[tuple[VobSubScreenState, int, int | None, bool]],
                rank: int, followed: bool) -> tuple[int, bool]:
    """Paquet recopié (image incomplète) : unités SPU d'attente à retirer (l'image d'avant déborde dessus ou le paquet
    passe sous zéro, sinon 0), et arrêt à avancer (plus tardif que la fin de l'image, que plus aucun paquet écrit ne
    remplace à cette fin ; ``followed`` : image suivante écrite)."""
    state, start_ns, end_ns, _copied = pieces[rank]
    packet = track.packets[state.packet]
    before = pieces[rank - 1][2] if rank else start_ns
    waits = start_ns >= 0 and before is not None and before <= start_ns + _TOLERANCE_NS
    lead = 0 if waits else _ticks(state.start_ns - packet.time_ns)
    if end_ns is None or state.end_ns is None:
        return lead, False
    later = [sequence for sequence in packet.sequences if packet.time_ns + _tick_ns(sequence.delay) > state.end_ns]
    ends = any(packet.time_ns + _tick_ns(sequence.delay) == state.end_ns for sequence in packet.sequences)
    replaced = followed and abs(pieces[rank + 1][1] - end_ns) <= _TOLERANCE_NS
    if ends or replaced or not any(sequence.stop for sequence in later):
        return lead, False
    if any(sequence.start for sequence in later):
        raise VobSubRetimeError(f"VobSub : image incomplète placée à {start_ns / 1e9:.3f} s, son paquet en affiche "
                                "une autre après elle : impossible à recaler sans perte.")
    return lead, True


def _bounded_delays(payload: bytes, first: int, last: int | None, sequences: int) -> bytes:
    """Paquet aux délais de ses ``sequences`` ramenés entre ``first`` et ``last``, comptés depuis ``first``."""
    data = bytearray(payload)
    position = int.from_bytes(data[2:4], "big")
    for _ in range(sequences):
        delay = max(int.from_bytes(data[position:position + 2], "big"), first)
        data[position:position + 2] = ((delay if last is None else min(delay, last)) - first).to_bytes(2, "big")
        position = int.from_bytes(data[position + 2:position + 4], "big")
    return bytes(data)


def _ticks(duration_ns: int) -> int:
    """Plus grand nombre d'unités SPU dont la durée (arrondie au ns comme à la lecture) tient dans ``duration_ns``."""
    ticks = max(0, duration_ns * SPU_TICK_NS_DEN // SPU_TICK_NS_NUM)
    while _tick_ns(ticks + 1) <= duration_ns:
        ticks += 1
    while ticks and _tick_ns(ticks) > duration_ns:
        ticks -= 1
    return ticks


def _tick_ns(ticks: int) -> int:
    return (ticks * SPU_TICK_NS_NUM + SPU_TICK_NS_DEN // 2) // SPU_TICK_NS_DEN


def _nibbles(values: tuple[int, int, int, int]) -> bytes:
    """Quatre valeurs (pixels 0 à 3) → deux octets « p b / e2 e1 » de SET_COLOR / SET_CONTR."""
    return bytes([values[3] << 4 | values[2], values[1] << 4 | values[0]])


def _colcon_command(bands: ColconBands) -> bytes:
    body = b""
    for band in bands:
        body += (band.first_line << 16 | len(band.columns) << 12 | band.last_line).to_bytes(4, "big")
        for column, colours, contrast in band.columns:
            body += column.to_bytes(2, "big") + _nibbles(colours) + _nibbles(contrast)
    body += (0x0FFFFFFF).to_bytes(4, "big")
    return bytes([7]) + (len(body) + 2).to_bytes(2, "big") + body


def _control(state: VobSubScreenState, stop_ticks: int | None, start: int) -> bytes:
    """Séquence de début (affichage, registres, zone, adresses, CHG_COLCON) à ``start`` et, s'il y a lieu, séquence
    d'arrêt après ``stop_ticks`` unités."""
    x1, y1, x2, y2 = state.area
    commands = (bytes([0 if state.forced else 1, 3]) + _nibbles(state.colors) + b"\x04" + _nibbles(state.contrast)
                + bytes([5, x1 >> 4, (x1 & 15) << 4 | x2 >> 8, x2 & 255, y1 >> 4, (y1 & 15) << 4 | y2 >> 8, y2 & 255])
                + b"\x06" + state.offsets[0].to_bytes(2, "big") + state.offsets[1].to_bytes(2, "big")
                + (_colcon_command(state.colcon) if state.colcon else b"") + b"\xff")
    stop = start + 4 + len(commands)
    control = (0).to_bytes(2, "big") + (stop if stop_ticks is not None else start).to_bytes(2, "big") + commands
    if stop_ticks is not None:
        control += stop_ticks.to_bytes(2, "big") + stop.to_bytes(2, "big") + b"\x02\xff"
    return control


def _body_end(state: VobSubScreenState, stop_ticks: int | None, time_ns: int) -> int:
    """Fin des octets d'origine recopiés : paquet entier (champs lus comme dans la source), sinon données de pixels
    seules si les commandes ajoutées n'y tiennent pas ; aucun des deux : refus."""
    control = len(_control(state, stop_ticks, 0))
    size, pixels = int.from_bytes(state.payload[:2], "big"), int.from_bytes(state.payload[2:4], "big")
    if size + control <= MAX_SPU_SIZE:
        return size
    if max(state.offsets) < pixels and pixels + control <= MAX_SPU_SIZE:
        return pixels
    raise VobSubRetimeError(f"VobSub : paquet placé à {time_ns / 1e9:.3f} s trop grand une fois régénéré.")


def _check_fields(packet: RetimedSpuPacket, source_runs: object) -> None:
    """Paquet régénéré de taille admise, champs lus comme ceux de la source (``source_runs``) : une adresse dans
    l'en-tête ou une lecture qui déborde de la partie recopiée verrait d'autres octets ; sinon refus."""
    state = packet.state
    _body_end(state, packet.stop_ticks, packet.time_ns)
    if field_runs(packet.payload(), state.area, state.offsets) != source_runs:
        raise VobSubRetimeError(f"VobSub : image placée à {packet.time_ns / 1e9:.3f} s dont les champs lisent "
                                "l'en-tête ou les commandes du paquet, impossible à recaler sans perte.")


def _spu_payload(state: VobSubScreenState, stop_ticks: int | None) -> bytes:
    """Paquet autonome : octets d'origine après l'en-tête (champs aux mêmes adresses, anciennes commandes inertes),
    puis les séquences de :func:`_control`."""
    body = state.payload[4:_body_end(state, stop_ticks, 0)]
    start = 4 + len(body)
    control = _control(state, stop_ticks, start)
    return (start + len(control)).to_bytes(2, "big") + start.to_bytes(2, "big") + body + control


__all__ = [
    "DEFAULT_GRID_NS", "MAX_SPU_TICKS", "PgsRetime", "PgsRetimeError", "RetimedDisplaySet", "RetimedSpuPacket", "Span",
    "BitmapRetimeError", "VobSubRetime", "VobSubRetimeError", "edited_spans", "retime_pgs", "retime_vobsub",
]
