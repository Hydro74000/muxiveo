"""Sondage adaptatif (E2) : tête des octets livrés par libbluray, jusqu'au premier contenu de chaque flux A/V.

Le lecteur de la passe (même commande ``bluray:``) livre la tête de la playlist ; le relevé indépendant y repère,
pour chaque **flux démultiplexé** à caractériser (un PID TrueHD + AC-3 en porte deux, séparés par leur extension),
le premier PES livré utile ; les sous-titres n'ont aucun paramètre exigé par le muxage, une piste tardive (forcés) ou
vide ne prolonge donc pas le sondage ; la lecture continue ensuite d'une marge
réelle en octets et en temps, bornée en mémoire et en durée. FFprobe analyse ces mêmes octets avec un sondage
fixé sur ce qui a été lu : index démultiplexés, signatures et paramètres exigés par le muxage.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Callable

from core.bluray_p7.clip import M2TS_PACKET, EligibleClip
from core.bluray_p7.relay import (
    Diagnostics, cancel_event, close_process, drain_stderr, reader_command, start_process,
)
from core.bluray_p7.survey import WINDOW, StreamSurvey
from core.subprocess_utils import ProbeCancelledError, kill_process_tree, run_probe

#: Bornes du sondage (mémoire : un sondage garde ses paquets, ≈ sa taille en RAM).
MAX_PROBE_BYTES = 1 << 30
MAX_PROBE_SECONDS = 120.0
_BYTE_MARGIN = 32 * 1024 * 1024
_TIME_MARGIN_90K = 2 * 90000
#: Extensions d'identifiant de flux d'un PID TrueHD + AC-3 (HDMV) : TrueHD 0x72, AC-3 0x76.
TRUEHD_EXTENSION, AC3_EXTENSION = 0x72, 0x76


@dataclass(frozen=True)
class ProbedStream:
    index: int
    pid: int
    codec_type: str
    codec_name: str
    raw: dict
    group: int = 0

    @property
    def signature(self) -> tuple:
        """Signature de flux : PID, flux du PID (extension), codec et paramètres qui fixent son muxage."""
        raw = self.raw
        if self.codec_type == "audio":
            return (self.pid, self.group, self.codec_name, raw.get("sample_rate"), raw.get("channels"),
                    raw.get("channel_layout"), raw.get("bits_per_raw_sample"))
        if self.codec_type == "video":
            return (self.pid, self.group, self.codec_name, raw.get("width"), raw.get("height"),
                    raw.get("r_frame_rate"))
        return (self.pid, self.group, self.codec_name)

    def characterized(self) -> bool:
        """Paramètres exigés par le muxage présents (audio : fréquence, canaux, disposition ; sous-titres : aucun)."""
        raw = self.raw
        if self.codec_type == "audio":
            return bool(int(raw.get("sample_rate") or 0) and int(raw.get("channels") or 0)
                        and raw.get("channel_layout") not in (None, "", "unknown"))
        return True


@dataclass(frozen=True)
class HeadProbe:
    streams: dict[int, ProbedStream]
    probesize: int
    analyzeduration_us: int
    late: frozenset[int]  # index audio / vidéo sans premier contenu utile dans la borne
    firsts: dict[int, int]  # index audio / vidéo → premier PTS livré (90 kHz)


def _pid(stream: dict) -> int:
    try:
        return int(str(stream.get("id")), 0)
    except ValueError:
        return -1


def stream_groups(streams: dict[int, ProbedStream] | dict[int, dict]) -> dict[int, tuple[int, frozenset[int] | None]]:
    """Index démultiplexé → (flux du PID, extensions) : un PID qui porte TrueHD et AC-3 donne deux flux séparés par
    leur extension (0x72 / 0x76) ; sinon un seul flux, toutes extensions (DTS-HD : cœur et extension ensemble)."""
    by_pid: dict[int, list[tuple[int, str]]] = {}
    for index, stream in streams.items():
        pid = stream.pid if isinstance(stream, ProbedStream) else _pid(stream)
        codec = stream.codec_name if isinstance(stream, ProbedStream) else str(stream.get("codec_name") or "")
        by_pid.setdefault(pid, []).append((index, codec))
    groups: dict[int, tuple[int, frozenset[int] | None]] = {}
    for pid, members in by_pid.items():
        if len(members) == 1:
            groups[members[0][0]] = (0, None)
            continue
        for index, codec in members:
            if codec == "truehd":
                groups[index] = (0, frozenset({TRUEHD_EXTENSION}))
            elif codec in ("ac3", "eac3"):
                groups[index] = (1, frozenset({AC3_EXTENSION}))
            else:
                raise RuntimeError(f"PID 0x{pid:04x} partagé par des flux non pris en charge")
    return groups


def pid_groups(groups: dict[int, tuple[int, frozenset[int] | None]], pids: dict[int, int]
               ) -> dict[int, dict[int, int]]:
    """PID → extension → flux, pour le relevé (seuls les PID partagés)."""
    found: dict[int, dict[int, int]] = {}
    for index, (group, extensions) in groups.items():
        if extensions is not None and index in pids:
            for extension in extensions:
                found.setdefault(pids[index], {})[extension] = group
    return found


def probe_head(
    clip: EligibleClip, work_dir: Path, *, ffmpeg: str, ffprobe: str, needed: dict[int, dict],
    program: dict[int, dict] | None = None, cancelled: Callable[[], bool] | None = None,
) -> HeadProbe:
    """Tête livrée jusqu'au premier contenu utile de chaque flux de ``needed`` (index démultiplexé → flux de
    l'inventaire ``bluray:`` : ``id``, ``codec_type``, ``codec_name``), puis une marge, sondée par FFprobe.

    Un flux sans contenu utile dans la borne (octets, et 120 s après le plus précoce des premiers contenus) reste
    non caractérisé (``late``) : sa décision revient à l'appelant (inventaire : marqué ; préparation : refus
    « retirer la piste »). ``program`` : tous les flux de la playlist (carte des extensions d'un PID partagé, même
    quand un seul de ses flux est demandé).
    """
    from core.runner import TaskCancelledError

    head = work_dir / "head.m2ts"
    survey_dir = work_dir / "head-survey"
    survey_dir.mkdir(exist_ok=True)
    everything = program or needed
    needed = {index: stream for index, stream in needed.items() if stream.get("codec_type") in ("video", "audio")}
    groups = stream_groups(everything)
    pids = {index: _pid(stream) for index, stream in everything.items()}
    kinds: dict[int, str] = {}
    for index, stream in needed.items():
        kinds[pids[index]] = str(stream["codec_type"])
    survey = StreamSurvey(survey_dir, kinds, groups=pid_groups(groups, pids))
    pids = {index: pids[index] for index in needed}
    wanted = {index: (pids[index], groups[index][0]) for index in needed}
    reader = start_process(reader_command(ffmpeg, clip), stdout=subprocess.PIPE)
    diagnostics = Diagnostics()
    drain = drain_stderr(reader, diagnostics)
    stop = threading.Event()

    def watch() -> None:
        while not stop.wait(0.1):
            if (cancelled is not None and cancelled()) or survey.failed.is_set():
                kill_process_tree(reader, timeout=0.2)
                return

    watcher = threading.Thread(target=watch, name="bluray-head-watch", daemon=True)
    watcher.start()
    delivered = 0
    found: dict[int, tuple[int, int]] = {}
    margin_from: tuple[int, int] | None = None
    assert reader.stdout is not None
    primary: BaseException | None = None
    try:
        with head.open("wb") as target:
            pending = bytearray()
            while delivered < MAX_PROBE_BYTES:
                chunk = reader.stdout.read(4 * 1024 * 1024)
                if not chunk:
                    break
                pending += chunk
                while len(pending) >= WINDOW and delivered < MAX_PROBE_BYTES:
                    window = bytes(pending[:WINDOW])
                    del pending[:WINDOW]
                    target.write(window)
                    survey.feed(window)
                    delivered += len(window)
                for index, (pid, group) in wanted.items():
                    first = survey.pids[pid].firsts.get(group)
                    if index not in found and first is not None:
                        found[index] = first
                starts = [pts for survey_pid in survey.pids.values() for _spn, pts in survey_pid.firsts.values()]
                latest = max((survey_pid.last_pts for survey_pid in survey.pids.values()), default=-1)
                # Marge : un premier PES commencé dans la borne doit pouvoir finir de s'assembler.
                if starts and latest >= 0 and latest - min(starts) > (MAX_PROBE_SECONDS + 5) * 90000:
                    break
                if len(found) == len(wanted):
                    if margin_from is None:
                        margin_from = (delivered, max(pts for _spn, pts in found.values()))
                    if delivered - margin_from[0] >= _BYTE_MARGIN and latest - margin_from[1] >= _TIME_MARGIN_90K:
                        break
            if pending and delivered < MAX_PROBE_BYTES:
                tail = bytes(pending[:len(pending) - len(pending) % M2TS_PACKET])
                target.write(tail)
                delivered += len(tail)
    except BaseException as exc:
        primary = exc
        raise
    finally:
        stop.set()
        kill_process_tree(reader)
        reader.wait()
        watcher.join()
        drain.join()
        close_process(reader)
        try:
            survey.close()
        except BaseException:
            if primary is None:  # sinon l'erreur de la lecture, première en date, reste celle rendue
                raise
        finally:
            shutil.rmtree(survey_dir, ignore_errors=True)
    if cancelled is not None and cancelled():
        head.unlink(missing_ok=True)
        raise TaskCancelledError()
    for index, (pid, group) in wanted.items():
        if index not in found and group in survey.pids[pid].firsts:
            found[index] = survey.pids[pid].firsts[group]  # PES terminé à la fermeture du relevé
    if found:
        # Borne en temps sur le premier contenu de chaque flux (une fenêtre peut la franchir).
        earliest = min(pts for _spn, pts in found.values())
        found = {index: first for index, first in found.items() if first[1] - earliest <= MAX_PROBE_SECONDS * 90000}
    try:
        starts = [pts for _spn, pts in found.values()]
        seconds = min(MAX_PROBE_SECONDS, (max(starts) - min(starts)) / 90000 + 2.0) if starts else 5.0
        probesize = max(5_000_000, delivered)
        analyzeduration = max(5_000_000, int(seconds * 1_000_000))
        try:
            with cancel_event(cancelled) as event:
                result = run_probe([
                    ffprobe, "-v", "error", "-probesize", str(probesize), "-analyzeduration", str(analyzeduration),
                    "-f", "mpegts", "-i", str(head), "-show_streams", "-of", "json",
                ], timeout=600, cancel_event=event)
        except ProbeCancelledError as exc:
            raise TaskCancelledError() from exc
        if result.returncode:
            raise RuntimeError(f"Sondage de la playlist Blu-ray impossible : {(result.stderr or '').strip()[-300:]}")
        listed = {raw["index"]: raw for raw in json.loads(result.stdout or "{}").get("streams", [])
                  if isinstance(raw.get("index"), int)}
        probed_groups = stream_groups(listed)
        streams = {index: ProbedStream(index, _pid(raw), str(raw.get("codec_type") or ""),
                                       str(raw.get("codec_name") or ""), raw, probed_groups[index][0])
                   for index, raw in listed.items()}
    finally:
        head.unlink(missing_ok=True)
    late = frozenset(index for index in needed if index not in found)
    return HeadProbe(streams, probesize, analyzeduration, late, {index: first[1] for index, first in found.items()})
