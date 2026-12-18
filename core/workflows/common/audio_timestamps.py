"""Origine commune du média et conservation du pré-roll des artefacts audio."""
from __future__ import annotations

import json
import math
import struct
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping

from core.bluray import ffprobe_input_args
from core.runner import TaskCancelledError
from core.subprocess_utils import run_cancellable_capture, subprocess_text_kwargs
from core.workflows.remux_models import RemuxError


def timestamp_seconds(value: object) -> float:
    """Valeur temporelle finie ; les formats sans origine explicite commencent à zéro."""
    try:
        result = float(str(value))
    except (ValueError, TypeError):
        return 0.0
    return result if math.isfinite(result) else 0.0


def common_timestamp_origin(payload: Mapping[str, object]) -> float:
    """Origine du conteneur, sans confondre son pré-roll négatif avec un décalage global.

    FFprobe 6 soustrait CodecDelay au start_time Matroska, FFprobe 8 expose
    l'origine présentée. Un pré-roll borné par initial_padding reste négatif ;
    une origine absolue (TS, M2TS, Blu-ray) est retirée avant toute coupe PCM.
    """
    fmt = payload.get("format")
    start = timestamp_seconds(fmt.get("start_time")) if isinstance(fmt, dict) else 0.0
    padding = 0.0
    streams = payload.get("streams")
    for stream in streams if isinstance(streams, list) else []:
        if not isinstance(stream, dict):
            continue
        rate = timestamp_seconds(stream.get("sample_rate"))
        if rate > 0:
            padding = max(padding, timestamp_seconds(stream.get("initial_padding")) / rate)
    if start < 0 and padding > 0 and start >= -padding - 0.001:
        return 0.0
    return start


def preroll_input_offset(payload: Mapping[str, object]) -> float:
    """Annule le rebasage dû au seul pré-roll, sans conserver une origine TS absolue."""
    fmt = payload.get("format")
    start = timestamp_seconds(fmt.get("start_time")) if isinstance(fmt, dict) else 0.0
    return start - common_timestamp_origin(payload)


def _input_options_range(cmd: Sequence[str], input_index: int) -> tuple[int, int]:
    """Bornes, dans un argv existant, des options propres à une entrée."""
    positions = [index for index, arg in enumerate(cmd) if arg == "-i"]
    return positions[input_index - 1] + 2 if input_index else 1, positions[input_index]


def copied_audio_cut_args(cmd: Sequence[str], input_index: int, output_audio_index: int) -> list[str]:
    """Piste audio copiée d'une entrée avancée (``-ss``) : commence au premier paquet situé après l'instant cherché.

    Sans cela, FFmpeg copie aussi ceux qui vont du point d'accès du fichier à cet instant (une image clé vidéo plus
    tôt : jusqu'à plusieurs secondes), à des horodatages négatifs que les lecteurs replacent au début du film."""
    start, position = _input_options_range(cmd, input_index)
    return [f"-copypriorss:a:{output_audio_index}", "0"] if "-ss" in cmd[start:position] else []


#: Sous-titre texte avancé sous zéro (route FFmpeg), règle de l'assembleur natif : réplique finie avant zéro écartée,
#: réplique à cheval placée à zéro et raccourcie.
TEXT_SUBTITLE_BEFORE_ZERO_BSF = (
    "noise=drop=lt(pts\\,0)*lte(pts+duration\\,0),"
    "setts=pts=max(PTS\\,0):dts=max(DTS\\,0):duration=if(lt(PTS\\,0)\\,DURATION+PTS\\,DURATION)"
)


def track_offset_input_args(offset_ms: int, *, text_subtitle: bool = False) -> list[str]:
    """Entrée rouverte pour une piste décalée : retard par ``-itsoffset``, avance par recherche (``-ss``) ; sous-titre
    texte avancé : ``-itsoffset`` négatif, sans recherche (elle perd la réplique en cours selon le découpage de la
    source en Clusters), répliques rendues par :func:`text_subtitle_before_zero_args`."""
    seconds = f"{abs(int(offset_ms)) / 1000.0:.3f}"
    if offset_ms > 0:
        return ["-itsoffset", seconds]
    return ["-itsoffset", f"-{seconds}"] if text_subtitle else ["-ss", seconds]


def text_subtitle_before_zero_args(cmd: Sequence[str], input_index: int, output_subtitle_index: int) -> list[str]:
    """Sous-titre **texte** (nature décidée par l'appelant) lu par une entrée avancée sans recherche (``-itsoffset``
    net négatif, pré-roll compris) : filtres de :data:`TEXT_SUBTITLE_BEFORE_ZERO_BSF` sur sa piste de sortie."""
    start, position = _input_options_range(cmd, input_index)
    options = list(cmd[start:position])
    if ("-ss" not in options and "-itsoffset" in options
            and float(options[options.index("-itsoffset") + 1]) < 0):
        return [f"-bsf:s:{output_subtitle_index}", TEXT_SUBTITLE_BEFORE_ZERO_BSF]
    return []


def adjust_input_timestamp(cmd: list[str], input_index: int, offset_s: float) -> None:
    """Compose la correction avec l'offset éventuel de cette entrée, dans un argv existant."""
    if not offset_s:
        return
    start, position = _input_options_range(cmd, input_index)
    options = cmd[start:position]
    if "-itsoffset" in options:
        value_index = start + options.index("-itsoffset") + 1
        cmd[value_index] = f"{float(cmd[value_index]) + offset_s:.9f}"
    else:
        cmd[position:position] = input_timestamp_offset_args(offset_s)


def probe_timestamp_payload(
    source: Path, ffprobe: str, *, cancel_cb: Callable[[], bool] | None = None,
) -> dict[str, object]:
    """Sonde courte annulable, réservée à l'exécution ; jamais appelée par les previews."""
    def check_cancelled() -> None:
        if cancel_cb is not None and cancel_cb():
            raise TaskCancelledError()

    command = [
        ffprobe, "-v", "error", "-show_entries",
        "format=start_time:stream=index,initial_padding,sample_rate", "-of", "json",
        *ffprobe_input_args(source),
    ]
    try:
        result = run_cancellable_capture(
            command, cancel_cb=cancel_cb, check_cancelled=check_cancelled,
            check=True, timeout=20, **subprocess_text_kwargs(),
        )
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError("réponse ffprobe non objet")
        return payload
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise RemuxError(f"Origine temporelle illisible : {source.name}") from exc


def file_identity(path: Path) -> tuple[int, int]:
    """Identité d'un fichier (périphérique, inœud) : un même fichier sous plusieurs chemins (alias de ligne, lien) n'est
    sondé qu'une fois."""
    stat = Path(path).stat()
    return stat.st_dev, stat.st_ino


#: Blocs examinés en tête d'un Matroska : départ nul reconnu sans processus, sous-titres antérieurs au départ relevés.
_HEAD_BLOCKS = 64
_VIDEO_AUDIO_TYPES = frozenset({1, 2})
_SUBTITLE_TYPE = 17


@dataclass(frozen=True)
class MatroskaInputOrigin:
    """Départ (ns) que FFmpeg retire d'un Matroska lu sans ``-copyts`` et premier horodatage (ns) de chaque piste de
    sous-titres (position de la piste) relevé en tête du fichier, avant ce départ."""

    origin_ns: int = 0
    early_subtitles_ns: Mapping[int, int] = field(default_factory=dict)

    def lead_ns(self, tracks: Iterable[tuple[int, int]]) -> int:
        """Avance (ns) que demande un sous-titre retenu (``(position, délai ns)``) antérieur au départ : FFmpeg ignore
        dans ``start_time`` un sous-titre antérieur de plus d'une seconde à l'image et au son, puis décale toute la
        sortie pour le garder à son instant, délai de la piste compris (horodatages jamais négatifs). Un sous-titre
        ordinaire décalé sous zéro reste coupé, comme avant."""
        return max([0, *(self.origin_ns - self.early_subtitles_ns[position] - delay_ns for position, delay_ns in tracks
                         if position in self.early_subtitles_ns)])


def _matroska_head(source: Path, until_ns: int | None = None, *,
                   cancel_cb: Callable[[], bool] | None = None) -> tuple[bool, dict[int, int]]:
    """Premiers blocs d'un Matroska (au plus ``_HEAD_BLOCKS``), lus élément par élément sans chercher la fin d'un
    Cluster de taille inconnue : (bloc audio ou vidéo à zéro, premier horodatage ns de chaque piste de sous-titres).
    Info et Tracks lus au passage avant le premier Cluster (sinon par le lecteur, via le SeekHead). ``until_ns`` :
    tous les blocs des Clusters qui peuvent en contenir un antérieur à cet instant (horodatage relatif signé : jusqu'à
    32 768 ticks avant celui du Cluster, × TrackTimestampScale), sans limite de nombre, abandonnés s'il n'y a aucune piste de sous-titres.
    Un bloc audio ou vidéo négatif avant tout bloc à zéro : départ laissé à FFprobe (pré-roll ou image antérieure)."""
    from core.matroska.ids import TRACK_TIMESTAMP_SCALE_ID
    from core.matroska.reader import MatroskaReader, _read_vint_value, payload_children, read_element

    reader = MatroskaReader(source)
    segment = reader.segment()
    end = segment.end if segment.end is not None else source.stat().st_size
    kinds: dict[int, tuple[int, int, float]] | None = None
    scale_ns: int | None = None
    subtitles: dict[int, int] = {}
    seen = 0

    def uint(payload: bytes, key: bytes) -> int | None:
        return next((int.from_bytes(value, "big") for element_id, value in payload_children(payload)
                     if element_id == key), None)

    def entry_kind(payload: bytes) -> tuple[int, float]:
        """Type de piste et TrackTimestampScale (RFC 9559 § 11.2 : horodatage relatif du bloc multiplié, 1 par
        défaut)."""
        raw = next((value for element_id, value in payload_children(payload)
                    if element_id == TRACK_TIMESTAMP_SCALE_ID), b"")
        track_scale = struct.unpack(">f" if len(raw) == 4 else ">d", raw)[0] if len(raw) in (4, 8) else 1.0
        return uint(payload, MatroskaReader.TRACK_TYPE_ID) or 0, (track_scale if track_scale > 0 else 1.0)

    def budget() -> bool:
        return until_ns is not None or seen < _HEAD_BLOCKS

    def block(header: bytes, cluster_ts: int) -> int:
        """Bloc relevé : 1 = bloc audio ou vidéo à zéro (départ nul), -1 = bloc audio ou vidéo négatif (FFprobe
        tranche), 0 = lecture poursuivie. Second passage : sous-titres seuls."""
        nonlocal seen
        seen += 1
        if cancel_cb is not None and seen % 4096 == 0 and cancel_cb():
            raise TaskCancelledError()
        number, length = _read_vint_value(header)
        position, kind, track_scale = (kinds or {}).get(number, (-1, 0, 1.0))
        relative = int.from_bytes(header[length:length + 2], "big", signed=True)
        timestamp = round((cluster_ts + relative * track_scale) * (scale_ns or 0))
        if kind in _VIDEO_AUDIO_TYPES and until_ns is None:
            return 1 if timestamp == 0 else -1 if timestamp < 0 else 0
        if kind == _SUBTITLE_TYPE:
            subtitles[position] = min(timestamp, subtitles.get(position, timestamp))
        return 0

    with source.open("rb") as fh:
        fh.seek(segment.payload_offset)
        while budget() and (item := read_element(fh, limit=end)) is not None:
            if item.element_id != MatroskaReader.CLUSTER_ID:
                if item.end is None:
                    break
                if item.element_id == MatroskaReader.INFO_ID and scale_ns is None:
                    scale_ns = uint(fh.read(item.size or 0), MatroskaReader.TIMESTAMP_SCALE_ID) or 1_000_000
                elif item.element_id == MatroskaReader.TRACKS_ID and kinds is None:
                    entries = [entry for key, entry in payload_children(fh.read(item.size or 0))
                               if key == MatroskaReader.TRACK_ENTRY_ID]
                    kinds = {uint(entry, MatroskaReader.TRACK_NUMBER_ID) or 0: (position, *entry_kind(entry))
                             for position, entry in enumerate(entries)}
                fh.seek(item.end)
                continue
            if kinds is None:
                kinds = {track.number: (position, track.track_type, entry_kind(track.raw_entry)[1])
                         for position, track in enumerate(reader.tracks())}
            if scale_ns is None:
                scale_ns = reader.timestamp_scale_ns()
            if until_ns is not None and not any(kind == _SUBTITLE_TYPE for _position, kind, _scale in kinds.values()):
                return False, subtitles
            cluster_end = item.end if item.end is not None else end
            cluster_ts = 0
            while budget() and (child := read_element(fh, limit=cluster_end)) is not None:
                if item.end is None and child.element_id in MatroskaReader.LEVEL1_IDS:
                    fh.seek(child.offset)  # fin d'un Cluster de taille inconnue
                    break
                if child.end is None:
                    return False, subtitles
                if child.element_id == MatroskaReader.TIMESTAMP_ID:
                    cluster_ts = int.from_bytes(fh.read(child.size or 0), "big")
                    reach = 32768 * max([1.0, *(scale for _position, _kind, scale in kinds.values())])
                    if until_ns is not None and (cluster_ts - reach) * (scale_ns or 0) > until_ns:
                        return False, subtitles  # Clusters suivants : aucun bloc antérieur au départ possible
                elif child.element_id == MatroskaReader.SIMPLE_BLOCK_ID:
                    if found := block(fh.read(min(child.size or 0, 12)), cluster_ts):
                        return found > 0, subtitles
                elif child.element_id == MatroskaReader.BLOCK_GROUP_ID:
                    while fh.tell() < child.end and (part := read_element(fh, limit=child.end)) is not None:
                        if part.element_id == MatroskaReader.BLOCK_ID:
                            if found := block(fh.read(min(part.size or 0, 12)), cluster_ts):
                                return found > 0, subtitles
                            break
                        if part.end is None:
                            break
                        fh.seek(part.end)
                fh.seek(child.end)
            else:
                fh.seek(cluster_end)
    return False, subtitles


def matroska_input_origin(
    source: Path, ffprobe: str, *, cancel_cb: Callable[[], bool] | None = None,
    payload: Mapping[str, object] | None = None,
) -> MatroskaInputOrigin:
    """Départ d'un Matroska lu sans ``-copyts`` : origine commune du conteneur, pré-roll d'un CodecDelay exclu
    (:func:`common_timestamp_origin`), sous-titres antérieurs relevés en tête.

    Bloc audio ou vidéo à zéro parmi les premiers du fichier (cas courant) : départ nul, lu sans processus. Sinon
    (départ tardif, bloc négatif, aucun bloc, en-tête illisible ici) : valeur de FFmpeg, sondée par FFprobe
    (``payload`` : sonde :func:`probe_timestamp_payload` déjà faite, réutilisée).
    """
    try:
        zero, subtitles = _matroska_head(Path(source))
    except (OSError, ValueError):
        zero, subtitles = False, {}  # en-tête illisible ici : FFprobe tranche (et signale un fichier illisible)
    if zero:
        return MatroskaInputOrigin()
    if payload is None:
        payload = probe_timestamp_payload(Path(source), ffprobe, cancel_cb=cancel_cb)
    origin_ns = round(common_timestamp_origin(payload) * 1_000_000_000)
    if origin_ns > 0:
        # Départ tardif : sous-titres antérieurs relevés jusqu'au départ (le budget de tête est partagé par toutes
        # les pistes ; avant le départ, seules des répliques en avance précèdent l'image et le son).
        try:
            _zero, subtitles = _matroska_head(Path(source), until_ns=origin_ns, cancel_cb=cancel_cb)
        except (OSError, ValueError):
            pass
    return MatroskaInputOrigin(origin_ns, {position: value for position, value in subtitles.items()
                                           if value < origin_ns})


def input_timestamp_offset_args(offset_s: float) -> list[str]:
    """Compense le rebasage FFmpeg d'une seule entrée, sans modifier les autres sources."""
    return ["-itsoffset", f"{offset_s:.9f}"] if offset_s else []


#: Démultiplexeurs FFmpeg à discontinuités (``AVFMT_TS_DISCONT``) : l'origine
#: retirée par ``ffmpeg`` est recalculée sur les flux retenus
#: (``correct_input_start_times``), jamais avant celle du format.
TS_DISCONT_FORMATS = frozenset({"mpegts", "mpegtsraw", "mpeg", "hls", "flv", "live_flv", "rtsp", "sdp", "rtp"})


def probe_origin_payload(
    source: Path, ffprobe: str, *, cancel_cb: Callable[[], bool] | None = None,
) -> dict[str, object]:
    """``start_time`` et nom du format, ``start_time``, pré-roll et débit de chaque flux (sonde annulable, au lancement ;
    lue aussi par :func:`common_timestamp_origin`)."""
    def check_cancelled() -> None:
        if cancel_cb is not None and cancel_cb():
            raise TaskCancelledError()

    command = [
        ffprobe, "-v", "error", "-show_entries",
        "format=start_time,format_name:stream=index,start_time,initial_padding,sample_rate", "-of", "json",
        *ffprobe_input_args(source),
    ]
    try:
        result = run_cancellable_capture(
            command, cancel_cb=cancel_cb, check_cancelled=check_cancelled,
            check=True, timeout=20, **subprocess_text_kwargs(),
        )
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError("réponse ffprobe non objet")
        return payload
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise RemuxError(f"Origine temporelle illisible : {Path(source).name}") from exc


def ffmpeg_input_origin(payload: Mapping[str, object], retained_streams: Sequence[int] = (), *,
                        ffmpeg: str | Path | None = None) -> float:
    """Origine (s) que ``ffmpeg`` retire d'une entrée lue sans ``-copyts``.

    ``start_time`` du format ; format à discontinuités : minimum des ``start_time`` des flux retenus s'il est
    postérieur (sans flux retenu lisible, ou départ du format inconnu : celle du format). Flux retenu antérieur (un
    sous-titre en avance de plus d'une seconde, écarté du départ du format par libavformat) : selon ``ffmpeg``
    (:func:`~core.workflows.common.ffmpeg_runtime.origin_follows_retained_streams`), sinon lu en négatif.
    """
    fmt = payload.get("format")
    fmt = fmt if isinstance(fmt, dict) else {}
    start = timestamp_seconds(fmt.get("start_time"))
    names = {name.strip() for name in str(fmt.get("format_name") or "").split(",")}
    if not names & TS_DISCONT_FORMATS or fmt.get("start_time") in (None, "", "N/A"):
        return start
    retained = {int(index) for index in retained_streams}
    streams = payload.get("streams")
    starts = [
        timestamp_seconds(stream.get("start_time"))
        for stream in (streams if isinstance(streams, list) else [])
        if isinstance(stream, dict) and str(stream.get("index", "")).isdigit()
        and int(stream["index"]) in retained and stream.get("start_time") not in (None, "", "N/A")
    ]
    if not starts:
        return start
    if min(starts) >= start:  # même origine pour toutes les versions de FFmpeg
        return min(starts)
    from .ffmpeg_runtime import ffmpeg_origin_follows_retained_streams

    return min(starts) if ffmpeg is not None and ffmpeg_origin_follows_retained_streams(ffmpeg) else start


def standalone_subtitle_shift(payload: Mapping[str, object], stream_index: int, *,
                              ffmpeg: str | Path | None = None) -> float:
    """Décalage (s) de l'axe d'une piste de sous-titres lue seule par ``ffmpeg`` vers un fichier autonome : instants
    relatifs au départ du média (pistes vidéo / audio, couvertures exclues) ; sous-titres seuls (``.sup``, ``.idx``) :
    ceux du fichier, que FFmpeg ramènerait sinon à zéro."""
    def media(item: object) -> bool:
        if not isinstance(item, dict) or item.get("codec_type") not in ("video", "audio"):
            return False
        disposition = item.get("disposition")
        return not (isinstance(disposition, dict) and disposition.get("attached_pic"))

    streams = payload.get("streams")
    fmt = payload.get("format")
    start = (timestamp_seconds(fmt.get("start_time"))
             if isinstance(fmt, dict) and any(media(item) for item in (streams if isinstance(streams, list) else []))
             else 0.0)
    return ffmpeg_input_origin(payload, [stream_index], ffmpeg=ffmpeg) - start



def subtitle_extraction_base(payload: Mapping[str, object], stream_index: int,
                             early_cue_s: float | None = None, *, signed_text: bool = False,
                             ffmpeg: str | Path | None = None) -> tuple[float, float]:
    """(base, origine) en s pour extraire une piste de sous-titres texte sans rien perdre.

    Origine : celle que FFmpeg retire d'une extraction sans ``-copyts`` (:func:`ffmpeg_input_origin`). Base : la plus
    petite valeur parmi l'origine, le départ annoncé de la piste et ``early_cue_s`` (première réplique antérieure au
    départ, relevée dans les blocs d'un Matroska : :func:`matroska_early_cue_s` ; FFprobe annonce parfois un départ
    de piste postérieur, réplique portée par un Cluster plus tardif). Extraction en ``-copyts`` décalée de ``-base`` :
    instants jamais négatifs (un texte n'en porte pas, FFmpeg décalerait toute la piste) ni démesurés (ASS plafonné à
    9:59:59.99), origine − base (≥ 0) laissée au recalage. ``signed_text`` (ASS) : FFmpeg écrit un instant négatif
    composante par composante sans décaler la piste (``0:00:-1.-90``), lu par le recalage : base = origine (instants
    petits même quand la piste couvre plus de dix heures)."""
    origin = ffmpeg_input_origin(payload, [stream_index], ffmpeg=ffmpeg)
    if signed_text:
        return origin, origin
    candidates = [origin]
    if early_cue_s is not None:
        candidates.append(early_cue_s)
    streams = payload.get("streams")
    for stream in streams if isinstance(streams, list) else []:
        if (isinstance(stream, dict) and str(stream.get("index", "")) == str(int(stream_index))
                and stream.get("start_time") not in (None, "", "N/A")):
            candidates.append(timestamp_seconds(stream.get("start_time")))
    return min(candidates), origin


_MATROSKA_SUFFIXES = frozenset({".mkv", ".webm", ".mka", ".mks", ".mk3d"})


def matroska_early_cue_s(source: Path, stream_index: int, ffprobe: str, *,
                         cancel_cb: Callable[[], bool] | None = None,
                         payload: Mapping[str, object] | None = None) -> float | None:
    """Première réplique (s) d'une piste de sous-titres d'un Matroska antérieure à son départ, lue dans les blocs
    (:func:`matroska_input_origin` : horodatage relatif signé des Clusters compris) ; ``None`` hors Matroska ou sans
    réplique en avance."""
    if Path(source).suffix.lower() not in _MATROSKA_SUFFIXES:
        return None
    value = matroska_input_origin(Path(source), ffprobe, cancel_cb=cancel_cb,
                                  payload=payload).early_subtitles_ns.get(int(stream_index))
    return None if value is None else value / 1_000_000_000
