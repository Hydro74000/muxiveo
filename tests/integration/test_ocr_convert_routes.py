"""Sous-titre image converti en texte par OCR (lot B14, étape 3) sur les vraies routes : remux conteneur / physique,
FFmpeg / natif, encodage FFmpeg / natif ; piste S_TEXT/UTF8 relue dans le MKV final aux instants projetés (moteur OCR
simulé), conversion faite même réécriture désactivée et sans aucune synchro."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from core.inspector import FileInspector
from core.matroska.reader import MatroskaReader
from core.ocr import engine as ocr_engine
from core.subtitles.ocr_text import TEXT_CODEC_ID
from core.workflows.remux import RemuxWorkflow
from core.workflows.remux_models import RemuxConfig, SourceInput, tracks_from_file_info
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests.test_ocr_text import _reader
from tests.test_subtitles_pgs import clear, show, sup

from ._synth import wait_task
from .test_bitmap_rewrite_remux import _ffmpeg

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                       reason="ffmpeg/ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

SILENCE = SyncCalibration((SyncSegment(0, 0), SyncSegment(2_000, 3_000)))  # 3 s de silence ajoutées à 2 s


@pytest.fixture(autouse=True)
def simulated_ocr(monkeypatch):
    monkeypatch.setattr(ocr_engine, "installed_engine_factory",
                        lambda: lambda: ocr_engine.SimulatedOcrEngine(read=_reader))


def _source(tmp_path: Path, first_s: float = 1.0) -> Path:
    """Vidéo FFV1 + PGS : « Bonjour. » de ``first_s`` à ``first_s`` + 2 s (instants gardés)."""
    subtitle = tmp_path / "in.sup"
    subtitle.write_bytes(sup((first_s, show([[1] * 20] * 12)), (first_s + 2, clear())))
    source = tmp_path / "pgs.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-copyts", "-i", str(subtitle),
            "-map", "0:v", "-map", "1:s", "-c:v", "ffv1", "-c:s", "copy", str(source))
    return source


def _text(path: Path, *, language: bool = True) -> list[tuple[int, int, str]]:
    """Répliques de la piste texte du MKV ; ``language`` : langue de la piste du job exigée (l'encodage construit à la
    main ici n'a pas les éditions de langue que pose le pont Conteneur → Encodage)."""
    reader = MatroskaReader(path)
    (track,) = [item for item in reader.tracks() if item.track_type == 0x11]
    assert track.codec_id == TEXT_CODEC_ID and (not language or track.language in {"fre", "fra"})
    return [(round(block.timestamp_ns / 1e6), round(block.duration_ns / 1e6), block.payload.decode("utf-8"))
            for block in reader.blocks(track_numbers={track.number})]


def _remux(tmp_path: Path, source: Path, backend: str, sync_mode: str, calibration: SyncCalibration | None,
           rewrite: bool, corrections: dict[str, str] | None = None) -> Path:
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="src")
    for track in tracks:
        if track.track_type == "subtitle":
            track.subtitle_convert, track.language = "srt", "fre"
            track.subtitle_corrections = dict(corrections or {})
    output = tmp_path / f"out_{backend}_{sync_mode}.mkv"
    config = RemuxConfig(sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
                         track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
                         mux_backend=backend, work_dir=tmp_path / f"work_{backend}_{sync_mode}",
                         sync_mode=sync_mode,
                         sync_calibrations={} if calibration is None else {"0": calibration.to_dict()})
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=rewrite)
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    return output


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("sync_mode", ["container", "physical"])
def test_converted_track_follows_the_calibration_on_every_remux_route(tmp_path, backend, sync_mode) -> None:
    output = _remux(tmp_path, _source(tmp_path), backend, sync_mode, SILENCE, rewrite=True)
    # Réplique coupée par le silence comme l'image le serait : [1 s, 2 s) puis [5 s, 6 s).
    assert _text(output) == [(1000, 1000, "Bonjour."), (5000, 1000, "Bonjour.")]


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_conversion_happens_without_sync_and_with_rewrite_disabled(tmp_path, backend) -> None:
    output = _remux(tmp_path, _source(tmp_path, 300.0), backend, "container", None, rewrite=False)
    assert _text(output) == [(300_000, 2000, "Bonjour.")]  # départ tardif gardé


def _image_key(source: Path) -> str:
    from core.subtitles.sources import load_bitmap_track

    return next(cue.image for cue in load_bitmap_track(source, 1).cues() if cue.image)


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("sync_mode", ["container", "physical"])
def test_reviewed_text_replaces_the_ocr_on_every_remux_route(tmp_path, backend, sync_mode) -> None:
    """Relecture OCR (étape 4) : texte relu de la piste écrit à la place de l'OCR, placé comme lui."""
    source = _source(tmp_path)
    output = _remux(tmp_path, source, backend, sync_mode, SILENCE, rewrite=True,
                    corrections={_image_key(source): "Salut.\n(Bas)"})
    assert _text(output) == [(1000, 1000, "Salut.\n(Bas)"), (5000, 1000, "Salut.\n(Bas)")]


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_converted_track_on_the_encode_routes(tmp_path, backend) -> None:
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.encode import EncodeConfig, EncodeWorkflow, VideoEncodeSettings

    source = _source(tmp_path)
    for reviewed in ((), ((_image_key(source), "Salut."),)):
        config = EncodeConfig(
            source=source, output=tmp_path / f"encode_{backend}_{len(reviewed)}.mkv",
            work_dir=tmp_path / f"encode_work_{backend}_{len(reviewed)}",
            video=VideoEncodeSettings(codec="copy"), audio_tracks=[], copy_subtitles=False,
            subtitle_tracks=[(source, 1)], keep_chapters=False, mux_backend=backend,
            track_time_offsets=[TrackOffset("subtitle", source, 1, calibration=SILENCE.to_dict())],
            subtitle_entry_ids=["sous-titre"], subtitle_conversions={"sous-titre": ("srt", "fre", reviewed)})
        workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", sync_rewrite_enabled=False, generate_nfo=False)
        state = wait_task(workflow.run(config), timeout=180.0)
        assert state["failed"] is None, state["failed"]
        text = "Salut." if reviewed else "Bonjour."  # texte relu à la place de l'OCR
        assert [(start, line) for start, _duration, line in _text(config.output, language=False)] == [
            (1000, text), (5000, text)]


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("shift, expected", [(400, [(1400, 2000, "Bonjour.")]), (-1500, [(0, 1500, "Bonjour.")])])
def test_forced_container_offset_is_kept_by_a_physical_conversion(tmp_path, backend, shift, expected) -> None:
    source = _source(tmp_path)
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="src")
    for track in tracks:
        if track.track_type == "subtitle":
            track.subtitle_convert, track.language = "srt", "fre"
            track.time_shift_ms, track.sync_rewrite_mode = shift, "offset"
    output = tmp_path / f"forced_{backend}.mkv"
    config = RemuxConfig(sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
                         track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
                         mux_backend=backend, work_dir=tmp_path / f"forced_work_{backend}", sync_mode="physical")
    state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    assert _text(output) == expected  # réplique à cheval sur zéro rognée, jamais perdue


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_vobsub_is_converted_on_the_remux_routes(tmp_path, backend) -> None:
    from tests.test_subtitles_vobsub import _mkv as vobsub_mks
    from tests.test_subtitles_vobsub import shown

    subtitle = tmp_path / "in.mks"
    vobsub_mks(subtitle, [(1000, None, shown(176, rows=[[1] * 20] * 12))])  # 176 unités ≈ 2,003 s
    source = tmp_path / "vobsub.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-copyts", "-i", str(subtitle),
            "-map", "0:v", "-map", "1:s", "-c:v", "ffv1", "-c:s", "copy", str(source))
    output = _remux(tmp_path, source, backend, "container", SILENCE, rewrite=True)
    texts = _text(output)
    assert [(start, text) for start, _duration, text in texts] == [(1000, "Bonjour."), (5000, "Bonjour.")]
    assert [duration for _start, duration, _text in texts] == [1000, 1002]  # 176 unités SPU : fin à 3 002,49 ms


def _mp4_vobsub(tmp_path: Path, origin_s: float = 0.0) -> Path:
    """VobSub « Bonjour. » de 1 s à 3,002 s (176 unités SPU) dans un MP4 commençant à ``origin_s`` (palette YCbCr)."""
    from tests.test_subtitles_vobsub import _mkv as vobsub_mks
    from tests.test_subtitles_vobsub import shown

    subtitle = tmp_path / "in.mks"
    vobsub_mks(subtitle, [(1000, None, shown(176, rows=[[1] * 20] * 12))])
    source = tmp_path / "vobsub.mp4"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-copyts", "-i", str(subtitle),
            "-map", "0:v", "-map", "1:s", "-c:v", "mpeg4", "-c:s", "copy",
            *(["-output_ts_offset", f"{origin_s}"] if origin_s else []), str(source))
    return source


#: Répliques attendues après le silence de 3 s à 2 s : (début, durée) en ms, fin à 3,002 s (176 unités SPU).
_MP4_TEXTS = [(1000, 1000, "Bonjour."), (5000, 1002, "Bonjour.")]


@pytest.mark.parametrize("origin_s", [0.0, 5.0])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("sync_mode", ["container", "physical"])
def test_vobsub_of_an_mp4_is_converted_on_the_remux_routes(tmp_path, backend, sync_mode, origin_s) -> None:
    output = _remux(tmp_path, _mp4_vobsub(tmp_path, origin_s), backend, sync_mode, SILENCE, rewrite=True)
    assert _text(output) == _MP4_TEXTS


@pytest.mark.parametrize("origin_s", [0.0, 5.0])
@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_vobsub_of_an_mp4_is_converted_on_the_encode_routes(tmp_path, backend, origin_s) -> None:
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.encode import EncodeConfig, EncodeWorkflow, VideoEncodeSettings

    source = _mp4_vobsub(tmp_path, origin_s)
    config = EncodeConfig(
        source=source, output=tmp_path / f"encode_{backend}.mkv", work_dir=tmp_path / f"encode_work_{backend}",
        video=VideoEncodeSettings(codec="copy"), audio_tracks=[], copy_subtitles=False,
        subtitle_tracks=[(source, 1)], keep_chapters=False, mux_backend=backend,
        track_time_offsets=[TrackOffset("subtitle", source, 1, calibration=SILENCE.to_dict())],
        subtitle_entry_ids=["sous-titre"], subtitle_conversions={"sous-titre": ("srt", "fre", ())})
    state = wait_task(EncodeWorkflow(ffmpeg_bin="ffmpeg", sync_rewrite_enabled=False, generate_nfo=False).run(config),
                      timeout=180.0)
    assert state["failed"] is None, state["failed"]
    assert _text(config.output, language=False) == _MP4_TEXTS


@pytest.mark.parametrize("origin_s", [0.0, 5.0])
def test_vobsub_of_an_mp4_is_extracted_as_srt(tmp_path, origin_s) -> None:
    from core.jobs import extract as ex
    from tests.test_ocr_text import _session

    source = _mp4_vobsub(tmp_path, origin_s)
    info = FileInspector().inspect(source)
    output = tmp_path / "piste.srt"
    ex.extract(info, ex.plan_track(info, str(info.subtitle_tracks[0].index), convert="srt"), output,
               tools=ex.ExtractTools("ffmpeg", ffprobe="ffprobe"), run=lambda *_a: None, ocr=_session())
    assert output.read_text(encoding="utf-8").split("\n")[1:3] == ["00:00:01,000 --> 00:00:03,002", "Bonjour."]  # 176 unités SPU


@pytest.mark.parametrize(("show_s", "duration"), [(1.0, 10), (14.0, 18)])  # 14 s : au-delà de la fenêtre de sonde
def test_an_open_last_image_of_a_late_ts_track_ends_with_the_media(tmp_path, show_s, duration) -> None:
    """Dernière image sans effacement d'une piste TS commençant après la vidéo : réplique placée depuis le départ de
    la vidéo, jusqu'à la fin du média (axe de la sortie), jamais au-delà du retard de la piste."""
    from core.jobs import extract as ex
    from tests.test_ocr_text import _session

    sup_path = tmp_path / "in.sup"
    sup_path.write_bytes(sup((show_s, show([[1] * 20] * 12))))
    source = tmp_path / "late.m2ts"
    _ffmpeg("-f", "lavfi", "-i", f"color=s=64x64:r=25:d={duration}", "-copyts", "-i", str(sup_path), "-map", "0:v",
            "-map", "1:s", "-c:v", "mpeg2video", "-c:s", "copy", "-f", "mpegts", str(source))
    info = FileInspector().inspect(source)
    output = tmp_path / "piste.srt"
    plan = ex.plan_track(info, str(info.subtitle_tracks[0].index), convert="srt", language="fre")  # PGS d'un TS : und
    ex.extract(info, plan, output, tools=ex.ExtractTools("ffmpeg", ffprobe="ffprobe"), run=lambda *_a: None,
               ocr=_session())
    end = round((info.duration_s or 0) * 1000)
    assert duration * 1000 - 100 <= end <= duration * 1000 + 200  # durée du média (format), départ de la vidéo
    stamp = f"00:00:{end // 1000:02d},{end % 1000:03d}"
    assert output.read_text(encoding="utf-8").split("\n")[1] == f"00:00:{int(show_s):02d},000 --> {stamp}"


def test_edited_language_is_written_in_the_extracted_matroska(tmp_path) -> None:
    from core.jobs import extract as ex
    from tests.test_ocr_text import _session

    source = _source(tmp_path)
    info = FileInspector().inspect(source)
    stream = info.subtitle_tracks[0].index
    output = tmp_path / "piste.mks"
    ex.extract(info, ex.plan_track(info, str(stream), convert="srt", container=True, language="fre"), output,
               tools=ex.ExtractTools("ffmpeg", ffprobe="ffprobe"), run=lambda *_a: None, ocr=_session())
    assert MatroskaReader(output).tracks()[0].language == "fre"
