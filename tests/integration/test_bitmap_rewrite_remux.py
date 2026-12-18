"""Sous-titres image calibrés (coupes, silence) réécrits en mode container : remux FFmpeg et natif, images relues
dans le MKV final aux instants projetés, départ tardif compris."""
from __future__ import annotations

import math
import shutil
import subprocess
from pathlib import Path

import pytest

from core.inspector import FileInspector
from core.matroska.reader import MatroskaReader
from core.subtitles import pgs, vobsub
from core.workflows.remux import RemuxWorkflow
from core.workflows.remux_models import RemuxConfig, SourceInput, tracks_from_file_info
from core.workflows.cadence import CadenceMismatch, CadenceType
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
CADENCE = SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=CadenceMismatch(CadenceType.CUSTOM, 24.0, 30.0, 0.8))


def _spu_end(start_ms: float, end_ms: float) -> float:
    """Fin d'un morceau VobSub écrit : départ à la ms supérieure (grille Matroska), arrêt après le plus grand nombre
    d'unités SPU (1 024 / 90 000 s) qui tient dans le morceau projeté."""
    first = math.ceil(start_ms - 1e-6)
    return first + math.floor((end_ms - first) * 90 / 1024 + 1e-6) * 1024 / 90


def _assert_times(states, expected, codec: str) -> None:
    """Instants relus face aux morceaux projetés exacts : départs et fins à 1 ms (VobSub : fin quantifiée d'après
    :func:`_spu_end`)."""
    assert len(states) == len(expected), (states, expected)
    for (got_start, got_end, _key), (want_start, want_end) in zip(states, expected):
        if codec == "vobsub":
            want_end = _spu_end(want_start, want_end)
        assert got_end is not None and abs(got_start - want_start) <= 1, (got_start, want_start)
        assert abs(got_end - want_end) <= 1, (got_end, want_end)


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _source(tmp_path: Path, codec: str, first_s: float) -> tuple[Path, list[tuple[float, float, str]]]:
    """Vidéo FFV1 + sous-titre image : une image de ``first_s`` à ``first_s`` + 2 s (PGS) ou + 176 unités SPU
    (VobSub) ; état attendu d'après la source écrite, relu à 1 ms près."""
    subtitle = tmp_path / ("in.sup" if codec == "pgs" else "in.mks")
    if codec == "pgs":
        subtitle.write_bytes(sup((first_s, show()), (first_s + 2, clear())))
    else:
        vobsub_mks(subtitle, [(round(first_s * 1000), None, shown(176))])  # 176 unités ≈ 2,003 s
    source = tmp_path / f"{codec}.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-copyts", "-i", str(subtitle),
            "-map", "0:v", "-map", "1:s", "-c:v", "ffv1", "-c:s", "copy", str(source))
    start = first_s * 1000
    end = start + (2000 if codec == "pgs" else _MP4_SPAN_MS)
    ((got_start, got_end, key),) = _states(source, codec)
    assert abs(got_start - start) <= 1 and got_end is not None and abs(got_end - end) <= 1, (got_start, got_end)
    return source, [(start, end, key)]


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


def _states(path: Path, codec: str, *, decoded: bool = False) -> list[tuple]:
    """Images de la piste de sous-titres du MKV, relues par B2 / B3 avec la CodecPrivate écrite dans le fichier
    (instants exacts en ms) ; ``decoded`` : TrackEntry sans ContentEncodings ni DefaultDuration exigée."""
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
    return [(state.start_ns / 1e6, None if state.end_ns is None else state.end_ns / 1e6, state.key)
            for state in read.states]


@pytest.mark.parametrize("codec", ["pgs", "vobsub"])
@pytest.mark.parametrize("first_s", [1.0, 300.0])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("sync_mode", ["container", "physical"])
def test_a_calibrated_bitmap_track_is_rewritten_at_its_projected_instants(tmp_path, codec, first_s, backend,
                                                                          sync_mode) -> None:
    source, ((start, end, key),) = _source(tmp_path, codec, first_s)
    output = _remux(tmp_path, source, backend, sync_mode)
    states = _states(output, codec, decoded=True)
    if first_s < 2:  # image coupée par le silence : [1 s, 2 s) puis [5 s, 6 s)
        expected = [(1000, 2000), (5000, 3000 + end)]
    else:  # après le silence : déplacée de 3 s, départ tardif conservé
        expected = [(start + 3000, end + 3000)]
    _assert_times(states, expected, codec)
    assert {item[2] for item in states} == {key}


def _encode(tmp_path: Path, source: Path, backend: str, calibration: SyncCalibration, *, audio: bool = False) -> Path:
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.encode import AudioTrackSettings, EncodeConfig, EncodeWorkflow, VideoEncodeSettings

    subtitle = 2 if audio else 1
    offsets = [TrackOffset("subtitle", source, subtitle, calibration=calibration.to_dict())]
    if audio:
        offsets.append(TrackOffset("audio", source, 1, calibration=calibration.to_dict()))
    config = EncodeConfig(
        source=source, output=tmp_path / f"encode_{backend}.mkv", work_dir=tmp_path / f"encode_work_{backend}",
        video=VideoEncodeSettings(codec="copy"), audio_tracks=[AudioTrackSettings(1)] if audio else [],
        copy_subtitles=False, subtitle_tracks=[(source, subtitle)], keep_chapters=False, mux_backend=backend,
        track_time_offsets=offsets)
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", sync_rewrite_enabled=True, generate_nfo=False)
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    return config.output


@pytest.mark.parametrize("codec", ["pgs", "vobsub"])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("case", ["silence", "advance", "cadence", "late"])
def test_a_calibrated_bitmap_track_is_rewritten_by_the_encode_routes(tmp_path, qt_app, codec, backend, case) -> None:
    first_s = {"silence": 1.0, "advance": 0.6, "cadence": 2.4, "late": 300.0}[case]
    calibration = {"silence": SILENCE, "advance": SyncCalibration((SyncSegment(0, -400), SyncSegment(1, -400))),
                   "cadence": CADENCE, "late": SILENCE}[case]
    source, ((start, end, key),) = _source(tmp_path, codec, first_s)
    states = _states(_encode(tmp_path, source, backend, calibration), codec, decoded=True)
    assert {item[2] for item in states} == {key}
    expected = {"silence": [(1000, 2000), (5000, 3000 + end)], "advance": [(start - 400, end - 400)],
                "cadence": [(start * 1.25, end * 1.25)], "late": [(start + 3000, end + 3000)]}[case]
    _assert_times(states, expected, codec)


@pytest.mark.parametrize("codec", ["pgs", "vobsub"])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_a_constant_bitmap_shift_in_physical_mode_is_placed_by_every_backend(tmp_path, codec, backend) -> None:
    """Décalage constant en mode physique : assemblage natif d'un PGS (décalage d'assemblage), sinon images
    recalées (FFmpeg, qui perdait l'image chevauchant zéro, et VobSub) ; mêmes instants partout."""
    source, ((start, end, key),) = _source(tmp_path, codec, 1.0)
    output = _remux(tmp_path, source, backend, "physical", SyncCalibration.linear(2_500))
    states = _states(output, codec)
    assert {item[2] for item in states} == {key}
    _assert_times(states, [(start + 2500, end + 2500)], codec)


@pytest.mark.parametrize("codec", ["pgs", "vobsub"])
def test_shift_subs_writes_the_bitmap_track_of_a_media_as_mks(tmp_path, codec) -> None:
    import json

    from cli.logging import Logger
    from cli.parser import build_parser
    from core.config import AppConfig

    source, ((_start, end, key),) = _source(tmp_path, codec, 1.0)
    calibration = tmp_path / "calib.json"
    calibration.write_text(json.dumps(SILENCE.to_dict()))
    output = tmp_path / "shifted.mks"
    args = build_parser().parse_args(["shift-subs", "-i", str(source), "--stream", "0:s:0", "-o", str(output),
                                      "--calibration", str(calibration)])
    assert args.func(args, AppConfig(), Logger(fmt="text")) == 0
    states = _states(output, codec)
    assert {item[2] for item in states} == {key}
    _assert_times(states, [(1000, 2000), (5000, 3000 + end)], codec)


@pytest.mark.parametrize("first_s", [2.4, 2.41])  # 2,41 s : départ projeté à 3 012,5 ms
@pytest.mark.parametrize("codec", ["pgs", "vobsub"])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("sync_mode", ["container", "physical"])
def test_a_cadence_stretches_the_bitmap_track_on_every_remux_route(tmp_path, codec, backend, sync_mode,
                                                                   first_s) -> None:
    source, ((start, end, key),) = _source(tmp_path, codec, first_s)
    states = _states(_remux(tmp_path, source, backend, sync_mode, CADENCE), codec, decoded=True)
    assert {item[2] for item in states} == {key}
    _assert_times(states, [(start * 1.25, end * 1.25)], codec)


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


#: Image d'un TS (début, fin en s, durée de la vidéo) → axe source (ms) → sortie sous ``SILENCE`` (3 s ajoutées à
#: 2 s). Premier paquet sondé par FFmpeg : piste lue seule depuis son départ ; au-delà de la fenêtre de sonde :
#: départ du format (celui de la vidéo).
_TS_CASES = {"probed": ((1.0, 4.0, 8), (0, 3000), [(0, 2000), (5000, 6000)]),
             "beyond_probe": ((14.0, 16.0, 18), (14000, 16000), [(17000, 19000)])}


@pytest.mark.parametrize("case", sorted(_TS_CASES))
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("sync_mode", ["container", "physical"])
def test_a_bitmap_track_of_a_transport_stream_is_recalibrated_on_its_source_axis(tmp_path, backend, sync_mode,
                                                                                case) -> None:
    """Calibration appliquée sur l'axe source de la piste (celui de sa mesure), attendus construits d'après le .sup
    écrit et la règle d'origine de FFmpeg, lecture vérifiée à part."""
    from core.subtitles.sources import read_bitmap_track

    (show_s, clear_s, duration), source_axis, expected = _TS_CASES[case]
    source = _ts_source(tmp_path, 0.0, show_s, clear_s, duration=duration)
    assert [(state.start_ns / 1e6, state.end_ns / 1e6) for state in read_bitmap_track(source).track.states] == [
        source_axis]
    states = _states(_remux(tmp_path, source, backend, sync_mode), "pgs", decoded=True)
    _assert_times(states, expected, "pgs")


#: Fin du VobSub de :func:`_mp4_source` : 176 unités SPU de 1 024 / 90 000 s après son départ (ms).
_MP4_SPAN_MS = 176 * 1024 / 90


def _mp4_source(tmp_path: Path, first_s: float, origin_s: float = 0.0) -> tuple[Path, list[tuple[float, float, str]]]:
    """Vidéo MPEG-4 + VobSub dans un MP4 (PGS : refusé par le format), conteneur commençant à ``origin_s`` ; état
    attendu sur l'axe source (départ demandé, 176 unités SPU), lecture par le producteur FFmpeg vérifiée à part
    (origine retirée, palette YCbCr du MP4 convertie : jaune gardé)."""
    import json

    from core.subtitles.sources import read_bitmap_track

    subtitle = tmp_path / "in.mks"
    vobsub_mks(subtitle, [(round(first_s * 1000), None, shown(176))])
    source = tmp_path / "vobsub.mp4"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-copyts", "-i", str(subtitle),
            "-map", "0:v", "-map", "1:s", "-c:v", "mpeg4", "-c:s", "copy",
            *(["-output_ts_offset", f"{origin_s}"] if origin_s else []), str(source))
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=start_time:stream=start_time",
                                       "-of", "json", str(source)], check=True, capture_output=True).stdout)
    assert float(probe["format"]["start_time"]) == pytest.approx(origin_s, abs=1e-3)
    assert float(probe["streams"][1]["start_time"]) == pytest.approx(origin_s + first_s, abs=1e-3)
    read = read_bitmap_track(source)
    ((state),) = read.track.states
    start, end = first_s * 1000, first_s * 1000 + _MP4_SPAN_MS
    assert read.reader == "ffmpeg" and read.origin_ns == 0  # origine retirée par le producteur
    assert abs(state.start_ns / 1e6 - start) <= 1 and abs(state.end_ns / 1e6 - end) <= 1
    palette = read.track.params.palette or ()
    yellow = palette[3]  # couleur 3 du glyphe écrit (PALETTE de la source : ffff00)
    assert abs((yellow >> 16) - 0xFE) <= 2 and abs((yellow >> 8 & 0xFF) - 0xFE) <= 2 and (yellow & 0xFF) <= 2, \
        [f"{color:06x}" for color in palette]
    return source, [(start, end, state.key)]


@pytest.mark.parametrize("first_s, origin_s", [(1.0, 0.0), (300.0, 0.0), (1.0, 5.0)])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("sync_mode", ["container", "physical"])
def test_a_vobsub_track_of_an_mp4_is_rewritten_on_every_remux_route(tmp_path, first_s, origin_s, backend,
                                                                     sync_mode) -> None:
    """Origine du conteneur retirée une fois (MP4 commençant à 5 s : image à 1 s de la sortie)."""
    source, ((start, end, key),) = _mp4_source(tmp_path, first_s, origin_s)
    states = _states(_remux(tmp_path, source, backend, sync_mode), "vobsub", decoded=True)
    expected = [(1000, 2000), (5000, 3000 + end)] if first_s < 2 else [(start + 3000, end + 3000)]
    _assert_times(states, expected, "vobsub")
    assert {item[2] for item in states} == {key}


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("case", ["silence", "cadence", "late", "origin"])
def test_a_vobsub_track_of_an_mp4_is_rewritten_by_the_encode_routes(tmp_path, qt_app, backend, case) -> None:
    first_s = {"silence": 1.0, "cadence": 2.4, "late": 300.0, "origin": 1.0}[case]
    source, ((start, end, key),) = _mp4_source(tmp_path, first_s, 5.0 if case == "origin" else 0.0)
    calibration = CADENCE if case == "cadence" else SILENCE
    states = _states(_encode(tmp_path, source, backend, calibration), "vobsub", decoded=True)
    expected = {"silence": [(1000, 2000), (5000, 3000 + end)], "cadence": [(start * 1.25, end * 1.25)],
                "late": [(start + 3000, end + 3000)], "origin": [(1000, 2000), (5000, 3000 + end)]}[case]
    _assert_times(states, expected, "vobsub")
    assert {item[2] for item in states} == {key}


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_a_constant_shift_of_an_mp4_vobsub_in_physical_mode_is_placed_by_every_backend(tmp_path, backend) -> None:
    source, ((start, end, key),) = _mp4_source(tmp_path, 1.0)
    output = _remux(tmp_path, source, backend, "physical", SyncCalibration.linear(2_500))
    states = _states(output, "vobsub")
    assert {item[2] for item in states} == {key}
    _assert_times(states, [(start + 2500, end + 2500)], "vobsub")


@pytest.mark.parametrize("origin_s", [0.0, 5.0])
def test_shift_subs_writes_the_vobsub_track_of_an_mp4_as_mks(tmp_path, origin_s) -> None:
    """Instants relatifs au départ du MP4 (5 s retirées), comme son extraction FFmpeg."""
    import json

    from cli.logging import Logger
    from cli.parser import build_parser
    from core.config import AppConfig

    source, ((_start, end, key),) = _mp4_source(tmp_path, 1.0, origin_s)
    calibration = tmp_path / "calib.json"
    calibration.write_text(json.dumps(SILENCE.to_dict()))
    output = tmp_path / "shifted.mks"
    args = build_parser().parse_args(["shift-subs", "-i", str(source), "--stream", "0:s:0", "-o", str(output),
                                      "--calibration", str(calibration)])
    assert args.func(args, AppConfig(), Logger(fmt="text")) == 0
    states = _states(output, "vobsub", decoded=True)
    assert {item[2] for item in states} == {key}
    _assert_times(states, [(1000, 2000), (5000, 3000 + end)], "vobsub")


@pytest.mark.parametrize("route", ["container", "physical", "encode"])
def test_a_compressed_vobsub_entirely_cut_keeps_a_decoded_empty_track(tmp_path, qt_app, route) -> None:
    from core.matroska.content_encoding import track_encodings

    subtitle = tmp_path / "in.mks"  # frames et CodecPrivate compressées (zlib), jamais réécrites par FFmpeg
    vobsub_mks(subtitle, [(1000, None, shown(90))], zlib_frames=True)
    assert track_encodings(MatroskaReader(subtitle).tracks()[0])
    video = tmp_path / "video.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-c:v", "ffv1", str(video))
    cut = SyncCalibration((SyncSegment(0, 0), SyncSegment(500, -4_000)))  # source [0,5 s ; 4,5 s) retirée
    if route != "encode":
        sources = [SourceInput(path=path, file_index=index,
                               tracks=tracks_from_file_info(FileInspector().inspect(path), file_id=f"s{index}"))
                   for index, path in enumerate((video, subtitle))]
        output = tmp_path / "remux.mkv"
        state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True).run(
            RemuxConfig(sources=sources, output=output, keep_chapters=False, mux_backend="native",
                        track_order=[(source.file_index, track.mkv_tid, track.entry_id)
                                     for source in sources for track in source.tracks],
                        work_dir=tmp_path / "remux_work", sync_mode=route,
                        sync_calibrations={"1": cut.to_dict()})), timeout=180.0)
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


def _ts_source(tmp_path: Path, video_s: float, show_s: float, clear_s: float, *, duration: int = 8) -> Path:
    """TS : vidéo de ``duration`` s commençant à ``video_s``, image PGS de ``show_s`` à ``clear_s`` (même horloge,
    décalage du muxeur commun)."""
    sup_path = tmp_path / "in.sup"
    sup_path.write_bytes(sup((show_s, show()), (clear_s, clear())))
    source = tmp_path / "pgs.m2ts"
    _ffmpeg("-itsoffset", f"{video_s}", "-f", "lavfi", "-i", f"color=s=64x64:r=25:d={duration}", "-copyts",
            "-i", str(sup_path), "-map", "0:v", "-map", "1:s", "-c:v", "mpeg2video", "-c:s", "copy", "-f", "mpegts",
            str(source))
    return source


#: TS (vidéo, image, effacement, durée en s) → instants attendus d'un fichier autonome (ms, départ de la vidéo).
_STANDALONE_TS = {"late": ((0.0, 1.0, 3.0, 8), (1000, 3000)), "advance": ((3.0, 1.0, 5.0, 8), (0, 2000)),
                  "beyond_probe": ((0.0, 14.0, 16.0, 18), (14000, 16000))}


@pytest.mark.parametrize("case", sorted(_STANDALONE_TS))
def test_shift_subs_places_the_track_of_a_transport_stream_from_the_media_start(tmp_path, case) -> None:
    """Fichier autonome tiré d'un TS : instants relatifs au départ de la vidéo (ceux du .sup muxé), jamais les PTS
    bruts du TS ni l'axe de la piste lue seule ; image commencée 2 s avant la vidéo : coupée à zéro ; premier paquet
    au-delà de la fenêtre de sonde : même placement."""
    from cli.logging import Logger
    from cli.parser import build_parser
    from core.config import AppConfig

    (video_s, show_s, clear_s, duration), expected = _STANDALONE_TS[case]
    source = _ts_source(tmp_path, video_s, show_s, clear_s, duration=duration)
    output = tmp_path / "shifted.mks"
    args = build_parser().parse_args(["shift-subs", "-i", str(source), "-o", str(output), "--offset-ms", "0"])
    assert args.func(args, AppConfig(), Logger(fmt="text")) == 0
    _assert_times(_states(output, "pgs"), [expected], "pgs")


@pytest.mark.parametrize("container", [False, True])
@pytest.mark.parametrize("media", ["ts", "ts_beyond_probe", "mp4"])
def test_ordinary_extraction_places_an_image_track_like_the_standalone_files(tmp_path, media, container) -> None:
    """Extraction sans conversion (copie FFmpeg, ``.sup`` / ``.mks``) : mêmes instants que ``shift-subs`` et la
    conversion OCR (départ du média), alors que FFmpeg seul ramène la piste d'un TS à zéro."""
    from core.jobs import extract as ex

    if media.startswith("ts"):
        (video_s, show_s, clear_s, duration), times = _STANDALONE_TS["late" if media == "ts" else "beyond_probe"]
        source, codec, expected = _ts_source(tmp_path, video_s, show_s, clear_s, duration=duration), "pgs", [times]
    else:
        source, ((start, end, _key),) = _mp4_source(tmp_path, 1.0, 5.0)
        codec, expected = "vobsub", [(start, end)]
    info = FileInspector().inspect(source)
    plan = ex.plan_track(info, str(info.subtitle_tracks[0].index), container=container)
    assert plan.plan is not None
    output = tmp_path / f"piste{plan.plan.extension}"
    ex.extract(info, plan, output, tools=ex.ExtractTools("ffmpeg", ffprobe="ffprobe"),
               run=lambda cmd, _label: subprocess.run(cmd, check=True, capture_output=True))
    if output.suffix == ".sup":
        times = [(state.start_ns / 1e6, state.end_ns / 1e6) for state in pgs.read_pgs(output).states]
    else:
        times = [(start, end) for start, end, _key in _states(output, codec)]
    _assert_times([(*item, "") for item in times], expected, "pgs")  # copie : instants de la source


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


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("mapping", ["video", "audio"])
def test_a_transport_stream_mapping_moves_the_bitmap_like_ffmpeg_does(tmp_path, backend, mapping) -> None:
    """Origine d'un TS = flux retenus : la piste réécrite suit le placement que FFmpeg donne à la même sélection
    (référence : copie FFmpeg de la même sélection), décalée de la calibration."""
    sup_path = tmp_path / "in.sup"
    sup_path.write_bytes(sup((10.0, show()), (12.0, clear())))
    source = tmp_path / "mapped.m2ts"
    _ffmpeg("-itsoffset", "1", "-f", "lavfi", "-i", "color=s=64x64:r=25:d=14", "-itsoffset", "4", "-f", "lavfi",
            "-i", "sine=frequency=440:duration=10", "-copyts", "-i", str(sup_path), "-map", "0:v", "-map", "1:a",
            "-map", "2:s", "-c:v", "mpeg2video", "-c:a", "ac3", "-c:s", "copy", "-f", "mpegts", str(source))
    kept = 0 if mapping == "video" else 1
    reference = tmp_path / "reference.mkv"
    _ffmpeg("-i", str(source), "-map", f"0:{kept}", "-map", "0:2", "-c", "copy", str(reference))
    ((ref_start, ref_end, key),) = _states(reference, "pgs")
    tracks = [track for track in tracks_from_file_info(FileInspector().inspect(source), file_id="ts")
              if track.mkv_tid in (kept, 2)]
    shifted = SyncCalibration((SyncSegment(0, 2_000), SyncSegment(1, 2_500)))  # recalage effectif : +2,5 s
    output = tmp_path / f"out_{backend}.mkv"
    state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True).run(
        RemuxConfig(sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
                    track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
                    mux_backend=backend, work_dir=tmp_path / "work", sync_calibrations={"0": shifted.to_dict()})),
        timeout=180.0)
    assert state["failed"] is None, state["failed"]
    states = _states(output, "pgs", decoded=True)
    assert {item[2] for item in states} == {key}
    _assert_times(states, [(ref_start + 2500, ref_end + 2500)], "pgs")


def test_shift_subs_writes_the_track_of_a_real_idx_pair_as_mks(tmp_path) -> None:
    from cli.logging import Logger
    from cli.parser import build_parser
    from core.config import AppConfig
    from tests.integration.test_subtitle_sources import _idx_sub

    idx = _idx_sub(tmp_path / "film", [("fr", [(1000, shown(90)), (4000, shown(90, x=300))]),
                                       ("en", [(2000, shown(90, x=200))])])
    output = tmp_path / "en.mks"
    args = build_parser().parse_args(["shift-subs", "-i", str(idx), "--stream", "1", "-o", str(output),
                                      "--offset-ms", "500"])
    assert args.func(args, AppConfig(), Logger(fmt="text")) == 0
    states = _states(output, "vobsub", decoded=True)
    assert len(states) == 1 and abs(states[0][0] - 2500) <= 1  # CodecPrivate reconstituée relue dans le fichier
    track = next(item for item in MatroskaReader(output).tracks() if item.codec_id == "S_VOBSUB")
    assert b"palette:" in track.codec_private and b"size: 720x576" in track.codec_private


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_seeking_into_the_final_mkv_finds_and_renders_the_recalibrated_image(tmp_path, backend) -> None:
    """Recherche dans le MKV final juste avant l'image recalée [12 s ; 15 s) puis lecture : image retrouvée et rendue
    comme la source à l'instant d'origine, absente hors de son intervalle (FFmpeg ne dessine pas une image commencée
    avant le point de recherche : limite de son décodage, source comprise)."""
    sup_path = tmp_path / "in.sup"
    sup_path.write_bytes(sup((9.0, show(y=500)), (12.0, clear())))
    source = tmp_path / "seek.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=c=black:s=1920x1080:r=5:d=20", "-copyts", "-i", str(sup_path),
            "-map", "0:v", "-map", "1:s", "-c:v", "ffv1", "-c:s", "copy", str(source))
    output = _remux(tmp_path, source, backend)

    def frame(path: Path, seek_s: float, then_s: float) -> bytes:
        return subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{seek_s:.3f}", "-i", str(path), "-ss", f"{then_s:.3f}",
                               "-filter_complex", "[0:v][0:s]overlay", "-frames:v", "1", "-f", "rawvideo",
                               "-pix_fmt", "gray", "-"], check=True, capture_output=True, timeout=120).stdout

    reference = frame(source, 8.6, 1.0)  # 9,6 s
    assert max(reference) == 255
    for seek_s, then_s in ((11.6, 1.0), (11.6, 2.6)):  # 12,6 s et 14,2 s
        assert frame(output, seek_s, then_s) == reference, (seek_s, then_s)
    # Rien à 11,6 s (recherche avant l'instant d'origine 9 s) ni à 15,6 s (lecture continue après l'affichage).
    for seek_s, then_s in ((8.6, 3.0), (11.6, 4.0)):
        assert max(frame(output, seek_s, then_s)) == 0, (seek_s, then_s)


def _loudness(path: Path, windows) -> list[float]:
    """Niveau efficace de la première piste audio de ``path`` dans chaque fenêtre (s), aux horodatages du fichier
    (``-copyts``, silence complété depuis 0)."""
    import numpy as np

    pcm = subprocess.run(["ffmpeg", "-v", "error", "-copyts", "-i", str(path), "-map", "0:a:0",
                          "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", "8000", "-f", "f32le", "-"],
                         check=True, capture_output=True, timeout=120).stdout
    samples = np.frombuffer(pcm, np.float32)
    return [float(np.sqrt(np.mean(samples[int(a * 8000):int(b * 8000)] ** 2))) for a, b in windows]


@pytest.mark.parametrize("route", ["remux", "encode"])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_a_rewritten_audio_and_a_late_bitmap_of_one_input_keep_their_own_times(tmp_path, qt_app, route,
                                                                               backend) -> None:
    sup_path = tmp_path / "in.sup"
    sup_path.write_bytes(sup((300.0, show()), (302.0, clear())))
    source = tmp_path / "shared.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=8", "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
            "-copyts", "-i", str(sup_path), "-map", "0:v", "-map", "1:a", "-map", "2:s", "-c:v", "ffv1",
            "-c:a", "ac3", "-c:s", "copy", str(source))
    if route == "encode":
        output = _encode(tmp_path, source, backend, SILENCE, audio=True)
    else:
        tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="src")
        output = tmp_path / f"out_{backend}.mkv"
        state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True).run(
            RemuxConfig(sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
                        track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
                        mux_backend=backend, work_dir=tmp_path / "work", sync_calibrations={"0": SILENCE.to_dict()})),
            timeout=180.0)
        assert state["failed"] is None, state["failed"]
    _assert_times(_states(output, "pgs", decoded=True), [(303_000, 305_000)], "pgs")
    # Audio : [0 ; 2 s) gardé, silence de 3 s inséré, [2 s ; 4 s) repris à 5 s.
    before, gap, after = _loudness(output, ((0.5, 1.5), (2.5, 4.5), (5.5, 6.5)))
    assert before > 0.05 and after > 0.05 and gap < 0.005, (before, gap, after)  # sinus lavfi : 0,088
    first = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-read_intervals", "%+#1",
                            "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(output)],
                           check=True, capture_output=True, text=True, timeout=60).stdout.replace(",", " ").split()
    assert first and abs(float(first[0])) <= 0.05, first  # premier paquet audio du MKV final à zéro (AC-3 : 32 ms)
