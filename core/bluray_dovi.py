"""Couches physiques d'une vidéo Dolby Vision Blu-ray (BL et EL sur deux PID) : détection et reconstitution P7."""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from itertools import zip_longest
import json
from pathlib import Path
from shutil import copyfileobj, disk_usage
from subprocess import TimeoutExpired
from threading import Event
from typing import Any, Callable, Sequence

from core.bluray import BluRayTitle, ffmpeg_input_args, ffprobe_input_args, title_for_playlist
from core.dovi_profile_detector import DoviProfileDetector
from core.subprocess_utils import run_probe

#: Paquet M2TS : en-tête TP_extra (4 octets) + paquet TS (188 octets).
_M2TS_PACKET = 192
#: Unité alignée M2TS (32 paquets) : toute fenêtre lue à un multiple commence sur un paquet.
_M2TS_ALIGNED_UNIT = 32 * _M2TS_PACKET
_SAMPLE_WINDOWS = 8
_SAMPLE_BYTES = 2730 * _M2TS_PACKET


@dataclass(frozen=True)
class BluRayDolbyVision:
    base_index: int
    enhancement_index: int
    base_pid: int
    enhancement_pid: int
    el_type: str | None
    width: int
    height: int
    frame_rate: str


def _pid(stream: dict) -> int | None:
    try:
        return int(str(stream.get("id")), 0)
    except ValueError:
        return None


#: Couple écarté hors d'une playlist d'un seul PlayItem : jonctions corrigées par chaque lecture d'après ses
#: propres flux, bornes rouvertes au point d'accès voisin ; la vidéo P7 lue à part pourrait se décaler de l'audio.
SINGLE_PLAY_ITEM_REASON = ("Dolby Vision Blu-ray : playlist de plusieurs segments, reconstitution P7 non prise en "
                           "charge ; BL et EL laissées en pistes séparées.")


def single_play_item(title: BluRayTitle) -> bool:
    """Playlist d'un seul PlayItem : une seule plage d'un clip, lue sans aucune jonction."""
    return len(title.segments) == 1


def detect_bluray_dolby_vision(
    source: Path, streams: list[dict], detector: DoviProfileDetector,
    *, ffprobe: str = "ffprobe", cancel_event: Event | None = None,
    rejected: Callable[[str], None] | None = None,
) -> BluRayDolbyVision | None:
    """Couple BL / EL d'une playlist Blu-ray Dolby Vision, ``None`` si la playlist n'en porte pas.

    Playlist de plusieurs segments : couple écarté (``rejected`` reçoit la raison), comme avant sa prise en charge.
    """
    title = title_for_playlist(source)
    if title is None:
        return None
    primary = {stream.pid for stream in title.streams if stream.kind == "video"}
    declared = {stream.pid for stream in title.streams}
    video = [stream for stream in streams if stream.get("codec_type") == "video"]
    bases = [stream for stream in video if _pid(stream) in primary]
    candidates = [
        stream for stream in video
        if _pid(stream) is not None and _pid(stream) not in declared
    ]
    if not bases or len(video) < 2:
        return None
    signalled = _dolby_vision_groups(source, ffprobe, cancel_event)
    if signalled:
        if len(signalled) != 1:
            return None
        signalled_base, signalled_enhancement = signalled[0]
        bases = [stream for stream in bases if _pid(stream) == signalled_base]
        candidates = [stream for stream in video if _pid(stream) == signalled_enhancement]
    elif len(primary) != 1:
        return None
    if len(bases) != 1 or len(candidates) != 1:
        return None
    base, enhancement = bases[0], candidates[0]
    if base.get("codec_name") != "hevc" or enhancement.get("codec_name") != "hevc":
        return None
    if not signalled and base.get("color_transfer") != "smpte2084":
        return None
    if not signalled and any(
        base.get(field) is None or base[field] != enhancement.get(field)
        for field in ("time_base", "r_frame_rate")
    ):
        return None
    base_index, enhancement_index = base.get("index"), enhancement.get("index")
    base_pid, enhancement_pid = _pid(base), _pid(enhancement)
    if (not isinstance(base_index, int) or not isinstance(enhancement_index, int)
            or base_pid is None or enhancement_pid is None):
        return None
    found = detector.detect_from_dovi_tool(source, stream_index=enhancement_index, cancel_event=cancel_event)
    el_type = found.el_type if found.profile == 7 and found.el_type in {"FEL", "MEL"} else None
    if el_type is None and not signalled:
        # Sans groupe Dolby Vision signalé par FFmpeg, seul un RPU P7 lu dans l'EL prouve le couple
        # (une seconde vidéo HEVC absente de la table MPLS peut être autre chose).
        return None
    width, height = base.get("width"), base.get("height")
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        return None
    rate = str(base.get("r_frame_rate") or "")
    try:
        if Fraction(rate) <= 0:
            return None
    except (ValueError, ZeroDivisionError):
        return None
    if not single_play_item(title):
        if rejected is not None:
            rejected(SINGLE_PLAY_ITEM_REASON)
        return None
    return BluRayDolbyVision(
        base_index, enhancement_index, base_pid, enhancement_pid, el_type, width, height, rate,
    )


def _dolby_vision_groups(source: Path, ffprobe: str, cancel_event: Event | None) -> list[tuple[int, int]]:
    try:
        probe = run_probe([
            ffprobe, "-v", "error", "-show_stream_groups",
            "-show_entries", "stream_group=id,type:stream_group_stream=id", "-of", "json",
            *ffprobe_input_args(source),
        ], timeout=8, cancel_event=cancel_event)
        if probe.returncode:
            return []
        groups = json.loads(probe.stdout).get("stream_groups") or []
    except (OSError, TimeoutExpired, ValueError):
        return []
    pairs = []
    for group in groups:
        if not str(group.get("type", "")).startswith("Dolby Vision"):
            continue
        enhancement = _pid(group)
        pids = {_pid(stream) for stream in group.get("streams", [])}
        if enhancement is None or enhancement not in pids or len(pids) != 2 or None in pids:
            continue
        base = next(pid for pid in pids if pid != enhancement)
        if base is not None:
            pairs.append((base, enhancement))
    return pairs


def clip_entry_points(clpi: Path, pid: int) -> list[tuple[float, int]]:
    """Points d'entrée du CLPI (EP_map) pour ``pid`` : (instant en s, numéro de paquet source), [] si illisible."""
    try:
        data = clpi.read_bytes()
        if data[:4] != b"HDMV":
            return []
        cpi = int.from_bytes(data[16:20], "big")
        if not int.from_bytes(data[cpi:cpi + 4], "big"):
            return []
        ep_map = cpi + 6
        position = ep_map + 2
        for _ in range(data[ep_map + 1]):
            stream_pid = int.from_bytes(data[position:position + 2], "big")
            bits = int.from_bytes(data[position + 2:position + 8], "big")
            table = ep_map + int.from_bytes(data[position + 8:position + 12], "big")
            position += 12
            if stream_pid == pid:
                return _entry_points(data, table, (bits >> 18) & 0xFFFF, bits & 0x3FFFF)
    except (OSError, IndexError, ValueError):
        return []
    return []


def _entry_points(data: bytes, table: int, coarse_count: int, fine_count: int) -> list[tuple[float, int]]:
    """Table grossière (PTS 14 bits, paquet 32 bits) affinée par la table fine (PTS 11 bits, paquet 17 bits)."""
    fine = table + int.from_bytes(data[table:table + 4], "big")
    coarse = []
    for index in range(coarse_count):
        entry = table + 4 + 8 * index
        head = int.from_bytes(data[entry:entry + 4], "big")
        coarse.append((head >> 14, head & 0x3FFF, int.from_bytes(data[entry + 4:entry + 8], "big")))
    points: list[tuple[float, int]] = []
    for index, (first_fine, pts_coarse, spn_coarse) in enumerate(coarse):
        last_fine = coarse[index + 1][0] if index + 1 < len(coarse) else fine_count
        for rank in range(first_fine, last_fine):
            value = int.from_bytes(data[fine + 4 * rank:fine + 4 * rank + 4], "big")
            pts = ((pts_coarse & ~0x01) << 19) + (((value >> 17) & 0x7FF) << 9)
            points.append((pts / 90000, (spn_coarse & ~0x1FFFF) + (value & 0x1FFFF)))
    return points


def _stc_sequences(data: bytes) -> int:
    """Séquences STC du clip (SequenceInfo), 0 si illisible."""
    position = int.from_bytes(data[8:12], "big") + 5  # length (4) + réservé (1)
    atc_count = data[position]
    position += 1
    total = 0
    for _ in range(atc_count):
        stc_count = data[position + 4]  # SPN_ATC_start (4), number_of_STC_sequences, offset_STC_id
        total += stc_count
        position += 6 + 14 * stc_count
    return total


def _played_range(segment: Any, pid: int, size: int) -> tuple[int, int]:
    """Octets du clip lus pour le segment : du point d'entrée précédant son début à celui qui suit sa fin."""
    clpi = segment.path.parent.parent / "CLIPINF" / f"{segment.clip_id}.clpi"
    try:
        # Plusieurs séquences STC : un même instant peut revenir ; sans le STC du segment, clip entier.
        single_stc = _stc_sequences(clpi.read_bytes()) == 1
    except (OSError, IndexError):
        single_stc = False
    points = clip_entry_points(clpi, pid) if single_stc else []
    if not points:
        return 0, size  # sans EP_map exploitable : clip entier (majorant)
    first = max((spn for instant, spn in points if instant <= segment.in_time_s + 1e-3), default=0)
    last = min((spn for instant, spn in points if instant >= segment.out_time_s - 1e-3), default=size // _M2TS_PACKET)
    return min(size, first * _M2TS_PACKET), min(size, max(first, last) * _M2TS_PACKET)


def _layer_share(path: Path, pids: set[int], start: int, end: int) -> float:
    """Part des paquets M2TS portant ``pids`` entre ``start`` et ``end``, mesurée sur des fenêtres réparties."""
    matched = counted = 0
    with path.open("rb") as handle:
        for window in range(_SAMPLE_WINDOWS):
            offset = (start + (end - start) * window // _SAMPLE_WINDOWS) // _M2TS_ALIGNED_UNIT * _M2TS_ALIGNED_UNIT
            handle.seek(offset)
            data = handle.read(max(0, min(_SAMPLE_BYTES, end - offset)))
            packets = len(data) // _M2TS_PACKET * _M2TS_PACKET
            for sync, high, low in zip(data[4:packets:_M2TS_PACKET], data[5:packets:_M2TS_PACKET],
                                       data[6:packets:_M2TS_PACKET]):
                if sync != 0x47:
                    continue
                counted += 1
                matched += ((high & 0x1F) << 8 | low) in pids
    return matched / counted if counted else 1.0


def estimated_layer_bytes(title: BluRayTitle, pair: BluRayDolbyVision) -> int:
    """Octets de la BL et de l'EL écrits par le démuxage de la playlist, estimés sans la lire.

    Chaque segment compte (un clip rejoué est réécrit) pour la plage d'octets qu'il lit, donnée par l'EP_map
    du CLPI (débit variable compris ; sans EP_map : clip entier, majorant), multipliée par la part des PID
    mesurée sur un échantillon de paquets de cette plage (points d'entrée : ceux de la BL).
    """
    pids = {pair.base_pid, pair.enhancement_pid}
    measured: dict[tuple[Path, int, int], int] = {}
    total = 0
    for segment in title.segments:
        try:
            size = segment.path.stat().st_size
            start, end = _played_range(segment, pair.base_pid, size)
            key = (segment.path, start, end)
            if key not in measured:
                measured[key] = round((end - start) * _layer_share(segment.path, pids, start, end))
        except OSError:
            continue
        total += measured[key]
    return total


def _require_space(work_dir: Path, bytes_needed: int, name: str) -> None:
    if disk_usage(work_dir).free < bytes_needed:
        raise RuntimeError(f"Espace de travail insuffisant pour préparer la vidéo Dolby Vision : {name}")


def _origin_payload(source: Path, ffprobe: str, cancelled: Callable[[], bool] | None) -> dict[str, object]:
    from core.workflows.remux_sync_rewrite import probe_origin_payload

    try:
        return probe_origin_payload(source, ffprobe, cancel_cb=cancelled)
    except Exception as exc:  # noqa: BLE001 — sonde illisible : refus explicite
        raise RuntimeError(f"Origine temporelle de la playlist Blu-ray introuvable : {source.name}") from exc


def _stream_starts(payload: dict[str, object], indexes: Sequence[int]) -> list[float]:
    from core.workflows.common.audio_timestamps import timestamp_seconds

    streams = payload.get("streams")
    return [
        timestamp_seconds(stream.get("start_time")) for stream in (streams if isinstance(streams, list) else [])
        if isinstance(stream, dict) and stream.get("index") in indexes
        and stream.get("start_time") not in (None, "", "N/A")
    ]


def require_common_origin(
    source: Path, pair: BluRayDolbyVision, ffprobe: str, *, retained_streams: Sequence[int],
    cancelled: Callable[[], bool] | None,
) -> None:
    """Refus avant tout démuxage si la vidéo P7 ne partage pas l'origine des pistes lues dans la playlist.

    Vidéo P7 lue à part : sa place n'est sûre que si le conteneur, la BL, l'EL et chacun des flux retenus
    démarrent au même instant (1 ms près) ; toute lecture de la playlist, quels que soient ses flux (piste
    décalée ou réécrite relue seule), retient alors cette même origine.
    """
    from core.workflows.common.audio_timestamps import timestamp_seconds

    payload = _origin_payload(source, ffprobe, cancelled)
    container = payload.get("format")
    expected = (pair.base_index, pair.enhancement_index, *retained_streams)
    starts = dict(zip(expected, (_stream_starts(payload, (index,)) for index in expected)))
    if not isinstance(container, dict) or container.get("start_time") in (None, "", "N/A") or not all(
            starts.values()):
        # Flux retenu sans origine lisible : sa place ne peut pas être garantie.
        raise RuntimeError(f"Origine temporelle d'une piste de la playlist Blu-ray introuvable ({source.name}) ; "
                           "choisissez « Remux HDR10, base seule ».")
    if starts[pair.base_index] != starts[pair.enhancement_index]:
        # BL et EL appariées à l'image près : le moindre écart de départ fait échouer la reconstruction.
        raise RuntimeError(f"Dolby Vision Blu-ray : EL décalée de la BL ({source.name}) ; choisissez « Remux "
                           "HDR10, base seule ».")
    origins = [timestamp_seconds(container.get("start_time"))] + [start for values in starts.values()
                                                                    for start in values]
    spread_ms = (max(origins) - min(origins)) * 1000
    if spread_ms > 1:
        raise RuntimeError(
            f"Dolby Vision Blu-ray : pistes de la playlist décalées de {spread_ms:.0f} ms entre elles ou par rapport "
            f"à la vidéo ({source.name}) ; reconstitution P7 non prise en charge, choisissez « Remux HDR10, base "
            "seule »."
        )


def _layers_offset_s(source: Path, pair: BluRayDolbyVision, ffprobe: str,
                     cancelled: Callable[[], bool] | None) -> float:
    """Départ des couches après l'origine du conteneur (s), comme ``bluray_dovi_start_offset_s``."""
    from core.workflows.common.audio_timestamps import timestamp_seconds

    payload = _origin_payload(source, ffprobe, cancelled)
    container = payload.get("format")
    layers = _stream_starts(payload, (pair.base_index, pair.enhancement_index))
    if not layers or not isinstance(container, dict) or container.get("start_time") in (None, "", "N/A"):
        raise RuntimeError(f"Origine temporelle de la playlist Blu-ray introuvable : {source.name}")
    return max(0.0, min(layers) - timestamp_seconds(container.get("start_time")))


def prepare_bluray_dolby_vision(
    source: Path, pair: BluRayDolbyVision, work_dir: Path, *,
    ffmpeg: str, dovi_tool: str, run: Callable[[list[str], str], object],
    cancelled: Callable[[], bool] | None,
    ffprobe: str = "ffprobe",
) -> Path:
    """Piste vidéo P7 (BL + EL + RPU) placée sur la chronologie de la playlist, pour le remux et l'encodage.

    Lecture sans ``-copyts`` (chronologie de FFmpeg, comme toute autre lecture de la playlist) ; départ des
    couches rapporté à l'origine du conteneur (:func:`require_common_origin` : nul dans les cas pris en charge).
    """
    from core.workflows.common.ffmpeg_runtime import matroska_output_args

    title = title_for_playlist(source)
    if title is None:
        raise RuntimeError(f"Playlist Blu-ray illisible : {source}")
    work_dir.mkdir()
    # Première écriture : BL et EL entières, avant tout contrôle sur fichiers réels.
    _require_space(work_dir, estimated_layer_bytes(title, pair), source.name)
    timed = work_dir / "base.mkv"
    timed_enhancement = work_dir / "enhancement.mkv"
    start_s = _layers_offset_s(source, pair, ffprobe, cancelled)
    # FFmpeg ramène l'entrée au départ des seules couches lues : leur place est rétablie.
    run([
        ffmpeg, "-nostdin", "-v", "error", "-itsoffset", f"{start_s:.9f}",
        *ffmpeg_input_args(source),
        "-map", f"0:i:0x{pair.base_pid:x}", "-c:v", "copy", "-map_chapters", "-1",
        "-avoid_negative_ts", "disabled", *matroska_output_args(ffmpeg, timed), str(timed),
        "-map", f"0:i:0x{pair.enhancement_pid:x}", "-c:v", "copy", "-map_chapters", "-1",
        "-avoid_negative_ts", "disabled", *matroska_output_args(ffmpeg, timed_enhancement), str(timed_enhancement),
    ], "Blu-ray BL/EL")
    return combine_dolby_vision_layers(
        timed, timed_enhancement, pair, work_dir,
        ffmpeg=ffmpeg, dovi_tool=dovi_tool, run=run, cancelled=cancelled, name=source.name,
    )


def combine_dolby_vision_layers(
    timed: Path, timed_enhancement: Path, pair: BluRayDolbyVision, work_dir: Path, *,
    ffmpeg: str, dovi_tool: str, run: Callable[[list[str], str], object],
    cancelled: Callable[[], bool] | None, name: str,
) -> Path:
    """``work_dir/p7.mkv`` : BL et EL (MKV d'une piste chacune, lues ensemble) réunies en P7 signalé.

    Horodatages de ``timed`` conservés. Avant ``dovi_tool mux``, chaque rang (ordre de décodage) doit porter
    le même instant dans les deux couches et un RPU dans l'EL ; les POC ne sont pas comparés (une EL peut
    placer ses images clés ailleurs que la BL). EL commençant hors image clé (extrait d'aperçu) : jeux de
    paramètres de son hvcC placés en tête. ``timed`` et ``timed_enhancement`` sont consommés.
    """
    from core.matroska.editors.dovi import DolbyVisionConfigRecord, minimum_dovi_level
    from core.matroska.hevc.payload_rewriter import MatroskaHevcPayloadRewriter
    from core.matroska.reader import MatroskaReader
    from core.runner import TaskCancelledError

    base = work_dir / "base.hevc"
    enhancement = work_dir / "enhancement.hevc"
    combined = work_dir / "combined.hevc"
    output = work_dir / "p7.mkv"
    enhancement_reader = MatroskaReader(timed_enhancement)
    enhancement_tracks = enhancement_reader.tracks()
    if not enhancement_tracks:
        raise RuntimeError(f"Couche d'amélioration Dolby Vision vide ({name}).")
    codec_private = enhancement_tracks[0].codec_private
    length_size = _length_size(codec_private)
    first_types: set[int] | None = None
    blocks = zip_longest(MatroskaReader(timed).blocks(read_payload=False), enhancement_reader.blocks())
    for frame, (base_block, enhancement_block) in enumerate(blocks, start=1):
        if cancelled is not None and cancelled():
            raise TaskCancelledError()
        if (base_block is None or enhancement_block is None
                or _block_ns(base_block) != _block_ns(enhancement_block)):
            raise RuntimeError(f"BL et EL Dolby Vision désalignées à l'image {frame} ({name}).")
        types = _nal_types(enhancement_block.payload, length_size)
        if 62 not in types:
            raise RuntimeError(f"Couche d'amélioration sans RPU Dolby Vision à l'image {frame} ({name}).")
        if first_types is None:
            first_types = types
    _require_space(work_dir, timed.stat().st_size + timed_enhancement.stat().st_size, name)
    run([
        ffmpeg, "-nostdin", "-v", "error", "-i", str(timed), "-i", str(timed_enhancement),
        # -copyinkf : images d'une couche découpée hors de ses images clés (EL d'un aperçu) gardées.
        "-map", "0:v:0", "-c:v", "copy", "-copyinkf", "-f", "hevc", str(base),
        "-map", "1:v:0", "-c:v", "copy", "-copyinkf", "-f", "hevc", str(enhancement),
    ], "Blu-ray BL")
    timed_enhancement.unlink()
    if first_types is not None and 33 not in first_types:
        # FFmpeg n'écrit les jeux de paramètres qu'avant une image clé : l'EL d'un extrait en milieu de GOP
        # en serait privée jusqu'à sa première image clé.
        _prepend_parameter_sets(enhancement, codec_private, work_dir, name)
    _require_space(work_dir, base.stat().st_size + enhancement.stat().st_size + 8 * 1024**2, name)
    run([dovi_tool, "mux", "--bl", str(base), "--el", str(enhancement), "-o", str(combined)],
        "Blu-ray Dolby Vision P7")
    base.unlink()
    enhancement.unlink()
    combined_size = combined.stat().st_size
    _require_space(work_dir, combined_size + max(combined_size // 100, 8 * 1024**2), name)
    record = DolbyVisionConfigRecord(
        profile=7, level=minimum_dovi_level(pair.width, pair.height, float(Fraction(pair.frame_rate))),
        rpu_present=True, el_present=True, bl_present=True, bl_signal_compat_id=6,
    )
    MatroskaHevcPayloadRewriter().rewrite(
        encoded_mkv=timed, injected_hevc=combined, output=output, dovi_record=record, cancel_cb=cancelled,
    )
    for artifact in (timed, combined):
        artifact.unlink()
    return output


def _block_ns(block: Any) -> int:
    return block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000


def _length_size(codec_private: bytes) -> int:
    """Taille des préfixes de longueur NAL d'un hvcC (4 par défaut)."""
    return (codec_private[21] & 0x03) + 1 if len(codec_private) >= 23 and codec_private[0] == 1 else 4


def _nal_types(payload: bytes, length_size: int) -> set[int]:
    """Types des NAL d'une image Matroska (NAL préfixées par leur longueur)."""
    types: set[int] = set()
    offset = 0
    while offset + length_size <= len(payload):
        size = int.from_bytes(payload[offset:offset + length_size], "big")
        offset += length_size
        if size <= 0 or offset + size > len(payload):
            break
        types.add((payload[offset] >> 1) & 0x3F)
        offset += size
    return types


def _hvcc_parameter_sets(codec_private: bytes) -> list[bytes]:
    """NAL des tableaux du hvcC (VPS, SPS, PPS, SEI ; ISO/IEC 14496-15 § 8.3.3.1)."""
    if len(codec_private) < 23 or codec_private[0] != 1:
        return []
    nals: list[bytes] = []
    offset = 23
    for _ in range(codec_private[22]):
        if offset + 3 > len(codec_private):
            break
        count = int.from_bytes(codec_private[offset + 1:offset + 3], "big")
        offset += 3
        for _ in range(count):
            size = int.from_bytes(codec_private[offset:offset + 2], "big")
            offset += 2
            if offset + size > len(codec_private):
                return nals
            nals.append(codec_private[offset:offset + size])
            offset += size
    return nals


def _prepend_parameter_sets(stream: Path, codec_private: bytes, work_dir: Path, name: str) -> None:
    """Jeux de paramètres du hvcC placés en tête d'un flux Annex B."""
    nals = _hvcc_parameter_sets(codec_private)
    if not nals:
        raise RuntimeError(f"Couche d'amélioration sans jeux de paramètres HEVC ({name}).")
    _require_space(work_dir, stream.stat().st_size + 8 * 1024**2, name)
    staged = stream.with_name(stream.name + ".ps")
    with staged.open("wb") as target, stream.open("rb") as origin:
        for nal in nals:
            target.write(b"\x00\x00\x00\x01" + nal)
        copyfileobj(origin, target, 8 * 1024**2)
    staged.replace(stream)
