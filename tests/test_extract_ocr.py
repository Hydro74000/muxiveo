"""Extraction d'une piste image en SRT par OCR (lot B14, étape 2) : plans, extraction réelle d'un .sup avec un moteur
simulé, opération media.extract (port ocr_engine, refus explicites), commande extract, menu du panneau Conteneur."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core import plugins
from core.inspector import FileInfo, HDRType, SubtitleTrack
from core.jobs import extract as ex
from core.jobs.constants import EXIT_VALIDATION
from core.jobs.errors import JobError
from core.ocr.engine import OcrUnavailable, SimulatedOcrEngine
from core.ocr.native import conversion_unavailable
from core.service import ExecutionContext, ListSink, call
from core.service.catalog import CATALOG
from core.service.ops import extract as extract_ops
from core.subtitles.ocr_text import ocr_track_text, projected, srt_content
from core.subtitles.sources import load_bitmap_track
from tests.test_ocr_text import _reader, _session, _sup


def _info(path: Path, language: str = "fre") -> FileInfo:
    return FileInfo(path=path, format="sup", duration_s=10.0, size_bytes=1, bit_rate=1, video_tracks=[],
                    audio_tracks=[], attachments=[], hdr_type=HDRType.NONE,
                    subtitle_tracks=[SubtitleTrack(0, "hdmv_pgs_subtitle", language, None)])


def _expected(source: Path) -> str:
    return srt_content(projected(ocr_track_text(load_bitmap_track(source), _session(), "fre"), None))


def test_plans_convert_image_subtitles_only(tmp_path: Path) -> None:
    info = _info(tmp_path / "piste.sup")
    plan = ex.plan_track(info, "s:0", convert="srt")
    assert plan.ocr and plan.plan.extension == ".srt" and plan.default_name.endswith(".srt")
    assert ex.plan_track(info, "s:0", convert="srt", container=True).plan.extension == ".mks"
    mixed = FileInfo(path=tmp_path / "f.mkv", format="matroska", duration_s=1.0, size_bytes=1, bit_rate=1,
                     video_tracks=[], audio_tracks=[], attachments=[], hdr_type=HDRType.NONE,
                     subtitle_tracks=[SubtitleTrack(0, "subrip", "fre", None),
                                      SubtitleTrack(1, "dvd_subtitle", "fre", None)])
    with pytest.raises(JobError, match="réservée aux sous-titres image") as caught:
        ex.plan_track(mixed, "s:0", convert="srt")
    assert caught.value.exit_code == EXIT_VALIDATION
    plans = ex.plan_all(mixed, convert="srt")
    assert [(plan.stream_index, plan.ocr) for plan in plans] == [(0, False), (1, True)]


def test_extract_writes_the_srt_of_a_sup(tmp_path: Path) -> None:
    source = _sup(tmp_path)
    info = _info(source)
    output = tmp_path / "sortie.srt"
    warnings: list[str] = []
    ex.extract(info, ex.plan_track(info, "s:0", convert="srt"), output, tools=ex.ExtractTools("ffmpeg"),
               run=lambda *_a: None, ocr=_session(), warn=warnings.append)
    assert output.read_text(encoding="utf-8") == _expected(source)
    assert any("douteuse" in warning for warning in warnings) and any("sans texte" in w for w in warnings)
    assert not list(tmp_path.glob("*.partial"))


def _ctx(factory, sink: ListSink | None = None) -> ExecutionContext:
    return ExecutionContext.create(SimpleNamespace(tool_ffmpeg="ffmpeg", tool_ffprobe="ffprobe",
                                                   tool_mediainfo="mediainfo"), sink or ListSink(),
                                   ports={"ocr_engine": factory})


def test_operation_converts_and_refuses_explicitly(tmp_path: Path, monkeypatch) -> None:
    source = _sup(tmp_path)
    monkeypatch.setattr(extract_ops.FileInspector, "inspect", lambda self, path: _info(source))
    sink = ListSink()
    request = {"source": str(source), "items": [{"track": "s:0", "output": str(tmp_path / "o.srt")}],
               "subtitle_convert": "srt"}
    result: Any = call(CATALOG, "media.extract", {**request, "dry_run": True},
                       _ctx(lambda: SimulatedOcrEngine(read=_reader)))
    assert result.outputs[0]["format"] == "SRT (OCR)" and not (tmp_path / "o.srt").exists()
    call(CATALOG, "media.extract", request, _ctx(lambda: SimulatedOcrEngine(read=_reader), sink))
    assert (tmp_path / "o.srt").read_text(encoding="utf-8") == _expected(source)
    assert any(e.to_dict().get("code") == "ocr" for e in sink.events if e.type.value == "warning")

    def missing():
        raise OcrUnavailable("OCR non installé")

    for factory, reason in ((missing, "non installé"),
                            (lambda: SimulatedOcrEngine(read=_reader, models={"eng": "sim"}), "sans modèle")):
        with pytest.raises(JobError, match=reason):
            call(CATALOG, "media.extract", {**request, "force": True}, _ctx(factory))


def test_cli_passes_the_conversion() -> None:
    import argparse

    from cli.extract import add_extract_parser, build_request

    parser = argparse.ArgumentParser()
    add_extract_parser(parser.add_subparsers())
    args = parser.parse_args(["extract", "-i", "f.mkv", "--track", "s:0", "--subtitle-convert", "srt"])
    assert build_request(args)["subtitle_convert"] == "srt"


def test_menu_availability_follows_the_installed_extension(tmp_path: Path, monkeypatch) -> None:
    assert conversion_unavailable("fre") == "extension OCR non installée (page Extensions)"
    folder = tmp_path / "mvo-ocr"
    folder.mkdir()
    (folder / "routes.json").write_text(json.dumps({"languages": {"fra": "ppocr-v6-small"}}), encoding="utf-8")
    monkeypatch.setattr(plugins, "installed_plugin", lambda spec, *a, **k: SimpleNamespace(path=folder))
    assert conversion_unavailable("fre") == "" and conversion_unavailable("fra") == ""
    assert conversion_unavailable("srp") == "langue « srp » sans modèle OCR"
    assert conversion_unavailable("und") == "langue « und » sans modèle OCR"


def test_panel_offers_ocr_extraction_for_image_tracks(qt_app, tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtWidgets import QFileDialog

    from ui.panels.remux_panel import panel as panel_module
    from ui.panels.remux_panel.panel import RemuxPanel

    source = _sup(tmp_path)
    info = _info(source)
    started: list[Any] = []
    monkeypatch.setattr(panel_module, "start_extraction", lambda info_, targets, **kwargs: started.append(targets)
                        or SimpleNamespace(connect_terminal=lambda **_k: None))
    filters: list[str] = []

    def dialog(_parent, _title, _start, file_filter, **_kwargs):
        filters.extend(file_filter.split(";;"))
        return str(tmp_path / "o.srt"), filters[0]

    monkeypatch.setattr(QFileDialog, "getSaveFileName", dialog)
    monkeypatch.setattr(panel_module, "confirm_output", lambda _parent, _path: object())
    fake = SimpleNamespace(
        _config=SimpleNamespace(tool_ffmpeg="ffmpeg", tool_dovi_tool="dovi_tool", tool_hdr10plus="hdr10plus_tool",
                                tool_ffprobe="ffprobe"),
        _find_source=lambda _id: SimpleNamespace(path=source, info=info),
        _can_start_auxiliary_operation=lambda: True,
        extract_started=SimpleNamespace(emit=lambda *_a: None),
        log_message=SimpleNamespace(emit=lambda *_a: None))
    from types import MethodType

    fake._start_extraction = MethodType(RemuxPanel._start_extraction, fake)
    RemuxPanel._on_extract_track(fake, SimpleNamespace(file_id="src", mkv_tid=0), "ocr")
    assert filters == ["SubRip (*.srt)", "Matroska (*.mks)"]
    ((plan, output),) = started[0]
    assert plan.ocr and output == tmp_path / "o.srt"
    entry = SimpleNamespace(orig_codec="hdmv_pgs_subtitle", codec="hdmv_pgs_subtitle", language="fre")
    from core.i18n import translate_text

    assert RemuxPanel._ocr_conversion_for(SimpleNamespace(), entry) == translate_text(
        "extension OCR non installée (page Extensions)")
    text = SimpleNamespace(orig_codec="subrip", codec="subrip", language="fre")
    assert RemuxPanel._ocr_conversion_for(SimpleNamespace(), text) is None
