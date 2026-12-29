"""Extraction d'un sous-titre retouché : même format et même chronologie que l'extraction ordinaire, répliques non
retouchées inchangées ; texte, image, conversion OCR, lecture unique d'une playlist Blu-ray P7."""
from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.inspector import FileInspector
from core.jobs import extract as ex
from core.jobs.constants import EXIT_VALIDATION, EXIT_WORKFLOW
from core.jobs.errors import JobError
from core.matroska.mux_plan import MatroskaMuxPlan, MatroskaMuxTrack
from core.matroska.reader import MatroskaReader
from core.matroska.writer import MatroskaWriter
from core.ocr.engine import OcrSession, SimulatedOcrEngine
from core.service import ApiError, call
from core.service.catalog import CATALOG
from core.subtitles.bitmap_artifact import source_track
from core.subtitles.cue_edits import CueEdits, EditedTrack
from core.subtitles.cues import read_subtitle_cues
from core.subtitles.sources import load_bitmap_track
from tests.test_extract_ocr import _ctx
from tests.test_ocr_text import _reader
from tests.test_subtitles_pgs import clear, show, sup

from .test_bitmap_rewrite_remux import _ffmpeg
from .test_subtitle_edits_routes import ASS, SRT, VTT, _pgs_film, _retouched, _text_film

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                reason="ffmpeg/ffprobe requis")

TOOLS = ex.ExtractTools("ffmpeg", ffprobe="ffprobe")


def _extract(source: Path, output: Path, *, edits: CueEdits | None = None, container: bool = False,
             convert: str | None = None, pass_source: Any = None, warnings: list[str] | None = None) -> Path:
    from core.service.context import CancelToken

    info = FileInspector().inspect(source)
    plan = ex.plan_track(info, "s:0", container=container, convert=convert, edits=edits,
                         language="fre" if convert else "")
    assert plan.plan is not None and output.suffix == plan.plan.extension
    return ex.extract(info, plan, output, tools=TOOLS, run=ex.tool_runner(CancelToken()), source=pass_source,
                      ocr=OcrSession(lambda: SimulatedOcrEngine(read=_reader)) if convert else None,
                      warn=(warnings if warnings is not None else []).append)


def _times(path: Path) -> list[tuple[float, float, str]]:
    return [(cue.start_ms, cue.end_ms, cue.plain) for cue in read_subtitle_cues(path, 0).cues]


@pytest.mark.parametrize("name, content", [("in.srt", SRT), ("in.vtt", VTT), ("in.ass", ASS)])
@pytest.mark.parametrize("container", [False, True])
@pytest.mark.parametrize("origin_s", [0.0, 5.0])
def test_a_retouched_text_track_keeps_the_format_and_the_times_of_its_extraction(tmp_path, qt_app, name, content,
                                                                                 container, origin_s) -> None:
    source = _text_film(tmp_path, name, content, origin_s=origin_s)
    edits = _retouched(EditedTrack.of(read_subtitle_cues(source, 1)))
    suffix = ".mks" if container else Path(name).suffix
    plain = _extract(source, tmp_path / f"brut{suffix}", container=container)
    first, _second, third = _times(plain)
    edited = _extract(source, tmp_path / f"retouche{suffix}", edits=edits, container=container)
    assert _times(edited) == [(first[0], first[1] + 500, "Un bis"), third]
    if not container and name == "in.ass":
        assert "[V4+ Styles]" in edited.read_text(encoding="utf-8")


def test_the_matroska_copy_keeps_the_language_title_and_flags(tmp_path, qt_app) -> None:
    source = tmp_path / "film.mkv"
    raw = _text_film(tmp_path, "in.srt", SRT).rename(tmp_path / "brut.mkv")
    _ffmpeg("-i", str(raw), "-map", "0", "-c", "copy", "-metadata:s:s:0", "language=fre", "-metadata:s:s:0",
            "title=Forcés", "-disposition:s:0", "forced+hearing_impaired+comment", str(source))
    edits = _retouched(EditedTrack.of(read_subtitle_cues(source, 1)))
    output = _extract(source, tmp_path / "o.mks", edits=edits, container=True)
    (track,) = FileInspector().inspect(output).subtitle_tracks
    assert (track.title, track.forced, track.default) == ("Forcés", True, False)
    assert track.raw["disposition"]["hearing_impaired"] and track.raw["disposition"]["comment"]
    assert MatroskaReader(output).tracks()[0].language == MatroskaReader(source).tracks()[1].language == "fre"


@pytest.mark.parametrize("container", [False, True])
def test_a_retouched_image_track_stays_an_image_track(tmp_path, qt_app, container) -> None:
    source = _pgs_film(tmp_path)
    edits = _retouched(EditedTrack(tuple(load_bitmap_track(source, 1).cues())))
    warnings: list[str] = []
    output = _extract(source, tmp_path / f"o{'.mks' if container else '.sup'}", edits=edits, container=container,
                      warnings=warnings)
    states = load_bitmap_track(output, 0).track.states
    assert [(round(state.start_ns / 1e6), round((state.end_ns or 0) / 1e6)) for state in states] == [
        (1000, 3500), (6000, 7000)]
    assert len(warnings) == 1 and "texte, scission et fusion sans effet" in warnings[0]


def test_flags_and_title_of_an_image_track_come_from_the_file(tmp_path) -> None:
    """Drapeaux et titre relevés par la sonde réelle : ce qu'écrit l'extraction d'une piste lue par FFmpeg."""
    source, film = tmp_path / "piste.sup", tmp_path / "film.mkv"
    source.write_bytes(sup((1000, show()), (3000, clear())))
    _ffmpeg("-i", str(source), "-map", "0", "-c", "copy", "-metadata:s:0", "title=Forcés", "-metadata:s:0", "language=fre",
            "-disposition:0", "default+forced+hearing_impaired", str(film))
    track = load_bitmap_track(film, None)
    assert (track.title, track.language, track.flags) == ("Forcés", "fre", {"default", "forced", "hearing_impaired"})
    written = source_track(film, track)
    assert (written.name, written.flag_default, written.flag_forced, written.flag_hearing_impaired) == (
        "Forcés", True, True, True)


def test_an_image_track_read_outside_matroska_keeps_its_flags(tmp_path, qt_app) -> None:
    """Drapeaux et titre de l'extraction ordinaire : absent, FlagDefault vaudrait « par défaut »."""
    source = tmp_path / "piste.sup"
    source.write_bytes(sup((1000, show()), (3000, clear()), (6000, show()), (7000, clear())))
    edits = _retouched(EditedTrack(tuple(load_bitmap_track(source, None).cues())))
    plain = _extract(source, tmp_path / "copie.mks", container=True)
    edited = _extract(source, tmp_path / "retouche.mks", edits=edits, container=True)
    (before,), (after,) = (FileInspector().inspect(path).subtitle_tracks for path in (plain, edited))
    assert after.raw["disposition"] == before.raw["disposition"] and not after.default
    bitmap = replace(load_bitmap_track(source, None), title="Forcés", flags=frozenset({"default", "forced", "comment"}))
    write = tmp_path / "drapeaux.mks"
    track = source_track(source, bitmap)
    MatroskaWriter().write(MatroskaMuxPlan(output=write, packets=iter(()), tracks=(
        MatroskaMuxTrack(source, track, 1, 1, patch_language=False, patch_name=False, patch_flags=False),)))
    (written,) = MatroskaReader(write).tracks()
    assert [(item.name, item.flag_default, item.flag_forced, item.flag_commentary, item.flag_hearing_impaired)
            for item in (track, written)] == [("Forcés", True, True, True, False)] * 2


def test_a_converted_track_takes_its_edits(tmp_path, qt_app) -> None:
    source = _pgs_film(tmp_path)
    edits = _retouched(EditedTrack(tuple(load_bitmap_track(source, 1).cues())))
    output = _extract(source, tmp_path / "o.srt", edits=edits, convert="srt")
    assert _times(output) == [(1000, 3500, "Un bis"), (6000, 7000, "Bonjour.")]


@pytest.mark.parametrize("suffix", [".srt", ".sup", ".mks"])
def test_a_playlist_read_once_takes_edits_made_on_the_playlist(tmp_path, qt_app, monkeypatch, suffix) -> None:
    """Artefact P7 en avance de 800 ms sur la lecture directe où les retouches ont été faites."""
    from core.bluray_p7 import subtitles as p7_subtitles

    lines = [[1] * 20] * 12

    def track(shift: float) -> bytes:
        return sup(*[(time + shift, data) for time, data in (
            (1.0, show(lines)), (3.0, clear()), (4.0, show([[1] * 60] * 12)), (5.0, clear()), (6.0, show(lines)),
            (7.0, clear()))])

    (tmp_path / "playlist.sup").write_bytes(track(0.0))
    (tmp_path / "passe.sup").write_bytes(track(0.8))
    artifact = tmp_path / "p7.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-copyts", "-i", str(tmp_path / "passe.sup"), "-map", "0:v",
            "-map", "1:s", "-c:v", "ffv1", "-c:s", "copy", str(artifact))
    monkeypatch.setattr(p7_subtitles, "write_sup",
                        lambda _reference, path, **_kwargs: Path(path).write_bytes(track(0.8)))
    bitmap = load_bitmap_track(tmp_path / "playlist.sup", 0)
    shift = bitmap.origin_ns / 1e6  # axe de la playlist : ses propres instants
    edits = _retouched(EditedTrack(tuple(bitmap.cues()))).translated(shift)
    prepared = SimpleNamespace(pgs_references={0: object()}, in_90k=0, out_90k=0, origin_90k=0, advance_ms=800,
                               tracks={0: 1}, path=artifact)
    source = SimpleNamespace(prepared=prepared, light=False)
    output = _extract(tmp_path / "playlist.sup", tmp_path / f"o{suffix}", edits=edits, pass_source=source,
                      convert="srt" if suffix == ".srt" else None, container=suffix == ".mks")
    if suffix == ".srt":
        assert _times(output) == [(1800, 4300, "Un bis"), (6800, 7800, "Bonjour.")]
    else:
        states = load_bitmap_track(output, 0).track.states
        assert [(round(state.start_ns / 1e6), round((state.end_ns or 0) / 1e6)) for state in states] == [
            (1800, 4300), (6800, 7800)]
    assert not list(tmp_path.glob("*.partial*"))


@pytest.mark.parametrize("kind", ["text", "image", "ocr"])
def test_a_track_with_every_cue_deleted_writes_nothing(tmp_path, qt_app, kind) -> None:
    source = _text_film(tmp_path, "in.srt", SRT) if kind == "text" else _pgs_film(tmp_path)
    track = EditedTrack.of(read_subtitle_cues(source, 1)) if kind == "text" else EditedTrack(
        tuple(load_bitmap_track(source, 1).cues()))
    output = tmp_path / ("vide.sup" if kind == "image" else "vide.srt")
    with pytest.raises(JobError, match="aucune réplique") as caught:
        _extract(source, output, edits=track.without_rows(track.rows), convert="srt" if kind == "ocr" else None)
    assert caught.value.exit_code == EXIT_WORKFLOW
    assert not list(tmp_path.glob("vide*"))


def test_the_operation_and_the_command_take_the_document_of_the_job(tmp_path, qt_app) -> None:
    import argparse

    from cli.extract import add_extract_parser, build_request

    raw = _text_film(tmp_path, "in.srt", SRT).rename(tmp_path / "brut.mkv")
    source = tmp_path / "film.mkv"
    _ffmpeg("-i", str(raw), "-f", "lavfi", "-i", "sine=d=2", "-map", "0", "-map", "0:s", "-map", "1:a", "-c:v", "copy",
            "-c:s", "copy", "-c:a", "ac3", str(source))
    document = _retouched(EditedTrack.of(read_subtitle_cues(source, 1))).to_dict()
    other = EditedTrack.of(read_subtitle_cues(source, 2))
    ctx = _ctx(lambda: SimulatedOcrEngine(read=_reader))
    items = [{"track": "s:0", "output": str(tmp_path / "a.srt"), "subtitle_edits": document},
             {"track": "s:1", "output": str(tmp_path / "b.srt"),
              "subtitle_edits": other.without_rows([other.rows[0]]).to_dict()},
             {"track": "s:0", "output": str(tmp_path / "c.srt")}]
    call(CATALOG, "media.extract", {"source": str(source), "items": items}, ctx)
    assert [[text for _start, _end, text in _times(tmp_path / name)] for name in ("a.srt", "b.srt", "c.srt")] == [
        ["Un bis", "Trois"], ["Deux", "Trois"], ["Un", "Deux", "Trois"]]

    def refused(item: dict[str, Any]) -> Exception:
        with pytest.raises(ApiError) as caught:
            call(CATALOG, "media.extract", {"source": str(source), "dry_run": True, "items": [item]}, ctx)
        return caught.value

    audio = refused({"track": "a:0", "subtitle_edits": document})
    assert isinstance(audio, JobError) and audio.exit_code == EXIT_VALIDATION
    assert "subtitle_edits" in str(refused({"attachment": "0", "subtitle_edits": document}))
    assert "version" in str(refused({"track": "s:0", "subtitle_edits": {**document, "version": 2}}))

    path = tmp_path / "retouches.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    parser = argparse.ArgumentParser()
    add_extract_parser(parser.add_subparsers())
    base = ["extract", "-i", "f.mkv", "--subtitle-edits", str(path)]
    assert build_request(parser.parse_args([*base, "--track", "s:0"]))["items"][0]["subtitle_edits"] == document
    for selection in (["--all"], ["--track", "s:0", "--track", "s:1"], ["--attachment", "0"]):
        with pytest.raises(JobError, match="une piste"):
            build_request(parser.parse_args([*base, *selection]))
