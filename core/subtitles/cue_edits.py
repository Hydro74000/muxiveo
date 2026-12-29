"""Retouches des répliques d'une piste : identité par le texte et le début, modèle fermé, opérations d'édition.

Instants sur l'axe source (``core/subtitles/cues.py``). Règles : plan ``2026-12-19-plan-retouche-repliques.md``.
"""
from __future__ import annotations

import math
import re
import unicodedata
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping, Sequence, TypeVar

from core.workflows.subtitle_sync import format_time

from .cues import SubtitleCue, SubtitleCueTrack

EDITS_VERSION = 1
#: Jumelles : même signe, débuts reliés de proche en proche par des écarts de cette taille au plus (ms).
TWIN_GAP_MS = 20.0
_EPS_MS = 1e-3
#: En deçà, une borne retouchée est celle du fichier (résolution des formats : 1 ms au mieux).
_SAME_MS = 0.5

#: Motifs d'une retouche non appliquée (``IgnoredGroup.reason``).
REASON_NOT_FOUND = "réplique d'origine introuvable"
REASON_AMBIGUOUS = "répliques d'origine confondues"
REASON_TIMES = "horaires impossibles"
REASON_INCOMPLETE = "image incomplète"
REASON_IMAGE = "texte, scission et fusion sans effet sur une piste gardée en image"

_BLOCK = re.compile(r"\{[^}]*\}")
_ESCAPE = re.compile(r"\\[hNn]")


class CueEditError(ValueError):
    """Retouche impossible ou document de retouches invalide."""


# ── Identité ────────────────────────────────────────────────────────────────────────────────────────────────────
def text_sign(text: str) -> str:
    """Signe d'un texte visible, le même pour tous les lecteurs : ses lettres et chiffres, à défaut ses autres
    caractères ; échappements ASS et blocs ``{…}`` (gardés par le repli FFmpeg seul) écartés. Vide : rien d'affiché."""
    full, bare = (unicodedata.normalize("NFKC", item).casefold()
                  for item in (text, _ESCAPE.sub(" ", _BLOCK.sub(" ", text))))
    return "".join(char for char in bare if char.isalnum()) or _compact(bare) or _compact(full)


def _compact(text: str) -> str:
    return "".join(text.split())


def cue_sign(cue: SubtitleCue) -> str:
    """Signe d'une réplique : clé d'état d'écran d'une piste image (texte reconnu ou non), sinon son texte."""
    return f"image:{cue.image}" if cue.image is not None else text_sign(cue.text)


@dataclass(frozen=True)
class CueKey:
    """Réplique d'origine : signe et début de chacune de ses jumelles."""

    sign: str
    starts: tuple[float, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.sign, str) or not self.sign:
            raise CueEditError("Retouche : signe de réplique vide.")
        object.__setattr__(self, "starts", tuple(_number(value, "début") for value in self.starts))
        if not self.starts or any(not -_EPS_MS <= after - before <= TWIN_GAP_MS + _EPS_MS
                                  for before, after in zip(self.starts, self.starts[1:])):
            raise CueEditError("Retouche : débuts de réplique invalides.")

    def near(self, other: CueKey) -> bool:
        """Vrai si un même événement peut répondre aux deux clés."""
        return self.sign == other.sign and any(abs(a - b) <= TWIN_GAP_MS + _EPS_MS
                                               for a in self.starts for b in other.starts)


@dataclass(frozen=True)
class CueEvent:
    """Événement du fichier, de durée nulle compris (``end_ms`` ≤ ``start_ms``)."""

    start_ms: float
    end_ms: float
    sign: str


def resolve_keys(keys: Sequence[CueKey], events: Sequence[CueEvent]) -> list[tuple[int, ...] | None]:
    """Rangs des événements de chaque clé : ceux de même signe à 20 ms au plus d'un de ses débuts, s'il y en a autant ;
    ``None`` : clé introuvable, ou dont un événement répond aussi à une autre."""
    by_sign: dict[str, list[tuple[float, int]]] = {}
    for rank, event in enumerate(events):
        by_sign.setdefault(event.sign, []).append((event.start_ms, rank))
    for found in by_sign.values():
        found.sort()
    resolved: list[tuple[int, ...] | None] = []
    owners: dict[int, list[int]] = {}
    for index, key in enumerate(keys):
        candidates = by_sign.get(key.sign, [])
        ranks: dict[int, None] = {}
        for start in key.starts:
            low = bisect_left(candidates, (start - TWIN_GAP_MS - _EPS_MS, -1))
            high = bisect_right(candidates, (start + TWIN_GAP_MS + _EPS_MS, len(events)))
            ranks.update(dict.fromkeys(rank for _start, rank in candidates[low:high]))
        for rank in ranks:
            owners.setdefault(rank, []).append(index)
        resolved.append(tuple(sorted(ranks, key=lambda rank: (events[rank].start_ms, rank)))
                        if len(ranks) == len(key.starts) else None)
    for claims in owners.values():
        if len(claims) > 1:
            for index in claims:
                resolved[index] = None
    return resolved


def _twin_groups(ranks: Iterable[int], events: Sequence[CueEvent]) -> list[tuple[int, ...]]:
    """Événements réunis en jumelles, dans l'ordre de leur début."""
    groups: list[list[int]] = []
    last: dict[str, list[int]] = {}
    for rank in sorted(ranks, key=lambda rank: (events[rank].start_ms, rank)):
        event = events[rank]
        group = last.get(event.sign)
        if group is None or event.start_ms - events[group[-1]].start_ms > TWIN_GAP_MS + _EPS_MS:
            group = []
            groups.append(group)
            last[event.sign] = group
        group.append(rank)
    return [tuple(group) for group in groups]


# ── Modèle ──────────────────────────────────────────────────────────────────────────────────────────────────────
def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise CueEditError(f"Retouche : {name} invalide.")
    return round(float(value), 3)


def _bounds(item: CueOrigin | CueResult) -> None:
    for name in ("start_ms", "end_ms"):
        if getattr(item, name) is not None:
            object.__setattr__(item, name, _number(getattr(item, name), name))
    if item.start_ms is not None and item.end_ms is not None and item.end_ms <= item.start_ms:
        raise CueEditError("Retouche : fin antérieure au début.")


@dataclass(frozen=True)
class CueOrigin:
    """Réplique d'origine et ses bornes retouchées tant qu'elle est entière (``None`` : celle du fichier)."""

    key: CueKey
    start_ms: float | None = None
    end_ms: float | None = None

    def __post_init__(self) -> None:
        _bounds(self)


@dataclass(frozen=True)
class CueResult:
    """Réplique écrite, tirée des origines ``first`` à ``last`` du groupe. ``None`` : début de ``first``, fin de
    ``last`` (bornes retouchées comprises), textes des origines, position de ``first``."""

    first: int
    last: int
    start_ms: float | None = None
    end_ms: float | None = None
    text: str | None = None
    top: bool | None = None

    def __post_init__(self) -> None:
        for name in ("first", "last"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise CueEditError(f"Retouche : {name} invalide.")
        if self.text is not None and (not isinstance(self.text, str) or not self.text.strip()):
            raise CueEditError("Retouche : texte vide.")
        if self.top is not None and not isinstance(self.top, bool):
            raise CueEditError("Retouche : position invalide.")
        _bounds(self)


_Timed = TypeVar("_Timed", CueOrigin, CueResult)


@dataclass(frozen=True)
class CueGroup:
    """Répliques d'origine remplacées par ``results`` : retouche, scission, fusion ou suppression (aucun résultat).
    Résultats dans l'ordre ; deux voisins peuvent partager une origine, bornes intérieures et textes alors écrits."""

    origins: tuple[CueOrigin, ...]
    results: tuple[CueResult, ...] = ()

    def __post_init__(self) -> None:
        starts = [origin.key.starts[0] for origin in self.origins]
        if not starts or starts != sorted(starts):
            raise CueEditError("Retouche : répliques d'origine absentes ou en désordre.")
        for result in self.results:
            if not result.first <= result.last < len(self.origins):
                raise CueEditError("Retouche : rang d'origine hors du groupe.")
        for before, after in zip(self.results, self.results[1:]):
            if after.first < before.last:
                raise CueEditError("Retouche : répliques composées qui se croisent.")
            if after.first == before.last and None in (before.end_ms, before.text, after.start_ms, after.text):
                raise CueEditError("Retouche : borne ou texte d'une réplique scindée absent.")

    @property
    def composed(self) -> bool:
        """Vrai si le groupe change autre chose que les bornes d'origine ou la présence de ses répliques."""
        return any(result != CueResult(result.first, result.first) for result in self.results)

    def kept(self) -> list[int]:
        """Rangs des origines encore présentes dans un résultat."""
        return [rank for rank in range(len(self.origins))
                if any(result.first <= rank <= result.last for result in self.results)]


@dataclass(frozen=True)
class CueEdits:
    """Retouches d'une piste, immuables ; une réplique d'origine appartient à un groupe au plus."""

    groups: tuple[CueGroup, ...] = ()

    def __post_init__(self) -> None:
        by_sign: dict[str, list[tuple[float, int]]] = {}
        origins = [origin for group in self.groups for origin in group.origins]
        for index, origin in enumerate(origins):
            by_sign.setdefault(origin.key.sign, []).extend((start, index) for start in origin.key.starts)
        for starts in by_sign.values():
            starts.sort()
            if any(a[1] != b[1] and b[0] - a[0] <= TWIN_GAP_MS + _EPS_MS for a, b in zip(starts, starts[1:])):
                raise CueEditError("Retouche : une réplique d'origine appartient à deux groupes.")

    def __bool__(self) -> bool:
        return bool(self.groups)

    def without(self, *groups: CueGroup) -> CueEdits:
        return CueEdits(tuple(group for group in self.groups if group not in groups))

    def translated(self, shift_ms: float) -> CueEdits:
        """Mêmes retouches pour une piste lue ``shift_ms`` plus tard (autre origine du fichier)."""
        def moved(item: _Timed) -> _Timed:
            return replace(item, start_ms=None if item.start_ms is None else item.start_ms + shift_ms,
                           end_ms=None if item.end_ms is None else item.end_ms + shift_ms)

        return CueEdits(tuple(CueGroup(
            tuple(replace(moved(origin), key=CueKey(origin.key.sign, tuple(start + shift_ms for start in origin.key.starts)))
                  for origin in group.origins),
            tuple(moved(result) for result in group.results)) for group in self.groups)) if shift_ms else self

    def to_dict(self) -> dict[str, Any]:
        """Document JSON ; valeurs non retouchées omises."""
        def present(**values: Any) -> dict[str, Any]:
            return {name: value for name, value in values.items() if value is not None}

        return {"version": EDITS_VERSION, "groups": [{
            "origins": [present(sign=item.key.sign, starts_ms=list(item.key.starts), start_ms=item.start_ms,
                                end_ms=item.end_ms) for item in group.origins],
            "results": [present(first=item.first, last=item.last, start_ms=item.start_ms, end_ms=item.end_ms,
                                text=item.text, top=item.top) for item in group.results],
        } for group in self.groups]}

    @classmethod
    def from_dict(cls, payload: Any) -> CueEdits:
        """Document fermé : clé inconnue, absente ou contradictoire refusée (:class:`CueEditError`)."""
        document = _fields(payload, {"version", "groups"})
        if type(document["version"]) is not int or document["version"] != EDITS_VERSION:
            raise CueEditError("Retouches : version non prise en charge.")
        groups = []
        for item in _items(document["groups"]):
            group = _fields(item, {"origins", "results"})
            origins = []
            for entry in _items(group["origins"]):
                values = _fields(entry, {"sign", "starts_ms"}, {"start_ms", "end_ms"})
                key = CueKey(values.pop("sign"), tuple(_items(values.pop("starts_ms"))))
                origins.append(CueOrigin(key, **values))
            results = [CueResult(**_fields(entry, {"first", "last"}, {"start_ms", "end_ms", "text", "top"}))
                       for entry in _items(group["results"])]
            groups.append(CueGroup(tuple(origins), tuple(results)))
        return cls(tuple(groups))


def _items(value: Any) -> Sequence[Any]:
    if not isinstance(value, (list, tuple)):
        raise CueEditError("Retouches : liste attendue.")
    return value


def _fields(value: Any, required: set[str], optional: Iterable[str] = ()) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise CueEditError("Retouches : objet attendu.")
    if missing := required - set(value):
        raise CueEditError(f"Retouches : champ absent ({', '.join(sorted(missing))}).")
    if unknown := {str(name) for name in value} - required - set(optional):
        raise CueEditError(f"Retouches : champ inconnu ({', '.join(sorted(unknown))}).")
    if empty := [name for name, item in value.items() if item is None]:
        raise CueEditError(f"Retouches : champ vide ({', '.join(empty)}).")
    return dict(value)


# ── Résolution ──────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class ResolvedGroup:
    """Groupe et rangs des événements de chacune de ses origines ; ``reason`` non vide : groupe entier ignoré.
    Des jumelles de fins différentes gardent chacune ses bornes non retouchées : celle qui n'aurait plus de durée n'est
    pas écrite, une autre au moins l'est toujours."""

    group: CueGroup
    events: tuple[tuple[int, ...], ...] = ()
    reason: str = ""

    @property
    def start_ms(self) -> float:
        return self.group.origins[0].key.starts[0]

    @property
    def warning(self) -> str:
        """Motif d'un groupe ignoré, horodaté (axe source)."""
        return unapplied(self.start_ms, self.reason)


def unapplied(start_ms: float, reason: str) -> str:
    """Avertissement d'une retouche non appliquée, horodaté (axe source)."""
    return f"Retouche non appliquée à {'-' if start_ms < 0 else ''}{format_time(abs(start_ms))} : {reason}."


def resolve_edits(edits: CueEdits, events: Sequence[CueEvent], *, composed: bool = True) -> list[ResolvedGroup]:
    """Groupes applicables à ces événements, même décision à l'affichage et à l'écriture : toutes les origines
    présentes, durées positives et débuts dans l'ordre. ``composed=False`` : bornes d'origine et suppressions seules
    (piste gardée en image)."""
    keys = [origin.key for group in edits.groups for origin in group.origins]
    found = iter(resolve_keys(keys, events))
    resolved = []
    for group in edits.groups:
        ranks = [next(found) for _origin in group.origins]
        if any(item is None for item in ranks):
            present = {event.sign for event in events}
            known = all(origin.key.sign in present for origin in group.origins)
            resolved.append(ResolvedGroup(group, reason=REASON_AMBIGUOUS if known else REASON_NOT_FOUND))
            continue
        matched = tuple(item for item in ranks if item is not None)
        spans = [_origin_span(origin, [events[rank] for rank in item]) for origin, item in zip(group.origins, matched)]
        if composed:
            spans = [(spans[item.first][0] if item.start_ms is None else item.start_ms,
                      spans[item.last][1] if item.end_ms is None else item.end_ms) for item in group.results]
        else:
            spans = [spans[rank] for rank in group.kept()]
        valid = (all(end > start for start, end in spans)
                 and (not composed or all(a[0] <= b[0] for a, b in zip(spans, spans[1:]))))
        resolved.append(ResolvedGroup(group, matched, "" if valid else REASON_TIMES))
    return resolved


def twins_shown(ranks: Sequence[int], events: Sequence[CueEvent]) -> tuple[int, ...]:
    """Jumelles affichées : celles de durée nulle ne comptent que seules."""
    return tuple(rank for rank in ranks if events[rank].end_ms > events[rank].start_ms) or tuple(ranks)


def twins_span(twins: Sequence[CueEvent]) -> tuple[float, float]:
    """Bornes affichées de jumelles."""
    shown = [twins[rank] for rank in twins_shown(range(len(twins)), twins)]
    return min(event.start_ms for event in shown), max(event.end_ms for event in shown)


def _origin_span(origin: CueOrigin, twins: Sequence[CueEvent]) -> tuple[float, float]:
    start, end = twins_span(twins)
    return start if origin.start_ms is None else origin.start_ms, end if origin.end_ms is None else origin.end_ms


# ── Édition ─────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class _Unit:
    """Réplique d'origine éditable : jumelles réunies (``cue`` : la première, bornes de toutes)."""

    key: CueKey
    cue: SubtitleCue
    order: int
    members: tuple[int, ...]


@dataclass(frozen=True)
class _Piece:
    """Résultat pendant l'édition : rangs d'unités de la piste au lieu de rangs dans le groupe."""

    first: int
    last: int
    start_ms: float | None = None
    end_ms: float | None = None
    text: str | None = None
    top: bool | None = None


@dataclass(frozen=True)
class EditedRow:
    """Réplique telle qu'elle sera écrite. ``units`` : répliques d'origine dont elle est tirée ; ``place`` : rang parmi
    les résultats de son groupe."""

    cue: SubtitleCue
    units: tuple[int, ...]
    edited: bool = False
    place: int = 0


@dataclass
class _Draft:
    """Groupes ouverts par une opération."""

    units: set[int]
    bounds: dict[int, tuple[float | None, float | None]]
    pieces: list[_Piece]
    opened: list[CueGroup]


def tidy_text(text: str) -> str:
    """Texte d'une réplique tel qu'il sera écrit : lignes sans blancs de bord, lignes vides retirées."""
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


@dataclass(frozen=True)
class EditedTrack:
    """Répliques d'une piste sous ses retouches. Chaque opération rend de nouvelles :class:`CueEdits`, sans rien
    changer ici. ``composed=False`` : piste gardée en image, qui n'admet que durées et suppressions ; ses scissions,
    fusions et textes restent enregistrés, sans effet (``inactive``)."""

    source: tuple[SubtitleCue, ...]
    edits: CueEdits = CueEdits()
    instants: tuple[tuple[float, str], ...] = ()
    composed: bool = True
    #: Répliques à afficher et à mesurer : celles du fichier, retouchées remplacées.
    cues: tuple[SubtitleCue, ...] = field(init=False, repr=False)
    rows: tuple[EditedRow, ...] = field(init=False, repr=False)
    #: Répliques d'origine supprimées.
    deleted: tuple[EditedRow, ...] = field(init=False, repr=False)
    #: Retouches non appliquées à cette lecture, conservées.
    ignored: tuple[ResolvedGroup, ...] = field(init=False, repr=False)
    inactive: tuple[CueGroup, ...] = field(init=False, repr=False)
    _units: tuple[_Unit, ...] = field(init=False, repr=False)
    #: Groupe d'une unité et unités de ce groupe, dans l'ordre de ses origines.
    _groups: dict[int, tuple[CueGroup, tuple[int, ...]]] = field(init=False, repr=False)
    _events: tuple[CueEvent, ...] = field(init=False, repr=False)

    @classmethod
    def of(cls, track: SubtitleCueTrack, edits: CueEdits = CueEdits(), *, composed: bool = True) -> EditedTrack:
        return cls(track.cues, edits, track.instants, composed)

    def __post_init__(self) -> None:
        members = (*self.source, *(SubtitleCue(start, start, text, plain=" ".join(text.split()),
                                               lines=tuple(text.splitlines())) for start, text in self.instants))
        events = tuple(CueEvent(cue.start_ms, cue.end_ms, cue_sign(cue)) for cue in members)
        resolved = resolve_edits(self.edits, events, composed=self.composed)
        applied = [item for item in resolved if not item.reason]
        # Unités des retouches d'abord (clé enregistrée, même si cette lecture grouperait autrement), puis les autres.
        found: list[tuple[CueKey, tuple[int, ...], CueGroup | None]] = []
        claimed: set[int] = set()
        for item in applied:
            for origin, ranks in zip(item.group.origins, item.events):
                found.append((origin.key, ranks, item.group))
                claimed.update(ranks)
        for ranks in _twin_groups((rank for rank, event in enumerate(events)
                                   if rank not in claimed and event.sign), events):
            if any(rank < len(self.source) for rank in ranks):
                found.append((CueKey(events[ranks[0]].sign, tuple(events[rank].start_ms for rank in ranks)), ranks, None))
        found.sort(key=lambda entry: entry[0].starts[0])  # tri stable : rangs d'un groupe gardés
        units: list[_Unit] = []
        belonging: dict[int, list[int]] = {}
        for index, (key, ranks, group) in enumerate(found):
            lead = members[next((rank for rank in ranks if rank < len(self.source)), ranks[0])]
            if len(ranks) > 1:
                start, end = twins_span([events[rank] for rank in ranks])
                lead = replace(lead, start_ms=start, end_ms=end)
            units.append(_Unit(key, lead, min(ranks), ranks))
            if group is not None:
                belonging.setdefault(id(group), []).append(index)
        groups = {index: (item.group, tuple(belonging[id(item.group)]))
                  for item in applied for index in belonging[id(item.group)]}
        for name, value in (("_units", tuple(units)), ("_groups", groups), ("_events", events),
                            ("ignored", tuple(item for item in resolved if item.reason)),
                            ("inactive", () if self.composed else tuple(
                                item.group for item in applied if item.group.composed))):
            object.__setattr__(self, name, value)
        self._build_rows(members)

    def _build_rows(self, members: Sequence[SubtitleCue]) -> None:
        rows, deleted, edited = [], [], []
        done: set[int] = set()
        replaced: set[int] = set()
        for index, unit in enumerate(self._units):
            if index in done:
                continue
            if index not in self._groups:
                rows.append(EditedRow(unit.cue, (index,)))
                continue
            draft = self._open((index,))
            done |= draft.units
            replaced.update(rank for item in draft.units for rank in self._units[item].members)
            covered: set[int] = set()
            for place, piece in enumerate(self._shown(draft)):
                row = EditedRow(self._cue(piece, draft, place), self._covered(piece, draft), True, place)
                covered.update(row.units)
                edited.append(row)
            deleted += [EditedRow(self._units[item].cue, (item,), True) for item in sorted(draft.units - covered)]
        rows += edited
        rows.sort(key=lambda row: (row.cue.start_ms, row.units, row.place))
        cues = self.source
        if replaced:
            kept = [cue for rank, cue in enumerate(self.source) if rank not in replaced]
            cues = tuple(sorted([*kept, *(row.cue for row in edited)], key=lambda cue: cue.start_ms))
        for name, value in (("rows", tuple(rows)), ("deleted", tuple(deleted)), ("cues", cues)):
            object.__setattr__(self, name, value)

    def origins(self, row: EditedRow) -> tuple[SubtitleCue, ...]:
        """Répliques du fichier dont celle-ci est tirée."""
        return tuple(self._units[unit].cue for unit in row.units)

    def whole(self, row: EditedRow) -> bool:
        """Vrai : toute une réplique d'origine, seule ; faux : fusion, ou partie (même la dernière) d'une scission."""
        if len(row.units) != 1 or row.units[0] not in self._groups:
            return len(row.units) == 1
        group, units = self._groups[row.units[0]]
        rank = units.index(row.units[0])
        results = [item for item in group.results if item.first <= rank <= item.last]
        return len(results) == 1 and results[0].start_ms is None and results[0].end_ms is None

    def rows_by_cue(self) -> dict[tuple[str, int], EditedRow]:
        """Réplique éditable de chaque réplique de ``cues``, par identifiant ; la même pour des jumelles."""
        found: dict[tuple[str, int], EditedRow] = {}
        for row in self.rows:
            cues = [row.cue] if row.edited else [self.source[rank] for rank in self._units[row.units[0]].members
                                                 if rank < len(self.source)]
            found.update((cue.cue_id, row) for cue in cues if cue.cue_id is not None)
        return found

    def editable(self, row: EditedRow) -> bool:
        """Faux : état d'écran incomplet d'une piste gardée en image, que rien ne sait réécrire."""
        return self.composed or all(self.source[rank].complete for unit in row.units
                                    for rank in self._units[unit].members if rank < len(self.source))

    def image_bounds(self) -> dict[int, tuple[float | None, float | None] | None]:
        """Piste gardée en image : bornes retouchées de ses états (rang de lecture ; borne ``None`` : celle du
        fichier), ``None`` pour un état supprimé. Jumelle qui n'aurait plus de durée : supprimée."""
        deleted = {row.units[0] for row in self.deleted}
        changed: dict[int, tuple[float | None, float | None] | None] = {}
        for unit, (group, units) in self._groups.items():
            origin = group.origins[units.index(unit)]
            for rank in self._units[unit].members:
                start = self._events[rank].start_ms if origin.start_ms is None else origin.start_ms
                end = self._events[rank].end_ms if origin.end_ms is None else origin.end_ms
                if unit in deleted:
                    changed[rank] = None
                elif (origin.start_ms, origin.end_ms) != (None, None):
                    changed[rank] = (origin.start_ms, origin.end_ms) if end > start else None
        return changed

    # ── Lecture d'un groupe ─────────────────────────────────────────────────────────────────────────────────────
    def _open(self, units: Iterable[int]) -> _Draft:
        """Groupes de ces unités (une unité intacte : sa réplique entière), réunis."""
        draft = _Draft(set(), {}, [], [])
        for unit in sorted(units):
            if unit in draft.units:
                continue
            if unit not in self._groups:
                draft.units.add(unit)
                draft.pieces.append(_Piece(unit, unit))
                continue
            group, ranks = self._groups[unit]
            draft.opened.append(group)
            draft.units.update(ranks)
            draft.bounds.update({index: (origin.start_ms, origin.end_ms)
                                 for index, origin in zip(ranks, group.origins)})
            draft.pieces += [_Piece(ranks[item.first], ranks[item.last], item.start_ms, item.end_ms, item.text, item.top)
                             for item in group.results]
        draft.pieces.sort(key=lambda piece: (piece.first, piece.last))
        return draft

    def _shown(self, draft: _Draft) -> list[_Piece]:
        """Résultats affichés : ceux du groupe, ou chaque origine encore présente d'une piste gardée en image."""
        if self.composed:
            return draft.pieces
        return [_Piece(unit, unit) for unit in sorted(
            {unit for piece in draft.pieces for unit in self._covered(piece, draft)})]

    @staticmethod
    def _covered(piece: _Piece, draft: _Draft) -> tuple[int, ...]:
        return tuple(unit for unit in sorted(draft.units) if piece.first <= unit <= piece.last)

    def _default(self, piece: _Piece, draft: _Draft) -> tuple[float, float]:
        """Bornes sans celles du résultat : bornes retouchées des origines, sinon celles du fichier."""
        start, end = draft.bounds.get(piece.first, (None, None))[0], draft.bounds.get(piece.last, (None, None))[1]
        return (self._units[piece.first].cue.start_ms if start is None else start,
                self._units[piece.last].cue.end_ms if end is None else end)

    def _own_text(self, piece: _Piece, draft: _Draft) -> str:
        return "\n".join(text for unit in self._covered(piece, draft) if (text := self._units[unit].cue.text))

    def _cue(self, piece: _Piece, draft: _Draft, place: int) -> SubtitleCue:
        """Réplique affichée d'un résultat, d'identité propre (jamais celle d'une réplique du fichier)."""
        unit = self._units[piece.first]
        start, end = self._default(piece, draft)
        text = self._own_text(piece, draft) if piece.text is None else piece.text
        lines = tuple(line for line in text.splitlines() if line.strip())
        lead = self._units[min(draft.units)]
        return replace(
            unit.cue, start_ms=start if piece.start_ms is None else piece.start_ms,
            end_ms=end if piece.end_ms is None else piece.end_ms, text=text, plain=" ".join(lines), lines=lines,
            cue_id=(f"{unit.cue.cue_id[0] if unit.cue.cue_id else ''}#retouche:{lead.order}", place),
            position=unit.cue.position if piece.top is None else "top" if piece.top else "bottom",
            image=unit.cue.image if piece.first == piece.last else None)

    # ── Opérations ──────────────────────────────────────────────────────────────────────────────────────────────
    def retimed(self, row: EditedRow, *, start_ms: float | None = None, end_ms: float | None = None) -> CueEdits:
        """Bornes changées (``None`` : inchangée), sans effet sur les autres répliques."""
        draft, index = self._opened(row)
        if not self.composed:
            draft.bounds[row.units[0]] = self._origin_bounds(row.units[0], draft, start_ms, end_ms)
            return self._closed(draft)
        piece = draft.pieces[index]
        before, after = self._shared(draft, index)
        if piece.first == piece.last and not (before or after) and piece.start_ms is None and piece.end_ms is None:
            draft.bounds[piece.first] = self._origin_bounds(piece.first, draft, start_ms, end_ms)
            return self._closed(draft)
        draft.pieces[index] = self._rebounded(
            piece, draft, index, row.cue.start_ms if start_ms is None else start_ms,
            row.cue.end_ms if end_ms is None else end_ms)
        return self._closed(draft)

    def with_text(self, row: EditedRow, text: str) -> CueEdits:
        """Texte remplacé ; vide : réplique supprimée."""
        return self.with_texts([(row, text)])

    def with_texts(self, texts: Sequence[tuple[EditedRow, str | None]]) -> CueEdits:
        """Textes remplacés d'un coup (une réplique au plus une fois) ; vide : réplique supprimée ; ``None`` : texte
        d'origine rendu, le reste gardé."""
        if any(text is None or tidy_text(text) for _row, text in texts):
            self._composable()
        for row, _text in texts:
            self._rank(row)
        if not self.composed:
            return self.without_rows([row for row, _text in texts])
        by_row = {(row.units, row.place): None if text is None else tidy_text(text) for row, text in texts}
        drafts = []
        for draft, rows in self._drafts([row for row, _text in texts]):
            wanted = {self._piece_index(draft, row): by_row[row.units, row.place] for row in rows}
            pieces: list[_Piece] = []
            for index, piece in enumerate(draft.pieces):
                if index in wanted:
                    text = wanted[index]
                    if text == "":
                        continue
                    if text is None or text == tidy_text(self._own_text(piece, draft)):
                        text = self._own_text(piece, draft) if any(self._shared(draft, index)) else None
                    piece = replace(piece, text=text)
                pieces.append(piece)
            draft.pieces = pieces
            drafts.append(draft)
        return self._closed(*drafts)

    def with_top(self, row: EditedRow, top: bool) -> CueEdits:
        """Réplique placée en haut ou en bas de l'image."""
        draft, index = self._opened(row, text_only=True)
        draft.pieces[index] = replace(draft.pieces[index], top=self._top(draft.pieces[index].first, top))
        return self._closed(draft)

    def split(self, row: EditedRow, at_ms: float, before_text: str, after_text: str) -> CueEdits:
        """Réplique coupée en deux à ``at_ms``, un texte pour chaque partie."""
        before_text, after_text = tidy_text(before_text), tidy_text(after_text)
        if not row.cue.start_ms < at_ms < row.cue.end_ms:
            raise CueEditError("Scission hors de la réplique.")
        if not before_text or not after_text:
            raise CueEditError("Scission : une des deux parties n'a pas de texte.")
        draft, index = self._opened(row, text_only=True)
        piece = draft.pieces[index]
        covered = self._covered(piece, draft)
        spans = {unit: self._default(_Piece(unit, unit), draft) for unit in covered}
        left = max((unit for unit in covered if spans[unit][0] < at_ms), default=covered[0])
        right = left if left == covered[-1] or at_ms < spans[left][1] else covered[covered.index(left) + 1]
        draft.pieces[index:index + 1] = [
            replace(piece, last=left, end_ms=at_ms, text=before_text),
            replace(piece, first=right, start_ms=at_ms, text=after_text,
                    top=None if piece.top is None else self._top(right, piece.top))]
        return self._closed(draft)

    def merged(self, rows: Sequence[EditedRow]) -> CueEdits:
        """Répliques consécutives réunies : style et position de la première, textes l'un sous l'autre. Parties d'une
        même réplique : elle retrouve son texte et ses balises si rien n'y a été changé."""
        self._composable()
        ranks = sorted(self._rank(row) for row in rows)
        if len(ranks) < 2 or ranks != list(range(ranks[0], ranks[-1] + 1)):
            raise CueEditError("Fusion : deux répliques consécutives au moins.")
        chosen = [self.rows[rank] for rank in ranks]
        draft = self._open({unit for row in chosen for unit in row.units})
        indexes = sorted(self._piece_index(draft, row) for row in chosen)
        if indexes != list(range(indexes[0], indexes[-1] + 1)):
            raise CueEditError("Fusion : une autre réplique est tirée des mêmes répliques d'origine.")
        pieces = [draft.pieces[index] for index in indexes]
        text = tidy_text("\n".join(row.cue.text for row in chosen))
        joined = _Piece(min(piece.first for piece in pieces), max(piece.last for piece in pieces), text=text or None)
        joined = replace(joined, top=self._top(joined.first, chosen[0].cue.position == "top"))
        draft.pieces[indexes[0]:indexes[-1] + 1] = [joined]
        index = indexes[0]
        if not any(self._shared(draft, index)) and _compact(text) == _compact(self._own_text(joined, draft)):
            joined = replace(joined, text=None)
        start_ms, end_ms = min(row.cue.start_ms for row in chosen), max(row.cue.end_ms for row in chosen)
        if joined.first == joined.last and joined.text is None:  # toutes ses parties réunies : réplique de nouveau entière
            draft.bounds[joined.first] = self._origin_bounds(joined.first, draft, start_ms, end_ms)
            draft.pieces[index] = joined
        else:
            draft.pieces[index] = self._rebounded(joined, draft, index, start_ms, end_ms)
        return self._closed(draft)

    def without_rows(self, rows: Sequence[EditedRow]) -> CueEdits:
        """Répliques supprimées. Piste gardée en image : l'état disparaît, et avec lui les compositions (sans effet)
        qui en étaient tirées, leurs autres répliques redevenant entières."""
        for row in rows:
            self._rank(row)
        if self.composed:
            drafts = []
            for draft, chosen in self._drafts(rows):
                gone = {self._piece_index(draft, row) for row in chosen}
                draft.pieces = [piece for index, piece in enumerate(draft.pieces) if index not in gone]
                drafts.append(draft)
            return self._closed(*drafts)
        draft = self._open({unit for row in rows for unit in row.units})
        dropped = {row.units[0] for row in rows}
        touched = {unit for piece in draft.pieces for unit in self._covered(piece, draft)
                   if dropped & set(self._covered(piece, draft))}
        draft.pieces = [piece for piece in draft.pieces if not dropped & set(self._covered(piece, draft))]
        held = {unit for piece in draft.pieces for unit in self._covered(piece, draft)}
        draft.pieces += [_Piece(unit, unit) for unit in sorted(touched - dropped - held)]
        draft.pieces.sort(key=lambda piece: (piece.first, piece.last))
        return self._closed(draft)

    def restored(self, rows: Sequence[EditedRow]) -> CueEdits:
        """Répliques d'origine rendues, avec toutes celles de leur groupe (``rows`` : affichées ou supprimées). Piste
        gardée en image : refusé si une autre, retouchée, occupe leur place (une seule image à la fois)."""
        draft = self._open({unit for row in rows for unit in row.units})
        edits = self.edits.without(*draft.opened)
        if not self.composed:
            after = EditedTrack(self.source, edits, self.instants, composed=False).rows
            back = [row.cue for row in after if draft.units.intersection(row.units)]
            taken = next((row.cue for row in after if row.edited and any(
                row.cue.start_ms < cue.end_ms - _SAME_MS and cue.start_ms < row.cue.end_ms - _SAME_MS for cue in back)), None)
            if taken is not None:
                raise CueEditError("Une autre réplique retouchée occupe sa place : la déplacer ou la rétablir d'abord.")
        return edits

    # ── Détail des opérations ───────────────────────────────────────────────────────────────────────────────────
    def _composable(self) -> None:
        if not self.composed:
            raise CueEditError("Piste gardée en image : durée et suppression seulement.")

    def _rank(self, row: EditedRow) -> int:
        try:
            return self.rows.index(row)
        except ValueError:
            raise CueEditError("Réplique absente de la piste.") from None

    def _opened(self, row: EditedRow, *, text_only: bool = False) -> tuple[_Draft, int]:
        if text_only:
            self._composable()
        self._rank(row)
        draft = self._open(row.units)
        return draft, self._piece_index(draft, row) if self.composed else -1

    def _drafts(self, rows: Sequence[EditedRow]) -> list[tuple[_Draft, list[EditedRow]]]:
        """Groupes de ces répliques, chacun ouvert à part : deux groupes imbriqués ne se mêlent pas."""
        by_group: dict[tuple[int, ...], list[EditedRow]] = {}
        for row in rows:
            unit = row.units[0]
            by_group.setdefault(self._groups[unit][1] if unit in self._groups else row.units, []).append(row)
        return [(self._open(units), chosen) for units, chosen in by_group.items()]

    def _piece_index(self, draft: _Draft, row: EditedRow) -> int:
        """Rang du résultat de ``row`` parmi ceux du groupe ouvert."""
        members = self._groups[row.units[0]][1] if row.units[0] in self._groups else row.units
        return [index for index, piece in enumerate(draft.pieces) if piece.first in members][row.place]

    @staticmethod
    def _shared(draft: _Draft, index: int) -> tuple[bool, bool]:
        """Première et dernière origines partagées avec le résultat précédent, suivant."""
        piece, pieces = draft.pieces[index], draft.pieces
        return (index > 0 and pieces[index - 1].last == piece.first,
                index + 1 < len(pieces) and pieces[index + 1].first == piece.last)

    def _top(self, unit: int, top: bool) -> bool | None:
        return None if (self._units[unit].cue.position == "top") == top else top

    def _origin_bounds(self, unit: int, draft: _Draft, start_ms: float | None,
                       end_ms: float | None) -> tuple[float | None, float | None]:
        start, end = draft.bounds.get(unit, (None, None))
        cue = self._units[unit].cue
        if start_ms is not None:
            start = None if abs(start_ms - cue.start_ms) < _SAME_MS else start_ms
        if end_ms is not None:
            end = None if abs(end_ms - cue.end_ms) < _SAME_MS else end_ms
        self._check_times(cue.start_ms if start is None else start, cue.end_ms if end is None else end)
        return start, end

    def _rebounded(self, piece: _Piece, draft: _Draft, index: int, start_ms: float, end_ms: float) -> _Piece:
        """Bornes écrites dans le résultat, sauf celles que ses origines donnent déjà."""
        self._check_times(start_ms, end_ms)
        start, end = self._default(piece, draft)
        before, after = self._shared(draft, index)
        return replace(piece, start_ms=None if not before and abs(start_ms - start) < _SAME_MS else start_ms,
                       end_ms=None if not after and abs(end_ms - end) < _SAME_MS else end_ms)

    @staticmethod
    def _check_times(start_ms: float, end_ms: float) -> None:
        if not (math.isfinite(start_ms) and math.isfinite(end_ms)) or end_ms <= start_ms:
            raise CueEditError("La fin doit suivre le début.")

    def _closed(self, *drafts: _Draft) -> CueEdits:
        """Groupes refermés : un par ensemble de répliques liées, ceux revenus à l'identique retirés, comme les
        retouches ignorées qui portaient sur les mêmes répliques."""
        groups = [group for draft in drafts for group in self._regrouped(draft)]
        units = {unit for draft in drafts for unit in draft.units}
        starts: dict[str, list[CueKey]] = {}
        for unit in units:
            starts.setdefault(self._units[unit].key.sign, []).append(self._units[unit].key)
        stale = [item.group for item in self.ignored
                 if any(origin.key.near(key) for origin in item.group.origins for key in starts.get(origin.key.sign, ()))]
        replaced = {id(group) for group in (*stale, *(group for draft in drafts for group in draft.opened))}
        kept = [group for group in self.edits.groups if id(group) not in replaced]
        edits = CueEdits(tuple(sorted([*kept, *groups], key=lambda group: group.origins[0].key.starts)))
        # Les deux lectures (texte, image) : une durée changée sur l'image ne rend jamais une scission impossible.
        if any(item.reason for composed in (True, False)
               for item in resolve_edits(CueEdits(tuple(groups)), self._events, composed=composed)):
            raise CueEditError("Horaires impossibles pour cette réplique.")
        return edits

    def _regrouped(self, draft: _Draft) -> list[CueGroup]:
        groups: list[CueGroup] = []
        linked: list[list[int]] = []
        for unit in sorted(draft.units):
            if linked and any(piece.first < unit <= piece.last for piece in draft.pieces):
                linked[-1].append(unit)
            else:
                linked.append([unit])
        for units in linked:
            ranks = {unit: rank for rank, unit in enumerate(units)}
            results = tuple(CueResult(ranks[piece.first], ranks[piece.last], piece.start_ms, piece.end_ms, piece.text,
                                      piece.top) for piece in draft.pieces if piece.first in ranks)
            origins = tuple(CueOrigin(self._units[unit].key, *(draft.bounds.get(unit, (None, None)) if results
                                                               else (None, None))) for unit in units)
            if results == (CueResult(0, 0),) and origins == (CueOrigin(self._units[units[0]].key),):
                continue
            groups.append(CueGroup(origins, results))
        return groups


# ── Répliques prévues d'une piste ───────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class CuePlan:
    """Ce que la sortie écrira des répliques d'une piste : corrections par image d'une conversion en texte, puis
    retouches. Faux : la piste telle qu'elle est lue."""

    edits: CueEdits = CueEdits()
    converted: bool = False
    corrections: tuple[tuple[str, str], ...] = ()

    def __bool__(self) -> bool:
        return bool(self.edits or (self.converted and self.corrections))

    @classmethod
    def of(cls, entry: object) -> CuePlan:
        """Plan d'une piste (``TrackEntry``)."""
        converted = bool(getattr(entry, "subtitle_convert", ""))
        corrections = getattr(entry, "subtitle_corrections", None) or {}
        return cls(getattr(entry, "subtitle_edits", None) or CueEdits(), converted,
                   tuple(sorted(corrections.items())) if converted else ())

    def view(self, track: SubtitleCueTrack) -> EditedTrack:
        """Répliques éditables de la piste lue."""
        fixes = dict(self.corrections) if self.converted else {}
        cues = []
        for cue in track.cues:
            if cue.image in fixes:
                lines = tuple(line.strip() for line in fixes[cue.image].splitlines() if line.strip())
                cue = replace(cue, text="\n".join(lines), plain=" ".join(lines), lines=lines)
            cues.append(cue)
        return EditedTrack(tuple(cues), self.edits, track.instants, track.kind != "bitmap" or self.converted)

    def applied(self, track: SubtitleCueTrack, view: EditedTrack | None = None) -> SubtitleCueTrack:
        """Piste telle qu'elle sera écrite, à afficher et à mesurer ; retouches ignorées signalées. ``view`` : ses
        répliques éditables, si elles sont déjà lues."""
        if not self:
            return track
        view = view or self.view(track)
        emptied = {image for image, text in self.corrections if not text.strip()} if self.converted else set()
        return replace(track, cues=tuple(cue for cue in view.cues if cue.lines or cue.image not in emptied),
                       instants=(), warnings=(*track.warnings, *(item.warning for item in view.ignored)))
