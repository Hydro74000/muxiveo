"""Identify the two physical streams of a Blu-ray Dolby Vision video."""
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
from typing import Callable

from core.bluray import ffmpeg_input_args, ffprobe_input_args, title_for_playlist
from core.dovi_profile_detector import DoviProfileDetector
from core.subprocess_utils import run_probe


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
        base_pid, enhancement_pid = signalled[0]
        bases = [stream for stream in bases if _pid(stream) == base_pid]
        candidates = [stream for stream in video if _pid(stream) == enhancement_pid]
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
    if not all(isinstance(value, int) for value in (base_index, enhancement_index, base_pid, enhancement_pid)):
        return None
    found = detector.detect_from_dovi_tool(source, stream_index=enhancement_index, cancel_event=cancel_event)
    el_type = found.el_type if found.profile == 7 and found.el_type in {"FEL", "MEL"} else None
    if el_type is None and not signalled and found.raw_source != "none":
        return None
    if not all(isinstance(base.get(key), int) and base[key] > 0 for key in ("width", "height")):
        return None
    rate = str(base.get("r_frame_rate") or "")
    try:
        if Fraction(rate) <= 0:
            return None
    except (ValueError, ZeroDivisionError):
        return None
    return BluRayDolbyVision(
        base_index, enhancement_index, base_pid, enhancement_pid, el_type,
        base["width"], base["height"], rate,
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


def prepare_bluray_dolby_vision(
    source: Path, pair: BluRayDolbyVision, work_dir: Path, *,
    ffmpeg: str, dovi_tool: str, run: Callable[[list[str], str], object],
    cancelled: Callable[[], bool] | None,
    ffprobe: str = "ffprobe",
) -> Path:
    """Create one timestamped video track for remux and reconstruction."""
    from core.matroska.editors.dovi import DolbyVisionConfigRecord, minimum_dovi_level
    from core.matroska.hevc.access_units import HevcStreamCancelled
    from core.matroska.hevc.payload_rewriter import MatroskaHevcPayloadRewriter
    from core.matroska.hevc.poc import iter_pictures
    from core.matroska.reader import MatroskaReader
    from core.runner import TaskCancelledError
    from core.workflows.common.audio_timestamps import probe_timestamp_payload

    title = title_for_playlist(source)
    if title is None:
        raise RuntimeError(f"Playlist Blu-ray illisible : {source}")
    if pair.el_type is None:
        raise RuntimeError(
            f"Dolby Vision Blu-ray : identification FEL/MEL impossible pour {source.name}. "
            "Vérifiez que dovi_tool est disponible et que la couche d’amélioration est lisible."
        )
    work_dir.mkdir()

    def require_space(bytes_needed: int) -> None:
        if disk_usage(work_dir).free < bytes_needed:
            raise RuntimeError(f"Espace de travail insuffisant pour préparer la vidéo Dolby Vision : {source.name}")

    timed = work_dir / "base.mkv"
    timed_enhancement = work_dir / "enhancement.mkv"
    base = work_dir / "base.hevc"
    enhancement = work_dir / "enhancement.hevc"
    combined = work_dir / "combined.hevc"
    output = work_dir / "p7.mkv"
    # FFmpeg's automatic start-at-zero can select the first mapped video PTS.
    # Rebase from the entire original playlist so omitted audio still anchors video.
    payload = probe_timestamp_payload(source, ffprobe, cancel_cb=cancelled)
    try:
        origin = float(str((payload.get("format") or {}).get("start_time")))
    except (TypeError, ValueError):
        origin = math.nan
    if not math.isfinite(origin):
        raise RuntimeError(f"Origine temporelle de la playlist Blu-ray introuvable : {source.name}")
    run([
        ffmpeg, "-nostdin", "-v", "error", "-copyts", "-itsoffset", f"{-origin:.9f}",
        *ffmpeg_input_args(source),
        "-map", f"0:i:0x{pair.base_pid:x}", "-c:v", "copy", "-map_chapters", "-1",
        "-avoid_negative_ts", "disabled", str(timed),
        "-map", f"0:i:0x{pair.enhancement_pid:x}", "-c:v", "copy", "-map_chapters", "-1",
        "-avoid_negative_ts", "disabled", str(timed_enhancement),
    ], "Blu-ray BL/EL")
    require_space(timed.stat().st_size + timed_enhancement.stat().st_size)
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
                raise RuntimeError(f"BL et EL Dolby Vision désalignées à l'image {frame} ({source.name}).")
    except HevcStreamCancelled as exc:
        raise TaskCancelledError() from exc
    timed_enhancement.unlink()
    require_space(base.stat().st_size + enhancement.stat().st_size + 8 * 1024**2)
    run([dovi_tool, "mux", "--bl", str(base), "--el", str(enhancement), "-o", str(combined)],
        "Blu-ray Dolby Vision P7")
    base.unlink()
    enhancement.unlink()
    combined_size = combined.stat().st_size
    require_space(combined_size + max(combined_size // 100, 8 * 1024**2))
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


def _matching_picture(packet_pair, picture_pair) -> bool:
    base_packet, enhancement_packet = packet_pair
    base_picture, enhancement_picture = picture_pair
    return (
        base_packet is not None and enhancement_packet is not None
        and base_packet.timestamp_ns == enhancement_packet.timestamp_ns
        and base_picture is not None and enhancement_picture is not None
        and base_picture[0] == enhancement_picture[0]
        and 62 in enhancement_picture[1]
    )
