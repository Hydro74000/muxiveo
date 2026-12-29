"""Éditeur des répliques d'une piste, sans Qt : lignes « Sortie prévue », texte, horaires, scission, fusion, suppression,
recherche et remplacement, annulation. Rend un :class:`CuePlan` ; règles : plan ``2026-12-19-plan-retouche-repliques.md``.
"""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from core.workflows.cue_gestures import MIN_CUE_MS, CueSpan, cue_fragments, drag_cue_end, drag_cue_start
from core.workflows.sync_calibration import SyncCalibration

from .cue_edits import CueEditError, CueEdits, CuePlan, EditedRow, EditedTrack, tidy_text
from .cues import SubtitleCueTrack
from .ocr_text import DOUBT_CHAR_CONFIDENCE, holds_lines

#: Un horaire demandé est obtenu à cet écart près (ms).
_REACHED_MS = 0.5


@dataclass(frozen=True)
class EditorLine:
    """Réplique de la liste. ``placed`` : morceaux joués (axe de la sortie ; vide : retirée par la synchro ou supprimée) ;
    ``whole`` : toute une réplique du fichier (faux : fusion, partie d'une scission) ; ``repeats`` : apparitions de son
    image, que « partout » corrige ensemble (1 : la sienne seule, ou sans objet) ;
    ``suspect`` : reconnaissance incertaine ou sans texte ; ``doubtful`` : suspecte et pas encore relue."""

    row: EditedRow
    placed: tuple[tuple[float, float], ...]
    deleted: bool = False
    changed: bool = False
    whole: bool = False
    repeats: int = 1
    suspect: bool = False
    doubtful: bool = False

    @property
    def text(self) -> str:
        return self.row.cue.text

    @property
    def key(self) -> tuple[tuple[int, ...], int]:
        """Identité gardée d'une édition à l'autre : répliques d'origine et place parmi celles qui en sont tirées."""
        return self.row.units, self.row.place


@dataclass(frozen=True)
class _State:
    edits: CueEdits
    corrections: tuple[tuple[str, str], ...]


def written_pieces(pieces: Iterable[tuple[float, float]], tick_ms: int) -> tuple[tuple[float, float], ...]:
    """Morceaux affichés d'une réplique, à la précision des horaires écrits ; plus court qu'elle : jamais écrit."""
    rounded = ((float(round(start / tick_ms) * tick_ms), float(round(end / tick_ms) * tick_ms))
               for start, end in pieces)
    return tuple(piece for piece in rounded if piece[1] > piece[0])


class CueEditor:
    """Édition d'une piste lue. ``confidences`` : image → confiance du caractère le plus faible (conversion en texte ;
    ``track`` porte alors le texte reconnu, avant corrections). Horaires montrés et saisis sur l'axe de la sortie :
    celui de ``calibration``, sans elle celui du fichier."""

    def __init__(self, track: SubtitleCueTrack, plan: CuePlan, *, confidences: Mapping[str, float] | None = None,
                 calibration: SyncCalibration | None = None, minimum_ms: float = MIN_CUE_MS) -> None:
        self._track, self._converted = track, plan.converted
        self._recognized = {cue.image: cue.lines for cue in track.cues if cue.image} if plan.converted else {}
        self._confidences = dict(confidences or {})
        self._images = Counter(cue.image for cue in track.cues if cue.image)
        self._calibration = calibration or SyncCalibration.linear(0.0)
        self._minimum_ms = minimum_ms
        #: Précision des horaires écrits (ms).
        self.tick_ms = 10 if track.codec in ("ass", "ssa") else 1
        self._undo: list[_State] = []
        self._redo: list[_State] = []
        #: Saisie en cours : réplique ; son état, sa ligne et les pas à rétablir avant le premier caractère.
        self._typing: tuple[tuple[tuple[int, ...], int], _State, EditorLine, list[_State]] | None = None
        self._load(_State(plan.edits, plan.corrections))

    # ── Lecture ─────────────────────────────────────────────────────────────────────────────────────────────────
    @property
    def plan(self) -> CuePlan:
        """Ce que la sortie écrira : retouches et corrections à garder sur la piste."""
        return self._plan(self._state)

    @property
    def view(self) -> EditedTrack:
        return self._view

    @property
    def lines(self) -> tuple[EditorLine, ...]:
        """Répliques dans l'ordre du fichier, supprimées comprises."""
        return self._lines

    @property
    def composed(self) -> bool:
        """Faux : piste gardée en image, durée et suppression seulement."""
        return self._view.composed

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    def find(self, line: EditorLine) -> int | None:
        """Rang actuel d'une ligne lue avant une édition ; disparue : celle qui a repris ses répliques d'origine."""
        if line in self._lines:
            return self._lines.index(line)
        ranks = {item.key: rank for rank, item in enumerate(self._lines)}
        units, place = _typed_key(line)
        # Réplique en cours de frappe et vidée d'abord : une autre partie de sa scission a pu prendre sa place.
        for key in ((units, -1 - place), (units, place)):
            if key in ranks:
                return ranks[key]
        near = [(abs(item.row.place - line.row.place), rank) for rank, item in enumerate(self._lines)
                if set(item.row.units) & set(line.row.units)]
        return min(near)[1] if near else None

    def search(self, query: str, *, match_case: bool = False) -> list[int]:
        """Rangs des répliques affichées qui contiennent ``query`` (un espace vaut aussi un saut de ligne)."""
        pattern = _pattern(query, match_case)
        return [] if pattern is None else [rank for rank, line in enumerate(self._lines)
                                           if not line.deleted and pattern.search(line.text)]

    def position_ms(self, line: EditorLine) -> float:
        """Début en sortie ; réplique non jouée : instant de la sortie où elle aurait commencé."""
        return line.placed[0][0] if line.placed else self._calibration.output_time_ms(line.row.cue.start_ms)

    def original_text(self, line: EditorLine) -> str:
        """Texte lu dans le fichier (reconnu, pour une image) des répliques dont celle-ci est tirée."""
        texts = ("\n".join(self._recognized[cue.image]) if cue.image in self._recognized else cue.text
                 for cue in self._view.origins(line.row))
        return "\n".join(text for text in texts if text)

    def images(self, line: EditorLine) -> list[str]:
        """Images du fichier dont la réplique est tirée, dans l'ordre."""
        return [cue.image for cue in self._view.origins(line.row) if cue.image]

    # ── Éditions : un pas d'annulation chacune ──────────────────────────────────────────────────────────────────
    def set_text(self, line: EditorLine, text: str, *, everywhere: bool = False, typing: bool = False) -> None:
        """Texte remplacé ; vide : réplique supprimée. ``everywhere`` : dans toutes les apparitions de son image.
        ``typing`` : frappe continue sur la même réplique, un seul pas."""
        base, redo = self._state, self._redo
        if typing and self._typing is not None and self._typing[0] == _typed_key(line):
            _key, base, line, redo = self._typing
        state = self._written(base, [(line, text, everywhere)])
        if not typing:
            self._commit(state)
            return
        if self._undo and self._undo[-1] is base:
            self._undo.pop()
        self._typing = (line.key, base, line, redo)
        if state != base:
            self._undo.append(base)
        self._redo = [] if state != base else redo
        self._load(state)
        if not tidy_text(text) and not any(item.deleted and item.key == line.key for item in self._lines):
            # Partie d'une scission ou fusion vidée : sans réplique à elle, gardée le temps de la frappe.
            row = replace(line.row, cue=replace(line.row.cue, text="", plain="", lines=()), edited=False,
                          place=-1 - line.row.place)
            self._show([*self._lines, EditorLine(row, (), deleted=True, changed=True)])

    def set_times(self, line: EditorLine, *, start_ms: float | None = None, end_ms: float | None = None) -> bool:
        """Horaires de sortie saisis (``None`` : inchangé), entre les répliques voisines ; faux : butée atteinte avant."""
        if not self._view.editable(line.row):
            raise CueEditError("Image incomplète dans le fichier : réplique non modifiable")
        if line.deleted or not line.placed:
            raise CueEditError("Réplique absente de la sortie : horaires non modifiables.")
        cue = line.row.cue
        span = CueSpan(cue.start_ms, cue.end_ms, 0.0)
        others = [(row.cue.start_ms, row.cue.end_ms) for row in self._view.rows if row != line.row]
        steps = [(drag_cue_start, start_ms, 0), (drag_cue_end, end_ms, -1)]
        if start_ms is not None and start_ms > line.placed[-1][1] - self._minimum_ms:
            steps.reverse()  # début au-delà de la fin actuelle, ou trop près : la fin s'écarte d'abord
        reached = True
        for drag, wanted, edge in steps:
            if wanted is None:
                continue
            fragment = cue_fragments(self._calibration, (span.start_ms, span.end_ms))[edge]
            delta = wanted - (fragment.end_ms if edge else fragment.start_ms)
            try:
                span = drag(self._calibration, (span.start_ms, span.end_ms), others, delta, minimum_ms=self._minimum_ms)
            except ValueError:
                raise CueEditError("Réplique coupée par la synchro : ce bord ne se règle pas.") from None
            reached = reached and abs(span.applied_ms - delta) <= _REACHED_MS
        self._commit(replace(self._state, edits=self._view.retimed(
            line.row, start_ms=None if start_ms is None else span.start_ms,
            end_ms=None if end_ms is None else span.end_ms)))
        return reached

    def set_top(self, line: EditorLine, top: bool) -> None:
        """Réplique en haut ou en bas de l'image."""
        self._commit(replace(self._state, edits=self._view.with_top(line.row, top)))

    def split(self, line: EditorLine, before: str, after: str) -> None:
        """Réplique coupée au curseur, ``before`` et ``after`` étant les textes de part et d'autre : durée jouée
        partagée selon leur longueur (celle du fichier si la synchro la retire)."""
        cue = line.row.cue
        weights = [len("".join(text.split())) for text in (before, after)]
        ratio = self._calibration.stretch_ratio
        played = [((item.start_ms - item.shift_ms) / ratio, (item.end_ms - item.start_ms) / ratio)
                  for item in cue_fragments(self._calibration, (cue.start_ms, cue.end_ms))]
        played = played or [(cue.start_ms, cue.duration_ms)]
        total = sum(duration for _start, duration in played)
        least = min(self._minimum_ms / ratio, total / 2)
        left = min(max(total * weights[0] / max(1, sum(weights)), least), total - least)
        at_ms = cue.start_ms
        for start, duration in played:
            at_ms = start + min(left, duration)
            if left <= duration:
                break
            left -= duration
        self._commit(replace(self._state, edits=self._view.split(line.row, at_ms, before, after)))

    def merge(self, lines: Sequence[EditorLine]) -> None:
        """Répliques consécutives réunies en une."""
        self._commit(replace(self._state, edits=self._view.merged([line.row for line in lines])))

    def delete(self, lines: Sequence[EditorLine]) -> None:
        """Répliques retirées de la sortie, elles seules (les autres apparitions d'une image restent)."""
        rows = [line.row for line in lines if not line.deleted]
        if rows:
            self._commit(replace(self._state, edits=self._view.without_rows(rows)))

    def restore(self, lines: Sequence[EditorLine]) -> None:
        """Répliques rendues telles que lues, corrections de leurs images comprises (conversion en texte)."""
        images = {cue.image for line in lines for cue in self._view.origins(line.row)} if self._converted else set()
        rows = [line.row for line in lines if line.row.edited]
        self._commit(_State(self._view.restored(rows) if rows else self._state.edits,
                            tuple(item for item in self._state.corrections if item[0] not in images)))

    def restore_all(self) -> None:
        """Piste telle que lue ; corrections sans effet ici gardées (image absente de cette lecture, piste non convertie)."""
        self._commit(_State(CueEdits(), tuple(item for item in self._state.corrections
                                              if not (self._converted and item[0] in self._images))))

    def replace_all(self, query: str, replacement: str, *, match_case: bool = False,
                    within: Iterable[int] | None = None) -> int:
        """Remplace partout, ou dans les lignes ``within`` ; un seul pas. Rend le nombre de répliques changées."""
        pattern = _pattern(query, match_case)
        if pattern is None:
            return 0
        chosen = None if within is None else set(within)
        texts = []
        for rank, line in enumerate(self._lines):
            if line.deleted or (chosen is not None and rank not in chosen):
                continue
            text = pattern.sub(lambda _match: replacement, line.text)
            if text != line.text:
                texts.append((line, text, chosen is None and self.shares_text(line)))
        if texts:
            self._commit(self._written(self._state, texts))
        return len(texts)

    # ── Annulation ──────────────────────────────────────────────────────────────────────────────────────────────
    def undo(self) -> None:
        self._step(self._undo, self._redo)

    def redo(self) -> None:
        self._step(self._redo, self._undo)

    def end_typing(self) -> None:
        """Frappe terminée : la suivante, même sur la même réplique, fera un autre pas."""
        emptied, self._typing = self.emptied, None
        if emptied:
            self._load(self._state)

    @property
    def emptied(self) -> bool:
        """La frappe en cours a vidé une réplique que la liste ne garde que jusqu'à :meth:`end_typing`."""
        return any(line.row.place < 0 for line in self._lines)

    def typing(self, line: EditorLine) -> bool:
        """Réplique en cours de frappe : modifiable même vidée, donc supprimée."""
        return (self._typing is not None and self._typing[0] == _typed_key(line)
                and self.emptied == (line.row.place < 0))

    def _step(self, source: list[_State], other: list[_State]) -> None:
        if source:
            other.append(self._state)
            self._typing = None
            self._load(source.pop())

    def _commit(self, state: _State) -> None:
        self._typing = None
        if state != self._state:
            self._undo.append(self._state)
            self._redo.clear()
            self._load(state)

    # ── État ────────────────────────────────────────────────────────────────────────────────────────────────────
    def _plan(self, state: _State) -> CuePlan:
        return CuePlan(state.edits, self._converted, state.corrections)

    def _load(self, state: _State) -> None:
        self._state = state
        self._view = view = self._plan(state).view(self._track)
        fixes = dict(state.corrections) if self._converted else {}
        lines = [self._line(row, fixes) for row in view.rows]
        self._show([*lines, *(EditorLine(row, (), deleted=True, changed=True) for row in view.deleted)])

    def _show(self, lines: Iterable[EditorLine]) -> None:
        self._lines = tuple(sorted(lines, key=lambda line: (line.row.cue.start_ms, line.key)))

    def _line(self, row: EditedRow, fixes: Mapping[str, str]) -> EditorLine:
        images = [cue.image for cue in self._view.origins(row) if cue.image]
        unread = [image for image in images if image not in fixes and image in self._recognized]
        # Texte saisi : relu. Même règle que l'avertissement de la conversion (``ocr_track_text``).
        doubtful = any(self._suspect(image) and (holds_lines(row.cue.lines, self._recognized[image])
                                                 if self._recognized[image] else not row.cue.lines) for image in unread)
        whole = self._view.whole(row)
        return EditorLine(
            row, self._placed(row),
            deleted=not row.cue.lines and any(image in fixes for image in images),
            changed=row.edited or any(image in fixes for image in images),
            whole=whole, repeats=self._images[images[0]] if self._converted and images and whole else 1,
            suspect=any(self._suspect(image) for image in images if image in self._recognized), doubtful=doubtful)

    def _placed(self, row: EditedRow) -> tuple[tuple[float, float], ...]:
        """Morceaux joués, aux horaires écrits ; plus court que leur précision : jamais affiché, comme à l'écriture."""
        return written_pieces(((start, end) for start, end, _source in self._calibration.source_intervals(
            row.cue.start_ms, row.cue.end_ms)), self.tick_ms)

    def _suspect(self, image: str) -> bool:
        return not self._recognized[image] or self._confidences.get(image, 1.0) < DOUBT_CHAR_CONFIDENCE

    def shares_text(self, line: EditorLine) -> bool:
        """Réplique entière dont le texte est celui de son image (reconnu ou corrigé), sans texte à elle."""
        return (line.whole and line.row.cue.image in self._recognized
                and line.row.cue.lines == self._view.origins(line.row)[0].lines)

    def _written(self, base: _State, texts: Sequence[tuple[EditorLine, str, bool]]) -> _State:
        """``base`` avec ces textes : ceux à écrire partout corrigent l'image, les autres leur seule réplique."""
        fixes = dict(base.corrections)
        wanted: dict[tuple[tuple[int, ...], int], tuple[str, bool]] = {}
        for line, text, everywhere in texts:
            text = tidy_text(text)
            image = line.row.cue.image or ""
            everywhere = everywhere and line.whole and image in self._recognized
            wanted[line.key] = text, everywhere
            if everywhere:
                if text == "\n".join(self._recognized[image]):
                    fixes.pop(image, None)
                else:
                    fixes[image] = text
        state = _State(base.edits, tuple(sorted(fixes.items())))
        view = self._view if state == self._state else self._plan(state).view(self._track)
        rows = {(row.units, row.place): row for row in (*view.rows, *view.deleted)}
        # Écrit partout : la réplique perd son seul texte à elle, même identique ; ses horaires restent.
        changes = [(rows[key], None if everywhere else text) for key, (text, everywhere) in wanted.items()
                   if (rows[key].edited if everywhere else rows[key].cue.text != text)]
        return replace(state, edits=view.with_texts(changes)) if changes else state


def _typed_key(line: EditorLine) -> tuple[tuple[int, ...], int]:
    """Clé d'une réplique ; celle qu'avait, avant d'être vidée, la réplique gardée le temps de la frappe."""
    units, place = line.key
    return units, place if place >= 0 else -1 - place


def _pattern(query: str, match_case: bool) -> re.Pattern[str] | None:
    parts = [re.escape(part) for part in re.split(r"\s+", query)]
    return re.compile(r"\s+".join(parts), 0 if match_case else re.IGNORECASE) if query.strip() else None
