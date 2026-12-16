"""Sous-titres image calibrés (coupes, silence) réécrits en mode container : remux FFmpeg et natif, images relues
dans le MKV final aux instants projetés, départ tardif compris."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from core.inspector import FileInspector
from core.matroska.reader import MatroskaReader
from core.subtitles import pgs, vobsub
from core.workflows.remux import RemuxWorkflow
from core.workflows.remux_models import RemuxConfig, SourceInput, tracks_from_file_info
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests.test_subtitles_pgs import clear, show, sup
from tests.test_subtitles_vobsub import PRIVATE, shown
from tests.test_subtitles_vobsub import _mkv as vobsub_mks

from ._synth import wait_task

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                       reason="ffmpeg/ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

SILENCE = SyncCalibration((SyncSegment(0, 0), SyncSegment(2_000, 3_000)))  # 3 s de silence ajoutées à 2 s


def _assert_times(states, expected, codec: str) -> None:
    """Instants relus face aux attendus : 1 ms (PGS), une unité SPU (VobSub, arrêt arrondi au-dessous)."""
    tolerance = 1 if codec == "pgs" else 12
    assert len(states) == len(expected), (states, expected)
    for (got_start, got_end, _key), (want_start, want_end) in zip(states, expected):
        assert got_end is not None and abs(got_start - want_start) <= tolerance, (got_start, want_start)
        assert abs(got_end - want_end) <= tolerance, (got_end, want_end)


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _source(tmp_path: Path, codec: str, first_s: float) -> Path:
    """Vidéo FFV1 + sous-titre image : une image de ``first_s`` à ``first_s`` + 2 s (instants gardés)."""
    subtitle = tmp_path / ("in.sup" if codec == "pgs" else "in.mks")
    if codec == "pgs":
        subtitle.write_bytes(sup((first_s, show()), (first_s + 2, clear())))
    else:
        vobsub_mks(subtitle, [(round(first_s * 1000), None, shown(176))])  # 176 unités ≈ 2,003 s
    source = tmp_path / f"{codec}.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-copyts", "-i", str(subtitle),
            "-map", "0:v", "-map", "1:s", "-c:v", "ffv1", "-c:s", "copy", str(source))
    return source


def _remux(tmp_path: Path, source: Path, backend: str, sync_mode: str = "container",
           calibration: SyncCalibration = SILENCE) -> Path:
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="src")
    output = tmp_path / f"out_{backend}_{sync_mode}.mkv"
    config = RemuxConfig(sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
                         track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
                         mux_backend=backend, work_dir=tmp_path / f"work_{backend}_{sync_mode}",
                         sync_mode=sync_mode, sync_calibrations={"0": calibration.to_dict()})
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True)
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    return output


def _states(path: Path, codec: str, *, decoded: bool = False) -> list[tuple[int, int | None, str]]:
    """Images de la piste de sous-titres du MKV, relues par B2 / B3 avec la CodecPrivate écrite dans le fichier
    (instants en ms) ; ``decoded`` : TrackEntry sans ContentEncodings ni DefaultDuration exigée."""
    from core.matroska.content_encoding import track_encodings

    reader = MatroskaReader(path)
    track = next(item for item in reader.tracks() if item.codec_id in {"S_HDMV/PGS", "S_VOBSUB"})
    encodings = track_encodings(track)
    if decoded:
        assert not encodings and track.default_duration_ns == 0
    blocks = [(block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000,
               block.duration_ns if block.duration_ns is not None else (
                   None if block.duration_ms is None else block.duration_ms * 1_000_000),
               bytes(encodings.decode_frame(block.payload)))
              for block in reader.blocks(track_numbers={track.number})]
    private = encodings.decode_private(track.codec_private) if track.codec_private else b""
    read = pgs.track_from_blocks(blocks) if codec == "pgs" else vobsub.track_from_blocks(blocks, private)
    return [(round(state.start_ns / 1e6), None if state.end_ns is None else round(state.end_ns / 1e6), state.key)
            for state in read.states]


@pytest.mark.parametrize("codec", ["pgs", "vobsub"])
@pytest.mark.parametrize("first_s", [1.0, 300.0])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("sync_mode", ["container", "physical"])
def test_a_calibrated_bitmap_track_is_rewritten_at_its_projected_instants(tmp_path, codec, first_s, backend,
                                                                          sync_mode) -> None:
    source = _source(tmp_path, codec, first_s)
    ((start, end, key),) = _states(source, codec)
    output = _remux(tmp_path, source, backend, sync_mode)
    states = _states(output, codec, decoded=True)
    if first_s < 2:  # image coupée par le silence : [1 s, 2 s) puis [5 s, 6 s)
        expected = [(1000, 2000), (5000, 3000 + end)]
    else:  # après le silence : déplacée de 3 s, départ tardif conservé
        expected = [(start + 3000, end + 3000)]
    _assert_times(states, expected, codec)
    assert {item[2] for item in states} == {key}


@pytest.mark.parametrize("codec", ["pgs", "vobsub"])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_a_calibrated_bitmap_track_is_rewritten_by_the_encode_routes(tmp_path, qt_app, codec, backend) -> None:
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.encode import EncodeConfig, EncodeWorkflow, VideoEncodeSettings

    source = _source(tmp_path, codec, 1.0)
    ((_start, end, key),) = _states(source, codec)
    config = EncodeConfig(
        source=source, output=tmp_path / f"encode_{backend}.mkv", work_dir=tmp_path / f"encode_work_{backend}",
        video=VideoEncodeSettings(codec="copy"), audio_tracks=[], copy_subtitles=False,
        subtitle_tracks=[(source, 1)], keep_chapters=False, mux_backend=backend,
        track_time_offsets=[TrackOffset("subtitle", source, 1, calibration=SILENCE.to_dict())])
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", sync_rewrite_enabled=True, generate_nfo=False)
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    states = _states(config.output, codec)
    assert len(states) == 2 and {item[2] for item in states} == {key}
    for (got_start, got_end, _key), (want_start, want_end) in zip(states, [(1000, 2000), (5000, 3000 + end)]):
        assert got_end is not None and abs(got_start - want_start) <= 12 and abs(got_end - want_end) <= 12


@pytest.mark.parametrize("codec", ["pgs", "vobsub"])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_a_constant_bitmap_shift_in_physical_mode_is_placed_by_every_backend(tmp_path, codec, backend) -> None:
    """Décalage constant en mode physique : assemblage natif d'un PGS (décalage d'assemblage), sinon images
    recalées (FFmpeg, qui perdait l'image chevauchant zéro, et VobSub) ; mêmes instants partout."""
    source = _source(tmp_path, codec, 1.0)
    ((start, end, key),) = _states(source, codec)
    output = _remux(tmp_path, source, backend, "physical", SyncCalibration.linear(2_500))
    ((got_start, got_end, got_key),) = _states(output, codec)
    assert got_key == key and abs(got_start - start - 2500) <= 1 and abs(got_end - end - 2500) <= 12


@pytest.mark.parametrize("codec", ["pgs", "vobsub"])
def test_shift_subs_writes_the_bitmap_track_of_a_media_as_mks(tmp_path, codec) -> None:
    import json

    from cli.logging import Logger
    from cli.parser import build_parser
    from core.config import AppConfig

    source = _source(tmp_path, codec, 1.0)
    ((_start, end, key),) = _states(source, codec)
    calibration = tmp_path / "calib.json"
    calibration.write_text(json.dumps(SILENCE.to_dict()))
    output = tmp_path / "shifted.mks"
    args = build_parser().parse_args(["shift-subs", "-i", str(source), "--stream", "0:s:0", "-o", str(output),
                                      "--calibration", str(calibration)])
    assert args.func(args, AppConfig(), Logger(fmt="text")) == 0
    states = _states(output, codec)
    assert {item[2] for item in states} == {key} and len(states) == 2
    for (got_start, got_end, _key), (want_start, want_end) in zip(states, [(1000, 2000), (5000, 3000 + end)]):
        assert got_end is not None and abs(got_start - want_start) <= 12 and abs(got_end - want_end) <= 12


CADENCE = SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=__import__(
    "core.workflows.cadence", fromlist=["CadenceMismatch"]).CadenceMismatch(
    __import__("core.workflows.cadence", fromlist=["CadenceType"]).CadenceType.CUSTOM, 24.0, 30.0, 0.8))


@pytest.mark.parametrize("codec", ["pgs", "vobsub"])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("sync_mode", ["container", "physical"])
def test_a_cadence_stretches_the_bitmap_track_on_every_remux_route(tmp_path, codec, backend, sync_mode) -> None:
    source = _source(tmp_path, codec, 2.4)
    ((start, end, key),) = _states(source, codec)
    states = _states(_remux(tmp_path, source, backend, sync_mode, CADENCE), codec, decoded=True)
    assert {item[2] for item in states} == {key}
    _assert_times(states, [(round(start * 1.25), round(end * 1.25))], codec)


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("sync_mode", ["container", "physical"])
def test_a_text_and_an_image_track_of_one_source_get_the_same_times(tmp_path, backend, sync_mode) -> None:
    srt = tmp_path / "in.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:03,000\nBonjour\n", encoding="utf-8")
    sup_path = tmp_path / "in.sup"
    sup_path.write_bytes(sup((1.0, show()), (3.0, clear())))
    source = tmp_path / "both.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-i", str(srt), "-copyts", "-i", str(sup_path),
            "-map", "0:v", "-map", "1:s", "-map", "2:s", "-c:v", "ffv1", "-c:s:0", "srt", "-c:s:1", "copy",
            str(source))
    output = _remux(tmp_path, source, backend, sync_mode)
    reader = MatroskaReader(output)
    text_track, image_track = [track for track in reader.tracks() if track.track_type == 0x11]
    text_times = [(block.timestamp_ms, block.timestamp_ms + (block.duration_ms or 0))
                  for block in reader.blocks(track_numbers={text_track.number})]
    image_times = [(start, end) for start, end, _key in _states(output, "pgs")]
    assert text_times == image_times == [(1000, 2000), (5000, 6000)]


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("sync_mode", ["container", "physical"])
def test_a_bitmap_track_of_a_transport_stream_is_placed_like_its_reading(tmp_path, backend, sync_mode) -> None:
    from core.subtitles.sources import read_bitmap_track

    sup_path = tmp_path / "in.sup"
    sup_path.write_bytes(sup((1.0, show()), (3.0, clear())))
    source = tmp_path / "pgs.m2ts"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=4", "-copyts", "-i", str(sup_path), "-map", "0:v", "-map",
            "1:s", "-c:v", "mpeg2video", "-c:s", "copy", "-f", "mpegts", str(source))
    read = read_bitmap_track(source)  # producteur : origine de la piste lue seule déjà retirée
    ((start, end),) = [(state.start_ns // 1_000_000, state.end_ns // 1_000_000) for state in read.track.states]
    expected = [(start + (3000 if start >= 2000 else 0), end + (3000 if end > 2000 else 0))]
    if start < 2000 < end:
        expected = [(start, 2000), (5000, end + 3000)]
    states = _states(_remux(tmp_path, source, backend, sync_mode), "pgs", decoded=True)
    _assert_times(states, expected, "pgs")


@pytest.mark.parametrize("route", ["remux", "encode"])
def test_a_compressed_vobsub_entirely_cut_keeps_a_decoded_empty_track(tmp_path, qt_app, route) -> None:
    from core.matroska.content_encoding import track_encodings

    subtitle = tmp_path / "in.mks"  # frames et CodecPrivate compressées (zlib), jamais réécrites par FFmpeg
    vobsub_mks(subtitle, [(1000, None, shown(90))], zlib_frames=True)
    assert track_encodings(MatroskaReader(subtitle).tracks()[0])
    video = tmp_path / "video.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-c:v", "ffv1", str(video))
    cut = SyncCalibration((SyncSegment(0, 0), SyncSegment(500, -4_000)))  # source [0,5 s ; 4,5 s) retirée
    if route == "remux":
        sources = [SourceInput(path=path, file_index=index,
                               tracks=tracks_from_file_info(FileInspector().inspect(path), file_id=f"s{index}"))
                   for index, path in enumerate((video, subtitle))]
        output = tmp_path / "remux.mkv"
        state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True).run(
            RemuxConfig(sources=sources, output=output, keep_chapters=False, mux_backend="native",
                        track_order=[(source.file_index, track.mkv_tid, track.entry_id)
                                     for source in sources for track in source.tracks],
                        work_dir=tmp_path / "remux_work", sync_calibrations={"1": cut.to_dict()})), timeout=180.0)
    else:
        from core.workflows.common.track_types import TrackOffset
        from core.workflows.encode import EncodeConfig, EncodeWorkflow, VideoEncodeSettings

        output = tmp_path / "encode.mkv"
        state = wait_task(EncodeWorkflow(ffmpeg_bin="ffmpeg", sync_rewrite_enabled=True, generate_nfo=False).run(
            EncodeConfig(source=video, output=output, work_dir=tmp_path / "encode_work",
                         video=VideoEncodeSettings(codec="copy"), audio_tracks=[], copy_subtitles=False,
                         subtitle_tracks=[(subtitle, 0)], keep_chapters=False, mux_backend="native",
                         track_time_offsets=[TrackOffset("subtitle", subtitle, 0, calibration=cut.to_dict())])),
            timeout=180.0)
    assert state["failed"] is None, state["failed"]
    assert _states(output, "vobsub", decoded=True) == []
    track = next(item for item in MatroskaReader(output).tracks() if item.codec_id == "S_VOBSUB")
    assert track.codec_private == PRIVATE  # CodecPrivate en clair


def test_shift_subs_restores_the_reading_origin_of_a_transport_stream(tmp_path) -> None:
    from cli.logging import Logger
    from cli.parser import build_parser
    from core.config import AppConfig
    from core.subtitles.sources import read_bitmap_track

    sup_path = tmp_path / "in.sup"
    sup_path.write_bytes(sup((1.0, show()), (3.0, clear())))
    source = tmp_path / "pgs.m2ts"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=4", "-copyts", "-i", str(sup_path), "-map", "0:v", "-map",
            "1:s", "-c:v", "mpeg2video", "-c:s", "copy", "-f", "mpegts", str(source))
    read = read_bitmap_track(source)
    assert read.origin_ns == 0 and read.reading_origin_ns > 0  # producteur : origine retirée, à rendre
    ((axis_start, axis_end),) = [(state.start_ns, state.end_ns) for state in read.track.states]
    output = tmp_path / "shifted.mks"
    args = build_parser().parse_args(["shift-subs", "-i", str(source), "-o", str(output), "--offset-ms", "0"])
    assert args.func(args, AppConfig(), Logger(fmt="text")) == 0
    origin_ms = read.reading_origin_ns / 1e6
    _assert_times(_states(output, "pgs"), [(round(axis_start / 1e6 + origin_ms), round(axis_end / 1e6 + origin_ms))],
                  "pgs")


def test_shift_subs_without_stream_takes_the_first_image_track_after_text_ones(tmp_path) -> None:
    from cli.logging import Logger
    from cli.parser import build_parser
    from core.config import AppConfig

    srt = tmp_path / "in.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:03,000\nBonjour\n", encoding="utf-8")
    sup_path = tmp_path / "in.sup"
    sup_path.write_bytes(sup((1.0, show()), (3.0, clear())))
    source = tmp_path / "both.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-i", str(srt), "-copyts", "-i", str(sup_path),
            "-map", "0:v", "-map", "1:s", "-map", "2:s", "-c:v", "ffv1", "-c:s:0", "srt", "-c:s:1", "copy",
            str(source))
    output = tmp_path / "shifted.mks"
    args = build_parser().parse_args(["shift-subs", "-i", str(source), "-o", str(output), "--offset-ms", "500"])
    assert args.func(args, AppConfig(), Logger(fmt="text")) == 0
    _assert_times(_states(output, "pgs"), [(1500, 3500)], "pgs")
