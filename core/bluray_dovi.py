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
from typing import Any, Callable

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


def detect_bluray_dolby_vision(
    source: Path, streams: list[dict], detector: DoviProfileDetector,
    *, ffprobe: str = "ffprobe", cancel_event: Event | None = None,
) -> BluRayDolbyVision | None:
    """Couple BL / EL d'une playlist Blu-ray Dolby Vision, ``None`` si la playlist n'en porte pas."""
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


def clip_duration_s(clpi: Path) -> float | None:
    """Durée d'un clip d'après son CLPI (SequenceInfo : séquences STC, horloge 45 kHz), ``None`` si illisible."""
    try:
        data = clpi.read_bytes()
    except OSError:
        return None
    if data[:4] != b"HDMV" or len(data) < 12:
        return None
    position = int.from_bytes(data[8:12], "big") + 5
    if position >= len(data):
        return None
    atc_count = data[position]
    position += 1
    ticks = 0
    for _ in range(atc_count):
        if position + 6 > len(data):
            return None
        stc_count = data[position + 4]
        position += 6
        for _ in range(stc_count):
            if position + 14 > len(data):
                return None
            start = int.from_bytes(data[position + 6:position + 10], "big")
            end = int.from_bytes(data[position + 10:position + 14], "big")
            ticks += max(0, end - start)
            position += 14
    return ticks / 45000 if ticks else None


def _layer_share(path: Path, pids: set[int]) -> tuple[int, float]:
    """Taille du clip et part de ses paquets M2TS portant ``pids``, mesurée sur des fenêtres réparties."""
    size = path.stat().st_size
    matched = counted = 0
    with path.open("rb") as handle:
        for window in range(_SAMPLE_WINDOWS):
            handle.seek(size * window // _SAMPLE_WINDOWS // _M2TS_ALIGNED_UNIT * _M2TS_ALIGNED_UNIT)
            data = handle.read(_SAMPLE_BYTES)
            packets = len(data) // _M2TS_PACKET * _M2TS_PACKET
            for sync, high, low in zip(data[4:packets:_M2TS_PACKET], data[5:packets:_M2TS_PACKET],
                                       data[6:packets:_M2TS_PACKET]):
                if sync != 0x47:
                    continue
                counted += 1
                matched += ((high & 0x1F) << 8 | low) in pids
    return size, (matched / counted if counted else 1.0)


def estimated_layer_bytes(title: BluRayTitle, pids: set[int]) -> int:
    """Octets des PID ``pids`` écrits par le démuxage de la playlist, estimés sans la lire.

    Chaque segment compte (un clip rejoué est réécrit) pour la part du clip qu'il joue (durée du clip lue
    dans son CLPI, sinon clip entier) ; part des PID mesurée sur un échantillon de paquets (clip illisible :
    taille entière, majorant).
    """
    shares: dict[Path, tuple[int, float]] = {}
    total = 0.0
    for segment in title.segments:
        if segment.path not in shares:
            try:
                shares[segment.path] = _layer_share(segment.path, pids)
            except OSError:
                continue
        size, share = shares[segment.path]
        duration = clip_duration_s(segment.path.parent.parent / "CLIPINF" / f"{segment.clip_id}.clpi")
        played = max(0.0, segment.out_time_s - segment.in_time_s)
        total += size * share * (min(1.0, played / duration) if duration else 1.0)
    return int(total)


def _require_space(work_dir: Path, bytes_needed: int, name: str) -> None:
    if disk_usage(work_dir).free < bytes_needed:
        raise RuntimeError(f"Espace de travail insuffisant pour préparer la vidéo Dolby Vision : {name}")


def _layers_offset_s(source: Path, pair: BluRayDolbyVision, ffprobe: str,
                     cancelled: Callable[[], bool] | None) -> float:
    """Départ des couches (la première des deux) après l'origine de la playlist (s)."""
    from core.workflows.common.audio_timestamps import timestamp_seconds
    from core.workflows.remux_sync_rewrite import probe_origin_payload

    try:
        payload = probe_origin_payload(source, ffprobe, cancel_cb=cancelled)
    except Exception as exc:  # noqa: BLE001 — sonde illisible : refus explicite
        raise RuntimeError(f"Origine temporelle de la playlist Blu-ray introuvable : {source.name}") from exc
    container = payload.get("format")
    origin = container.get("start_time") if isinstance(container, dict) else None
    streams = payload.get("streams")
    starts = [
        timestamp_seconds(stream.get("start_time")) for stream in (streams if isinstance(streams, list) else [])
        if isinstance(stream, dict) and stream.get("index") in (pair.base_index, pair.enhancement_index)
        and stream.get("start_time") not in (None, "", "N/A")
    ]
    if origin in (None, "", "N/A") or not starts:
        raise RuntimeError(f"Origine temporelle de la playlist Blu-ray introuvable : {source.name}")
    return max(0.0, min(starts) - timestamp_seconds(origin))


def prepare_bluray_dolby_vision(
    source: Path, pair: BluRayDolbyVision, work_dir: Path, *,
    ffmpeg: str, dovi_tool: str, run: Callable[[list[str], str], object],
    cancelled: Callable[[], bool] | None,
    ffprobe: str = "ffprobe",
    source_timestamps: bool = False,
) -> Path:
    """Piste vidéo P7 (BL + EL + RPU) placée sur la chronologie de la playlist, pour le remux et l'encodage.

    ``source_timestamps`` : horodatages bruts de la playlist (``-copyts``), comme les producteurs du muxage
    natif ; sinon chronologie de FFmpeg (sauts de jonction corrigés), comme toute autre lecture de la playlist
    sans ``-copyts``. Départ des couches rapporté à l'origine de la playlist dans les deux cas.
    """
    from core.workflows.common.ffmpeg_runtime import matroska_output_args

    title = title_for_playlist(source)
    if title is None:
        raise RuntimeError(f"Playlist Blu-ray illisible : {source}")
    work_dir.mkdir()
    # Première écriture : BL et EL entières, avant tout contrôle sur fichiers réels.
    _require_space(work_dir, estimated_layer_bytes(title, {pair.base_pid, pair.enhancement_pid}), source.name)
    timed = work_dir / "base.mkv"
    timed_enhancement = work_dir / "enhancement.mkv"
    if source_timestamps:
        from core.workflows.common.audio_timestamps import probe_timestamp_payload, timestamp_seconds

        payload = probe_timestamp_payload(source, ffprobe, cancel_cb=cancelled)
        container = payload.get("format")
        origin = container.get("start_time") if isinstance(container, dict) else None
        if origin in (None, "", "N/A"):
            raise RuntimeError(f"Origine temporelle de la playlist Blu-ray introuvable : {source.name}")
        timeline = ["-copyts", "-itsoffset", f"{-timestamp_seconds(origin):.9f}"]
    else:
        # FFmpeg ramène l'entrée au départ des seules couches lues : leur écart à l'origine est rétabli.
        timeline = ["-itsoffset", f"{_layers_offset_s(source, pair, ffprobe, cancelled):.9f}"]
    run([
        ffmpeg, "-nostdin", "-v", "error", *timeline,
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
        "-map", "0:v:0", "-c:v", "copy", "-f", "hevc", str(base),
        "-map", "1:v:0", "-c:v", "copy", "-f", "hevc", str(enhancement),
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
