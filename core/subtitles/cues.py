"""Répliques d'une piste de sous-titres texte : fichiers, blocs Matroska lus directement, repli FFmpeg.

Instants sur l'axe source : lecture FFmpeg de la piste seule, origine de l'entrée retirée (:func:`to_source_axis`).
"""
from __future__ import annotations

import html
import json
import re
import struct
import subprocess
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from core.subprocess_utils import ProbeCancelledError, run_probe, subprocess_windows_no_window_kwargs
from core.workflows.subtitle_sync import _TIMING, parse_time

if TYPE_CHECKING:
    from core.matroska.reader import MatroskaBlock, MatroskaReader, MatroskaTrack
    from core.subtitles.store import ByteAccount
    from core.workflows.preparation_cache import FileIdentity, PreparationCache

#: Version du lecteur : toute évolution du résultat invalide les répliques mémorisées.
READER_VERSION = 4

#: Sous-titres image : la synchro par répliques exige une piste texte.
IMAGE_SUBTITLES_UNSUPPORTED = "Sous-titres image (PGS, VobSub…) : aucune réplique texte à lire."
CANCELLED_MESSAGE = "Analyse annulée par l'utilisateur."
#: Dernière réplique sans durée connue (ni BlockDuration, ni DefaultDuration, ni réplique suivante).
LAST_CUE_DEFAULT_MS = 5000.0
LAST_CUE_WARNING = "Dernière réplique sans durée : 5 s retenues."
OUT_OF_ORDER_WARNING = "Paquets de sous-titres hors ordre : instants approximatifs."
UNVERIFIED_STREAM_WARNING = "Piste choisie par FFmpeg : instants non vérifiés."
UNDATED_PACKETS_WARNING = "Relevé des paquets de sous-titres incomplet : instants non vérifiés."
#: Avertissements de lecture (``SubtitleCueTrack.warnings``), traduits par l'interface.
READING_WARNINGS = (LAST_CUE_WARNING, OUT_OF_ORDER_WARNING, UNVERIFIED_STREAM_WARNING, UNDATED_PACKETS_WARNING)

TEXT_FILE_SUFFIXES = frozenset({".srt", ".vtt", ".ass", ".ssa"})
MATROSKA_SUFFIXES = frozenset({".mkv", ".mks", ".mka", ".mk3d", ".webm"})
#: ``.sub`` absent : MicroDVD (texte) ou VobSub (image), FFmpeg tranche.
IMAGE_FILE_SUFFIXES = frozenset({".sup", ".idx"})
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
_BLOCK_ADD_ID = b"\xee"
#: Repli FFmpeg : délai d'au moins 45 s, étendu à 50 Mo/s pour les gros fichiers.
_FFMPEG_MIN_TIMEOUT_S = 45.0
_FFMPEG_MIN_BYTES_PER_S = 50 * 1024 * 1024


class SubtitleSyncError(Exception):
    """Erreur survenue pendant la lecture, l'analyse ou la synchronisation de sous-titres."""


class ImageTrackError(SubtitleSyncError):
    """Piste image : aucune réplique texte à lire. ``codec`` : codec FFmpeg de la piste (vide : inconnu)."""

    def __init__(self, codec: str = "") -> None:
        super().__init__(IMAGE_SUBTITLES_UNSUPPORTED)
        self.codec = codec


class MissingStreamError(SubtitleSyncError):
    """Aucun flux ne correspond au sélecteur (établi par FFprobe, ou ``-map`` sans correspondance) : requête à
    corriger (``validation``), jamais une autre piste lue."""


def missing_stream(selector: object, path: Path) -> MissingStreamError:
    return MissingStreamError(f"Aucun flux ne correspond à « {selector} » dans {Path(path).name}.")


def ffmpeg_failure(err: str, selector: object, path: Path) -> SubtitleSyncError:
    """Erreur d'une extraction FFmpeg : sous-titres image, flux sans correspondance, sinon échec générique."""
    if "from text to text or bitmap to bitmap" in err:
        return ImageTrackError()
    if "matches no streams" in err:
        return missing_stream(selector, path)
    return SubtitleSyncError(f"Échec de l'extraction des sous-titres : {err}")


@dataclass(frozen=True)
class SubtitleCue:
    """Réplique sur l'axe source de sa piste (ms).

    ``text`` : lignes visibles séparées par ``\\n`` (balises retirées) ; ``plain`` : mêmes lignes sur une seule.
    ``cue_id`` = (clé de piste, rang de l'événement brut), gardé par chaque morceau projeté. ``position`` :
    ``bottom`` (défaut), ``top`` ou ``free`` (milieu, position libre). ``image`` : clé d'état bitmap (phase B) ;
    ``complete`` faux : état d'écran incomplet, qui ne peut être que recopié.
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
    complete: bool = field(default=True, kw_only=True)

    @property
    def duration_ms(self) -> float:
        return max(0.0, self.end_ms - self.start_ms)


@dataclass(frozen=True)
class SubtitleCueTrack:
    """Répliques d'une piste et leur provenance (``reader`` : ``file``, ``matroska-cues``, ``matroska`` ou
    ``ffmpeg``). ``instants`` : (début, texte) des événements de durée nulle, jamais affichés mais présents dans le
    fichier (une retouche doit les compter, voir ``cue_edits``)."""

    kind: str
    codec: str
    language: str
    canvas: tuple[int, int] | None
    cues: tuple[SubtitleCue, ...]
    reader: str = "ffmpeg"
    warnings: tuple[str, ...] = ()
    instants: tuple[tuple[float, str], ...] = ()


# ── Mise en forme : lignes, italique, position ──────────────────────────────────────────────────────────────────
#: Glué à « < » ou « \ » : caractère affiché, jamais le début d'une balise ou d'un échappement (règle de FFmpeg).
WORD_JOINER = "\u2060"
_TOKENS = re.compile(rf"(\{{[^}}]*\}})|(<(?!{WORD_JOINER})[^>]*>)|([^{{<]+|[{{<])")
#: ASS : « \{ » est une accolade affichée (libass).
_ASS_TOKENS = re.compile(rf"((?<!\\)\{{[^}}]*\}})|(<(?!{WORD_JOINER})[^>]*>)|([^{{<]+|[{{<])")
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


_OVERRIDE_TAGS = re.compile(r"\\(an\d|a\d+|pos\([^)]*\)|i\d|r[^\\]*)")


def _styled(raw: str, *, style: _Style = _Style(), styles: dict[str, _Style] | None = None,
            play_res_y: int | None = None, ass: bool = False) -> tuple[tuple[str, ...], bool, str]:
    """Lignes visibles, italique (tout le texte visible en italique) et position d'un événement.

    Balises HTML (``<i>``…) et blocs de surcharge ASS : ``\\pos`` l'emporte sur l'ancrage ``\\an`` / ``\\a``, le
    premier de chaque sorte compte (comme libass), ``\\r[Style]`` rétablit le style nommé. ``ass`` : texte ASS
    (tout bloc entre accolades est une surcharge ou un commentaire, échappements ``\\N`` / ``\\n`` / ``\\h``) ;
    sinon seul un bloc ``{\\…}`` est une surcharge, les autres accolades restent du texte.
    """
    current = style
    italic = style.italic
    anchored: str | None = None
    placed: str | None = None
    out: list[str] = []
    italic_chars = visible_chars = 0
    for block, tag, text in (_ASS_TOKENS if ass else _TOKENS).findall(raw):
        if block and not ass and not block.startswith("{\\"):
            text, block = block, ""
        if block:
            for item in _OVERRIDE_TAGS.findall(block[1:-1]):
                if item.startswith("an") and anchored is None:
                    anchored = _numpad_position(int(item[2:]))
                elif item.startswith("a") and not item.startswith("an") and anchored is None:
                    anchored = _legacy_position(int(item[1:]))
                elif item.startswith("pos") and placed is None:
                    coords = re.findall(r"-?\d+(?:\.\d+)?", item)
                    if len(coords) >= 2:
                        placed = "top" if float(coords[1]) < (play_res_y or 288) / 2 else "free"
                elif item.startswith("i"):
                    italic = item[1:] != "0"
                elif item.startswith("r"):
                    current = (styles or {}).get(item[1:].strip(), style) if item[1:].strip() else style
                    italic = current.italic
            continue
        if tag:
            lowered = tag.lower().replace(" ", "")
            if lowered == "<i>":
                italic = True
            elif lowered == "</i>":
                italic = current.italic
            continue
        if ass:
            text = text.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
        out.append(text)
        count = sum(1 for char in text if not char.isspace())
        visible_chars += count
        italic_chars += count if italic else 0
    shown = "".join(out)
    if ass:
        shown = shown.replace("\\{", "{").replace("\\}", "}")
    shown = shown.replace("<" + WORD_JOINER, "<").replace("\\" + WORD_JOINER, "\\")
    lines = tuple(line.strip() for line in shown.splitlines() if line.strip())
    return lines, bool(visible_chars) and italic_chars == visible_chars, placed or anchored or style.position


def _cue(start_ms: float, end_ms: float, raw: str, cue_id: tuple[str, int], *, style: _Style = _Style(),
         styles: dict[str, _Style] | None = None, play_res_y: int | None = None, ass: bool = False,
         position: str | None = None, unescape: bool = False) -> SubtitleCue | None:
    """Réplique d'un événement ; ``None`` si sans texte visible (rang consommé)."""
    lines, italic, styled_position = _styled(raw, style=style, styles=styles, play_res_y=play_res_y, ass=ass)
    if unescape:
        lines = tuple(html.unescape(line) for line in lines)
    if not lines:
        return None
    return SubtitleCue(start_ms, end_ms, "\n".join(lines), cue_id=cue_id, plain=" ".join(lines), lines=lines,
                       italic=italic, position=position or styled_position)


def visible_text(raw: str, suffix: str) -> str:
    """Texte affiché d'un événement de fichier, tel que le rend :func:`parse_subtitle_events` ; vide : rien d'affiché."""
    cue = _cue(0.0, 1.0, raw.strip("\r\n"), ("", 0), ass=suffix in (".ass", ".ssa"), unescape=suffix == ".vtt")
    return cue.text if cue is not None else ""


def _collect(cue: SubtitleCue | None, cues: list[SubtitleCue], instants: list[tuple[float, str]]) -> None:
    """Range l'événement : réplique affichée, ou instant (durée nulle ou négative)."""
    if cue is not None and cue.end_ms > cue.start_ms:
        cues.append(cue)
    elif cue is not None:
        instants.append((cue.start_ms, cue.text))


# ── Fichiers et en-têtes ────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class _AssHeader:
    styles: dict[str, _Style]
    play_res: tuple[int, int] | None
    legacy: bool
    #: PlayResY seul (repère des ``\\pos``), même sans PlayResX.
    play_res_y: int | None = None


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
    return _AssHeader(styles, play_res, legacy, res.get("playresy"))


def _style_named(header: _AssHeader, name: str) -> _Style:
    return header.styles.get(name) or header.styles.get(name.lstrip("*")) or header.styles.get("Default") or _Style()


def parse_subtitle_text(text: str, suffix: str, track_key: str) -> tuple[list[SubtitleCue], tuple[int, int] | None]:
    """Répliques d'un fichier SRT, WebVTT, ASS ou SSA (et de la sortie SRT de FFmpeg), avec le canevas ASS."""
    cues, _instants, canvas = parse_subtitle_events(text, suffix, track_key)
    return cues, canvas


def parse_subtitle_events(text: str, suffix: str, track_key: str
                          ) -> tuple[list[SubtitleCue], list[tuple[float, str]], tuple[int, int] | None]:
    """:func:`parse_subtitle_text` et événements de durée nulle (``SubtitleCueTrack.instants``)."""
    suffix = suffix.lower()
    cues: list[SubtitleCue] = []
    instants: list[tuple[float, str]] = []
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
            cue = _cue(start, end, values[-1], (track_key, current), style=style, styles=header.styles,
                       play_res_y=header.play_res_y, ass=True)
            _collect(cue, cues, instants)
        return cues, instants, header.play_res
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
        _collect(cue, cues, instants)
    return cues, instants, None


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


class _ProbeRejected(_NativeUnavailable):
    """Sonde FFprobe terminée en erreur (sélecteur refusé, fichier illisible) : réponse stable, mémorisable, à la
    différence d'un échec de lancement ou d'un délai dépassé."""


@dataclass(frozen=True)
class _RawEvent:
    timestamp_ns: int
    duration_ns: int | None
    payload: bytes
    additions: bytes
    order: int


def track_timestamp_scale(raw_entry: bytes) -> float:
    """``TrackTimestampScale`` d'un TrackEntry brut (1 si absent ou illisible)."""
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
                     cancel_event: threading.Event | None,
                     account: ByteAccount | None = None) -> tuple[MatroskaTrack, list[_RawEvent], str]:
    """(piste, événements bruts, lecteur) d'une piste texte d'un Matroska ; index FFmpeg = rang du TrackEntry (la
    correspondance est vérifiée par l'appelant). Rang d'un événement = ordre physique dans le fichier. ``account`` :
    octets décodés comptés sous le plafond partagé (dépassement : repli FFmpeg)."""
    from core.matroska.content_encoding import ContentEncodingError, track_encodings
    from core.matroska.reader import MatroskaReader

    from .budget import BudgetExceeded

    try:
        reader = MatroskaReader(path)
        reader.on_cluster = lambda: _check(cancel_event)  # parcours linéaire éventuel des métadonnées
        tracks = reader.tracks()
    except (OSError, ValueError) as exc:
        raise _NativeUnavailable(f"en-tête illisible ({exc})") from exc
    if not 0 <= stream_index < len(tracks):
        raise _NativeUnavailable("piste absente")
    track = tracks[stream_index]
    if track.codec_id in _IMAGE_CODEC_IDS:
        raise ImageTrackError({"S_HDMV/PGS": "hdmv_pgs_subtitle", "S_VOBSUB": "dvd_subtitle"}.get(track.codec_id, ""))
    text_codec = (track.codec_id in _SRT_CODEC_IDS or track.codec_id in _ASS_CODEC_IDS
                  or track.codec_id in _WEBM_VTT_CODEC_IDS or track.codec_id == _MATROSKA_VTT_CODEC_ID)
    if track.track_type != _SUBTITLE_TRACK_TYPE or not text_codec:
        raise _NativeUnavailable(f"codec {track.codec_id}")
    # Compression zlib ou suppression d'en-tête décodées ici ; chiffrement, bzlib, LZO… laissés à FFmpeg.
    try:
        encodings = track_encodings(track)
        track = replace(track, codec_private=encodings.decode_private(track.codec_private))
    except ContentEncodingError as exc:
        raise _NativeUnavailable(f"encodage de la piste ({exc})") from exc
    if abs(track_timestamp_scale(track.raw_entry) - 1.0) > 1e-9:
        raise _NativeUnavailable("TrackTimestampScale")
    scale_ns = reader.timestamp_scale_ns()

    def event(block: MatroskaBlock, order: int) -> _RawEvent:
        if block.lace_count != 1:
            raise _NativeUnavailable("laçage")
        timestamp_ns = block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000
        try:
            payload = encodings.decode_frame(block.payload)
            if account is not None:
                account.add(len(payload))
        except ContentEncodingError as exc:
            raise _NativeUnavailable(f"bloc illisible ({exc})") from exc
        except BudgetExceeded as exc:
            raise _NativeUnavailable(f"mémoire ({exc})") from exc
        return _RawEvent(timestamp_ns, block.duration_ns, payload, block.block_additions, order)

    if not element_count:
        element_count = _statistics_count(reader, track)
    if element_count:
        try:
            index = (reader.cue_block_index({track.number}) or {}).get(track.number)
            if index and len(index) == element_count:
                order = sorted(index, key=lambda position: (index[position], position))
                physical = {position: rank for rank, position in enumerate(sorted(index))}
                events: list[_RawEvent] = []
                valid = True
                for rank, block in enumerate(reader.indexed_blocks(order, ordered=True, known_size_only=True)):
                    _check(cancel_event)
                    if (rank >= len(order) or block.track_number != track.number
                            or (block.timestamp_ns or 0) != index[order[rank]] * scale_ns):
                        valid = False
                        break
                    events.append(event(block, physical[order[rank]]))
                if valid and len(events) == len(order):
                    return track, events, "matroska-cues"
        except (OSError, ValueError):
            pass  # Cues faux, illisibles ou vers un Cluster de taille inconnue : parcours séquentiel
    if account is not None:
        account.clear()  # événements de l'index abandonnés
    events = []
    try:
        for order_index, block in enumerate(reader.blocks(track_numbers={track.number},
                                                          on_cluster=lambda: _check(cancel_event))):
            events.append(event(block, order_index))
    except (OSError, ValueError) as exc:
        raise _NativeUnavailable(f"blocs illisibles ({exc})") from exc
    return track, events, "matroska"


def _statistics_count(reader: MatroskaReader, track: MatroskaTrack) -> int | None:
    """``NUMBER_OF_FRAMES`` des statistiques de la piste (balise ciblant son TrackUID), sinon ``None``."""
    return track_statistic(reader, track, "NUMBER_OF_FRAMES")


def track_statistic(reader: MatroskaReader, track: MatroskaTrack, name: str) -> int | None:
    """Statistique entière ``name`` de la piste (balise ciblant son TrackUID), sinon ``None``."""
    try:
        tags = reader.tags()
    except (OSError, ValueError):
        return None
    for tag in tags:
        if tag.targets.get("63c5") != track.uid:
            continue
        for key, value in tag.values:
            if key == name and value.strip().isdigit():
                return int(value.strip())
    return None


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
            fields = dict(payload_children(more))
            add_id = int.from_bytes(fields.get(_BLOCK_ADD_ID, b"\x01"), "big")
            if add_id == 1 and _BLOCK_ADDITIONAL_ID in fields:
                settings = fields[_BLOCK_ADDITIONAL_ID].decode("utf-8", "replace").split("\n", 1)[0]
                break
    except ValueError:
        pass
    return text, settings


def _matroska_cues(path: Path, stream_index: int, element_count: int | None, origin_ns: int,
                   track_key: str, cancel_event: threading.Event | None,
                   language: str = "und") -> tuple[SubtitleCueTrack, bool]:
    """Répliques natives sur l'axe source ; second élément : dernière durée inconnue (avertissement)."""
    from .store import shared_store

    with shared_store().account() as account:
        return _cues_of_events(*_matroska_events(path, stream_index, element_count, cancel_event, account),
                               origin_ns, track_key, language)


def _cues_of_events(track: MatroskaTrack, events: list[_RawEvent], reader_name: str, origin_ns: int, track_key: str,
                    language: str) -> tuple[SubtitleCueTrack, bool]:
    events.sort(key=lambda item: (item.timestamp_ns, item.order))
    private = track.codec_private.decode("utf-8", "replace") if track.codec_id in _ASS_CODEC_IDS else None
    header = _parse_ass_header(private) if private is not None else None
    cues: list[SubtitleCue] = []
    instants: list[tuple[float, str]] = []
    if private is not None:  # FFmpeg ≥ 05/2026 range les événements ASS de durée nulle dans l'en-tête, sans bloc
        instants.extend((to_source_axis(round(start_ms * 1_000_000), origin_ns), text)
                        for start_ms, text in parse_subtitle_events(private, ".ass", track_key)[1])
    warnings: list[str] = []
    for position, item in enumerate(events):
        duration_ns = item.duration_ns if item.duration_ns is not None else (track.default_duration_ns or None)
        if duration_ns is None:
            following = next((other.timestamp_ns for other in events[position + 1:]
                              if other.timestamp_ns > item.timestamp_ns), None)
            if following is not None:
                duration_ns = following - item.timestamp_ns
            else:
                duration_ns = round(LAST_CUE_DEFAULT_MS * 1_000_000)
                warnings.append(LAST_CUE_WARNING)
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
            cue = _cue(start_ms, end_ms, raw, (track_key, rank), style=style, styles=header.styles,
                       play_res_y=header.play_res_y, ass=True)
        elif track.codec_id in _WEBM_VTT_CODEC_IDS or track.codec_id == _MATROSKA_VTT_CODEC_ID:
            text, settings = _vtt_block(track.codec_id, item.payload, item.additions)
            cue = _cue(start_ms, end_ms, text, (track_key, rank), position=_vtt_position(settings), unescape=True)
        else:
            cue = _cue(start_ms, end_ms, item.payload.decode("utf-8", "replace"), (track_key, rank))
        _collect(cue, cues, instants)
    codec = ("ass" if header is not None else "webvtt" if "WEBVTT" in track.codec_id else "subrip")
    if language == "und":
        language = track.language or "und"
    return SubtitleCueTrack("text", codec, language, header.play_res if header else None,
                            tuple(cues), reader_name, tuple(warnings), tuple(instants)), bool(warnings)


def to_source_axis(raw_ns: int, origin_ns: int) -> float:
    """Instant brut d'un bloc (ns) → axe source (ms) : origine retirée par FFmpeg à la lecture sans ``-copyts``."""
    return (raw_ns - origin_ns) / 1_000_000


# ── Sondes et repli FFmpeg ──────────────────────────────────────────────────────────────────────────────────────
def probe_subtitle_payload(path: Path, ffprobe: str, cancel_event: threading.Event | None) -> dict:
    """Format (départ, nom) et flux (index, type, codec, départ, cadence, langue, titre, dispositions) d'un fichier :
    une sonde."""
    from core.bluray import ffprobe_input_args

    try:
        source = ffprobe_input_args(path)
    except ValueError as exc:
        raise _NativeUnavailable(str(exc)) from exc
    command = [ffprobe, "-v", "error", "-show_entries",
               "format=start_time,format_name:stream=index,id,codec_type,codec_name,start_time,avg_frame_rate,"
               "r_frame_rate:stream_tags=language,title:stream_disposition",
               "-of", "json", *source]
    return _probe_json(command, cancel_event)


def stream_language(path: Path, entry: dict) -> str:
    """Langue d'un flux de la sonde : sa balise, sinon (playlist Blu-ray : FFprobe n'en donne aucune) celle de la
    table STN du MPLS, sinon « und »."""
    from core.bluray import playlist_stream_language

    tags = entry.get("tags")
    return (str(tags.get("language") or "") if isinstance(tags, dict) else "") or playlist_stream_language(
        path, entry) or "und"


def _cached_probe(path: Path, ffprobe: str, cancel_event: threading.Event | None, cache: PreparationCache | None,
                  identity: FileIdentity | None) -> dict:
    """Sonde d'un fichier, mémorisée par identité dans ``cache`` (une seule par fichier pour une mesure)."""
    payload: dict | None = cache.subtitle_cues(identity, ("probe",)) if cache and identity else None
    if payload is None:
        payload = probe_subtitle_payload(path, ffprobe, cancel_event)
        if cache is not None and identity is not None:
            cache.store_subtitle_cues(identity, ("probe",), payload)
    return payload


def cached_subtitle_payload(path: Path, ffprobe: str, cancel_event: threading.Event | None,
                            cache: PreparationCache | None = None) -> dict:
    """Sonde des flux d'un fichier partagée avec le lecteur de répliques (même entrée de ``cache``). Sonde en
    échec : :class:`SubtitleSyncError`."""
    from core.workflows.preparation_cache import file_identity

    try:
        return _cached_probe(Path(path), ffprobe, cancel_event, cache, file_identity(Path(path)))
    except _NativeUnavailable as exc:
        raise SubtitleSyncError(f"Flux de {Path(path).name} illisibles : {exc}") from exc


def ffprobe_stream_spec(spec: str) -> str:
    """Spécificateur de flux tel que ``ffprobe -select_streams`` l'accepte (sans index d'entrée ``0:`` ni « ? »)."""
    spec = spec.rstrip("?")
    return spec[2:] if spec.startswith("0:") else spec


def _probe_json(command: list[str], cancel_event: threading.Event | None, *, timeout: float = 30.0) -> dict:
    try:
        result = run_probe(command, timeout=timeout, cancel_event=cancel_event)
    except ProbeCancelledError as exc:
        raise SubtitleSyncError(CANCELLED_MESSAGE) from exc
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise _NativeUnavailable(f"sonde FFprobe ({exc})") from exc
    if result.returncode:
        raise _ProbeRejected("sonde FFprobe en échec")
    try:
        payload = json.loads(result.stdout or "{}")
    except ValueError as exc:
        raise _NativeUnavailable("sonde FFprobe illisible") from exc
    return payload if isinstance(payload, dict) else {}


def select_subtitle_streams(path: Path, spec: str, ffprobe: str, cancel_event: threading.Event | None,
                            cache: PreparationCache | None = None) -> list[int]:
    """Index des flux qu'un spécificateur FFmpeg désigne (``ffprobe -select_streams``), mémorisés par identité du
    fichier dans ``cache`` (choix des flux et lecture d'une même mesure). Sélecteur refusé par FFprobe : aucun flux,
    réponse mémorisée aussi ; échec de lancement ou délai dépassé : exception, jamais mémorisée."""
    return [int(item["index"]) for item in select_stream_entries(path, spec, ffprobe, cancel_event, cache)]


def select_stream_entries(path: Path, spec: str, ffprobe: str, cancel_event: threading.Event | None,
                          cache: PreparationCache | None = None) -> list[dict]:
    """Flux désignés par un spécificateur FFmpeg (index, type, codec : même sonde que
    :func:`select_subtitle_streams`, même mémoire)."""
    return select_stream_probe(path, spec, ffprobe, cancel_event, cache)[1]


def select_stream_probe(path: Path, spec: str, ffprobe: str, cancel_event: threading.Event | None,
                        cache: PreparationCache | None = None) -> tuple[bool, list[dict]]:
    """``(réponse, flux)`` de la sonde sélective : ``réponse`` vraie si FFprobe a lu le fichier et appliqué le
    sélecteur (liste vide = aucun flux ne correspond), fausse s'il l'a refusé (code non nul : sélecteur invalide ou
    fichier illisible, liste vide). Les deux sont mémorisés ; échec de lancement ou délai dépassé : exception."""
    from core.workflows.preparation_cache import file_identity

    identity = file_identity(Path(path)) if cache is not None else None
    key = ("select", spec)
    cached = cache.subtitle_cues(identity, key) if cache is not None and identity else None
    if cached is None:
        try:
            found, answered = _select_streams(path, spec, ffprobe, cancel_event), True
        except _ProbeRejected:
            found, answered = [], False
        cached = (answered, tuple(_stream_record(item) for item in found))
        if cache is not None and identity is not None and file_identity(Path(path)) == identity:
            cache.store_subtitle_cues(identity, key, cached)
    answered, records = cached
    return answered, [{"index": index, "codec_type": kind, "codec_name": codec} for index, kind, codec in records]


def _stream_record(item: int | dict) -> tuple[int, str, str]:
    if isinstance(item, int):
        return item, "", ""
    return int(item["index"]), str(item.get("codec_type") or ""), str(item.get("codec_name") or "")


def _select_streams(path: Path, spec: str, ffprobe: str, cancel_event: threading.Event | None) -> list[dict]:
    from core.bluray import ffprobe_input_args

    try:
        source = ffprobe_input_args(path)
    except ValueError as exc:
        raise _NativeUnavailable(str(exc)) from exc
    command = [ffprobe, "-v", "error", "-select_streams", spec, "-show_entries", "stream=index,codec_type,codec_name",
               "-of", "json", *source]
    return [item for item in _payload_streams(_probe_json(command, cancel_event))
            if str(item.get("index", "")).isdigit()]


def _payload_streams(payload: dict) -> list[dict]:
    streams = payload.get("streams")
    return [item for item in streams if isinstance(item, dict)] if isinstance(streams, list) else []


#: Index décimal canonique, ASCII, sans débordement possible : seul écrit résolu localement (FFmpeg lit « 010 » en
#: octal, « 0x8 » en hexadécimal, réduit un grand nombre modulo 2³² ; FFprobe refuse les chiffres non ASCII).
CANONICAL_INDEX = r"(?:0|[1-9][0-9]{0,8})"


def resolve_subtitle_stream(payload: dict, selector: int | str | None) -> int | None:
    """Index FFmpeg désigné par un sélecteur simple (entier, ``0:N``, ``0:s:N``, ``s:N``, absent = premier
    sous-titre) d'après la sonde ; ``None`` pour un autre spécificateur (voir :func:`select_subtitle_streams`)."""
    streams = _payload_streams(payload)
    if isinstance(selector, int):
        return selector
    spec = "s:0" if selector is None else str(selector).strip()
    spec = spec[2:] if spec.startswith("0:") else spec
    # Entiers décimaux canoniques seuls : FFmpeg lit « 010 » en octal (strtol base 0), « 0x8 » en hexadécimal ; tout
    # autre écrit est confié à la sonde sélective.
    if re.fullmatch(CANONICAL_INDEX, spec):
        return int(spec)
    match = re.fullmatch(rf"s:({CANONICAL_INDEX})", spec)
    if not match:
        return None
    subtitles = [item for item in streams if item.get("codec_type") == "subtitle"]
    wanted = int(match.group(1))
    if wanted >= len(subtitles) or not str(subtitles[wanted].get("index", "")).isdigit():
        return None
    return int(subtitles[wanted]["index"])


def _tracks_match_streams(path: Path, payload: dict, cancel_event: threading.Event | None) -> bool:
    """Rang du TrackEntry = index FFmpeg : autant de pistes que de flux hors pièces jointes et pochettes
    (``attached_pic`` : pièce jointe image exposée en flux vidéo), dans le même ordre de types (sinon FFmpeg a écarté
    une piste, les rangs divergent)."""
    from core.matroska.reader import MatroskaReader

    kinds = {1: "video", 2: "audio", 0x11: "subtitle"}
    try:
        reader = MatroskaReader(path)
        reader.on_cluster = lambda: _check(cancel_event)
        tracks = reader.tracks()
    except (OSError, ValueError):
        return False

    def attached(item: dict) -> bool:
        disposition = item.get("disposition")
        return isinstance(disposition, dict) and bool(disposition.get("attached_pic"))

    streams = [item for item in _payload_streams(payload)
               if item.get("codec_type") != "attachment" and not attached(item)]
    if len(streams) != len(tracks):
        return False
    return all(str(stream.get("index")) == str(rank) and kinds.get(track.track_type) == stream.get("codec_type")
               for rank, (track, stream) in enumerate(zip(tracks, streams)))


def packet_times_s(path: Path, index: int, ffprobe: str,
                   cancel_event: threading.Event | None) -> tuple[list[float], bool]:
    """Instants bruts (s) des paquets datés du flux FFmpeg ``index``, dans l'ordre de lecture (même flux que
    l'extraction, quelle que soit la correspondance des pistes), et vrai si tous les paquets étaient datés."""
    from core.bluray import ffprobe_input_args

    try:
        source = ffprobe_input_args(path)
        size = path.stat().st_size if path.is_file() else 0
    except (OSError, ValueError) as exc:
        raise _NativeUnavailable(str(exc)) from exc
    command = [ffprobe, "-v", "error", "-select_streams", str(index), "-show_entries", "packet=pts_time",
               "-of", "json", *source]
    packets = _probe_json(command, cancel_event,
                          timeout=max(_FFMPEG_MIN_TIMEOUT_S, size / _FFMPEG_MIN_BYTES_PER_S)).get("packets")
    times: list[float] = []
    complete = True
    for packet in packets if isinstance(packets, list) else []:
        value = packet.get("pts_time") if isinstance(packet, dict) else None
        try:
            times.append(float(str(value)))
        except (TypeError, ValueError):
            complete = False  # paquet sans instant : relevé incomplet, les instants datés restent exploités
    return times, complete


def _ffmpeg_map(selector: int | str | None) -> str:
    """Argument ``-map`` historique, sans « ? » final : un flux absent fait échouer FFmpeg (flux sans correspondance)
    au lieu d'être ignoré, ce qui laisserait lire une autre piste."""
    if isinstance(selector, str):
        selector = selector.strip().rstrip("?")
    if isinstance(selector, str) and (selector.startswith("0:") or ":" in selector):
        return selector
    if selector is not None:
        return f"0:{selector}"
    return "0:s:0"


RunCommand = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class _Extraction:
    """Repli en ``-copyts`` : instants extraits = brut − ``base_s`` ; axe source = extrait + base − origine."""

    base_s: float
    origin_s: float


def ffmpeg_cues(path: Path, selector: int | str | None, *, ffmpeg: str, run: RunCommand, track_key: str,
                language: str = "und", extraction: _Extraction | None = None, codec: str = "") -> SubtitleCueTrack:
    """Repli : sortie SRT de FFmpeg, mise en forme lue sur ses balises ; piste WebVTT (``codec``) copiée telle quelle
    (en SRT, un texte échappé « &lt;Paul&gt; » deviendrait une balise).

    ``extraction`` (piste et origine connues) : lecture en ``-copyts`` sur une base jamais postérieure à la première
    réplique (:func:`subtitle_extraction_base`), puis instants ramenés sur l'axe source : une réplique antérieure au
    départ garde son instant négatif (sans ``-copyts``, FFmpeg décalerait toute la piste). Sinon commande historique.
    """
    from core.bluray import analysis_input_args
    from core.workflows.common.audio_timestamps import input_timestamp_offset_args

    try:
        media_source = analysis_input_args(path)
    except ValueError as exc:
        raise SubtitleSyncError(str(exc)) from exc
    try:
        size = path.stat().st_size if path.is_file() else 0
    except OSError:
        size = 0
    timing = ["-copyts", *input_timestamp_offset_args(-extraction.base_s)] if extraction is not None else []
    vtt = codec.lower() == "webvtt"
    command = [ffmpeg, "-nostdin", "-v", "error", *timing, *media_source, "-map", _ffmpeg_map(selector),
               *(("-c:s", "copy", "-f", "webvtt") if vtt else ("-f", "srt")), "pipe:1"]
    result = run(command, timeout=max(_FFMPEG_MIN_TIMEOUT_S, size / _FFMPEG_MIN_BYTES_PER_S),
                 **subprocess_windows_no_window_kwargs())
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace") if isinstance(result.stderr, bytes) \
            else str(result.stderr)
        raise ffmpeg_failure(err, selector, path)
    text = result.stdout.decode("utf-8", errors="replace") if isinstance(result.stdout, bytes) else str(result.stdout)
    if not vtt:  # WebVTT non reconnu : accolades et barres obliques inverses échappées dans le texte intermédiaire
        text = text.replace("\\{{}", "{").replace("\\\u2060", "\\")
    cues, instants, _canvas = parse_subtitle_events(text, ".vtt" if vtt else ".srt", track_key)
    if extraction is not None:
        shift = (extraction.base_s - extraction.origin_s) * 1000.0
        cues = [replace(cue, start_ms=cue.start_ms + shift, end_ms=cue.end_ms + shift) for cue in cues]
        instants = [(start_ms + shift, plain) for start_ms, plain in instants]
    return SubtitleCueTrack("text", "webvtt" if vtt else "subrip", language, None, tuple(cues), "ffmpeg",
                            instants=tuple(instants))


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

    ``stream`` : index FFmpeg, spécificateur FFmpeg (``0:s:1``, ``0:s:m:language:eng``…, résolu par FFprobe) ou
    ``None`` (premier sous-titre). ``codec`` / ``element_count`` : informations de l'inspection (statistiques :
    seules garantes des Cues). ``cache`` : sonde et répliques mémorisées par identité de fichier et index résolu.
    ``run`` : exécution FFmpeg du repli (annulable) ; ``on_fallback`` reçoit le motif d'un repli. Piste sans
    réplique : :class:`SubtitleSyncError` « Aucune réplique… ». Piste image : refus explicite.
    """
    from core.workflows.preparation_cache import file_identity

    path = Path(path)
    if not path.exists():
        raise SubtitleSyncError(f"Fichier introuvable : {path}")
    _check(cancel_event)
    suffix = path.suffix.lower()
    if suffix in IMAGE_FILE_SUFFIXES or (codec or "").lower() in IMAGE_CODECS:
        raise ImageTrackError((codec or "").lower() or ("hdmv_pgs_subtitle" if suffix == ".sup" else "dvd_subtitle"))
    identity = file_identity(path)
    base_key = str(identity[0]) if identity else str(path)
    if suffix in TEXT_FILE_SUFFIXES:
        cached = cache.subtitle_cues(identity, ("file", READER_VERSION)) if cache and identity else None
        if cached is not None:
            return cached
        try:
            content = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            raise SubtitleSyncError(f"Erreur de lecture du sous-titre {path.name} : {exc}") from exc
        cues, instants, canvas = parse_subtitle_events(content, suffix, f"{base_key}#0")
        codec_name = {".srt": "subrip", ".vtt": "webvtt"}.get(suffix, "ass")
        result = SubtitleCueTrack("text", codec_name, "und", canvas, tuple(cues), "file", instants=tuple(instants))
        if not result.cues:
            raise SubtitleSyncError(f"Aucune réplique de sous-titre trouvée dans {path.name}.")
        if cache is not None and identity is not None and file_identity(path) == identity:
            cache.store_subtitle_cues(identity, ("file", READER_VERSION), result)
        return result
    return _read_container(path, stream, codec=codec, element_count=element_count, ffmpeg=ffmpeg,
                           ffprobe=ffprobe, cancel_event=cancel_event, cache=cache, identity=identity,
                           base_key=base_key, run=run or _default_run(cancel_event), on_fallback=on_fallback)


def _read_container(path: Path, stream: int | str | None, *, codec: str | None, element_count: int | None,
                    ffmpeg: str, ffprobe: str, cancel_event: threading.Event | None,
                    cache: PreparationCache | None, identity: FileIdentity | None, base_key: str,
                    run: RunCommand, on_fallback: Callable[[str], None] | None) -> SubtitleCueTrack:
    from core.workflows.common.audio_timestamps import ffmpeg_input_origin, subtitle_extraction_base
    from core.workflows.preparation_cache import file_identity

    def checked(track: SubtitleCueTrack) -> SubtitleCueTrack:
        if not track.cues:
            raise SubtitleSyncError(f"Aucune réplique de sous-titre trouvée dans {path.name}.")
        return track

    try:
        payload = _cached_probe(path, ffprobe, cancel_event, cache, identity)
    except _NativeUnavailable as exc:
        if on_fallback is not None:
            on_fallback(str(exc))
        # Sonde en échec (passagère ou fichier illisible) : lecture historique, jamais mémorisée.
        fallback = ffmpeg_cues(path, stream, ffmpeg=ffmpeg, run=run, track_key=f"{base_key}#{stream}")
        return checked(replace(fallback, warnings=(*fallback.warnings, UNVERIFIED_STREAM_WARNING)))
    # « ? » final (flux facultatif) : accepté par -map, refusé par FFprobe ; le sélecteur d'origine reste au repli.
    probe_spec = stream.rstrip("?") if isinstance(stream, str) else stream
    index = resolve_subtitle_stream(payload, probe_spec)
    if index is not None and not any(str(item.get("index")) == str(index) for item in _payload_streams(payload)):
        # Flux absent de la sonde : jamais confié à FFmpeg, qui ignorerait un flux facultatif (« ? ») et lirait
        # une autre piste.
        raise missing_stream(stream, path)
    if index is None and isinstance(probe_spec, str):
        try:
            answered, entries = select_stream_probe(path, ffprobe_stream_spec(probe_spec), ffprobe, cancel_event,
                                                    cache)
        except _NativeUnavailable:
            answered, entries = False, []
        if answered and not entries:  # FFprobe a lu le fichier : aucun flux ne correspond (même règle)
            raise missing_stream(stream, path)
        index = int(entries[0]["index"]) if len(entries) == 1 else None
    key = (index if index is not None else stream, READER_VERSION)
    if cache is not None and identity is not None and index is not None:
        cached = cache.subtitle_cues(identity, key)
        if cached is not None:
            return cached
    track_key = f"{base_key}#{index if index is not None else stream}"
    entry = next((item for item in _payload_streams(payload) if str(item.get("index")) == str(index)), {}) \
        if index is not None else {}
    if str(entry.get("codec_name") or codec or "").lower() in IMAGE_CODECS:
        raise ImageTrackError(str(entry.get("codec_name") or codec or "").lower())
    language = stream_language(path, entry)
    result: SubtitleCueTrack | None = None
    certain = index is not None
    warnings: list[str] = []
    reason = "conteneur non Matroska" if path.suffix.lower() not in MATROSKA_SUFFIXES else ""
    if index is None:
        reason = "piste non résolue"
    elif not reason:
        try:
            if not _tracks_match_streams(path, payload, cancel_event):
                raise _NativeUnavailable("pistes Matroska et flux FFmpeg sans correspondance")
            origin_ns = round(ffmpeg_input_origin(payload, [index]) * 1_000_000_000)
            result, _last_unknown = _matroska_cues(path, index, element_count, origin_ns, track_key, cancel_event,
                                                   language)
        except _NativeUnavailable as exc:
            reason = str(exc)
    if result is None:
        if on_fallback is not None:
            on_fallback(reason)
        extraction = None
        if index is None:
            warnings.append(UNVERIFIED_STREAM_WARNING)
        else:
            # Base jamais postérieure à la première réplique : plus petit instant des paquets du flux lu par FFprobe
            # (le flux même que l'extraction). Sans instant exploitable, ou paquets hors ordre (le muxeur SRT relève
            # un instant décroissant) : instants incertains, jamais mémorisés.
            try:
                times, complete = packet_times_s(path, index, ffprobe, cancel_event)
            except _NativeUnavailable:
                times, complete = [], False
            early = min(times) if times else None
            if times != sorted(times):
                warnings.append(OUT_OF_ORDER_WARNING)
            if not complete or not times:
                warnings.append(UNDATED_PACKETS_WARNING)
            certain = certain and not warnings
            base_s, origin_s = subtitle_extraction_base(payload, index, early, ffmpeg=ffmpeg)
            extraction = _Extraction(base_s, origin_s)
        # Codec de la piste lue, jamais celui du format intermédiaire (« -f srt ») ; inconnu : celui du repli.
        source_codec = str(entry.get("codec_name") or codec or "")
        result = ffmpeg_cues(path, index if index is not None else stream, ffmpeg=ffmpeg, run=run,
                             track_key=track_key, language=language, extraction=extraction,
                             codec=str(entry.get("codec_name") or ""))
        if source_codec:
            result = replace(result, codec=source_codec)
        if warnings:
            result = replace(result, warnings=(*result.warnings, *warnings))
    checked(result)
    if cache is not None and identity is not None and certain and file_identity(path) == identity:
        cache.store_subtitle_cues(identity, key, result)
    return result


def subtitle_element_count(info: object, stream_index: int) -> int | None:
    """Nombre d'éléments d'une piste de sous-titres d'après une inspection (``FileInfo``), ``None`` sinon."""
    tracks = getattr(info, "subtitle_tracks", None) or ()
    return next((getattr(track, "element_count", None) for track in tracks
                 if getattr(track, "index", None) == int(stream_index)), None)
