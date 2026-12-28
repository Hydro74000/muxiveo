"""Origine commune, pré-roll et cycle de vie des sondes audio du runtime."""
import threading
import time
from pathlib import Path

import pytest

from core.runner import TaskCancelledError
from core.workflows.common.audio_timestamps import (
    adjust_input_seek, adjust_input_timestamp, common_timestamp_origin, offset_seek_corrections, preroll_input_offset,
    probe_timestamp_payload,
)
from core.workflows.common.sync_rewrite import SyncRewriteService
from core.workflows.physical_sync import preparation_commands
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
from tests.test_probe_lifecycle import _fake_tool


@pytest.mark.parametrize("start,padding,rate,expected", [
    ("602.834667", 0, 48000, 602.834667),
    ("-0.005", 256, 48000, 0),
    ("-0.021", 1024, 48000, 0),
    ("0.5", 256, 48000, 0.5),
    ("-2.0", 256, 48000, -2),
    ("N/A", 0, 48000, 0),
    ("nan", 0, 0, 0),
])
def test_common_origin_distinguishes_container_and_codec_delay(start, padding, rate, expected):
    payload = {"format": {"start_time": start}, "streams": [
        {"codec_type": "video", "start_time": "0.5"},
        {"codec_type": "audio", "start_time": "0.625", "initial_padding": padding, "sample_rate": rate},
    ]}
    assert common_timestamp_origin(payload) == expected
    raw = 0 if start in {"N/A", "nan"} else float(start)
    assert preroll_input_offset(payload) == pytest.approx(raw - expected)


def test_input_correction_composes_offsets_without_touching_other_inputs():
    cmd = ["ffmpeg", "-itsoffset", "0.25", "-f", "matroska", "-i", "one.mkv",
           "-i", "two.ts", "-i", "three.mkv"]
    adjust_input_timestamp(cmd, 0, -0.005)
    adjust_input_timestamp(cmd, 2, -0.021)
    assert cmd == ["ffmpeg", "-itsoffset", "0.245000000", "-f", "matroska", "-i", "one.mkv",
                   "-i", "two.ts", "-itsoffset", "-0.021000000", "-i", "three.mkv"]


@pytest.mark.parametrize("faulty", [False, True])
def test_seek_of_an_advanced_transport_stream_track_counts_from_its_own_start(monkeypatch, faulty):
    """TS : recherche complétée de l'écart du flux au format ; FFmpeg 6.0 → 7.1.5 (qui retire max(recherche relative,
    départ du flux)) : avance rendue par ``-itsoffset``. Flux au départ du format, Matroska : rien à corriger ; flux
    antérieur au format : lu en négatif (8.0+), origine reculée (6.0 → 7.1.5)."""
    payloads = {
        "a.m2ts": {"format": {"start_time": "1.44", "format_name": "mpegts"},
                   "streams": [{"index": 0, "start_time": "1.44"}, {"index": 3, "start_time": "3.44"},
                               {"index": 4, "start_time": "-0.06"}]},
        "b.mkv": {"format": {"start_time": "0", "format_name": "matroska,webm"},
                  "streams": [{"index": 0, "start_time": "0"}, {"index": 1, "start_time": "2"}]},
    }
    probed = []
    monkeypatch.setattr("core.workflows.common.audio_timestamps.probe_origin_payload",
                        lambda source, ffprobe, cancel_cb=None: probed.append(source.name) or payloads[source.name])
    monkeypatch.setattr("core.workflows.common.ffmpeg_runtime.ffmpeg_origin_follows_retained_streams",
                        lambda _ffmpeg: faulty)
    corrections = offset_seek_corrections([("a.m2ts", 3, -250), ("a.m2ts", 0, -250), ("a.m2ts", 4, -250),
                                           ("b.mkv", 1, -250)], ffmpeg="ffmpeg", ffprobe="ffprobe")
    expected = {(Path("a.m2ts"), 3, -250): (2.0, -0.25 if faulty else 0.0)}
    if faulty:  # origine reculée au départ du flux : recherche négative, avance rendue par -itsoffset
        expected[(Path("a.m2ts"), 4, -250)] = (-1.5, -0.25)
    assert corrections == {key: pytest.approx(value) for key, value in expected.items()}
    assert probed == ["a.m2ts", "b.mkv"]
    cmd = ["ffmpeg", "-i", "a.m2ts", "-ss", "0.250", "-i", "a.m2ts", "-itsoffset", "-0.250", "-i", "a.m2ts"]
    adjust_input_seek(cmd, 1, corrections[(Path("a.m2ts"), 3, -250)])
    adjust_input_seek(cmd, 2, (2.0, -0.25))
    assert cmd == ["ffmpeg", "-i", "a.m2ts", "-ss", "2.250000",
                   *(["-itsoffset", "-0.250000000"] if faulty else []), "-i", "a.m2ts",
                   "-itsoffset", "-0.250", "-i", "a.m2ts"]


@pytest.mark.parametrize("kind", ["source", "artifact"])
def test_cancellation_stops_the_timestamp_probe(tmp_path, kind):
    tool = _fake_tool(tmp_path, "silent-ffprobe", "import time; time.sleep(30)\n")
    media = tmp_path / "source.mkv"
    media.write_bytes(b"placeholder")
    cancelled = threading.Event()
    timer = threading.Timer(0.2, cancelled.set)
    started = time.monotonic()
    timer.start()
    try:
        with pytest.raises(TaskCancelledError):
            if kind == "source":
                SyncRewriteService(ffmpeg_bin="ffmpeg", ffprobe_bin=tool)._probe_stream(media, 1, cancel_cb=cancelled.is_set)
            else:
                probe_timestamp_payload(media, tool, cancel_cb=cancelled.is_set)
        assert time.monotonic() - started < 5
    finally:
        timer.cancel()


def test_physical_preview_never_probes_or_executes(tmp_path, monkeypatch):
    def no_process(*_args, **_kwargs):
        pytest.fail("Un aperçu ne doit lancer aucun outil")

    monkeypatch.setattr("subprocess.Popen", no_process)
    monkeypatch.setattr("subprocess.run", no_process)
    track = TrackEntry(1, "audio", "AC3", "", "fra", "", time_shift_ms=125)
    config = RemuxConfig([SourceInput(tmp_path / "source.ts", 0, [track])], tmp_path / "out.mkv",
                         [(0, 1)], sync_mode="physical")
    commands = preparation_commands(config, tmp_path, "ffmpeg")
    assert len(commands) == 1


def test_physical_normalization_keeps_the_bluray_playlist_input(tmp_path):
    from tests.test_bluray import _make_bluray_tree
    root, playlist = _make_bluray_tree(tmp_path, playlist_id=12)
    track = TrackEntry(1, "audio", "AC3", "", "fra", "", time_shift_ms=125)
    config = RemuxConfig([SourceInput(playlist, 0, [track])], tmp_path / "out.mkv", [(0, 1)], sync_mode="physical")
    _, _, command, _ = preparation_commands(config, tmp_path, "ffmpeg", audio_origins={(playlist, 1): 600})[0]
    assert command[command.index("-i")+1] == f"bluray:{root}"
    assert command[command.index("-playlist")+1] == "12"
    assert command[command.index("-itsoffset")+1] == "-600.000000000"
    assert command.index("-itsoffset") < command.index("-i")
