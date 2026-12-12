"""Répliques d'une piste de sous-titres texte : fichiers, blocs Matroska lus directement, repli FFmpeg.

Axe des instants (« axe source ») : celui de la lecture FFmpeg de la piste seule, sans ``-copyts`` : instant brut
moins l'origine que FFmpeg retire de l'entrée (:func:`ffmpeg_input_origin`). Les blocs Matroska sont bruts : cette
origine leur est retirée ici (:func:`to_source_axis`) ; la sortie SRT de FFmpeg l'a déjà perdue ; un fichier de
sous-titres autonome n'en a pas. Une réplique antérieure à l'origine garde un instant négatif.

Lecture Matroska : blocs désignés par les Cues quand leur nombre égale les statistiques de la piste et que chaque
bloc indexé appartient à la piste au CueTime annoncé, sinon parcours séquentiel des Clusters filtré sur la piste
(annulation vérifiée à chaque Cluster). Repli FFmpeg (``-f srt``, même axe) : piste compressée ou chiffrée
(ContentEncodings), laçage, TrackTimestampScale ≠ 1, conteneur non Matroska, lecture native en échec.
"""
from __future__ import annotations

import html
import json
import re
import struct
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from core.subprocess_utils import ProbeCancelledError, run_probe, subprocess_windows_no_window_kwargs
from core.workflows.subtitle_sync import _TIMING, parse_time

if TYPE_CHECKING:
    from core.matroska.reader import MatroskaBlock, MatroskaTrack
    from core.workflows.preparation_cache import PreparationCache

#: Version du lecteur : toute évolution du résultat invalide les répliques mémorisées.
READER_VERSION = 1

#: Sous-titres image : la synchro par répliques exige une piste texte.
IMAGE_SUBTITLES_UNSUPPORTED = "Sous-titres image (PGS, VobSub…) : aucune réplique texte à lire."
CANCELLED_MESSAGE = "Analyse annulée par l'utilisateur."
#: Dernière réplique sans durée connue (ni BlockDuration, ni DefaultDuration, ni réplique suivante).
LAST_CUE_DEFAULT_MS = 5000.0

TEXT_FILE_SUFFIXES = frozenset({".srt", ".vtt", ".ass", ".ssa"})
MATROSKA_SUFFIXES = frozenset({".mkv", ".mks", ".mka", ".mk3d", ".webm"})
IMAGE_FILE_SUFFIXES = frozenset({".sup", ".idx", ".sub"})
IMAGE_CODECS = frozenset({"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub", "dvb_teletext"})
_IMAGE_CODEC_IDS = frozenset({"S_HDMV/PGS", "S_VOBSUB", "S_DVBSUB", "S_IMAGE/BMP", "S_HDMV/TEXTST"})
_SRT_CODEC_IDS = frozenset({"S_TEXT/UTF8", "S_TEXT/ASCII"})
_ASS_CODEC_IDS = frozenset({"S_TEXT/ASS", "S_TEXT/SSA", "S_ASS", "S_SSA"})
_WEBM_VTT_CODEC_IDS = frozenset({"D_WEBVTT/SUBTITLES", "D_WEBVTT/CAPTIONS", "D_WEBVTT/DESCRIPTIONS"})
_MATROSKA_VTT_CODEC_ID = "S_TEXT/WEBVTT"
_SUBTITLE_TRACK_TYPE = 0x11
_TRACK_TIMESTAMP_SCALE_ID = b"\x23\x31\x4f"
_BLOCK_MORE_ID = b"\xa6"
_BLOCK_ADDITIONAL_ID = b"\xa5"
#: Repli FFmpeg : délai d'au moins 45 s, étendu à 50 Mo/s pour les gros fichiers.
_FFMPEG_MIN_TIMEOUT_S = 45.0
_FFMPEG_MIN_BYTES_PER_S = 50 * 1024 * 1024
_VTT_SETTING_KEYS = ("line:", "position:", "align:", "size:", "vertical:", "region:")


class SubtitleSyncError(Exception):
    """Erreur survenue pendant la lecture, l'analyse ou la synchronisation de sous-titres."""


@dataclass(frozen=True)
class SubtitleCue:
    """Réplique sur l'axe source de sa piste (ms).

    ``text`` : lignes visibles séparées par ``\\n`` (balises retirées) ; ``plain`` : mêmes lignes sur une seule.
    ``cue_id`` = (clé de piste, rang de l'événement brut), gardé par chaque morceau projeté. ``position`` :
    ``bottom`` (défaut), ``top`` ou ``free`` (milieu, position libre). ``image`` : clé d'état bitmap (phase B).
    """

    start_ms: float
    end_ms: float
    text: str = ""
    cue_id: tuple[str, int] | None = field(default=None, kw_only=True)
    plain: str = field(default="", kw_only=True)
    lines: tuple[str, ...] = field(default=(), kw_only=True)
    italic: bool = field(default=False, kw_only=True)
    position: str = field(default="bottom", kw_only=True)
    forced: bool = field(default=False, kw_only=True)
    image: str | None = field(default=None, kw_only=True)

    @property
    def duration_ms(self) -> float:
        return max(0.0, self.end_ms - self.start_ms)


@dataclass(frozen=True)
class SubtitleCueTrack:
    """Répliques d'une piste et leur provenance (``reader`` : ``file``, ``matroska-cues``, ``matroska`` ou
    ``ffmpeg``)."""

    kind: str
    codec: str
    language: str
    canvas: tuple[int, int] | None
    cues: tuple[SubtitleCue, ...]
    reader: str = "ffmpeg"
    warnings: tuple[str, ...] = ()


# ── Mise en forme : lignes, italique, position ──────────────────────────────────────────────────────────────────
_TOKENS = re.compile(r"(\{[^}]*\})|(<[^>]*>)|([^{<]+|[{<])")
_ALIGN_TOP = frozenset({7, 8, 9})
_ALIGN_MIDDLE = frozenset({4, 5, 6})


@dataclass(frozen=True)
class _Style:
    italic: bool = False
    position: str = "bottom"


def _numpad_position(alignment: int) -> str:
    return "top" if alignment in _ALIGN_TOP else "free" if alignment in _ALIGN_MIDDLE else "bottom"


def _legacy_position(alignment: int) -> str:
    """Alignement SSA (``\\a``, styles v4) : 1–3 bas, 5–7 haut, 9–11 milieu."""
    return "top" if alignment in (5, 6, 7) else "free" if alignment in (9, 10, 11) else "bottom"


def _styled(raw: str, *, style: _Style = _Style(), play_res_y: int | None = None,
            ass_escapes: bool = False) -> tuple[tuple[str, ...], bool, str]:
    """Lignes visibles, italique (tout le texte visible en italique) et position d'un événement.

    Balises HTML (``<i>``…) et blocs de surcharge ASS (``{\\an8}``, ``{\\pos(x,y)}``, ``{\\i1}``) : le premier
    positionnement l'emporte, comme dans libass. ``ass_escapes`` : ``\\N`` / ``\\n`` / ``\\h`` d'un texte ASS.
    """
    italic = style.italic
    position: str | None = None
    out: list[str] = []
    italic_chars = visible_chars = 0
    for block, tag, text in _TOKENS.findall(raw):
        if block:
            body = block[1:-1]
            for name, value in re.findall(r"\\(an|a|pos|i|r)(\([^)]*\)|-?\d*)", body):
                if name == "an" and value.isdigit() and position is None:
                    position = _numpad_position(int(value))
                elif name == "a" and value.isdigit() and position is None:
                    position = _legacy_position(int(value))
                elif name == "pos" and position is None:
                    coords = re.findall(r"-?\d+(?:\.\d+)?", value)
                    if len(coords) >= 2:
                        y = float(coords[1])
                        position = "top" if y < (play_res_y or 288) / 2 else "free"
                elif name == "i" and value.isdigit():
                    italic = value != "0"
                elif name == "r":
                    italic = style.italic
            continue
        if tag:
            lowered = tag.lower().replace(" ", "")
            if lowered == "<i>":
                italic = True
            elif lowered == "</i>":
                italic = style.italic
            continue
        if ass_escapes:
            text = text.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
        out.append(text)
        count = sum(1 for char in text if not char.isspace())
        visible_chars += count
        italic_chars += count if italic else 0
    lines = tuple(line.strip() for line in "".join(out).splitlines() if line.strip())
    return lines, bool(visible_chars) and italic_chars == visible_chars, position or style.position


def _cue(start_ms: float, end_ms: float, raw: str, cue_id: tuple[str, int], *, style: _Style = _Style(),
         play_res_y: int | None = None, ass_escapes: bool = False, position: str | None = None,
         unescape: bool = False) -> SubtitleCue | None:
    """Réplique d'un événement ; ``None`` si sans texte visible ou de durée nulle (rang consommé)."""
    lines, italic, styled_position = _styled(raw, style=style, play_res_y=play_res_y, ass_escapes=ass_escapes)
    if unescape:
        lines = tuple(html.unescape(line) for line in lines)
    if not lines or end_ms <= start_ms:
        return None
    return SubtitleCue(start_ms, end_ms, "\n".join(lines), cue_id=cue_id, plain=" ".join(lines), lines=lines,
                       italic=italic, position=position or styled_position)


# ── Fichiers et en-têtes ────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class _AssHeader:
    styles: dict[str, _Style]
    play_res: tuple[int, int] | None
    legacy: bool


def _parse_ass_header(text: str) -> _AssHeader:
    """Styles (italique, alignement) et PlayRes d'un en-tête ASS / SSA (fichier ou CodecPrivate)."""
    section = ""
    fields: list[str] = []
    styles: dict[str, _Style] = {}
    res: dict[str, int] = {}
    legacy = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            section = stripped.lower()
            legacy = legacy or section == "[v4 styles]"
            continue
        key, _, value = stripped.partition(":")
        key = key.strip().lower()
        if section == "[script info]" and key in ("playresx", "playresy"):
            try:
                res[key] = int(float(value.strip()))
            except ValueError:
                pass
        elif section in ("[v4+ styles]", "[v4 styles]"):
            if key == "format":
                fields = [item.strip().lower() for item in value.split(",")]
            elif key == "style" and fields:
                values = [item.strip() for item in value.split(",", len(fields) - 1)]
                if len(values) != len(fields):
                    continue
                record = dict(zip(fields, values))
                italic = record.get("italic", "0") not in ("0", "")
                try:
                    alignment = int(record.get("alignment", "2"))
                except ValueError:
                    alignment = 2
                position = _legacy_position(alignment) if section == "[v4 styles]" else _numpad_position(alignment)
                styles[record.get("name", "")] = _Style(italic, position)
    play_res = (res["playresx"], res["playresy"]) if "playresx" in res and "playresy" in res else None
    return _AssHeader(styles, play_res, legacy)


def _style_named(header: _AssHeader, name: str) -> _Style:
    return header.styles.get(name) or header.styles.get(name.lstrip("*")) or header.styles.get("Default") or _Style()


def parse_subtitle_text(text: str, suffix: str, track_key: str) -> tuple[list[SubtitleCue], tuple[int, int] | None]:
    """Répliques d'un fichier SRT, WebVTT, ASS ou SSA (et de la sortie SRT de FFmpeg), avec le canevas ASS."""
    suffix = suffix.lower()
    cues: list[SubtitleCue] = []
    if suffix in (".ass", ".ssa"):
        header = _parse_ass_header(text)
        section = ""
        fields: list[str] = []
        rank = 0
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("["):
                section = stripped.lower()
                continue
            if section != "[events]":
                continue
            key, _, value = stripped.partition(":")
            key = key.strip().lower()
            if key == "format":
                fields = [item.strip().lower() for item in value.split(",")]
                continue
            if key != "dialogue" or not fields or "start" not in fields or "end" not in fields:
                continue
            values = value.lstrip().split(",", len(fields) - 1)
            current = rank
            rank += 1
            if len(values) != len(fields):
                continue
            record = dict(zip(fields, values))
            try:
                start, end = parse_time(record["start"]), parse_time(record["end"])
            except (ValueError, IndexError):
                continue
            style = _style_named(header, record.get("style", "").strip())
            cue = _cue(start, end, values[-1], (track_key, current), style=style,
                       play_res_y=header.play_res[1] if header.play_res else None, ass_escapes=True)
            if cue is not None:
                cues.append(cue)
        return cues, header.play_res
    vtt = suffix == ".vtt"
    for rank, block in enumerate(re.split(r"\r?\n\s*\r?\n", text.strip())):
        match = _TIMING.search(block)
        if not match:
            continue
        try:
            start, end = parse_time(match["a"]), parse_time(match["b"])
        except (ValueError, IndexError):
            continue
        position = _vtt_position(match["settings"]) if vtt else None
        cue = _cue(start, end, block[match.end():].strip("\r\n"), (track_key, rank), position=position,
                   unescape=vtt)
        if cue is not None:
            cues.append(cue)
    return cues, None


def _vtt_position(settings: str) -> str | None:
    """Position d'une réplique WebVTT d'après ``line:`` (pourcentage < 50 ou numéro ≥ 0 : haut)."""
    match = re.search(r"(?:^|\s)line:(-?\d+(?:\.\d+)?)(%?)", settings or "")
    if not match:
        return None
    value = float(match.group(1))
    if match.group(2):
        return "top" if value < 50 else "bottom"
    return "top" if value >= 0 else "bottom"


# ── Matroska ────────────────────────────────────────────────────────────────────────────────────────────────────
class _NativeUnavailable(Exception):
    """Lecture native impossible : le repli FFmpeg tranche (motif pour le journal)."""


@dataclass(frozen=True)
class _RawEvent:
    timestamp_ns: int
    duration_ns: int | None
    payload: bytes
    additions: bytes
    order: int


def _track_timestamp_scale(raw_entry: bytes) -> float:
    from core.matroska.reader import payload_children

    raw = next((value for element_id, value in payload_children(raw_entry)
                if element_id == _TRACK_TIMESTAMP_SCALE_ID), b"")
    if len(raw) not in (4, 8):
        return 1.0
    return struct.unpack(">f" if len(raw) == 4 else ">d", raw)[0]


def _check(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise SubtitleSyncError(CANCELLED_MESSAGE)


def _matroska_events(path: Path, stream_index: int, element_count: int | None,
                     cancel_event: threading.Event | None) -> tuple[MatroskaTrack, list[_RawEvent], str]:
    """(piste, événements bruts, lecteur) d'une piste texte d'un Matroska ; index FFmpeg = rang du TrackEntry."""
    from core.matroska.reader import MatroskaReader

    try:
        reader = MatroskaReader(path)
        tracks = reader.tracks()
        encodings = reader.content_encodings_by_track()
    except (OSError, ValueError) as exc:
        raise _NativeUnavailable(f"en-tête illisible ({exc})") from exc
    if not 0 <= stream_index < len(tracks):
        raise _NativeUnavailable("piste absente")
    track = tracks[stream_index]
    if track.codec_id in _IMAGE_CODEC_IDS:
        raise SubtitleSyncError(IMAGE_SUBTITLES_UNSUPPORTED)
    text_codec = (track.codec_id in _SRT_CODEC_IDS or track.codec_id in _ASS_CODEC_IDS
                  or track.codec_id in _WEBM_VTT_CODEC_IDS or track.codec_id == _MATROSKA_VTT_CODEC_ID)
    if track.track_type != _SUBTITLE_TRACK_TYPE or not text_codec:
        raise _NativeUnavailable(f"codec {track.codec_id}")
    if any(encodings[stream_index]):
        raise _NativeUnavailable("piste compressée ou chiffrée")
    if abs(_track_timestamp_scale(track.raw_entry) - 1.0) > 1e-9:
        raise _NativeUnavailable("TrackTimestampScale")
    scale_ns = reader.timestamp_scale_ns()

    def event(block: MatroskaBlock, order: int) -> _RawEvent:
        if block.lace_count != 1:
            raise _NativeUnavailable("laçage")
        timestamp_ns = block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000
        return _RawEvent(timestamp_ns, block.duration_ns, block.payload, block.block_additions, order)

    if element_count:
        try:
            index = (reader.cue_block_index({track.number}) or {}).get(track.number)
            if index and len(index) == element_count:
                order = sorted(index, key=lambda position: (index[position], position))
                events: list[_RawEvent] = []
                valid = True
                for rank, block in enumerate(reader.indexed_blocks(order, ordered=True)):
                    _check(cancel_event)
                    if (rank >= len(order) or block.track_number != track.number
                            or (block.timestamp_ns or 0) != index[order[rank]] * scale_ns):
                        valid = False
                        break
                    events.append(event(block, rank))
                if valid and len(events) == len(order):
                    return track, events, "matroska-cues"
        except (OSError, ValueError):
            pass  # Cues faux ou illisibles : parcours séquentiel
    events = []
    try:
        for order_index, block in enumerate(reader.blocks(track_numbers={track.number},
                                                          on_cluster=lambda: _check(cancel_event))):
            events.append(event(block, order_index))
    except (OSError, ValueError) as exc:
        raise _NativeUnavailable(f"blocs illisibles ({exc})") from exc
    return track, events, "matroska"


def _vtt_block(codec_id: str, payload: bytes, additions: bytes) -> tuple[str, str]:
    """(texte, réglages) d'un bloc WebVTT : WebM = identifiant, réglages puis texte ; Matroska = texte seul, réglages
    dans un BlockAdditional."""
    from core.matroska.reader import payload_children

    text = payload.decode("utf-8", "replace")
    if codec_id in _WEBM_VTT_CODEC_IDS:
        parts = text.split("\n", 2)
        while len(parts) < 3:
            parts.append("")
        return parts[2], parts[1]
    settings = ""
    try:
        for more_id, more in payload_children(additions) if additions else ():
            if more_id != _BLOCK_MORE_ID:
                continue
            for child_id, value in payload_children(more):
                if child_id == _BLOCK_ADDITIONAL_ID:
                    for line in value.decode("utf-8", "replace").splitlines():
                        if any(key in line for key in _VTT_SETTING_KEYS):
                            settings = settings or line
    except ValueError:
        pass
    return text, settings


def _matroska_cues(path: Path, stream_index: int, element_count: int | None, origin_ns: int,
                   track_key: str, cancel_event: threading.Event | None,
                   language: str = "und") -> tuple[SubtitleCueTrack, bool]:
    """Répliques natives sur l'axe source ; second élément : dernière durée inconnue (avertissement)."""
    track, events, reader_name = _matroska_events(path, stream_index, element_count, cancel_event)
    events.sort(key=lambda item: (item.timestamp_ns, item.order))
    header = _parse_ass_header(track.codec_private.decode("utf-8", "replace")) \
        if track.codec_id in _ASS_CODEC_IDS else None
    cues: list[SubtitleCue] = []
    warnings: list[str] = []
    for position, item in enumerate(events):
        duration_ns = item.duration_ns or track.default_duration_ns or None
        if not duration_ns:
            following = next((other.timestamp_ns for other in events[position + 1:]
                              if other.timestamp_ns > item.timestamp_ns), None)
            if following is not None:
                duration_ns = following - item.timestamp_ns
            else:
                duration_ns = round(LAST_CUE_DEFAULT_MS * 1_000_000)
                warnings.append("Dernière réplique sans durée : 5 s retenues.")
        start_ms = to_source_axis(item.timestamp_ns, origin_ns)
        end_ms = to_source_axis(item.timestamp_ns + duration_ns, origin_ns)
        rank = item.order
        cue: SubtitleCue | None
        if header is not None:
            fields = item.payload.decode("utf-8", "replace").split(",", 8)
            if len(fields) == 9:
                rank = int(fields[0]) if fields[0].strip().isdigit() else rank
                raw = fields[8]
                style = _style_named(header, fields[2].strip())
            else:
                raw, style = fields[-1], _Style()
            cue = _cue(start_ms, end_ms, raw, (track_key, rank), style=style,
                       play_res_y=header.play_res[1] if header.play_res else None, ass_escapes=True)
        elif track.codec_id in _WEBM_VTT_CODEC_IDS or track.codec_id == _MATROSKA_VTT_CODEC_ID:
            text, settings = _vtt_block(track.codec_id, item.payload, item.additions)
            cue = _cue(start_ms, end_ms, text, (track_key, rank), position=_vtt_position(settings), unescape=True)
        else:
            cue = _cue(start_ms, end_ms, item.payload.decode("utf-8", "replace"), (track_key, rank))
        if cue is not None:
            cues.append(cue)
    codec = ("ass" if header is not None else "webvtt" if "WEBVTT" in track.codec_id else "subrip")
    if language == "und":
        language = track.language or "und"
    return SubtitleCueTrack("text", codec, language, header.play_res if header else None,
                            tuple(cues), reader_name, tuple(warnings)), bool(warnings)


def to_source_axis(raw_ns: int, origin_ns: int) -> float:
    """Instant brut d'un bloc (ns) → axe source (ms) : origine retirée par FFmpeg à la lecture sans ``-copyts``."""
    return (raw_ns - origin_ns) / 1_000_000


# ── Sondes et repli FFmpeg ──────────────────────────────────────────────────────────────────────────────────────
def probe_subtitle_payload(path: Path, ffprobe: str, cancel_event: threading.Event | None) -> dict:
    """Format (départ, nom) et flux (index, type, codec, départ, langue) d'un fichier : une sonde."""
    from core.bluray import ffprobe_input_args

    command = [ffprobe, "-v", "error", "-show_entries",
               "format=start_time,format_name:stream=index,codec_type,codec_name,start_time:stream_tags=language",
               "-of", "json", *ffprobe_input_args(path)]
    try:
        result = run_probe(command, timeout=30.0, cancel_event=cancel_event)
    except ProbeCancelledError as exc:
        raise SubtitleSyncError(CANCELLED_MESSAGE) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise _NativeUnavailable(f"sonde FFprobe ({exc})") from exc
    if result.returncode:
        raise _NativeUnavailable("sonde FFprobe en échec")
    try:
        payload = json.loads(result.stdout or "{}")
    except ValueError as exc:
        raise _NativeUnavailable("sonde FFprobe illisible") from exc
    return payload if isinstance(payload, dict) else {}


def _payload_streams(payload: dict) -> list[dict]:
    streams = payload.get("streams")
    return [item for item in streams if isinstance(item, dict)] if isinstance(streams, list) else []


def resolve_subtitle_stream(payload: dict, selector: int | str | None) -> int | None:
    """Index FFmpeg désigné par un sélecteur simple (entier, ``0:N``, ``0:s:N``, ``s:N``, absent = premier
    sous-titre) d'après la sonde ; ``None`` pour un spécificateur que seul FFmpeg résout (repli tel quel)."""
    streams = _payload_streams(payload)
    if isinstance(selector, int):
        return selector
    spec = "s:0" if selector is None else str(selector).strip()
    spec = spec[2:] if spec.startswith("0:") else spec
    if spec.isdigit():
        return int(spec)
    match = re.fullmatch(r"s:(\d+)", spec)
    if not match:
        return None
    subtitles = [item for item in streams if item.get("codec_type") == "subtitle"]
    wanted = int(match.group(1))
    if wanted >= len(subtitles) or not str(subtitles[wanted].get("index", "")).isdigit():
        return None
    return int(subtitles[wanted]["index"])


def _ffmpeg_map(selector: int | str | None) -> str:
    """Argument ``-map`` historique."""
    if isinstance(selector, str) and (selector.startswith("0:") or ":" in selector):
        return selector
    if selector is not None:
        return f"0:{selector}"
    return "0:s:0"


RunCommand = Callable[..., subprocess.CompletedProcess]


def ffmpeg_cues(path: Path, selector: int | str | None, *, ffmpeg: str, run: RunCommand, track_key: str,
                language: str = "und") -> SubtitleCueTrack:
    """Repli : sortie SRT de FFmpeg (même axe source), mise en forme lue sur ses balises."""
    from core.bluray import analysis_input_args

    try:
        media_source = analysis_input_args(path)
    except ValueError as exc:
        raise SubtitleSyncError(str(exc)) from exc
    try:
        size = path.stat().st_size if path.is_file() else 0
    except OSError:
        size = 0
    command = [ffmpeg, "-nostdin", "-v", "error", *media_source, "-map", _ffmpeg_map(selector), "-f", "srt",
               "pipe:1"]
    result = run(command, timeout=max(_FFMPEG_MIN_TIMEOUT_S, size / _FFMPEG_MIN_BYTES_PER_S),
                 **subprocess_windows_no_window_kwargs())
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace") if isinstance(result.stderr, bytes) \
            else str(result.stderr)
        if "from text to text or bitmap to bitmap" in err:
            raise SubtitleSyncError(IMAGE_SUBTITLES_UNSUPPORTED)
        raise SubtitleSyncError(f"Échec de l'extraction des sous-titres : {err}")
    text = result.stdout.decode("utf-8", errors="replace") if isinstance(result.stdout, bytes) else str(result.stdout)
    cues, _canvas = parse_subtitle_text(text, ".srt", track_key)
    return SubtitleCueTrack("text", "subrip", language, None, tuple(cues), "ffmpeg")


def _default_run(cancel_event: threading.Event | None) -> RunCommand:
    def run(command: list[str], *, timeout: float, **kwargs) -> subprocess.CompletedProcess:
        from core.subprocess_utils import run_interruptible

        return run_interruptible(command, timeout=timeout, error=SubtitleSyncError,
                                 stops=[(cancel_event, CANCELLED_MESSAGE)],
                                 timeout_message="Délai d'analyse dépassé.", **kwargs)
    return run


# ── Point d'entrée ──────────────────────────────────────────────────────────────────────────────────────────────
def read_subtitle_cues(
    path: Path,
    stream: int | str | None = None,
    *,
    codec: str | None = None,
    element_count: int | None = None,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
    cancel_event: threading.Event | None = None,
    cache: PreparationCache | None = None,
    run: RunCommand | None = None,
    on_fallback: Callable[[str], None] | None = None,
) -> SubtitleCueTrack:
    """Répliques d'une piste de sous-titres texte, sur l'axe source (voir le module).

    ``stream`` : index FFmpeg, spécificateur FFmpeg (``0:s:1``, ``0:s:m:language:eng``…) ou ``None`` (premier
    sous-titre). ``codec`` / ``element_count`` : informations de l'inspection (statistiques : seules garantes des
    Cues). ``run`` : exécution FFmpeg du repli (annulable) ; ``on_fallback`` reçoit le motif d'un repli.
    Piste sans réplique : :class:`SubtitleSyncError` « Aucune réplique… ». Piste image : refus explicite.
    """
    from core.workflows.preparation_cache import file_identity

    path = Path(path)
    if not path.exists():
        raise SubtitleSyncError(f"Fichier introuvable : {path}")
    _check(cancel_event)
    suffix = path.suffix.lower()
    if suffix in IMAGE_FILE_SUFFIXES or (codec or "").lower() in IMAGE_CODECS:
        raise SubtitleSyncError(IMAGE_SUBTITLES_UNSUPPORTED)
    identity = file_identity(path)
    cache_key = (stream, READER_VERSION)
    if cache is not None and identity is not None:
        cached = cache.subtitle_cues(identity, cache_key)
        if cached is not None:
            return cached
    track_key = f"{identity[0] if identity else path}#{stream if stream is not None else 's:0'}"
    if suffix in TEXT_FILE_SUFFIXES:
        try:
            content = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            raise SubtitleSyncError(f"Erreur de lecture du sous-titre {path.name} : {exc}") from exc
        cues, canvas = parse_subtitle_text(content, suffix, track_key)
        codec_name = {".srt": "subrip", ".vtt": "webvtt"}.get(suffix, "ass")
        result = SubtitleCueTrack("text", codec_name, "und", canvas, tuple(cues), "file")
    else:
        result = _read_container(path, stream, codec=codec, element_count=element_count, ffmpeg=ffmpeg,
                                 ffprobe=ffprobe, cancel_event=cancel_event, track_key=track_key,
                                 run=run or _default_run(cancel_event), on_fallback=on_fallback)
    if not result.cues:
        raise SubtitleSyncError(f"Aucune réplique de sous-titre trouvée dans {path.name}.")
    if cache is not None and identity is not None and file_identity(path) == identity:
        cache.store_subtitle_cues(identity, cache_key, result)
    return result


def _read_container(path: Path, stream: int | str | None, *, codec: str | None, element_count: int | None,
                    ffmpeg: str, ffprobe: str, cancel_event: threading.Event | None, track_key: str,
                    run: RunCommand, on_fallback: Callable[[str], None] | None) -> SubtitleCueTrack:
    from core.workflows.common.audio_timestamps import ffmpeg_input_origin

    language = "und"
    reason = "conteneur non Matroska"
    if path.suffix.lower() in MATROSKA_SUFFIXES:
        try:
            payload = probe_subtitle_payload(path, ffprobe, cancel_event)
            index = resolve_subtitle_stream(payload, stream)
            if index is None:
                raise _NativeUnavailable("spécificateur résolu par FFmpeg")
            entry = next((item for item in _payload_streams(payload) if str(item.get("index")) == str(index)), {})
            if str(entry.get("codec_name") or codec or "").lower() in IMAGE_CODECS:
                raise SubtitleSyncError(IMAGE_SUBTITLES_UNSUPPORTED)
            tags = entry.get("tags")
            language = str((tags or {}).get("language") or "und") if isinstance(tags, dict) else "und"
            origin_ns = round(ffmpeg_input_origin(payload, [index]) * 1_000_000_000)
            track, _last_unknown = _matroska_cues(path, index, element_count, origin_ns, track_key, cancel_event,
                                                  language)
            return track
        except _NativeUnavailable as exc:
            reason = str(exc)
    if on_fallback is not None:
        on_fallback(reason)
    return ffmpeg_cues(path, stream, ffmpeg=ffmpeg, run=run, track_key=track_key, language=language)
