"""Retouches (``cue_edits``) appliquées aux événements d'un fichier SRT, WebVTT ou ASS, avant son recalage.

Mêmes décisions qu'à l'affichage (:func:`resolve_edits`) ; mise en forme de l'événement gardée autant que le texte le
permet. Règles : plan ``2026-12-19-plan-retouche-repliques.md``.
"""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Callable, Sequence

from core.workflows.subtitle_sync import FileEvent, retime_ass_override

from .cue_edits import CueEdits, CueEvent, CueResult, ResolvedGroup, resolve_edits, text_sign, twins_shown, twins_span
from .cues import WORD_JOINER, visible_text

_ASS_SUFFIXES = (".ass", ".ssa")
_BLOCK = re.compile(r"(?<!\\)\{[^}]*\}")
_ASS_LEAD = re.compile(r"(?:\{[^}]*\})*")
_LEAD = re.compile(r"(?:\s*(?:\{\\[^}]*\}|<[A-Za-z][^>]*>))*")
_TAG_NAME = re.compile(r"[A-Za-z]+")
_CLOSINGS = re.compile(r"(?:\s*</[^>]*>)*\s*$")
#: Balises d'une réplique réunie à la précédente : le reste (position, fondu, karaoké) vaut pour tout l'événement.
_INLINE_TAG = re.compile(r"\\[ibus]\d+")
_PLACING_TAG = re.compile(r"\\an\d|\\a\d+|\\(?:pos|move)\s*\([^)]*\)")
_VTT_LINE = re.compile(r"(?:^|\s+)line:\S+")


#: Balises saisies qui gardent leur effet, format par format ; tout le reste du texte est écrit pour être affiché.
_TYPED_SRT = r"/?(?:[bius]|font\b[^>]*)>"
_TYPED_VTT = re.compile(r"(</?[biu]>)")
#: Barre oblique inverse qui commencerait un échappement ASS (ou protégerait la suite).
_ESCAPING = re.compile(r"\\(?=[Nnh{}\n]|$)")
_TYPED_ASS = re.compile(r"(\{\\[^{}]*\})")


def typed_text(text: str, suffix: str) -> str:
    """Texte saisi, tel qu'il s'écrit dans un événement du format : lignes vides retirées, ce qui passerait pour une
    balise ou un échappement protégé."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if suffix in _ASS_SUFFIXES:
        # « <mot> » s'y affiche, mais nos lecteurs, comme la sortie SRT de FFmpeg, le prendraient pour une balise.
        parts = _TYPED_ASS.split(re.sub(r"<(?=[^>]*>)", "<" + WORD_JOINER, "\n".join(lines)))
        parts[::2] = [_ESCAPING.sub(lambda _match: "\\" + WORD_JOINER, part)
                      .replace("{", "\\{").replace("}", "\\}").replace("\n", "\\N") for part in parts[::2]]
        return "".join(parts)
    if suffix == ".vtt":
        parts = _TYPED_VTT.split("\n".join(lines))
        parts[::2] = [part.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") for part in parts[::2]]
        return "".join(parts)
    # Un SRT lu par FFmpeg devient de l'ASS : « \n » y couperait la ligne.
    text = _ESCAPING.sub(lambda _match: "\\" + WORD_JOINER, "\n".join(lines))
    return re.sub(rf"<(?!{_TYPED_SRT})(?=[^>]*>)", "<" + WORD_JOINER, text, flags=re.IGNORECASE)


def retouched_events(items: Sequence[str | FileEvent], edits: CueEdits, *, suffix: str, newline: str = "\n",
                     origin_ms: float = 0.0, warn: Callable[[str], None] | None = None) -> list[str | FileEvent]:
    """Contenu du fichier (``subtitle_sync.file_events``) sous ses retouches. ``origin_ms`` : instant du fichier
    moins instant de l'axe source, celui des retouches. Retouche inapplicable : signalée par ``warn``, le reste
    est appliqué."""
    ranks: list[int] = []
    events: list[CueEvent] = []
    for rank, item in enumerate(items):
        if isinstance(item, FileEvent) and (sign := text_sign(visible_text(item.text, suffix))):
            ranks.append(rank)
            events.append(CueEvent(item.start_ms - origin_ms, item.end_ms - origin_ms, sign))
    replaced: dict[int, list[FileEvent]] = {}
    for group in resolve_edits(edits, events):
        if group.reason:
            if warn is not None:
                warn(group.warning)
            continue
        written = _GroupWriter(group, items, ranks, events, suffix, newline, origin_ms).written()
        replaced.update({ranks[index]: written.get(index, []) for twins in group.events for index in twins})
    return [event for rank, item in enumerate(items) for event in replaced.get(rank, [item])]


class _GroupWriter:
    """Événements écrits d'un groupe, par rang de l'événement d'origine qui leur donne place, style et champs."""

    def __init__(self, group: ResolvedGroup, items: Sequence[str | FileEvent], ranks: Sequence[int],
                 events: Sequence[CueEvent], suffix: str, newline: str, origin_ms: float) -> None:
        self._origins, self._results = group.group.origins, group.group.results
        self._events, self._origin_ms = events, origin_ms
        self._suffix, self._newline = suffix, newline
        self._twins = [twins_shown(twins, events) for twins in group.events]
        self._items = {index: item for twins in group.events for index in twins
                       if isinstance(item := items[ranks[index]], FileEvent)}

    def written(self) -> dict[int, list[FileEvent]]:
        written: dict[int, list[FileEvent]] = {}
        for first in dict.fromkeys(result.first for result in self._results):
            parts = [result for result in self._results if result.first == first]  # plusieurs : réplique scindée
            for index in self._twins[first]:
                spans = [self._span(result, index) for result in parts]
                kept = [(result, span) for result, span in zip(parts, spans) if span[1] > span[0]]
                if not kept:
                    continue
                whole = (min(start for _result, (start, _end) in kept), max(end for _result, (_start, end) in kept))
                written[index] = [self._event(result, index, span, whole if len(kept) > 1 else None, bool(place))
                                  for place, (result, span) in enumerate(kept)]
        return written

    def _span(self, result: CueResult, index: int) -> tuple[float, float]:
        """Bornes sur l'axe du fichier : du résultat, sinon de ses origines, sinon de l'événement ``index``."""
        start, end = result.start_ms, result.end_ms
        if start is None:
            start = self._origins[result.first].start_ms
        if end is None:
            end = self._origins[result.last].end_ms
        if end is None and result.last != result.first:
            end = twins_span([self._events[rank] for rank in self._twins[result.last]])[1]
        item = self._items[index]
        return (item.start_ms if start is None else start + self._origin_ms,
                item.end_ms if end is None else end + self._origin_ms)

    def _event(self, result: CueResult, index: int, span: tuple[float, float], whole: tuple[float, float] | None,
               following: bool) -> FileEvent:
        item = self._items[index]
        text, settings, ass = item.text, item.settings, self._suffix in _ASS_SUFFIXES
        if result.text is not None:
            text = self._replaced(text, result.text)
        elif result.last != result.first:
            text = self._joined(text, [self._items[self._twins[rank][0]].text
                                       for rank in range(result.first + 1, result.last + 1)])
        if result.top is not None:
            if self._suffix == ".vtt":
                settings = _VTT_LINE.sub("", settings) + (" line:0" if result.top else "")
            else:
                text = self._placed(text, result.top)
        if ass and whole is not None:  # animations et fondus de tête continués d'une partie à l'autre
            text = retime_ass_override(text, 1.0, elapsed_ms=span[0] - whole[0], duration_ms=whole[1] - whole[0],
                                       split=True)
        # WebVTT : identifiant à la première partie seule.
        return replace(item, start_ms=span[0], end_ms=span[1], text=text, settings=settings,
                       head="" if following else item.head)

    def _body(self, raw: str) -> str:
        """Texte d'un événement, sans le retour qui suit l'horodatage d'un bloc."""
        return raw if self._suffix in _ASS_SUFFIXES else raw.strip("\r\n")

    def _block(self, body: str) -> str:
        return body if self._suffix in _ASS_SUFFIXES else self._newline + body

    def _replaced(self, raw: str, text: str) -> str:
        """Texte remplacé : balises de tête gardées, avec leurs fermetures ; celles de l'intérieur perdues."""
        body, text = self._body(raw), typed_text(text, self._suffix)
        if self._suffix in _ASS_SUFFIXES:
            lead = _ASS_LEAD.match(body)
            return (lead[0] if lead else "") + text
        lead = _LEAD.match(body)
        head = "".join((lead[0] if lead else "").split("\n"))
        inner = _CLOSINGS.sub("", body[lead.end() if lead else 0:])
        closings = ""
        for tag in re.findall(r"<[A-Za-z][^>]*>", head):
            name = _TAG_NAME.findall(tag)[0]
            # Refermée puis rouverte à la ligne suivante : elle porte bien tout le texte.
            rest = re.sub(rf"</{name}>\s*<{name}\b[^>]*>", "", inner, flags=re.IGNORECASE)
            if re.search(rf"</{name}>", rest, re.IGNORECASE):
                head = head.replace(tag, "", 1)  # ne portait que le début du texte
            elif re.search(rf"</{name}>", body, re.IGNORECASE):
                closings = f"</{name}>{closings}"
        return self._block(head + text.replace("\n", self._newline) + closings)

    def _joined(self, raw: str, following: Sequence[str]) -> str:
        """Répliques réunies, l'une sous l'autre : mise en forme de la première, italique, gras et souligné des
        suivantes."""
        parts = [self._body(raw)]
        for body in map(self._body, following):
            if self._suffix != ".vtt":
                body = _BLOCK.sub(self._inline, body)
            if body.strip():
                parts.append(body)
        return self._block(("\\N" if self._suffix in _ASS_SUFFIXES else self._newline).join(parts))

    def _inline(self, block: re.Match[str]) -> str:
        if self._suffix not in _ASS_SUFFIXES and not block[0].startswith("{\\"):
            return block[0]  # SRT : accolades affichées
        tags = "".join(_INLINE_TAG.findall(block[0]))
        return f"{{{tags}}}" if tags else ""

    def _placed(self, raw: str, top: bool) -> str:
        """Réplique ASS ou SRT ancrée en haut ou en bas, sur la même colonne si elle n'était qu'ancrée."""
        body, ass = self._body(raw), self._suffix in _ASS_SUFFIXES
        blocks = "".join(block for block in _BLOCK.findall(body) if ass or block.startswith("{\\"))
        anchor = re.search(r"\\an([1-9])", blocks)
        column = (int(anchor[1]) - 1) % 3 if anchor and not re.search(r"\\(?:pos|move)\s*\(", blocks) else 1

        def cleaned(block: re.Match[str]) -> str:
            if not ass and not block[0].startswith("{\\"):
                return block[0]
            kept = _PLACING_TAG.sub("", block[0])
            return "" if kept == "{}" else kept

        number = (7 if top else 1) + column
        # SRT : le bas est la place ordinaire, sans balise.
        return self._block((f"{{\\an{number}}}" if ass or number != 2 else "") + _BLOCK.sub(cleaned, body))
