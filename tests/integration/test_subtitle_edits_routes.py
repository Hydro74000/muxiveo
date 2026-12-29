"""Retouches des répliques sur les quatre routes de remux (conteneur / physique × FFmpeg / natif) et les deux routes
d'encodage : piste relue dans le MKV final aux temps absolus attendus, texte et image, avec ou sans synchro,
réécriture désactivée comprise."""
from __future__ import annotations

import shlex
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from core.inspector import FileInspector
from core.matroska.reader import MatroskaReader
from core.ocr import engine as ocr_engine
from core.subtitles.cue_edits import CueEdits, EditedTrack
from core.subtitles.cues import read_subtitle_cues
from core.subtitles.sources import load_bitmap_track
from core.workflows.remux import RemuxWorkflow
from core.workflows.remux_models import RemuxConfig, SourceInput, tracks_from_file_info
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests.test_ocr_text import _reader
from tests.test_subtitles_pgs import clear, show, sup
from tests.test_subtitles_vobsub import shown

from ._synth import wait_task
from .test_bitmap_rewrite_remux import _ffmpeg
from .test_subtitle_sources import _idx_sub

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                       reason="ffmpeg/ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

SILENCE = SyncCalibration((SyncSegment(0, 0), SyncSegment(6_500, 3_000)))  # 3 s de silence ajoutées à 6,5 s
ROUTES = [(backend, mode) for backend in ("ffmpeg", "native") for mode in ("container", "physical")]

SRT = "1\n00:00:01,000 --> 00:00:02,000\nUn\n\n2\n00:00:03,000 --> 00:00:04,000\nDeux\n\n" \
      "3\n00:00:06,000 --> 00:00:07,000\nTrois\n"
VTT = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000 line:10%\nUn\n\n00:00:03.000 --> 00:00:04.000\nDeux\n\n" \
      "00:00:06.000 --> 00:00:07.000 align:start\nTrois\n"
ASS = """[Script Info]
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\i1}Un
Dialogue: 0,0:00:03.00,0:00:04.00,Default,,0,0,0,,Deux
Dialogue: 0,0:00:06.00,0:00:07.00,Default,,0,0,0,,Trois
"""


@pytest.fixture(autouse=True)
def simulated_ocr(monkeypatch):
    monkeypatch.setattr(ocr_engine, "installed_engine_factory",
                        lambda: lambda: ocr_engine.SimulatedOcrEngine(read=_reader))


def _film(tmp_path: Path, subtitle: Path, *, origin_s: float = 0.0) -> Path:
    """Vidéo FFV1 et sous-titre copié (instants gardés, fichier commençant à ``origin_s``)."""
    source = tmp_path / "film.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-copyts", "-i", str(subtitle), "-map", "0:v", "-map", "1:s",
            "-c:v", "ffv1", "-c:s", "copy", *(["-output_ts_offset", f"{origin_s}"] if origin_s else []), str(source))
    return source


def _text_film(tmp_path: Path, name: str, content: str, *, origin_s: float = 0.0) -> Path:
    subtitle = tmp_path / name
    subtitle.write_text(content, encoding="utf-8")
    return _film(tmp_path, subtitle, origin_s=origin_s)


def _pgs_film(tmp_path: Path) -> Path:
    """PGS : « Bonjour. » 1–3 s, « Où / étiez-vous ? » 4–5 s, « Bonjour. » 6–7 s."""
    subtitle = tmp_path / "in.sup"
    lines = [[1] * 20] * 12
    subtitle.write_bytes(sup((0.0, clear()), (1.0, show(lines)), (3.0, clear()), (4.0, show([[1] * 60] * 12)),
                             (5.0, clear()), (6.0, show(lines)), (7.0, clear())))
    return _film(tmp_path, subtitle)


def _retouched(track: EditedTrack) -> CueEdits:
    """Première réplique prolongée d'une demi-seconde et réécrite, deuxième supprimée."""
    track = EditedTrack(track.source, track.retimed(track.rows[0], end_ms=track.rows[0].cue.end_ms + 500))
    track = EditedTrack(track.source, track.with_text(track.rows[0], "Un bis"))
    return EditedTrack(track.source, track.without_rows([track.rows[1]])).edits


def _remux(tmp_path: Path, source: Path, backend: str, sync_mode: str, edits: CueEdits, *, rewrite: bool = True,
           calibration: SyncCalibration | None = None, shift: int = 0, forced: bool = False, convert: str = "",
           fail: bool = False):
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="src")
    for track in tracks:
        if track.track_type == "subtitle":
            track.subtitle_edits, track.subtitle_convert, track.language = edits, convert, "fre"
            track.time_shift_ms, track.sync_rewrite_mode = shift, "offset" if forced else ""
    output = tmp_path / f"out_{backend}_{sync_mode}_{shift}.mkv"
    config = RemuxConfig(sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
                         track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
                         mux_backend=backend, work_dir=tmp_path / f"work_{backend}_{sync_mode}_{shift}",
                         sync_mode=sync_mode,
                         sync_calibrations={} if calibration is None else {"0": calibration.to_dict()})
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=rewrite)
    state = wait_task(workflow.run(config), timeout=180.0)
    if fail:
        return state["failed"]
    assert state["failed"] is None, state["failed"]
    return output


def _blocks(path: Path) -> tuple[str, list[tuple[int, int, str]]]:
    reader = MatroskaReader(path)
    (track,) = [item for item in reader.tracks() if item.track_type == 0x11]
    return track.codec_id, [(round(block.timestamp_ns / 1e6), round((block.duration_ns or 0) / 1e6),
                             block.payload.decode("utf-8")) for block in reader.blocks(track_numbers={track.number})]


@pytest.mark.parametrize("backend, sync_mode", ROUTES)
@pytest.mark.parametrize("name, content, codec, first, last", [
    ("in.srt", SRT, "S_TEXT/UTF8", "Un bis", "Trois"),
    ("in.vtt", VTT, "D_WEBVTT/SUBTITLES", "\nline:10%\nUn bis", "\nalign:start\nTrois"),
    ("in.ass", ASS, "S_TEXT/ASS", r"{\i1}Un bis", "Trois"),
])
def test_text_cues_are_written_retouched_without_sync(tmp_path, backend, sync_mode, name, content, codec, first,
                                                      last) -> None:
    """Réécriture désactivée ; styles ASS et réglages WebVTT gardés."""
    source = _text_film(tmp_path, name, content)
    edits = _retouched(EditedTrack.of(read_subtitle_cues(source, 1)))
    output = _remux(tmp_path, source, backend, sync_mode, edits, rewrite=False)
    found, blocks = _blocks(output)
    assert found == codec
    assert [(start, duration) for start, duration, _text in blocks] == [(1000, 1500), (6000, 1000)]
    assert [text.rsplit(",,", 1)[-1] if name == "in.ass" else text for _start, _duration, text in blocks] == [first, last]


@pytest.mark.parametrize("backend, sync_mode", ROUTES)
def test_retouches_are_made_before_the_sync(tmp_path, backend, sync_mode) -> None:
    source = _text_film(tmp_path, "in.srt", SRT, origin_s=5.0)  # axe source : départ du fichier retiré
    edits = _retouched(EditedTrack.of(read_subtitle_cues(source, 1)))
    output = _remux(tmp_path, source, backend, sync_mode, edits, calibration=SILENCE)
    assert _blocks(output)[1] == [(1000, 1500, "Un bis"), (6000, 500, "Trois"), (9500, 500, "Trois")]


@pytest.mark.parametrize("backend, sync_mode", ROUTES)
@pytest.mark.parametrize("shift", [400, -1500])
def test_a_forced_container_offset_is_kept_by_a_retouched_track(tmp_path, backend, sync_mode, shift) -> None:
    source = _text_film(tmp_path, "in.srt", SRT)
    edits = _retouched(EditedTrack.of(read_subtitle_cues(source, 1)))
    output = _remux(tmp_path, source, backend, sync_mode, edits, shift=shift, forced=True, rewrite=False)
    start = max(0, 1000 + shift)
    assert _blocks(output)[1] == [(start, 2500 + shift - start, "Un bis"), (6000 + shift, 1000, "Trois")]


@pytest.mark.parametrize("backend, sync_mode", ROUTES)
@pytest.mark.parametrize("shift", [0, 400, -1500])
def test_images_kept_as_images_take_their_new_times(tmp_path, backend, sync_mode, shift, monkeypatch) -> None:
    def no_ocr():
        raise AssertionError("OCR demandé sans conversion")

    monkeypatch.setattr(ocr_engine, "installed_engine_factory", no_ocr)
    source = _pgs_film(tmp_path)
    before = load_bitmap_track(source, 1)
    edits = _retouched(EditedTrack(tuple(before.cues())))  # texte saisi : sans effet sur une image, signalé
    output = _remux(tmp_path, source, backend, sync_mode, edits, shift=shift, rewrite=False)
    after = load_bitmap_track(output, 1)
    first, _second, third = (state.key for state in before.track.states)
    assert [(round(state.start_ns / 1e6), round((state.end_ns or 0) / 1e6), state.key) for state in after.track.states] == [
        (max(0, 1000 + shift), 3500 + shift, first), (6000 + shift, 7000 + shift, third)]


@pytest.mark.parametrize("backend, sync_mode", ROUTES)
def test_converted_images_take_their_edits(tmp_path, backend, sync_mode) -> None:
    source = _pgs_film(tmp_path)
    edits = _retouched(EditedTrack(tuple(load_bitmap_track(source, 1).cues())))
    output = _remux(tmp_path, source, backend, sync_mode, edits, convert="srt", calibration=SILENCE)
    codec, blocks = _blocks(output)
    assert codec == "S_TEXT/UTF8"
    assert blocks == [(1000, 2500, "Un bis"), (6000, 500, "Bonjour."), (9500, 500, "Bonjour.")]


@pytest.mark.parametrize("backend, sync_mode", ROUTES)
@pytest.mark.parametrize("kind", ["texte", "image", "converti"])
def test_a_track_with_every_cue_deleted_is_empty_or_refused(tmp_path, backend, sync_mode, kind) -> None:
    if kind == "texte":
        source = _text_film(tmp_path, "in.srt", SRT)
        track = EditedTrack.of(read_subtitle_cues(source, 1))
    else:
        source = _pgs_film(tmp_path)
        track = EditedTrack(tuple(load_bitmap_track(source, 1).cues()))
    edits, convert = track.without_rows(track.rows), "srt" if kind == "converti" else ""
    result = _remux(tmp_path, source, backend, sync_mode, edits, convert=convert, fail=backend == "ffmpeg")
    if backend == "ffmpeg":  # FFmpeg n'écrit pas de piste sans paquet
        assert result is not None
        return
    codec, blocks = _blocks(result)
    assert (codec, blocks) == ("S_HDMV/PGS" if kind == "image" else "S_TEXT/UTF8", [])


def _encode(tmp_path: Path, source: Path, backend: str, lines: list[dict], *, name: str = "", codec: str = "copy",
            rewrite: bool = False, fail: bool = False, subtitles: Path | None = None, preview: bool = False):
    """Encodage préparé par le pont du Conteneur : une ligne par élément de ``lines``, tirée du sous-titre de
    ``source`` ou du fichier ``subtitles`` ; ``preview`` : commandes annoncées seulement."""
    from core.workflows.encode import EncodeConfig, EncodeWorkflow, VideoEncodeSettings
    from core.workflows.encode.remux_bridge import merge_remux_into_encode_config

    video, *rest = tracks_from_file_info(FileInspector().inspect(source), file_id="src")
    subtitle = rest[0] if rest else video
    inputs = [SourceInput(path=source, file_index=0, tracks=[video])]
    if subtitles is not None:
        (subtitle, *_others) = tracks_from_file_info(FileInspector().inspect(subtitles), file_id="sub")
        inputs.append(SourceInput(path=subtitles, file_index=1, tracks=[]))
    copies = [replace(subtitle, entry_id=f"ligne-{rank}", language="fre", **line) for rank, line in enumerate(lines)]
    inputs[-1].tracks = [*inputs[-1].tracks, *copies]
    output = tmp_path / f"encode_{backend}_{name}.mkv"
    work = tmp_path / f"encode_work_{backend}_{name}"
    remux = RemuxConfig(sources=inputs, output=output, keep_chapters=False, mux_backend=backend,
                        track_order=[(item.file_index, track.mkv_tid, track.entry_id)
                                     for item in inputs for track in item.tracks])
    config = merge_remux_into_encode_config(
        EncodeConfig(source=source, output=output, work_dir=work, video=VideoEncodeSettings(codec=codec),
                     audio_tracks=[], keep_chapters=False), remux)
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", sync_rewrite_enabled=rewrite, generate_nfo=False)
    if preview:
        return workflow.preview_command(config)
    state = wait_task(workflow.run(config), timeout=180.0)
    if fail:
        return state["failed"]
    assert state["failed"] is None, state["failed"]
    return output


def _all_blocks(path: Path) -> list[tuple[str, list[tuple[int, int, str]]]]:
    reader = MatroskaReader(path)
    return [(track.codec_id, [(round(block.timestamp_ns / 1e6), round((block.duration_ns or 0) / 1e6),
                               block.payload.decode("utf-8", "replace"))
                              for block in reader.blocks(track_numbers={track.number})])
            for track in reader.tracks() if track.track_type == 0x11]


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("retouched_rank", [0, 1])
@pytest.mark.parametrize("codec", ["copy", "libx264"])
def test_only_the_retouched_line_of_a_stream_is_rewritten_by_the_encode(tmp_path, backend, retouched_rank, codec) -> None:
    """Deux lignes du même flux : l'une retouchée, l'autre copiée telle quelle, réécriture désactivée."""
    source = _text_film(tmp_path, "in.srt", SRT, origin_s=5.0)
    edits = _retouched(EditedTrack.of(read_subtitle_cues(source, 1)))
    lines = [{"subtitle_edits": edits if rank == retouched_rank else None} for rank in range(2)]
    found = _all_blocks(_encode(tmp_path, source, backend, lines, codec=codec))
    expected = [("S_TEXT/UTF8", [(1000, 1500, "Un bis"), (6000, 1000, "Trois")])
                if rank == retouched_rank else
                ("S_TEXT/UTF8", [(1000, 1000, "Un"), (3000, 1000, "Deux"), (6000, 1000, "Trois")])
                for rank in range(2)]
    assert found == expected


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("sync, expected", [
    ({"sync_calibration": SILENCE.to_dict()}, [(1000, 1500, "Un bis"), (6000, 500, "Trois"), (9500, 500, "Trois")]),
    ({"time_shift_ms": 400}, [(1400, 1500, "Un bis"), (6400, 1000, "Trois")]),
    ({"time_shift_ms": -1500, "sync_rewrite_mode": "offset"}, [(0, 1000, "Un bis"), (4500, 1000, "Trois")]),
])
def test_retouches_are_made_before_the_sync_by_the_encode(tmp_path, backend, sync, expected) -> None:
    source = _text_film(tmp_path, "in.srt", SRT)
    edits = _retouched(EditedTrack.of(read_subtitle_cues(source, 1)))
    ((_codec, blocks),) = _all_blocks(_encode(tmp_path, source, backend, [{"subtitle_edits": edits, **sync}]))
    assert blocks == expected


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
@pytest.mark.parametrize("convert", ["", "srt"])
def test_images_take_their_retouches_on_the_encode_routes(tmp_path, backend, convert) -> None:
    source = _pgs_film(tmp_path)
    before = load_bitmap_track(source, 1)
    edits = _retouched(EditedTrack(tuple(before.cues())))
    output = _encode(tmp_path, source, backend, [{"subtitle_edits": edits, "subtitle_convert": convert}])
    if convert:
        assert _all_blocks(output) == [("S_TEXT/UTF8", [(1000, 2500, "Un bis"), (6000, 1000, "Bonjour.")])]
        return
    first, _second, third = (state.key for state in before.track.states)
    assert [(round(state.start_ns / 1e6), round((state.end_ns or 0) / 1e6), state.key)
            for state in load_bitmap_track(output, 1).track.states] == [(1000, 3500, first), (6000, 7000, third)]


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_a_line_with_every_cue_deleted_is_empty_or_refused_by_the_encode(tmp_path, backend) -> None:
    source = _text_film(tmp_path, "in.srt", SRT)
    track = EditedTrack.of(read_subtitle_cues(source, 1))
    result = _encode(tmp_path, source, backend, [{"subtitle_edits": track.without_rows(track.rows)}],
                     fail=backend == "ffmpeg")
    if backend == "ffmpeg":
        assert result is not None
        return
    assert _all_blocks(result) == [("S_TEXT/UTF8", [])]


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_two_lines_of_an_external_dvd_subtitle_keep_their_own_edits(tmp_path, backend) -> None:
    """Ligne en double d'un ``.idx`` : son alias reste lisible avec son ``.sub``."""
    subtitles = _idx_sub(tmp_path / "fr", [("fr", [(1000, shown()), (4000, shown(x=300))])])
    source = tmp_path / "film.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-c:v", "ffv1", str(source))
    track = EditedTrack(tuple(load_bitmap_track(subtitles, 0).cues()), composed=False)
    lines = [{}, {"subtitle_edits": track.without_rows([track.rows[0]])}]
    output = _encode(tmp_path, source, backend, lines, subtitles=subtitles)
    assert [[round(state.start_ns / 1e6) for state in load_bitmap_track(output, rank).track.states]
            for rank in (1, 2)] == [[1000, 4000], [4000]]


def test_the_encode_preview_announces_each_line_of_a_stream(tmp_path) -> None:
    """Aperçu FFmpeg : deux lignes du même flux, la seconde retouchée et décalée ; rien n'est écrit."""
    source = _text_film(tmp_path, "in.srt", SRT)
    edits = _retouched(EditedTrack.of(read_subtitle_cues(source, 1)))
    before = set(tmp_path.iterdir())
    text = _encode(tmp_path, source, "ffmpeg", [{}, {"subtitle_edits": edits, "time_shift_ms": 400}], preview=True)
    assert set(tmp_path.iterdir()) == before
    command = next(line for line in text.splitlines() if not line.startswith("#"))
    assert "ligne" not in command and "Sous-titres convertis par OCR ou retouchés : 1" in text
    words = shlex.split("\n".join(line for line in text.splitlines() if not line.startswith("#")))
    inputs = [words[rank + 1] for rank, word in enumerate(words) if word == "-i"]
    maps = [words[rank + 1].split(":") for rank, word in enumerate(words) if word == "-map"]
    assert len(maps) == 3 and "-itsoffset" not in words, text
    first, second = maps[1:]
    assert Path(inputs[int(first[0])]).samefile(source) and first[1] == "1", text
    assert inputs[int(second[0])].endswith(".mks") and second[1] == "0", text
