"""Décalage constant des pistes d'un TS dont les premiers paquets sont sondés après celui de la vidéo : piste décalée
placée sur son axe source (celui de sa mesure : piste lue seule), comme FFmpeg la lit sur une entrée à elle ; pistes
non décalées à leur place dans le fichier ; remux et encodage, assemblage FFmpeg et natif, son copié."""
from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from core.inspector import FileInspector
from core.matroska.reader import MatroskaReader
from core.workflows.common.audio_timestamps import measured_axis_lead_ms
from core.workflows.remux import RemuxWorkflow
from core.workflows.remux_models import RemuxConfig, SourceInput, tracks_from_file_info
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests.integration.test_bitmap_rewrite_remux import _states
from tests.test_subtitles_pgs import clear, show, sup

from ._synth import wait_task

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                       reason="ffmpeg/ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

#: Flux du TS : 0 vidéo (0 s), 1 son A (1 s, 440 Hz), 2 son B (2 s, 880 Hz après 0,5 s de silence), 3 PGS (images
#: [2, 3) et [4, 5) s).
SOUNDS = (1, 2)
IMAGE = 3
#: Décalages par flux : aucun (témoin), son A seul, son B avancé seul, image avancée seule, tout décalé.
CASES = {"none": {}, "sound": {1: 250}, "sound_advance": {2: -250}, "image_advance": {IMAGE: -250},
         "all": {1: 250, 2: 250, IMAGE: 250}}


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


@pytest.fixture(scope="module")
def source(tmp_path_factory) -> Path:
    folder = tmp_path_factory.mktemp("ts_shift")
    sup_path = folder / "in.sup"
    sup_path.write_bytes(sup((2.0, show()), (3.0, clear()), (4.0, show()), (5.0, clear())))
    path = folder / "src.m2ts"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=8",
            "-itsoffset", "1", "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
            "-itsoffset", "2", "-f", "lavfi", "-i", "sine=frequency=880:duration=5,adelay=500:all=1",
            "-copyts", "-i", str(sup_path), "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:s",
            "-c:v", "mpeg2video", "-c:a", "ac3", "-c:s", "copy", "-f", "mpegts", str(path))
    return path


def _lead_ms(path: Path, stream: int) -> float:
    """Départ du flux dans le fichier, rapporté à celui du format (vidéo)."""
    data = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=start_time:stream=start_time",
                                      "-of", "json", str(path)], check=True, capture_output=True).stdout)
    return (float(data["streams"][stream]["start_time"]) - float(data["format"]["start_time"])) * 1000


def _first_block_ms(path: Path, track_type: int) -> float:
    reader = MatroskaReader(path)
    track = next(item for item in reader.tracks() if item.track_type == track_type)
    block = next(iter(reader.blocks(track_numbers={track.number})))
    return (block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000) / 1e6


def _sound(path: Path, rank: int) -> tuple[float, np.ndarray]:
    """Piste audio de rang ``rank`` : instant (ms) de sa première trame décodée et rangs de ses échantillons sonores
    (48 kHz) ; axe de sortie d'un MKV, axe source (celui de la mesure : départ propre du flux retiré) d'un TS.
    Un délai d'encodeur (amorce d'un son réencodé) compte ainsi de même pour chaque version de FFmpeg : 6.1 décode
    l'amorce depuis un instant négatif et recule tout le fichier d'autant, les suivantes la retirent."""
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-select_streams", f"a:{rank}", "-show_frames",
                                       "-read_intervals", "%+#8", "-show_entries", "stream=start_time:frame=pts_time",
                                       "-of", "json", str(path)], check=True, capture_output=True).stdout)
    origin = float(probe["streams"][0]["start_time"]) if path.suffix == ".m2ts" else 0.0
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:a:{rank}", "-ac", "1", "-ar", "48000",
                          "-f", "s16le", "-"], check=True, capture_output=True).stdout
    samples = np.abs(np.frombuffer(pcm, dtype="<i2").astype(np.int32))
    return (float(probe["frames"][0]["pts_time"]) - origin) * 1000, np.flatnonzero(samples > 1000)


def _sound_onset_ms(path: Path, rank: int) -> float:
    start, heard = _sound(path, rank)
    return start + float(heard[0]) / 48


def _silence_ms(path: Path, rank: int) -> tuple[float, float]:
    """Milieu et durée (ms) du plus long silence entre le premier et le dernier son de la piste."""
    start, heard = _sound(path, rank)
    longest = int(np.argmax(np.diff(heard)))
    first, last = float(heard[longest]) / 48, float(heard[longest + 1]) / 48
    return start + (first + last) / 2, last - first


def _assert_placed(source: Path, output: Path, offsets: dict[int, int], *, shifted_sound: bool = True) -> None:
    """Vidéo à zéro ; piste décalée : son axe source + décalage ; piste non décalée : son axe source + son départ dans
    le fichier. Son à 2 ms près (trames AC-3), images à 1 ms (celles placées sous zéro ignorées)."""
    assert _first_block_ms(output, 1) == pytest.approx(0, abs=1)

    def expected(stream: int, own_ms: float) -> float:
        return own_ms + (offsets[stream] if stream in offsets else _lead_ms(source, stream))

    for rank, stream in enumerate(SOUNDS):
        if stream in offsets and not shifted_sound:
            continue
        assert _sound_onset_ms(output, rank) == pytest.approx(expected(stream, _sound_onset_ms(source, rank)),
                                                              abs=2), stream
    starts = [start for start, _end, _key in _states(output, "pgs") if start > 0.5]
    wanted = [value for value in (expected(IMAGE, 0), expected(IMAGE, 2000)) if value > 0.5]
    assert starts == pytest.approx(wanted, abs=1)


def _remux(tmp_path: Path, source: Path, offsets: dict[int, int], backend: str, sync_mode: str) -> Path:
    tracks = [replace(track, time_shift_ms=offsets.get(track.mkv_tid, 0))
              for track in tracks_from_file_info(FileInspector().inspect(source), file_id="ts")]
    output = tmp_path / f"out_{backend}.mkv"
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=False)
    state = wait_task(workflow.run(RemuxConfig(
        sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
        track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
        mux_backend=backend, work_dir=tmp_path / "work", sync_mode=sync_mode)), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    return output


@pytest.mark.parametrize(("case", "sync_mode"), [*((case, "container") for case in CASES),
                                                  ("image_advance", "physical"), ("all", "physical")])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_constant_shifts_place_transport_stream_tracks_on_their_source_axis(tmp_path, source, backend, case,
                                                                            sync_mode) -> None:
    """Mode physique : son décalé préparé (placé sur l'axe du fichier, non vérifié ici), image décalée à
    l'assemblage (natif) ou recalée (FFmpeg)."""
    offsets = CASES[case]
    output = _remux(tmp_path, source, offsets, backend, sync_mode)
    _assert_placed(source, output, offsets, shifted_sound=sync_mode == "container")


def test_a_calibrated_source_places_its_transport_stream_image_on_its_source_axis(tmp_path, source) -> None:
    """Calibration de source constante (réécriture active) : image placée sur son axe source par les deux assemblages."""
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="ts")
    for backend in ("ffmpeg", "native"):
        output = tmp_path / f"calibrated_{backend}.mkv"
        workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True)
        state = wait_task(workflow.run(RemuxConfig(
            sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
            track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
            mux_backend=backend, work_dir=tmp_path / f"work_{backend}",
            sync_calibrations={"0": SyncCalibration.linear(250).to_dict()})), timeout=180.0)
        assert state["failed"] is None, state["failed"]
        assert [start for start, _end, _key in _states(output, "pgs")] == pytest.approx([250, 2250], abs=1)


#: Calibration à coupe (réécrite en conteneur, préparée en physique) : +250 ms, puis +750 ms après 3 s de la piste.
_CUT = SyncCalibration(segments=(SyncSegment(0.0, 250.0), SyncSegment(3_000.0, 750.0)))


def _assert_cut_placed(source: Path, output: Path) -> None:
    """Chaque son recalé depuis son propre départ (axe de sa mesure, comme un décalage simple), jamais depuis celui du
    fichier ; silence de 500 ms ajouté à la jonction (3 s de la piste, fondus de 80 ms compris) ; images de même."""
    for rank in range(len(SOUNDS)):
        assert _sound_onset_ms(output, rank) == pytest.approx(_sound_onset_ms(source, rank) + 250, abs=2), rank
        middle, length = _silence_ms(output, rank)
        assert middle == pytest.approx(3_500, abs=15) and 480 <= length <= 620, rank
    assert [start for start, _end, _key in _states(output, "pgs")] == pytest.approx([250, 2250], abs=1)


def _assert_inherited_cut_placed(source: Path, output: Path) -> None:
    """Calibration mesurée sur le son A (départ à 1 s du fichier) : le son B (2 s) et les images (2 s) gardent leur
    écart de départ avec lui, jonction comprise (3 s du son A)."""
    lead = {stream: _lead_ms(source, stream) - _lead_ms(source, SOUNDS[0]) for stream in (*SOUNDS, IMAGE)}
    for rank, stream in enumerate(SOUNDS):
        assert _sound_onset_ms(output, rank) == pytest.approx(_sound_onset_ms(source, rank) + lead[stream] + 250,
                                                              abs=2), rank
        middle, length = _silence_ms(output, rank)
        assert middle == pytest.approx(3_500, abs=15) and 480 <= length <= 620, rank
    assert [start for start, _end, _key in _states(output, "pgs")] == pytest.approx(
        [lead[IMAGE] + 250, lead[IMAGE] + 2_750], abs=1)


def _measured_on_sound_a(source: Path) -> dict:
    lead = measured_axis_lead_ms(source, SOUNDS[0], "ffprobe")
    assert lead == pytest.approx(_lead_ms(source, SOUNDS[0]), abs=0.01)
    return replace(_CUT, axis_lead_ms=lead).to_dict()


@pytest.mark.parametrize("inherited", [False, True])
@pytest.mark.parametrize("sync_mode", ["container", "physical"])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_a_cut_calibration_places_transport_stream_sounds_on_their_source_axis(tmp_path, source, backend,
                                                                                sync_mode, inherited) -> None:
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="ts")
    output = tmp_path / f"cut_{backend}_{sync_mode}.mkv"
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True)
    state = wait_task(workflow.run(RemuxConfig(
        sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
        track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
        mux_backend=backend, work_dir=tmp_path / "work", sync_mode=sync_mode,
        sync_calibrations={"0": _measured_on_sound_a(source) if inherited else _CUT.to_dict()})), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    (_assert_inherited_cut_placed if inherited else _assert_cut_placed)(source, output)


@pytest.mark.parametrize("sync_mode", ["container", "physical"])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_a_sound_starting_in_a_removed_part_of_its_source_resumes_with_it(tmp_path, source, backend,
                                                                          sync_mode) -> None:
    """Son A coupé de 0,5 à 2,1 s (retirés) : le son B et la première image, partis pendant la coupe, y perdent leur
    début ; tout reprend à 750 ms (son B déjà sonore), la seconde image garde sa place dans le fichier."""
    removed = SyncCalibration((SyncSegment(0, 250), SyncSegment(500, -1_350)),
                              axis_lead_ms=measured_axis_lead_ms(source, SOUNDS[0], "ffprobe"))
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="ts")
    output = tmp_path / f"removed_{backend}_{sync_mode}.mkv"
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True)
    state = wait_task(workflow.run(RemuxConfig(
        sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
        track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
        mux_backend=backend, work_dir=tmp_path / "work", sync_mode=sync_mode,
        sync_calibrations={"0": removed.to_dict()})), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    assert _sound_onset_ms(output, 0) == pytest.approx(_sound_onset_ms(source, 0) + 250, abs=2)
    assert _sound_onset_ms(output, 1) == pytest.approx(750, abs=20)  # fondu d'entrée de la reprise
    second = _lead_ms(source, IMAGE) - _lead_ms(source, SOUNDS[0]) + 2_000 - 1_350
    assert [start for start, _end, _key in _states(output, "pgs")] == pytest.approx([second], abs=1)


@pytest.mark.parametrize("codec", ["aac", "flac"])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_a_cut_calibration_places_transport_stream_sounds_on_their_source_axis_in_encode(tmp_path, source, backend,
                                                                                         codec) -> None:
    """Son A réencodé (AAC : produit par la réécriture ; FLAC : intermédiaire sans perte encodé ensuite), son B gardé
    en AC-3 (réencodé par la réécriture), images recalées."""
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.encode import AudioTrackSettings, EncodeConfig, EncodeWorkflow, VideoEncodeSettings

    config = EncodeConfig(
        source=source, output=tmp_path / f"cut_encode_{backend}.mkv", work_dir=tmp_path / "work",
        video=VideoEncodeSettings(codec="copy"),
        audio_tracks=[AudioTrackSettings(stream, codec=codec if stream == SOUNDS[0] else "copy") for stream in SOUNDS],
        copy_subtitles=False, subtitle_tracks=[(source, IMAGE)], keep_chapters=False, mux_backend=backend,
        track_time_offsets=[TrackOffset("subtitle" if stream == IMAGE else "audio", source, stream, offset_ms=250,
                                        calibration=_CUT.to_dict()) for stream in (*SOUNDS, IMAGE)])
    state = wait_task(EncodeWorkflow(ffmpeg_bin="ffmpeg", sync_rewrite_enabled=True, generate_nfo=False).run(config),
                      timeout=180.0)
    assert state["failed"] is None, state["failed"]
    _assert_cut_placed(source, config.output)


@pytest.mark.parametrize("sound", ["copy", "flac"])
@pytest.mark.parametrize("video", ["copy", "libx264"])
@pytest.mark.parametrize("case", list(CASES))
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_constant_shifts_place_transport_stream_tracks_on_their_source_axis_in_encode(tmp_path, source, backend,
                                                                                      case, video, sound) -> None:
    """Vidéo copiée ou réencodée (lue alors dans son artefact : absente de l'entrée commune de la source) ; son A copié
    ou réencodé (produit à part en natif : lu seul par FFmpeg)."""
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.encode import AudioTrackSettings, EncodeConfig, EncodeWorkflow, VideoEncodeSettings

    offsets = CASES[case]
    config = EncodeConfig(
        source=source, output=tmp_path / f"encode_{backend}.mkv", work_dir=tmp_path / "work",
        video=VideoEncodeSettings(codec=video, preset="ultrafast"),
        audio_tracks=[AudioTrackSettings(stream, codec=sound if stream == SOUNDS[0] else "copy") for stream in SOUNDS],
        copy_subtitles=False, subtitle_tracks=[(source, IMAGE)], keep_chapters=False, mux_backend=backend,
        track_time_offsets=[TrackOffset("subtitle" if stream == IMAGE else "audio", source, stream, offset_ms=value,
                                        calibration=SyncCalibration.linear(value).to_dict())
                            for stream, value in offsets.items()])
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", sync_rewrite_enabled=False, generate_nfo=False)
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    _assert_placed(source, config.output, offsets)


@pytest.mark.parametrize(("video", "video_delay", "sound_delay"), [
    ("libx264", 0, 0), ("copy", 250, 0), ("libx264", 250, 0), ("libx264", 0, 250), ("copy", 0, 250)])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_a_transport_stream_video_keeps_its_place_with_an_earlier_sound(tmp_path, backend, video, video_delay,
                                                                        sound_delay) -> None:
    """Son à 0 s, vidéo à 0,5 s, copiée ou réencodée (grille d'images de l'encodeur FFmpeg : une demi-image) : piste
    décalée sur son axe + décalage, les autres sur l'axe des flux non décalés de l'entrée commune (la vidéo seule
    quand le son est décalé), comme la commande FFmpeg directe."""
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.encode import AudioTrackSettings, EncodeConfig, EncodeWorkflow, VideoEncodeSettings

    source = tmp_path / "early_sound.m2ts"
    _ffmpeg("-itsoffset", "0.5", "-f", "lavfi", "-i", "color=s=64x64:r=25:d=6",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-map", "0:v", "-map", "1:a",
            "-c:v", "mpeg2video", "-c:a", "ac3", "-f", "mpegts", str(source))
    delays = {0: video_delay, 1: sound_delay}
    config = EncodeConfig(
        source=source, output=tmp_path / f"encode_{backend}.mkv", work_dir=tmp_path / "work",
        video=VideoEncodeSettings(codec=video, preset="ultrafast"), audio_tracks=[AudioTrackSettings(1)],
        copy_subtitles=False, keep_chapters=False, mux_backend=backend,
        track_time_offsets=[TrackOffset("video" if stream == 0 else "audio", source, stream, offset_ms=value)
                            for stream, value in delays.items() if value])
    state = wait_task(EncodeWorkflow(ffmpeg_bin="ffmpeg", sync_rewrite_enabled=False, generate_nfo=False).run(config),
                      timeout=180.0)
    assert state["failed"] is None, state["failed"]
    leads = {stream: _lead_ms(source, stream) for stream in delays}
    base = min((leads[stream] for stream, value in delays.items() if not value), default=0.0)
    placed = {stream: value or leads[stream] - base for stream, value in delays.items()}
    assert _first_block_ms(config.output, 1) == pytest.approx(placed[0], abs=1 if video == "copy" else 20)
    assert _sound_onset_ms(config.output, 0) == pytest.approx(_sound_onset_ms(source, 0) + placed[1], abs=2)


@pytest.mark.parametrize(("route", "sound", "video"), [("remux", "copy", "copy"), ("encode", "copy", "copy"),
                                                      ("encode", "flac", "copy"), ("encode", "flac", "libx264")])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_a_delayed_video_leaves_the_other_tracks_on_the_axis_of_the_unshifted_ones(tmp_path, source, backend, route,
                                                                                  sound, video) -> None:
    """Vidéo copiée ou réencodée retardée de 250 ms, sons et images non décalés partis après elle : vidéo sur son axe
    + retard (entrée à elle chez FFmpeg), les autres sur l'axe des seuls flux non décalés (départ du son A, le premier,
    copié ou réencodé : produit à part en natif)."""
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.encode import AudioTrackSettings, EncodeConfig, EncodeWorkflow, VideoEncodeSettings

    if route == "remux":
        output = _remux(tmp_path, source, {0: 250}, backend, "container")
    else:
        output = tmp_path / f"encode_{backend}.mkv"
        config = EncodeConfig(
            source=source, output=output, work_dir=tmp_path / "work",
            video=VideoEncodeSettings(codec=video, preset="ultrafast"),
            audio_tracks=[AudioTrackSettings(stream, codec=sound if stream == SOUNDS[0] else "copy")
                          for stream in SOUNDS],
            copy_subtitles=False, subtitle_tracks=[(source, IMAGE)], keep_chapters=False, mux_backend=backend,
            track_time_offsets=[TrackOffset("video", source, 0, offset_ms=250)])
        state = wait_task(EncodeWorkflow(ffmpeg_bin="ffmpeg", sync_rewrite_enabled=False, generate_nfo=False)
                          .run(config), timeout=180.0)
        assert state["failed"] is None, state["failed"]
    base = _lead_ms(source, SOUNDS[0])
    assert _first_block_ms(output, 1) == pytest.approx(250, abs=1 if video == "copy" else 20)
    for rank, stream in enumerate(SOUNDS):
        assert _sound_onset_ms(output, rank) == pytest.approx(
            _sound_onset_ms(source, rank) + _lead_ms(source, stream) - base, abs=2), stream
    image = _lead_ms(source, IMAGE) - base
    assert [start for start, _end, _key in _states(output, "pgs")] == pytest.approx([image, image + 2000], abs=1)


@pytest.mark.parametrize("sound", ["copy", "flac"])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_a_second_transport_stream_reads_its_images_apart_from_its_sounds(tmp_path, source, backend, sound) -> None:
    """Vidéo d'un autre fichier ; TS secondaire : son A non décalé (copié ou réencodé), son B retardé de 250 ms, images
    non décalées. FFmpeg lit les images d'une source qui ne fournit pas la vidéo sur une entrée à elles : son A sur
    son axe, images sur le leur, son B sur le sien + retard."""
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.encode import AudioTrackSettings, EncodeConfig, EncodeWorkflow, VideoEncodeSettings

    main = tmp_path / "main.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=8", "-c:v", "mpeg2video", str(main))
    output = tmp_path / f"second_{backend}.mkv"
    config = EncodeConfig(
        source=main, output=output, work_dir=tmp_path / "work", video=VideoEncodeSettings(codec="copy"),
        audio_tracks=[AudioTrackSettings(SOUNDS[0], codec=sound, source_path=source),
                      AudioTrackSettings(SOUNDS[1], source_path=source)],
        copy_subtitles=False, subtitle_tracks=[(source, IMAGE)], keep_chapters=False, mux_backend=backend,
        track_time_offsets=[TrackOffset("audio", source, SOUNDS[1], offset_ms=250)])
    state = wait_task(EncodeWorkflow(ffmpeg_bin="ffmpeg", sync_rewrite_enabled=False, generate_nfo=False).run(config),
                      timeout=180.0)
    assert state["failed"] is None, state["failed"]
    assert _first_block_ms(output, 1) == pytest.approx(0, abs=1)
    assert _sound_onset_ms(output, 0) == pytest.approx(_sound_onset_ms(source, 0), abs=2)
    assert _sound_onset_ms(output, 1) == pytest.approx(_sound_onset_ms(source, 1) + 250, abs=2)
    assert [start for start, _end, _key in _states(output, "pgs")] == pytest.approx([0, 2000], abs=1)


@pytest.fixture(scope="module")
def early_image_source(tmp_path_factory) -> Path:
    """TS : vidéo et son à 2 s, images [0, 1) et [2, 3) s : le PGS précède de 2 s le départ du format (libavformat
    l'en écarte), FFmpeg le garde en avançant toute la sortie."""
    folder = tmp_path_factory.mktemp("ts_early_image")
    sup_path = folder / "in.sup"
    sup_path.write_bytes(sup((0.0, show()), (1.0, clear()), (2.0, show()), (3.0, clear())))
    path = folder / "early_image.m2ts"
    _ffmpeg("-itsoffset", "2", "-f", "lavfi", "-i", "color=s=64x64:r=25:d=6",
            "-itsoffset", "2", "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
            "-copyts", "-i", str(sup_path), "-map", "0:v", "-map", "1:a", "-map", "2:s",
            "-c:v", "mpeg2video", "-c:a", "ac3", "-c:s", "copy", "-f", "mpegts", str(path))
    return path


@pytest.mark.parametrize("offsets", [{}, {2: 250}, {1: 250}], ids=["none", "image", "sound"])
@pytest.mark.parametrize("route", ["remux", "encode"])
def test_an_image_earlier_than_the_format_is_kept_where_ffmpeg_places_it(tmp_path, early_image_source, route,
                                                                         offsets) -> None:
    """Natif = FFmpeg (vidéo, son, images), première image gardée."""
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.encode import AudioTrackSettings, EncodeConfig, EncodeWorkflow, VideoEncodeSettings

    source = early_image_source
    placed: dict[str, tuple[float, float, list[float]]] = {}
    for backend in ("ffmpeg", "native"):
        folder = tmp_path / backend
        folder.mkdir()
        if route == "remux":
            output = _remux(folder, source, offsets, backend, "container")
        else:
            output = folder / "encode.mkv"
            config = EncodeConfig(
                source=source, output=output, work_dir=folder / "work", video=VideoEncodeSettings(codec="copy"),
                audio_tracks=[AudioTrackSettings(1)], copy_subtitles=False, subtitle_tracks=[(source, 2)],
                keep_chapters=False, mux_backend=backend,
                track_time_offsets=[TrackOffset("subtitle" if stream == 2 else "audio", source, stream, offset_ms=value)
                                    for stream, value in offsets.items()])
            state = wait_task(EncodeWorkflow(ffmpeg_bin="ffmpeg", sync_rewrite_enabled=False, generate_nfo=False)
                              .run(config), timeout=180.0)
            assert state["failed"] is None, state["failed"]
        placed[backend] = (_first_block_ms(output, 1), _sound_onset_ms(output, 0),
                           [start for start, _end, _key in _states(output, "pgs")])
    ffmpeg, native = placed["ffmpeg"], placed["native"]
    assert len(ffmpeg[2]) == len(native[2]) == 2
    assert native[0] == pytest.approx(ffmpeg[0], abs=1)
    assert native[1] == pytest.approx(ffmpeg[1], abs=2)
    assert native[2] == pytest.approx(ffmpeg[2], abs=1)
