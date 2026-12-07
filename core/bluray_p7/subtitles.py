"""Sous-titres PGS aux bornes de la playlist : ce que le spectateur voit entre ``IN`` et ``OUT``, rien d'autre.

libbluray ne filtre les PG que dans sa plage (0x1200 + rang) ; ceux des UHD (0x12A0…) arrivent entiers. Quel que soit
le cas, la piste écrite montre la même chose que la playlist : jeux composés avant ``IN`` ou à partir de ``OUT``
écartés, affichage encore visible à ``OUT`` terminé à ``OUT``, affichage ou ressources d'avant ``IN`` encore utiles
repris à l'origine par les jeux d'origine, octets inchangés (le dernier s'il se suffit, sinon toute l'époque). Le
résultat est comparé par décodage à la chronologie attendue. Une piste que la source elle-même rend indécodable est
copiée telle quelle, avec un avertissement : sa fidélité reste prouvée bloc par bloc.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Generator, Iterable

import numpy as np

from core.bluray_p7 import pgs
from core.bluray_p7.confirm import PassCheckError, pgs_units, quantized_ms
from core.bluray_p7.survey import iter_pes_payloads, parse_pes_header, write_pes_payloads
from core.matroska.reader import MatroskaBlock

Entry = tuple[int, int, int, bytes]


def quantize(ticks: int) -> int:
    """Milliseconde Matroska d'un instant relatif à 90 kHz."""
    return int(quantized_ms(np.array([ticks]))[0])


@dataclass
class PgsTrack:
    """Piste PGS livrée : repères légers de chaque PES (les charges restent sur disque), blocs du muxeur."""

    path: Path
    spns: np.ndarray
    pts: np.ndarray
    units: list[tuple[int, int]]
    orphans: set[int]

    @classmethod
    def read(cls, path: Path, cancelled: Callable[[], bool] | None = None) -> "PgsTrack":
        spns, pts, kinds = [], [], []
        with closing(_entries(path, cancelled)) as entries:
            for spn, stamp, _dts, payload in entries:
                spns.append(spn)
                pts.append(stamp)
                kinds.append(payload[0] if payload else -1)
        units, orphans = pgs_units(np.array(kinds, dtype=np.int16))
        return cls(path, np.array(spns, dtype=np.int64), np.array(pts, dtype=np.int64), units, orphans)

    def sets(self, ranks: set[int], cancelled: Callable[[], bool] | None = None
             ) -> Generator[tuple[int, list[bytes]], None, None]:
        """(PTS du PCS, segments) des blocs ``ranks``, dans l'ordre, relus depuis le disque."""
        unit = 0
        current: list[bytes] = []
        for position, (_spn, _pts, _dts, payload) in enumerate(_entries(self.path, cancelled)):
            first, last = self.units[unit]
            if unit in ranks:
                current += pgs.split_segments(payload)
            if position == last:
                if unit in ranks:
                    yield int(self.pts[first]), current
                    current = []
                unit += 1


def _entries(path: Path, cancelled: Callable[[], bool] | None) -> Generator[Entry, None, None]:
    if not path.exists():
        return
    for rank, entry in enumerate(iter_pes_payloads(path)):
        if cancelled is not None and rank % 256 == 0 and cancelled():
            from core.runner import TaskCancelledError

            raise TaskCancelledError()
        yield entry


def neutralized_entries(neutralized: Iterable) -> list[Entry]:
    """PES PGS neutralisés par libbluray, relus dans le clip : charges sans en-tête, PTS / DTS source."""
    found: list[Entry] = []
    for entry in neutralized:
        data = bytes(entry.data)
        pts, dts, length, _extension, defect = parse_pes_header(data)
        declared = int.from_bytes(data[4:6], "big") if len(data) >= 6 else 0
        if not defect and declared and declared + 6 != len(data):
            defect = f"longueur annoncée {declared + 6} ≠ {len(data)}"
        if defect:
            raise PassCheckError(f"PES PGS neutralisé illisible (paquet {entry.spn}) : {defect}")
        found.append((entry.spn, pts, dts, data[length:]))
    return sorted(found, key=lambda item: item[0])


def _merged(delivered: Generator[Entry, None, None], extra: list[Entry]) -> Generator[Entry, None, None]:
    pending = list(extra)
    with closing(delivered):
        for entry in delivered:
            while pending and pending[0][0] < entry[0]:
                yield pending.pop(0)
            yield entry
    yield from pending


def _display_sets(entries: Iterable[Entry]) -> Generator[tuple[int, list[bytes]], None, None]:
    """Jeux de la référence : PES d'un PCS au suivant, charges brutes (validées par qui les décode)."""
    time = 0
    current: list[bytes] = []
    for _spn, pts, _dts, payload in entries:
        if payload[:1] == bytes([pgs.PCS]):
            if current:
                yield time, current
            time, current = pts, []
        current.append(payload)
    if current:
        yield time, current


def _recover(built: pgs.Chronology, time: int, display_set: list[bytes]) -> pgs.Chronology | None:
    """Reprise après un jeu défectueux d'avant ``IN``, jusqu'au prochain début d'époque (règle commune au ``.sup`` et
    à l'artefact) : jeu essayé sur une copie de l'état reconstruit, toute entrée de palette rendue exigée ; nouvel
    état s'il s'y décode, ``None`` s'il réclame une ressource perdue (ressources qu'il redéfinissait oubliées).
    Défaut propre au jeu (structure, RLE…) : :class:`PgsDecodeError` levée."""
    trial = built.trial_copy()
    try:
        trial.add(time, display_set)
    except pgs.PgsMissingResource:
        built.forget(display_set)
        return None
    return trial


def _expected(reference: Path, memo: pgs.PgsMemo, *, in_90k: int, out_90k: int, origin: int,
              cancelled: Callable[[], bool] | None) -> tuple[list[pgs.Change], list[list[bytes]]]:
    """Chronologie que la playlist présente (ms, repère de la passe) et jeux de l'époque ouverte avant ``IN``.

    Un jeu composé à partir de ``OUT`` n'est pas décodé ; un jeu défectueux d'avant ``IN`` n'empêche rien tant qu'une
    époque repart ensuite."""
    built = pgs.Chronology(memo)
    epoch: list[list[bytes]] = []
    broken = False
    with closing(_entries(reference, cancelled)) as entries:
        for time, payloads in _display_sets(entries):
            if time >= out_90k:
                continue
            try:
                display_set = [segment for payload in payloads for segment in pgs.split_segments(payload)]
                fresh = pgs.starts_epoch(display_set)
                if broken and not fresh:
                    if time >= in_90k:  # artefact : jeux de [IN, OUT) copiés tels quels, avec avertissement
                        raise pgs.PgsDecodeError("jeu dépendant d'un jeu défectueux")
                    recovered = _recover(built, time, display_set)
                    if recovered is None:
                        continue
                    built = recovered
                else:
                    if fresh and broken:
                        built.set_strict_palette(False)
                    broken = False
                    built.add(time, display_set)
            except pgs.PgsDecodeError:
                if time >= in_90k:
                    raise
                built, epoch, broken = pgs.Chronology(memo, strict_palette=True), [], True
                continue
            if time < in_90k:
                epoch = [display_set] if fresh else [*epoch, display_set]
    changes = built.finish(start=in_90k, end=out_90k)
    return pgs.normalized(pgs.Change(quantize(change.time - origin), change.image, change.forced, change.forced_flags)
                          for change in changes), epoch


@dataclass
class PgsPlan:
    """Piste PGS de ``p7.mkv``, instants en ms dans le repère de la passe."""

    reference: Path
    drop: frozenset[int]
    #: Jeux d'avant ``IN`` repris à l'origine (octets d'origine), dans l'ordre.
    leading: list[bytes] = field(default_factory=list)
    #: Dernier bloc gardé encore affiché à ``OUT`` (rang d'origine ; -1 : dernier jeu repris), ``None`` sinon.
    open_rank: int | None = None
    expected: list[pgs.Change] | None = None
    first_ms: int | None = None
    warning: str | None = None
    memo: pgs.PgsMemo = field(default_factory=pgs.PgsMemo)


def plan_track(track: PgsTrack, neutralized: Iterable, reference: Path, *, in_90k: int, out_90k: int, origin: int,
               cancelled: Callable[[], bool] | None = None) -> PgsPlan:
    """Décide des blocs gardés, des jeux repris et de la fin à ``OUT`` ; écrit la référence complète de la piste."""
    write_pes_payloads(reference, _merged(_entries(track.path, cancelled), neutralized_entries(neutralized)))
    in_ms, out_ms = quantize(in_90k - origin), quantize(out_90k - origin)
    kept = {rank for rank, (first, _last) in enumerate(track.units) if rank not in track.orphans
            and in_90k <= int(track.pts[first]) < out_90k and quantize(int(track.pts[first]) - origin) < out_ms}
    plan = PgsPlan(reference, frozenset(range(len(track.units))) - kept)
    if kept:
        plan.first_ms = min(quantize(int(track.pts[track.units[rank][0]]) - origin) for rank in kept)
    try:
        expected, epoch = _expected(reference, plan.memo, in_90k=in_90k, out_90k=out_90k, origin=origin,
                                    cancelled=cancelled)
    except pgs.PgsDecodeError as exc:
        plan.warning = f"sous-titres PGS atypiques dans la source ({exc}) : copiés sans contrôle de l'affichage"
        plan.open_rank = _still_composed(track, kept, cancelled)
        return plan
    candidates: list[list[list[bytes]]] = [[]]
    if epoch and pgs.refreshes(epoch[-1]):
        candidates.append([epoch[-1]])
    if len(epoch) > 1 or (epoch and not pgs.refreshes(epoch[-1])):  # dont un jeu repris après un jeu défectueux
        candidates.append(epoch)
    for leading in candidates:
        try:
            attempt = pgs.Chronology(plan.memo)
            for display_set in leading:
                attempt.add(in_ms, display_set)
            with closing(track.sets(kept, cancelled)) as sets:
                for time, display_set in sets:
                    attempt.add(quantize(time - origin), display_set)
        except pgs.PgsDecodeError:
            continue
        if attempt.finish(end=out_ms) == expected:
            plan.leading = [b"".join(display_set) for display_set in leading]
            plan.expected = expected
            if not attempt.empty:
                plan.open_rank = max(kept) if kept else -1
            return plan
    plan.warning = "affichage PGS antérieur au début de la playlist non reproductible : sous-titres suivants copiés seuls"
    plan.open_rank = _still_composed(track, kept, cancelled)
    return plan


def _still_composed(track: PgsTrack, kept: set[int], cancelled: Callable[[], bool] | None) -> int | None:
    """Sans décodage possible : dernier jeu gardé s'il compose au moins un objet (à terminer à ``OUT``)."""
    if not kept:
        return None
    wanted = track.units[max(kept)][0]
    with closing(_entries(track.path, cancelled)) as entries:
        payload = next(entry[3] for position, entry in enumerate(entries) if position == wanted)
    return max(kept) if len(payload) > 13 and payload[:1] == bytes([pgs.PCS]) and payload[13] else None


def leading_blocks(plan: PgsPlan, track_number: int, *, at_ms: int, out_ms: int) -> list[MatroskaBlock]:
    """Blocs repris d'avant ``IN`` (repère de ``p7.mkv``) ; le dernier finit à ``OUT`` si rien ne le remplace."""
    blocks = []
    for rank, payload in enumerate(plan.leading):
        key = rank == 0 or pgs.refreshes(pgs.split_segments(payload))
        block = MatroskaBlock(track_number=track_number, timestamp_ms=at_ms, timestamp_ns=at_ms * 1_000_000,
                              flags=0x80 if key else 0, is_keyframe=key, payload=payload)
        if plan.open_rank == -1 and rank == len(plan.leading) - 1:
            block = with_duration(block, (out_ms - at_ms) * 1_000_000, earlier_ns=at_ms * 1_000_000)
        blocks.append(block)
    return blocks


def with_duration(block: MatroskaBlock, duration_ns: int, *, earlier_ns: int | None) -> MatroskaBlock:
    """Bloc à durée explicite, tel qu'un ``BlockGroup`` l'écrit : pas de bit « clé » ; un jeu non clé le reste par sa
    référence au bloc précédent de la piste."""
    stamp = block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000
    key = bool(block.flags & 0x80) if block.is_keyframe is None else block.is_keyframe
    key = key or earlier_ns is None
    references = () if key or earlier_ns is None else (earlier_ns - stamp,)
    return replace(block, flags=block.flags & 0x0E, is_keyframe=key, duration_ns=duration_ns,
                   duration_ms=duration_ns // 1_000_000, references_ns=references,
                   references=tuple(value // 1_000_000 for value in references))


class WrittenSubtitles:
    """Oracle d'une piste PGS de ``p7.mkv``, nourri bloc par bloc pendant sa relecture."""

    def __init__(self, plan: PgsPlan, label: str) -> None:
        self._plan, self._label = plan, label
        self._built = pgs.Chronology(plan.memo)

    def feed(self, block: MatroskaBlock) -> None:
        if self._plan.expected is None:
            return
        try:
            self._built.add(block.timestamp_ms, pgs.split_segments(block.payload), block.duration_ms)
        except pgs.PgsDecodeError as exc:
            raise PassCheckError(f"Sous-titres PGS de p7.mkv ({self._label}) : {exc}") from exc

    def check(self, shift_ms: int) -> None:
        if self._plan.expected is None:
            return
        wanted = pgs.normalized(pgs.Change(max(0, change.time - shift_ms), change.image, change.forced,
                                           change.forced_flags) for change in self._plan.expected)
        try:
            pgs.compare(wanted, self._built.finish(), label=self._label)
        except pgs.PgsDecodeError as exc:
            raise PassCheckError(f"Sous-titres PGS de p7.mkv : {exc}") from exc


def clear_set(display_sets: Iterable[list[bytes]]) -> list[bytes] | None:
    """Jeu d'effacement après ``display_sets`` : PCS du dernier jeu sans objet (état normal, numéro de composition
    suivant), fenêtres du dernier WDS (un PCS vide sans WDS peut être ignoré tant que le plan est occupé), END."""
    pcs_segment = wds_segment = None
    for display_set in display_sets:
        for segment in display_set:
            if segment[:1] == bytes([pgs.PCS]):
                pcs_segment = segment
            elif segment[:1] == bytes([pgs.WDS]):
                wds_segment = segment
    if pcs_segment is None or len(pcs_segment) < 14:
        return None
    data = pcs_segment[3:]
    number = (int.from_bytes(data[5:7], "big") + 1) % 65536
    body = data[:5] + number.to_bytes(2, "big") + b"\x00\x00" + data[9:10] + b"\x00"
    found = [bytes([pgs.PCS]) + len(body).to_bytes(2, "big") + body]
    if wds_segment is not None:
        found.append(wds_segment)
    found.append(bytes([pgs.END, 0, 0]))
    return found


def _sup_entry(pts: int, dts: int, segment: bytes) -> bytes:
    return b"PG" + (pts & 0xFFFFFFFF).to_bytes(4, "big") + (dts & 0xFFFFFFFF).to_bytes(4, "big") + segment


def read_sup(path: Path) -> list[tuple[int, list[bytes]]]:
    """Jeux d'un ``.sup`` : (PTS du PCS, segments), dans l'ordre."""
    data = path.read_bytes()
    sets: list[tuple[int, list[bytes]]] = []
    offset = 0
    while offset < len(data):
        if data[offset:offset + 2] != b"PG" or offset + 13 > len(data):
            raise pgs.PgsDecodeError(f"en-tête .sup invalide à l'octet {offset}")
        pts = int.from_bytes(data[offset + 2:offset + 6], "big")
        size = int.from_bytes(data[offset + 11:offset + 13], "big")
        segment = data[offset + 10:offset + 13 + size]
        if len(segment) != 3 + size:
            raise pgs.PgsDecodeError("segment .sup tronqué")
        if segment[:1] == bytes([pgs.PCS]) or not sets:
            sets.append((pts, []))
        sets[-1][1].append(segment)
        offset += 13 + size
    return sets


def write_sup(reference: Path, output: Path, *, in_90k: int, out_90k: int, origin_90k: int,
              cancelled: Callable[[], bool] | None = None) -> None:
    """``.sup`` de la piste telle que la playlist la présente, depuis la référence de la passe, à 90 kHz (PTS / DTS
    d'origine, segments recopiés tels quels, repère ``origin_90k`` de l'artefact, instant antérieur ramené à zéro) :
    jeux de l'époque ouverte avant ``IN`` repris à ``IN``, chacun à part (octets d'origine), jeux présentés de ``IN`` à
    ``OUT`` exclu, effacement écrit à ``OUT`` si une image y est encore affichée. Jeu défectueux d'avant ``IN`` :
    écarté avec les jeux qui en dépendent (indécodables sur un état vierge, même après ``IN``). Vérifié
    par décodage du fichier écrit : chronologie de la référence bornée à ``IN`` – ``OUT``. Jeu indécodable à partir
    de ``IN`` : piste copiée telle quelle (r54), rien de déduit."""
    Item = tuple[int, int, bytes]
    built: pgs.Chronology | None = pgs.Chronology()
    epoch: list[list[Item]] = []
    kept: list[list[Item]] = []
    broken = False

    def display_sets(entries: Iterable[Entry]) -> Generator[tuple[int, list[Item]], None, None]:
        time = 0
        current: list[Item] = []
        for _spn, pts, dts, payload in entries:
            if payload[:1] == bytes([pgs.PCS]):
                if current:
                    yield time, current
                time, current = pts, []
            current.append((pts, dts, payload))
        if current:
            yield time, current

    with closing(_entries(reference, cancelled)) as entries:
        for time, items in display_sets(entries):
            if time >= out_90k:
                continue
            if built is None:  # source atypique à partir de IN : copiée telle quelle
                if time >= in_90k:
                    kept.append(items)
                continue
            try:
                display_set = [segment for _pts, _dts, payload in items for segment in pgs.split_segments(payload)]
                fresh = pgs.starts_epoch(display_set)
                if broken and not fresh:
                    # Reprise (``_recover``) : gardé s'il se décode sur l'état reconstruit, écarté s'il réclame une
                    # ressource perdue ; défaut propre au jeu : traité plus bas (copie telle quelle après IN, r54).
                    recovered = _recover(built, time, display_set)
                    if recovered is None:
                        continue
                    built = recovered
                else:
                    if fresh:
                        built.set_strict_palette(False)
                        broken = False
                    built.add(time, display_set)
            except pgs.PgsDecodeError:
                if time >= in_90k:
                    built = None
                    kept.append(items)
                    continue
                built, epoch, broken = pgs.Chronology(strict_palette=True), [], True
                continue
            if time < in_90k:
                epoch = [items] if fresh else [*epoch, items]
            else:
                kept.append(items)

    def at(time: int) -> int:
        return max(0, time - origin_90k)

    wanted = None
    clear = None
    if built is not None:
        reference_changes = built.finish(start=in_90k, end=out_90k)
        wanted = pgs.normalized(pgs.Change(at(change.time), change.image, change.forced, change.forced_flags)
                                for change in reference_changes)
        if reference_changes and reference_changes[-1].time == out_90k:  # encore affiché à OUT
            clear = clear_set([segment for _pts, _dts, payload in items for segment in pgs.split_segments(payload)]
                              for items in [*epoch, *kept])
    with output.open("wb") as handle:
        for items in epoch:
            for _pts, _dts, payload in items:
                for segment in pgs.split_segments(payload):
                    handle.write(_sup_entry(at(in_90k), at(in_90k), segment))
        for items in kept:
            for pts, dts, payload in items:
                for segment in pgs.split_segments(payload):
                    handle.write(_sup_entry(at(pts), at(dts), segment))
        if clear is not None:
            for segment in clear:
                handle.write(_sup_entry(at(out_90k), at(out_90k), segment))
    if wanted is None:
        return
    decoded = pgs.Chronology()
    for time, display_set in read_sup(output):
        decoded.add(time, display_set)
    if [(change.time, change.image, change.forced) for change in decoded.finish()] != \
            [(change.time, change.image, change.forced) for change in wanted]:
        raise pgs.PgsDecodeError("chronologie du .sup différente de celle de la playlist")
