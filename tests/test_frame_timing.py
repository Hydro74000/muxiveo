"""Régularité de la cadence : statistiques trompeuses, trous, cadence variable (core.workflows.encode.runtime.frame_timing)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from core.workflows.encode import EncodeWorkflow
from core.workflows.encode.runtime import frame_timing as ft

RATE = 24000 / 1001


def _stream(seconds: float, frames: int, *, stats_s: float | None = None) -> dict:
    """Flux Matroska ; ``stats_s`` : durée du fichier d'où viennent les statistiques (défaut : la sienne)."""
    size = 10_000_000
    return {"index": 0, "codec_type": "video", "r_frame_rate": "24000/1001", "avg_frame_rate": "24000/1001",
            "tags": {"DURATION": f"00:{int(seconds // 60):02d}:{seconds % 60:012.9f}", "NUMBER_OF_FRAMES": str(frames),
                     "NUMBER_OF_BYTES": str(size), "BPS": str(round(size * 8 / (stats_s or seconds)))}}


def _packets(monkeypatch, times: list[float]) -> list[list[str]]:
    commands: list[list[str]] = []

    def run(command, **_kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stderr="", stdout=json.dumps(
            {"packets": [{"pts_time": f"{time:.3f}"} for time in times]}))

    monkeypatch.setattr(ft, "run_detection", run)
    return commands


def test_missing_frames_come_from_measured_counts_only():
    film = Path("film.mkv")
    assert not ft.frames_are_missing(_stream(100.0, round(100 * RATE)), round(100 * RATE))
    assert ft.frames_are_missing(_stream(101.0, round(100 * RATE)), round(100 * RATE))  # trou d'une seconde
    assert not ft.frames_are_missing(_stream(100.0, round(100 * RATE) - 4), round(100 * RATE) - 4)  # fin de coupe
    assert ft.frame_count_is_measured(film, _stream(100.0, 2398))
    assert not ft.frame_count_is_measured(film, _stream(100.0, 176448, stats_s=7359.0))  # recopiées par FFmpeg
    assert not ft.frame_count_is_measured(film, {"tags": {"DURATION": "00:01:40.000000000"}})
    assert ft.frame_count_is_measured(Path("film.mp4"), {})


@pytest.mark.parametrize(("gap", "regular"), [(0.0, True), (0.334, False)])
def test_sampled_timestamps_ignore_rounding_and_reordering(monkeypatch, gap, regular):
    times = [round(rank / RATE, 3) + (gap if rank >= 40 else 0.0) for rank in range(ft._WINDOW_PACKETS)]
    # Ordre de décodage : la fenêtre s'arrête avant des images B d'affichage antérieur.
    times[-1] += 0.125
    _packets(monkeypatch, times[::-1])
    assert ft.sampled_cadence_is_regular("ffprobe", Path("film.mkv"), _stream(10.0, 240)) is regular


def test_every_timestamp_of_a_short_clip_is_read(monkeypatch):
    """Trou d'une seconde après la première fenêtre : vu, l'extrait tient en entier dans le relevé."""
    times = [rank / RATE + (1.0 if rank >= 143 else 0.0) for rank in range(190)]
    commands = _packets(monkeypatch, times)
    assert ft.sampled_cadence_is_regular("ffprobe", Path("coupe.mkv"), _stream(9.0, 190), duration_s=9.0) is False
    assert "-read_intervals" not in commands[0]


def test_long_films_are_sampled_in_three_places(monkeypatch):
    commands = _packets(monkeypatch, [])
    assert ft.sampled_cadence_is_regular("ffprobe", Path("film.mkv"), _stream(10.0, 240), duration_s=7200) is None
    assert commands[0][commands[0].index("-read_intervals") + 1] == "%+#120,2400.000%+#120,4800.000%+#120"


def test_vfr_announced_by_mediainfo_is_checked_on_real_timestamps(monkeypatch, tmp_path, qt_app):
    """Fichier coupé par FFmpeg : MediaInfo annonce « VFR 18235 i/s » d'après les statistiques du film entier."""
    _ = qt_app
    source = tmp_path / "coupe.mkv"
    source.touch()
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", generate_nfo=False)
    payload = {"streams": [_stream(9.676, 176448, stats_s=7359.0)]}
    monkeypatch.setattr(workflow, "_ffprobe_streams_payload", lambda *_a, **_k: payload)
    monkeypatch.setattr(workflow, "_load_mediainfo_video_track",
                        lambda *_a: {"FrameRate_Mode": "VFR", "FrameCount": "176448"})
    commands = _packets(monkeypatch, [rank / RATE for rank in range(ft._WINDOW_PACKETS)])
    assert not workflow._stream_is_vfr(source, 0) and not workflow._stream_is_vfr(source, 0)
    assert len(commands) == 1  # relevé gardé pour le fichier
