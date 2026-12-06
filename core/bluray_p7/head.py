"""Sondage adaptatif (E2) : tête des octets livrés par libbluray, jusqu'au premier PES utile de chaque flux.

Le lecteur de la passe (même commande ``bluray:``) livre la tête de la playlist ; le relevé indépendant y repère le
premier PES livré (non neutralisé) de chaque flux à caractériser ; FFprobe analyse ces mêmes octets avec un sondage
fixé juste au-delà du plus tardif : index démultiplexés, signatures et paramètres exigés par le muxage.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import subprocess
from typing import Callable

from core.bluray_p7.clip import M2TS_PACKET, EligibleClip
from core.bluray_p7.relay import reader_command, start_process
from core.bluray_p7.survey import WINDOW, StreamSurvey
from core.subprocess_utils import kill_process_tree, run_probe

#: Bornes du sondage (mémoire : un sondage garde ses paquets, ≈ sa taille en RAM).
MAX_PROBE_BYTES = 1 << 30
MAX_PROBE_SECONDS = 120.0
_BYTE_MARGIN = 32 * 1024 * 1024
_TIME_MARGIN_S = 2.0
#: Extensions d'identifiant de flux d'un PID TrueHD + AC-3 (HDMV) : TrueHD 0x72, AC-3 0x76.
TRUEHD_EXTENSION, AC3_EXTENSION = 0x72, 0x76


@dataclass(frozen=True)
class ProbedStream:
    index: int
    pid: int
    codec_type: str
    codec_name: str
    raw: dict

    @property
    def signature(self) -> tuple:
        """Signature de flux : PID, codec et paramètres qui fixent son muxage."""
        raw = self.raw
        if self.codec_type == "audio":
            return (self.pid, self.codec_name, raw.get("sample_rate"), raw.get("channels"),
                    raw.get("channel_layout"), raw.get("bits_per_raw_sample"))
        if self.codec_type == "video":
            return (self.pid, self.codec_name, raw.get("width"), raw.get("height"), raw.get("r_frame_rate"))
        return (self.pid, self.codec_name, raw.get("width"), raw.get("height"))

    def characterized(self) -> bool:
        """Paramètres exigés par le muxage présents (audio : fréquence, canaux, disposition ; PGS : dimensions)."""
        raw = self.raw
        if self.codec_type == "audio":
            return bool(int(raw.get("sample_rate") or 0) and int(raw.get("channels") or 0)
                        and raw.get("channel_layout") not in (None, "", "unknown"))
        if self.codec_name == "hdmv_pgs_subtitle":
            return bool(int(raw.get("width") or 0) and int(raw.get("height") or 0))
        return True


@dataclass(frozen=True)
class HeadProbe:
    streams: dict[int, ProbedStream]
    probesize: int
    analyzeduration_us: int
    late: frozenset[int]  # index sans premier PES utile dans la borne


def _pid(stream: dict) -> int:
    try:
        return int(str(stream.get("id")), 0)
    except ValueError:
        return -1


def probe_head(
    clip: EligibleClip, work_dir: Path, *, ffmpeg: str, ffprobe: str, needed: dict[int, str],
    cancelled: Callable[[], bool] | None = None,
) -> HeadProbe:
    """Tête livrée jusqu'au premier PES utile de chaque PID de ``needed`` (PID → nature), sondée par FFprobe.

    Un PID sans PES utile dans la borne reste non caractérisé (``late``) : sa décision revient à l'appelant
    (inventaire : marqué ; préparation : refus « retirer la piste »).
    """
    head = work_dir / "head.m2ts"
    survey_dir = work_dir / "head-survey"
    survey_dir.mkdir(exist_ok=True)
    survey = StreamSurvey(survey_dir, needed)
    reader = start_process(reader_command(ffmpeg, clip), stdout=subprocess.PIPE)
    assert reader.stdout is not None and reader.stderr is not None
    first: dict[int, tuple[int, int]] = {}
    delivered = 0
    try:
        with head.open("wb") as target:
            pending = bytearray()
            while delivered < MAX_PROBE_BYTES:
                if cancelled is not None and cancelled():
                    from core.runner import TaskCancelledError

                    raise TaskCancelledError()
                chunk = reader.stdout.read(4 * 1024 * 1024)
                if not chunk:
                    break
                pending += chunk
                while len(pending) >= WINDOW:
                    window = bytes(pending[:WINDOW])
                    del pending[:WINDOW]
                    target.write(window)
                    survey.feed(window)
                    delivered += len(window)
                for pid, found in survey.pids.items():
                    if pid not in first and found.first is not None:
                        first[pid] = found.first
                if len(first) == len(needed):
                    break
            if pending and len(first) < len(needed):
                target.write(bytes(pending[:len(pending) - len(pending) % M2TS_PACKET]))
    finally:
        kill_process_tree(reader)
        reader.wait()
        reader.stdout.close()
        reader.stderr.close()
        survey.close()
        shutil.rmtree(survey_dir, ignore_errors=True)
    try:
        if first:
            last_byte = max(spn for spn, _pts in first.values()) * M2TS_PACKET + M2TS_PACKET
            earliest = min(pts for _spn, pts in first.values())
            latest = max(pts for _spn, pts in first.values())
        else:
            last_byte, earliest, latest = 0, 0, 0
        probesize = min(MAX_PROBE_BYTES, max(5_000_000, last_byte + _BYTE_MARGIN))
        seconds = min(MAX_PROBE_SECONDS, (latest - earliest) / 90000 + _TIME_MARGIN_S)
        analyzeduration = max(5_000_000, int(seconds * 1_000_000))
        result = run_probe([
            ffprobe, "-v", "error", "-probesize", str(probesize), "-analyzeduration", str(analyzeduration),
            "-f", "mpegts", "-i", str(head), "-show_streams", "-of", "json",
        ], timeout=600)
        if result.returncode:
            raise RuntimeError(f"Sondage de la playlist Blu-ray impossible : {(result.stderr or '').strip()[-300:]}")
        streams = {}
        for raw in json.loads(result.stdout or "{}").get("streams", []):
            if isinstance(raw.get("index"), int):
                streams[raw["index"]] = ProbedStream(raw["index"], _pid(raw), str(raw.get("codec_type") or ""),
                                                     str(raw.get("codec_name") or ""), raw)
    finally:
        head.unlink(missing_ok=True)
    late = frozenset(index for index, stream in streams.items() if stream.pid in needed and stream.pid not in first)
    return HeadProbe(streams, probesize, analyzeduration, late)


def stream_groups(streams: dict[int, ProbedStream]) -> dict[int, tuple[int, frozenset[int] | None]]:
    """Index démultiplexé → (flux du PID, extensions) : un PID qui porte TrueHD et AC-3 donne deux flux séparés par
    leur extension (0x72 / 0x76) ; sinon un seul flux, toutes extensions (DTS-HD : cœur et extension ensemble)."""
    by_pid: dict[int, list[ProbedStream]] = {}
    for stream in streams.values():
        by_pid.setdefault(stream.pid, []).append(stream)
    groups: dict[int, tuple[int, frozenset[int] | None]] = {}
    for members in by_pid.values():
        if len(members) == 1:
            groups[members[0].index] = (0, None)
            continue
        for stream in members:
            if stream.codec_name == "truehd":
                groups[stream.index] = (0, frozenset({TRUEHD_EXTENSION}))
            elif stream.codec_name in ("ac3", "eac3"):
                groups[stream.index] = (1, frozenset({AC3_EXTENSION}))
            else:
                raise RuntimeError(f"PID 0x{stream.pid:04x} partagé par des flux non pris en charge")
    return groups
