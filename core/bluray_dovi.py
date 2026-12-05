"""Couches physiques d'une vidéo Dolby Vision Blu-ray (BL et EL sur deux PID) : détection et reconstitution P7."""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from itertools import zip_longest
import json
import math
from pathlib import Path
from shutil import disk_usage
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
    if el_type is None and not signalled and found.raw_source != "none":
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


def estimated_layer_bytes(title: BluRayTitle, pids: set[int]) -> int:
    """Octets des PID ``pids`` dans les clips de la playlist, estimés sur un échantillon de paquets M2TS.

    Part des paquets des PID mesurée sur des fenêtres réparties dans chaque clip, appliquée à sa taille ;
    clip illisible ou sans paquet reconnu : taille entière (majorant).
    """
    total = 0
    seen: set[Path] = set()
    for segment in title.segments:
        if segment.path in seen:
            continue
        seen.add(segment.path)
        try:
            size = segment.path.stat().st_size
        except OSError:
            continue
        matched = counted = 0
        try:
            with segment.path.open("rb") as handle:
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
        except OSError:
            counted = 0
        total += size * matched // counted if counted else size
    return total


def _require_space(work_dir: Path, bytes_needed: int, name: str) -> None:
    if disk_usage(work_dir).free < bytes_needed:
        raise RuntimeError(f"Espace de travail insuffisant pour préparer la vidéo Dolby Vision : {name}")


def prepare_bluray_dolby_vision(
    source: Path, pair: BluRayDolbyVision, work_dir: Path, *,
    ffmpeg: str, dovi_tool: str, run: Callable[[list[str], str], object],
    cancelled: Callable[[], bool] | None,
    ffprobe: str = "ffprobe",
) -> Path:
    """Piste vidéo P7 (BL + EL + RPU) horodatée sur la playlist entière, pour le remux et l'encodage."""
    from core.workflows.common.audio_timestamps import probe_timestamp_payload
    from core.workflows.common.ffmpeg_runtime import matroska_output_args

    title = title_for_playlist(source)
    if title is None:
        raise RuntimeError(f"Playlist Blu-ray illisible : {source}")
    work_dir.mkdir()
    # Première écriture : BL et EL entières, avant tout contrôle sur fichiers réels.
    _require_space(work_dir, estimated_layer_bytes(title, {pair.base_pid, pair.enhancement_pid}), source.name)
    timed = work_dir / "base.mkv"
    timed_enhancement = work_dir / "enhancement.mkv"
    # Le départ à zéro automatique de FFmpeg peut retenir le premier PTS vidéo : origine prise sur la
    # playlist entière, pour que l'audio omis ici reste la référence de la vidéo.
    payload = probe_timestamp_payload(source, ffprobe, cancel_cb=cancelled)
    container = payload.get("format")
    try:
        origin = float(str(container.get("start_time") if isinstance(container, dict) else None))
    except (TypeError, ValueError):
        origin = math.nan
    if not math.isfinite(origin):
        raise RuntimeError(f"Origine temporelle de la playlist Blu-ray introuvable : {source.name}")
    run([
        ffmpeg, "-nostdin", "-v", "error", "-copyts", "-itsoffset", f"{-origin:.9f}",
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
    """``work_dir/p7.mkv`` : BL et EL (MKV d'une piste chacune, mêmes horodatages) réunies en P7 signalé.

    Horodatages de ``timed`` conservés ; images comparées une à une (instant, POC, RPU dans l'EL) avant
    ``dovi_tool mux``. ``timed`` et ``timed_enhancement`` sont consommés.
    """
    from core.matroska.editors.dovi import DolbyVisionConfigRecord, minimum_dovi_level
    from core.matroska.hevc.access_units import HevcStreamCancelled
    from core.matroska.hevc.payload_rewriter import MatroskaHevcPayloadRewriter
    from core.matroska.hevc.poc import iter_pictures
    from core.matroska.reader import MatroskaReader
    from core.runner import TaskCancelledError

    base = work_dir / "base.hevc"
    enhancement = work_dir / "enhancement.hevc"
    combined = work_dir / "combined.hevc"
    output = work_dir / "p7.mkv"
    _require_space(work_dir, timed.stat().st_size + timed_enhancement.stat().st_size, name)
    run([
        ffmpeg, "-nostdin", "-v", "error", "-i", str(timed), "-i", str(timed_enhancement),
        "-map", "0:v:0", "-c:v", "copy", "-f", "hevc", str(base),
        "-map", "1:v:0", "-c:v", "copy", "-f", "hevc", str(enhancement),
    ], "Blu-ray BL")
    try:
        packets = zip_longest(MatroskaReader(timed).blocks(), MatroskaReader(timed_enhancement).blocks())
        pictures = zip_longest(iter_pictures(base, cancelled=cancelled),
                               iter_pictures(enhancement, cancelled=cancelled))
        for frame, (packet_pair, picture_pair) in enumerate(zip_longest(packets, pictures), start=1):
            if cancelled is not None and cancelled():
                raise TaskCancelledError()
            if packet_pair is None or picture_pair is None or not _matching_picture(packet_pair, picture_pair):
                raise RuntimeError(f"BL et EL Dolby Vision désalignées à l'image {frame} ({name}).")
            if 62 not in picture_pair[1][1]:
                raise RuntimeError(f"Couche d'amélioration sans RPU Dolby Vision à l'image {frame} ({name}).")
    except HevcStreamCancelled as exc:
        raise TaskCancelledError() from exc
    timed_enhancement.unlink()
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


def _matching_picture(packet_pair: tuple[Any, Any], picture_pair: tuple[Any, Any]) -> bool:
    """Même instant et même POC pour l'image de la BL et celle de l'EL."""
    base_packet, enhancement_packet = packet_pair
    base_picture, enhancement_picture = picture_pair
    return (
        base_packet is not None and enhancement_packet is not None
        and base_packet.timestamp_ns == enhancement_packet.timestamp_ns
        and base_picture is not None and enhancement_picture is not None
        and base_picture[0] == enhancement_picture[0]
    )
