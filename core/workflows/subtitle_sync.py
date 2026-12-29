"""Recalage SRT, WebVTT et ASS ; contenu des répliques changé par leurs seules retouches."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from core.workflows.sync_calibration import SyncCalibration

if TYPE_CHECKING:
    from core.subtitles.cue_edits import CueEdits

#: Description sonore entre crochets ou parenthèses, marque des sous-titres SDH.
SOUND_DESCRIPTION = re.compile(
    r"[\[(](?:music|musique|rires|laughter|applause|applaudissements|cris|screams|gunshots|tirs)[^\])]*[\])]", re.I)
_TIMING = re.compile(r"(?P<a>(?:\d+:)?\d{2}:\d{2}[,.]\d{3})\s+-->\s+(?P<b>(?:\d+:)?\d{2}:\d{2}[,.]\d{3})(?P<settings>[^\r\n]*)")


_VTT_STAMP = re.compile(r"<((?:\d+:)?\d{2}:\d{2}\.\d{3})>")
_SIGNED_ASS_TIME = re.compile(r"\s*(-?\d+):(-?\d+):(-?\d+)\.(-?\d+)\s*")


def parse_time(value: str) -> float:
    if "-" in value and (match := _SIGNED_ASS_TIME.fullmatch(value)):
        # Instant ASS négatif écrit par FFmpeg composante par composante, toutes du même signe (``0:00:-1.-90``,
        # ``-10:00:00.00``) : réplique antérieure au départ, placée (ou coupée) par le recalage.
        hours, minutes, seconds, centiseconds = (int(part) for part in match.groups())
        return ((hours * 60 + minutes) * 60 + seconds) * 1000 + centiseconds * 10
    parts = value.replace(",", ".").split(":")
    return sum(float(v) * 60 ** i for i, v in enumerate(reversed(parts))) * 1000


def format_time(value: float, *, ass=False, vtt=False) -> str:
    units = max(0, round(value / (10 if ass else 1)))
    seconds, fraction = divmod(units, 100 if ass else 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if ass:
        return f"{hours}:{minutes:02d}:{seconds:02d}.{fraction:02d}"
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{'.' if vtt else ','}{fraction:03d}"


# Balises lues comme libass : espaces, signe « + », argument entre parenthèses, espace avant « ( » ;
# « \{ » est une accolade affichée, jamais le début d'un bloc.
_ASS_KARAOKE = re.compile(
    r"\\(?P<tag>kt|kf|ko|k|K)\s*(?:\(\s*(?P<inner>[+-]?\d+(?:\.\d+)?)\s*\)|(?P<value>[+-]?\d+(?:\.\d+)?))")
_ASS_OVERRIDE_BLOCK = re.compile(r"(?<!\\)\{[^}]*\}")
_ASS_TIMED_TAG = re.compile(r"\\(move|fade|fad|t)\s*\(")


def _number(value: float) -> str:
    """Nombre d'une balise ASS : entier si possible, sinon deux décimales au plus."""
    rounded = round(value, 2)
    return str(int(rounded)) if rounded == int(rounded) else f"{rounded:g}"


def _split_args(inner: str) -> list[str]:
    """Arguments d'une balise, séparés au premier niveau de parenthèses."""
    args: list[str] = []
    current: list[str] = []
    depth = 0
    for char in inner:
        if char == "," and depth == 0:
            args.append("".join(current))
            current = []
            continue
        depth += char == "("
        depth -= char == ")"
        current.append(char)
    args.append("".join(current))
    return args


def _float(value: str) -> float | None:
    try:
        return float(value)
    except ValueError:
        return None


def retime_ass_override(text: str, ratio: float, *, elapsed_ms: float = 0.0, duration_ms: float = 0.0,
                        split: bool = False) -> str:
    """Temps internes des balises (relatifs au début de l'événement, ms ; karaoké en centièmes) d'un
    morceau d'événement : étirés par la conversion de cadence (`ratio`) et, pour un morceau qui ne
    commence pas au début de l'événement (`elapsed_ms` déjà écoulées, coupe ou début rogné), repris
    là où l'animation en était. `split` : événement découpé (animations et fondus sur toute sa durée
    rendus explicites aux temps du morceau)."""
    if (abs(ratio - 1.0) < 1e-12 and not split) or "{" not in text:
        return text

    def out(source_ms: float) -> int:
        """Temps source (depuis le début de l'événement) → temps du morceau, étiré."""
        return round((source_ms - elapsed_ms) * ratio)

    karaoke_source = [0.0]
    karaoke_out = [0]

    def karaoke(match: re.Match) -> str:
        value = float(match["inner"] or match["value"])
        if match["tag"] == "kt":
            # \kt : début des syllabes suivantes depuis le début de l'événement (libass, VSFilter).
            karaoke_source[0] = value * 10
            karaoke_out[0] = round((karaoke_source[0] - elapsed_ms) * ratio / 10)
            return f"\\kt{karaoke_out[0]}"
        if value < 0:
            return match[0]  # durée négative : laissée telle quelle
        # Bornes cumulées étirées puis différences : aucune dérive d'arrondi syllabe après syllabe.
        tag = "\\" + match["tag"]
        start_source = karaoke_source[0]
        karaoke_source[0] += value * 10
        end = round(max(0.0, karaoke_source[0] - elapsed_ms) * ratio / 10)
        if tag in {"\\kf", "\\K"} and start_source < elapsed_ms < karaoke_source[0]:
            # Remplissage progressif coupé : la syllabe garde sa durée et commence avant le morceau
            # (\kt négatif), le remplissage reprend où il en était.
            begin = round((start_source - elapsed_ms) * ratio / 10)
            restart = f"\\kt{begin}" if begin != karaoke_out[0] else ""
            karaoke_out[0] = end
            return f"{restart}{tag}{end - begin}"
        duration, karaoke_out[0] = end - karaoke_out[0], end
        return tag + str(duration)

    def retime_block(block: str) -> str:
        """Balises d'un bloc `{…}` ; karaoké cumulé d'un bloc à l'autre."""
        block = _ASS_KARAOKE.sub(karaoke, block)
        result: list[str] = []
        position = 0
        while (match := _ASS_TIMED_TAG.search(block, position)) is not None:
            start = match.end()
            depth, end = 1, start
            while end < len(block) and depth:
                depth += block[end] == "("
                depth -= block[end] == ")"
                end += 1
            if depth:
                break  # parenthèse non fermée : balise laissée telle quelle
            name, args = match[1], _split_args(block[start:end - 1])
            values = [_float(arg) for arg in args]
            replacement = None
            if name == "move" and len(args) in {4, 6} and all(value is not None for value in values):
                x1, y1, x2, y2 = (float(value or 0.0) for value in values[:4])
                t1, t2 = (float(values[4] or 0.0), float(values[5] or 0.0)) if len(args) == 6 else (0.0, 0.0)
                t1, t2 = min(t1, t2), max(t1, t2)  # bornes inversées remises dans l'ordre (libass, VSFilter)
                if t2 <= 0:
                    t1, t2 = 0.0, duration_ms  # bornes nulles ou négatives : tout l'événement (libass, VSFilter)
                if not split:
                    replacement = (f"\\move({','.join(args[:4])},{out(t1)},{out(t2)})" if len(args) == 6
                                   else block[match.start():end])
                elif elapsed_ms >= t2:
                    replacement = f"\\pos({_number(x2)},{_number(y2)})"
                elif elapsed_ms > t1:
                    k = (elapsed_ms - t1) / (t2 - t1)
                    replacement = (f"\\move({_number(x1 + (x2 - x1) * k)},{_number(y1 + (y2 - y1) * k)},"
                                   f"{_number(x2)},{_number(y2)},0,{out(t2)})")
                else:
                    replacement = f"\\move({','.join(args[:4])},{out(t1)},{out(t2)})"
            elif name == "fad" and len(args) == 2 and None not in values:
                fade_in, fade_out = float(values[0] or 0.0), float(values[1] or 0.0)
                if split:
                    # Opacité de l'événement d'origine à chaque instant du morceau (\fade, temps négatifs avant
                    # son début) : fondu coupé repris où il en était, fondu de sortie là où l'original le jouait.
                    replacement = (f"\\fade(255,0,255,{out(0.0)},{out(fade_in)},"
                                   f"{out(duration_ms - fade_out)},{out(duration_ms)})")
                else:
                    replacement = f"\\fad({round(fade_in * ratio)},{round(fade_out * ratio)})"
            elif name == "fade" and len(args) == 7 and None not in values:
                times = ",".join(str(out(float(value or 0.0))) for value in values[3:])
                replacement = f"\\fade({','.join(args[:3])},{times})"
            elif name == "t":
                timed = len(args) >= 3 and values[0] is not None and values[1] is not None
                if timed or split:
                    t1, t2 = (float(values[0] or 0.0), float(values[1] or 0.0)) if timed else (0.0, duration_ms)
                    if not t2:
                        t2 = duration_ms  # fin 0 : jusqu'à la fin de l'événement (libass, VSFilter)
                    rest = args[2:] if timed else args
                    o1, o2 = out(t1), out(t2)
                    if o2 <= 0:
                        # Transformation déjà achevée : jamais une fin à 0, qui la rejouerait sur le morceau.
                        o1, o2 = -2, -1
                    replacement = f"\\t({o1},{o2},{','.join(rest)})"
            result.append(block[position:match.start()] + (replacement or block[match.start():end]))
            position = end
        result.append(block[position:])
        return "".join(result)

    # Balises seulement dans les blocs `{…}` : un « \kt50 » du texte affiché reste tel quel.
    return _ASS_OVERRIDE_BLOCK.sub(lambda block: retime_block(block[0]), text)


@dataclass(frozen=True)
class FileEvent:
    """Événement d'un fichier de sous-titres : bornes (ms) et texte brut. ``head`` : numéro ou identifiant avant
    l'horodatage ; ``settings`` : réglages qui le suivent ; ``values`` / ``columns`` : champs d'une ligne ASS et rangs
    du début, de la fin et du texte."""

    start_ms: float
    end_ms: float
    text: str
    head: str = ""
    settings: str = ""
    values: tuple[str, ...] = ()
    columns: tuple[int, int, int] = (0, 0, 0)


def file_events(text: str, suffix: str) -> list[str | FileEvent]:
    """Contenu d'un fichier dans l'ordre : lignes d'ASS ou blocs de SRT / WebVTT, événements analysés."""
    items: list[str | FileEvent] = []
    if suffix in {".ass", ".ssa"}:
        fields, events = [], False
        for line in text.splitlines():
            if line.startswith("["):
                events = line.strip().lower() == "[events]"
            if events and line.lower().startswith("format:"):
                fields = [f.strip().lower() for f in line.split(":", 1)[1].split(",")]
            if not events or not line.lower().startswith("dialogue:"):
                items.append(line)
                continue
            if "start" not in fields or "end" not in fields:
                raise ValueError("ASS : Format des événements manquant.")
            values = line.split(":", 1)[1].split(",", len(fields) - 1)
            if len(values) != len(fields):
                raise ValueError("ASS : événement invalide.")
            a, b = fields.index("start"), fields.index("end")
            column = fields.index("text") if "text" in fields else len(fields) - 1
            items.append(FileEvent(parse_time(values[a]), parse_time(values[b]), values[column],
                                   values=tuple(values), columns=(a, b, column)))
        return items
    for block in re.split(r"\r?\n\s*\r?\n", text.strip()):
        match = _TIMING.search(block)
        if match:
            items.append(FileEvent(parse_time(match["a"]), parse_time(match["b"]), block[match.end():],
                                   head=block[:match.start()], settings=match["settings"]))
        elif "-->" in block:
            raise ValueError("Horodatage de sous-titre invalide.")
        elif suffix == ".vtt":
            items.append(block)
        elif block.strip():
            raise ValueError("Bloc SRT invalide.")
    return items


def _ass_lines(event: FileEvent, calibration: SyncCalibration) -> list[str]:
    """Lignes d'un événement ASS recalé, une par morceau joué."""
    ratio = calibration.cadence_mismatch.time_stretch_ratio if calibration.cadence_mismatch else 1.0
    pieces = list(calibration.source_intervals(event.start_ms, event.end_ms))
    # Fin rognée (coupe négative) : le dernier morceau s'arrête avant la fin de l'événement.
    tail_clipped = bool(pieces) and pieces[-1][2] + (pieces[-1][1] - pieces[-1][0]) / ratio < event.end_ms - 0.5
    split = len(pieces) > 1 or (bool(pieces) and pieces[0][2] > event.start_ms + 0.5) or tail_clipped
    a, b, column = event.columns
    lines = []
    for start, end, source_start in pieces:
        values = list(event.values)
        values[column] = retime_ass_override(
            event.text, ratio, elapsed_ms=max(0.0, source_start - event.start_ms),
            duration_ms=event.end_ms - event.start_ms, split=split)
        values[a], values[b] = format_time(start, ass=True), format_time(end, ass=True)
        if values[a] != values[b]:  # morceau plus court que la précision du format : jamais affiché
            lines.append("Dialogue:" + ",".join(values))
    return lines


def _block_pieces(event: FileEvent, calibration: SyncCalibration, *, vtt: bool) -> list[tuple[float, str, str]]:
    """Morceaux joués d'un bloc SRT ou WebVTT recalé : (début, identifiant, reste du bloc)."""
    pieces: list[tuple[float, str, str]] = []
    for start, end, source_start in calibration.source_intervals(event.start_ms, event.end_ms):
        begin, stop = format_time(start, vtt=vtt), format_time(end, vtt=vtt)
        if begin == stop:
            continue

        text = event.text
        if vtt:  # texte révélé peu à peu : instants strictement croissants, ceux hors du morceau retirés
            parts, previous = _VTT_STAMP.split(text), begin
            for rank in range(1, len(parts), 2):
                at = format_time(start + (parse_time(parts[rank]) - source_start) * calibration.stretch_ratio, vtt=True)
                kept = previous < at < stop
                parts[rank], previous = (f"<{at}>", at) if kept else ("", previous)
            text = "".join(parts)
        # Identifiant WebVTT unique : au premier morceau.
        pieces.append((start, event.head if vtt and not pieces else "", f"{begin} --> {stop}{event.settings}{text}"))
    return pieces


def shift_text(text: str, calibration: SyncCalibration, *, suffix=".srt", edits: CueEdits | None = None,
               origin_ms: float = 0.0, warn: Callable[[str], None] | None = None) -> str:
    """Fichier recalé par ``calibration``, d'abord retouché par ``edits`` (axe source ; ``origin_ms`` : instant du
    fichier moins instant source ; retouches inapplicables signalées par ``warn``)."""
    suffix = suffix.lower()
    if suffix not in {".srt", ".ass", ".ssa", ".vtt"}:
        raise ValueError("Sous-titres pris en charge : SRT, ASS, SSA, VTT.")
    newline = "\r\n" if "\r\n" in text else "\n"
    items = file_events(text, suffix)
    if edits:
        # Avant le recalage et sur les mêmes événements : un instant négatif n'a pas d'écriture en SRT ni en WebVTT.
        from core.subtitles.text_retouch import retouched_events

        items = retouched_events(items, edits, suffix=suffix, newline=newline, origin_ms=origin_ms, warn=warn)
    result: list[str] = []
    vtt = suffix == ".vtt"
    slots: list[int] = []
    blocks: list[tuple[float, str, str]] = []
    for item in items:
        if isinstance(item, str):
            result.append(item)
        elif item.values:
            result.extend(_ass_lines(item, calibration))
        else:
            placed = _block_pieces(item, calibration, vtt=vtt)
            slots.extend(range(len(result), len(result) + len(placed)))
            blocks.extend(placed)
            result.extend("" for _piece in placed)
    if edits:  # retouches : débuts remis dans l'ordre, exigé par WebVTT (blocs annexes à leur place)
        blocks.sort(key=lambda block: block[0])
    for counter, (slot, (_start, head, body)) in enumerate(zip(slots, blocks), 1):
        result[slot] = f"{head if vtt else f'{counter}{newline}'}{body}"
    return (newline if suffix in {".ass", ".ssa"} else newline * 2).join(result) + newline


def shift_file(source: Path, output: Path, calibration: SyncCalibration, *, edits: CueEdits | None = None,
               origin_ms: float = 0.0, warn: Callable[[str], None] | None = None):
    from core.workflows.workflow_store import atomic_write_text
    with source.open(encoding="utf-8-sig", newline="") as stream:
        content = stream.read()
    atomic_write_text(output, shift_text(content, calibration, suffix=source.suffix, edits=edits, origin_ms=origin_ms,
                                         warn=warn))


def subtitle_hints(text: str, *, count: int | None, language: str,
                   audio_language: str, threshold=50, title="") -> dict[str, bool]:
    from core.lang_tags import Rfc5646LanguageTags
    def canonical(value):
        return Rfc5646LanguageTags.to_iso639_2(value) or value.casefold()
    forced = (count is not None and 0 < count < threshold and bool(language)
              and canonical(language) == canonical(audio_language))
    sdh = bool(re.search(r"\bSDH\b|\b(?:hearing impaired|malentendant)\b", title, re.I)
               or SOUND_DESCRIPTION.search(text))
    return {"forced": forced, "hearing_impaired": sdh}
