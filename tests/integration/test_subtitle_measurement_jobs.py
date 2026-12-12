"""Mesure faite sur un sous-titre appliquée par les jobs (lot A3) : répliques réellement muxées.

Donneur = audio + SRT + PGS, ``sync_subtitles: none`` ; mesure (simulée) à coupes sur le SRT : le SRT est recalé
(synchro propre), le PGS garde sa position (protégé, avertissement), l'audio ne bouge pas ; en conteneur (réécriture)
comme en physique, backends natif et FFmpeg ; même cas par le chemin avec profil (donneur sans audio) ; calibration
fournie : règle historique (synchro de la source).
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.jobs.errors import JobError
from core.jobs.options import CommonOptions
from core.jobs.remux_config import build_remux_config
from core.matroska.reader import MatroskaReader
from core.workflows.remux import RemuxWorkflow
from core.workflows.sync_calibration import SyncCalibration, SyncSegment

from ._synth import wait_task

pytestmark = [
    pytest.mark.skipif(not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")), reason="FFmpeg et ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

_SRT = ("1\n00:00:00,800 --> 00:00:01,600\nBonjour\n\n2\n00:00:02,200 --> 00:00:03,000\nAu revoir\n\n"
        "3\n00:00:04,000 --> 00:00:04,800\nFin\n")
#: Mesure simulée : +400 ms puis +100 ms à partir de 2 s (coupe de 300 ms).
CUTS = SyncCalibration((SyncSegment(0, 400), SyncSegment(2000, 100)))
#: Répliques attendues en sortie (début, durée) en secondes.
EXPECTED_SRT = [(1.2, 0.8), (2.4, 0.7), (4.1, 0.8)]  # 2,0–2,3 s de la source retirés par la coupe


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _sup(sets) -> bytes:
    out = bytearray()
    for time_ms, segments in sets:
        pts = time_ms * 90
        for item in segments:
            out += b"PG" + pts.to_bytes(4, "big") + pts.to_bytes(4, "big") + item
    return bytes(out)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    from tests._bluray_ts import erase, subtitle

    folder = tmp_path_factory.mktemp("subtitle-measurement")
    srt = folder / "donor.srt"
    srt.write_text(_SRT, encoding="utf-8")
    sup = folder / "donor.sup"
    sup.write_bytes(_sup([(600, subtitle(1)), (1200, erase())]))
    master = folder / "master.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=6", "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
            "-i", str(srt), "-map", "0:v", "-map", "1:a", "-map", "2:s", "-c:v", "ffv1", "-c:a", "flac",
            "-c:s", "srt", str(master))
    donor = folder / "donor.mkv"
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=880:duration=6", "-i", str(srt), "-copyts", "-i", str(sup),
            "-map", "0:a", "-map", "1:s", "-map", "2:s", "-c:a", "flac", "-c:s:0", "srt", "-c:s:1", "copy",
            str(donor))
    subtitles_only = folder / "donor_subs.mkv"
    # Vidéo seule (départ à 0) : aucune piste audio, la mesure automatique passe par les sous-titres.
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=6", "-i", str(srt), "-copyts", "-i", str(sup),
            "-map", "0:v", "-map", "1:s", "-map", "2:s", "-c:v", "ffv1", "-c:s:0", "srt", "-c:s:1", "copy",
            str(subtitles_only))
    return SimpleNamespace(master=master, donor=donor, subtitles_only=subtitles_only)


class _Logger:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def emit(self, level: str, message: str, **_fields: object) -> None:
        self.lines.append((level, message))


def _app_config(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(tool_ffmpeg="ffmpeg", tool_ffprobe="ffprobe", tool_mediainfo="/bin/false",
                           sync_cadence_auto_apply=True, sync_cadence_audio_method="auto", sync_quick_audio_check=True,
                           output_dir=tmp_path, work_dir=tmp_path / "work", app_data_dir=tmp_path / "data",
                           ensure_work_dir=lambda: tmp_path / "work", release_group_tag_enabled=False,
                           release_group_tag="", generate_nfo=False, tmdb_api_key="", tmdb_bearer_token="",
                           ffmpeg_threads=2, sync_rewrite_enabled=True, matroska_mux_backend="auto",
                           profiles_dir=tmp_path / "profiles")


def _run(config, backend: str, tmp_path: Path) -> Path:
    config.mux_backend = backend
    config.output = tmp_path / f"out-{backend}-{config.sync_mode}.mkv"
    config.work_dir = tmp_path / "work"
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True)
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    return config.output


def _cues(path: Path, codec: str) -> list[tuple[float, float]]:
    """Répliques de la **dernière** piste ``codec`` (celle du donneur, après celle du master)."""
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
                                      check=True, capture_output=True, text=True).stdout)
    index = [stream["index"] for stream in probe["streams"] if stream.get("codec_name") == codec][-1]
    packets = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", str(index), "-show_entries", "packet=pts_time,duration_time",
         "-of", "json", str(path)], check=True, capture_output=True, text=True).stdout)["packets"]
    return [(round(float(item["pts_time"]), 3), round(float(item.get("duration_time") or 0), 3)) for item in packets]


def _pgs_shown(path: Path, times_ms: tuple[int, ...]) -> list[bool]:
    from core.bluray_p7.pgs import Chronology, split_segments

    reader = MatroskaReader(path)
    number = next(track.number for track in reader.tracks() if track.codec_id == "S_HDMV/PGS")
    built = Chronology()
    for block in reader.blocks(track_numbers={number}):
        built.add(block.timestamp_ms, split_segments(block.payload), block.duration_ms)
    changes = built.finish()
    shown = []
    for time in times_ms:
        current = [change for change in changes if change.time <= time]
        shown.append(bool(current) and not current[-1].empty)
    return shown


def _assert_output(path: Path) -> None:
    assert _cues(path, "subrip") == EXPECTED_SRT
    assert _pgs_shown(path, (599, 600, 1199, 1200)) == [False, True, True, False]  # position conservée


@pytest.mark.parametrize("sync_mode", ["container", "physical"])
@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_job_measured_on_subtitle_moves_text_subtitles_only(media, tmp_path, monkeypatch, sync_mode, backend):
    monkeypatch.setattr("core.jobs.source_sync.measure_pair", lambda *a, **k: CUTS)
    logger = _Logger()
    job = {"version": 1, "output": str(tmp_path / "out.mkv"), "sync_subtitles": "none", "sync_mode": sync_mode,
           "sources": [{"path": str(media.master)},
                       {"path": str(media.donor), "sync": {"reference": 0, "type": "subtitle", "track": "s:0"}}]}
    config = build_remux_config(job, _app_config(tmp_path), CommonOptions(mediainfo="/bin/false"),  # type: ignore[arg-type]
                                logger)  # type: ignore[arg-type]
    audio, srt, pgs = config.sources[1].tracks
    assert config.sync_mode == sync_mode and "1" not in config.sync_calibrations
    assert audio.time_shift_ms == 0 and audio.sync_calibration is None and not audio.sync_own
    assert srt.sync_own == "user" and pgs.sync_own == "protected"
    assert any(level == "warning" and "non recalé" in message for level, message in logger.lines)
    _assert_output(_run(config, backend, tmp_path))


def test_profile_auto_sync_measured_on_subtitle(media, tmp_path, monkeypatch):
    from core.jobs.profile import build_profile_remux_config

    monkeypatch.setattr("core.jobs.dynamic_sync.measure_pair", lambda *a, **k: CUTS)
    profile = {"version": 1, "kind": "decision-profile", "name": "Mesure", "rules": []}
    config, _report = build_profile_remux_config(
        profile, cli_inputs=[str(media.master), str(media.subtitles_only)], cli_output=str(tmp_path / "out.mkv"),
        config=_app_config(tmp_path), options=CommonOptions(mediainfo="/bin/false", auto_sync=True,  # type: ignore[arg-type]
                                                            sync_subtitles="none", sync_mode="container"),
        logger=_Logger(),  # type: ignore[arg-type]
    )
    _video, srt, pgs = config.sources[1].tracks
    assert srt.sync_own == "user" and pgs.sync_own == "protected" and not config.sync_calibrations
    _assert_output(_run(config, "native", tmp_path))


def test_given_calibration_keeps_the_donor_rule(media, tmp_path):
    job = {"version": 1, "output": str(tmp_path / "out.mkv"), "sync_subtitles": "none", "sync_mode": "physical",
           "sources": [{"path": str(media.master)},
                       {"path": str(media.donor), "sync": {"reference": 0, "type": "subtitle",
                                                           "calibration": CUTS.to_dict()}}]}
    config = build_remux_config(job, _app_config(tmp_path), CommonOptions(mediainfo="/bin/false"),  # type: ignore[arg-type]
                                _Logger())  # type: ignore[arg-type]
    audio, srt, pgs = config.sources[1].tracks
    # Fournie : synchro de la source (audio), sous-titres hors miroir inchangés, aucune synchro propre.
    assert SyncCalibration.from_dict(config.sync_calibrations["1"]).segments == CUTS.segments
    assert not srt.sync_own and not pgs.sync_own and srt.sync_calibration is None
    output = _run(config, "native", tmp_path)
    assert _cues(output, "subrip") == [(0.8, 0.8), (2.2, 0.8), (4.0, 0.8)]
    with pytest.raises(JobError, match="coupures"):
        build_remux_config({**job, "sync_mode": "container"}, _app_config(tmp_path),  # type: ignore[arg-type]
                           CommonOptions(mediainfo="/bin/false"), _Logger())  # type: ignore[arg-type]
