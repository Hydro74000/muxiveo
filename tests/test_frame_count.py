"""tests/test_frame_count.py — Frame count fiable face aux statistiques Matroska périmées."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from core.frame_count import (
    ffprobe_packet_count,
    frame_count_is_plausible,
    reliable_frame_count,
    stream_duration_s,
)


def _completed(stdout: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


def _fake_tools(mediainfo: str, duration: str | None, fps: str, packets: str):
    def run(cmd, **_kwargs):
        if "--Inform=Video;%FrameCount%" in cmd:
            return _completed(mediainfo)
        if "-count_packets" in cmd:
            return _completed(packets)
        return _completed(json.dumps({"streams": [{"avg_frame_rate": fps}], "format": {"duration": duration}}))
    return run


def test_plausibility_only_tolerates_duration_rounding_and_unknowns():
    assert frame_count_is_plausible(288, 12.012, 24000 / 1001)
    assert frame_count_is_plausible(288, 12.020, 24000 / 1001)
    assert not frame_count_is_plausible(292, 12.012, 24000 / 1001)
    assert not frame_count_is_plausible(288, 4.212, 24000 / 1001)
    assert frame_count_is_plausible(288, None, 23.976)


def test_reliable_frame_count_keeps_consistent_mediainfo_value():
    with patch("core.frame_count.subprocess.run", side_effect=_fake_tools("288", "12.012", "24000/1001", "288")) as run:
        assert reliable_frame_count(Path("a.mkv"), mediainfo_bin="mi", ffprobe_bin="fp") == 288
    assert not any("-count_packets" in call.args[0] for call in run.call_args_list)


def test_reliable_frame_count_counts_packets_when_statistics_are_stale():
    logs: list[str] = []
    with patch("core.frame_count.subprocess.run", side_effect=_fake_tools("288", "4.212", "24000/1001", "98")):
        assert reliable_frame_count(Path("a.mkv"), mediainfo_bin="mi", ffprobe_bin="fp", log=logs.append) == 98
    assert logs and "périmées" in logs[0]


def test_raw_stream_estimate_without_duration_is_recounted():
    """Flux HEVC brut : sans durée, l'estimation mediainfo (parfois fausse) est remplacée par le comptage."""
    with patch("core.frame_count.subprocess.run", side_effect=_fake_tools("16", None, "24000/1001", "48")):
        assert reliable_frame_count(Path("film.hevc"), mediainfo_bin="mi", ffprobe_bin="fp") == 48


def test_display_mode_never_reads_whole_file():
    """``full_scan=False`` (panneau) : valeur invérifiable → None, sans comptage des paquets."""
    with patch("core.frame_count.subprocess.run", side_effect=_fake_tools("16", None, "24000/1001", "48")) as run:
        assert reliable_frame_count(Path("film.hevc"), mediainfo_bin="mi", ffprobe_bin="fp", full_scan=False) is None
    assert not any("-count_packets" in call.args[0] for call in run.call_args_list)
    with patch("core.frame_count.subprocess.run", side_effect=_fake_tools("288", "12.012", "24000/1001", "0")):
        assert reliable_frame_count(Path("a.mkv"), mediainfo_bin="mi", ffprobe_bin="fp", full_scan=False) == 288


@pytest.mark.parametrize("count,duration,fps,packets", [
    ("1000", "39.2", "25/1", "980"),  # petite coupe, moins de 3 %
    ("288", "11.8", "24/1", "283"),  # moins de six images
])
def test_small_cuts_do_not_reuse_stale_statistics(count, duration, fps, packets):
    with patch("core.frame_count.subprocess.run", side_effect=_fake_tools(count, duration, fps, packets)):
        assert reliable_frame_count(Path("cut.mkv"), mediainfo_bin="mi", ffprobe_bin="fp") == int(packets)


def test_video_duration_is_the_reference_when_audio_outlasts_video():
    """Piste audio plus longue que la vidéo : la durée conteneur ne borne que par le haut."""
    # Cas réel : vidéo 11 840,703 s, conteneur 11 855,829 s (audio +15 s), 283 893 trames.
    assert frame_count_is_plausible(283893, 11855.829, 24000 / 1001, video_duration_s=11840.703)
    assert not frame_count_is_plausible(283893, 11855.829, 24000 / 1001)
    # Coupe avec tags de piste recopiés tels quels : le compte dépasse le conteneur.
    assert not frame_count_is_plausible(1000, 39.2, 25.0, video_duration_s=40.0)
    # Tags NUMBER_OF_FRAMES périmés, DURATION réécrit par le muxer.
    assert not frame_count_is_plausible(1000, 39.2, 25.0, video_duration_s=39.2)


def test_stream_duration_reads_duration_field_then_matroska_tag():
    assert stream_duration_s({"duration": "12.5"}) == 12.5
    assert stream_duration_s({"tags": {"DURATION": "03:17:20.703000000"}}) == 11840.703
    assert stream_duration_s({"tags": {"DURATION-eng": "00:00:01.500000000"}}) == 1.5
    assert stream_duration_s({"duration": "N/A", "tags": {"DURATION": "bogus"}}) is None


def test_reliable_frame_count_trusts_video_duration_tag_without_counting():
    payload = json.dumps({
        "streams": [{"avg_frame_rate": "24000/1001", "tags": {"DURATION": "03:17:20.703000000"}}],
        "format": {"duration": "11855.829"},
    })

    def run(cmd, **_kwargs):
        if "--Inform=Video;%FrameCount%" in cmd:
            return _completed("283893")
        if "-count_packets" in cmd:
            raise AssertionError("comptage complet inattendu")
        return _completed(payload)

    with patch("core.frame_count.subprocess.run", side_effect=run):
        assert reliable_frame_count(Path("a.mkv"), mediainfo_bin="mi", ffprobe_bin="fp") == 283893


def test_packet_count_rejects_partial_stdout_when_ffprobe_fails():
    partial = subprocess.CompletedProcess([], 1, stdout="999\n", stderr="read error")
    with patch("core.frame_count.subprocess.run", return_value=partial):
        assert ffprobe_packet_count("ffprobe", Path("damaged.mkv")) is None


@pytest.mark.parametrize(("stdout", "count"), [("48\n\n48\n", 48), ("48\n47\n", None), ("48\nN/A\n", None)])
def test_packet_count_reads_a_transport_stream_listed_twice(stdout, count):
    """MPEG-TS : FFprobe liste le flux seul puis dans son programme."""
    with patch("core.frame_count.subprocess.run", return_value=_completed(stdout)):
        assert ffprobe_packet_count("ffprobe", Path("a.ts")) == count
