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
from core.jobs.constants import EXIT_VALIDATION, EXIT_WORKFLOW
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
    RemuxPanel._on_extract_track(
        fake, SimpleNamespace(file_id="src", mkv_tid=0, language="fre", subtitle_corrections={"k": "Relu."},
                              subtitle_edits=None), "ocr")
    assert filters == ["SubRip (*.srt)", "Matroska (*.mks)"]
    ((plan, output),) = started[0]
    assert plan.ocr and output == tmp_path / "o.srt" and plan.corrections == (("k", "Relu."),)  # relecture suivie
    entry = SimpleNamespace(orig_codec="hdmv_pgs_subtitle", codec="hdmv_pgs_subtitle", language="fre")
    from core.i18n import translate_text

    assert RemuxPanel._ocr_conversion_for(SimpleNamespace(), entry) == translate_text(
        "extension OCR non installée (page Extensions)")
    text = SimpleNamespace(orig_codec="subrip", codec="subrip", language="fre")
    assert RemuxPanel._ocr_conversion_for(SimpleNamespace(), text) is None


# ── Relecture n° 1 (Gemini) : cas complémentaires ──────────────────────────────────────────────────────────────────
def test_sessions_are_closed_and_refusals_are_explicit(tmp_path: Path, monkeypatch) -> None:
    from core.ocr.engine import OcrLine

    source = _sup(tmp_path)
    monkeypatch.setattr(extract_ops.FileInspector, "inspect", lambda self, path: _info(source))
    engines: list[SimulatedOcrEngine] = []

    def factory(read=_reader, **options):
        def make() -> SimulatedOcrEngine:
            engines.append(SimulatedOcrEngine(read=read, **options))
            return engines[-1]
        return make

    request = {"source": str(source), "items": [{"track": "s:0", "output": str(tmp_path / "o.srt")}],
               "subtitle_convert": "srt"}
    call(CATALOG, "media.extract", request, _ctx(factory()))
    with pytest.raises(JobError, match="sans modèle"):
        call(CATALOG, "media.extract", {**request, "force": True}, _ctx(factory(models={"eng": "sim"})))
    with pytest.raises(JobError, match="aucun texte reconnu") as caught:
        call(CATALOG, "media.extract", {**request, "items": [{"track": "s:0", "output": str(tmp_path / "v.srt")}]},
             _ctx(factory(read=lambda _line: OcrLine("", 0.0), name="vide")))  # autre moteur : hors du cache
    assert caught.value.exit_code == EXIT_WORKFLOW and not (tmp_path / "v.srt").exists()  # rien publié
    assert engines and all(engine.closed for engine in engines)
    assert not list(tmp_path.glob("*.partial*"))


def test_text_track_and_attachment_cannot_be_converted(tmp_path: Path, monkeypatch) -> None:
    from core.service import ApiError

    info = FileInfo(path=tmp_path / "f.mkv", format="matroska", duration_s=1.0, size_bytes=1, bit_rate=1,
                    video_tracks=[], audio_tracks=[], attachments=[], hdr_type=HDRType.NONE,
                    subtitle_tracks=[SubtitleTrack(0, "subrip", "fre", None)])
    monkeypatch.setattr(extract_ops.FileInspector, "inspect", lambda self, path: info)
    with pytest.raises(JobError) as caught:
        call(CATALOG, "media.extract", {"source": str(info.path), "items": [{"track": "s:0"}],
                                        "subtitle_convert": "srt", "dry_run": True},
             _ctx(lambda: SimulatedOcrEngine(read=_reader)))
    assert caught.value.exit_code == EXIT_VALIDATION
    with pytest.raises(ApiError, match="réservé aux sous-titres image"):
        call(CATALOG, "media.extract", {"source": str(info.path), "items": [{"attachment": "0"}],
                                        "subtitle_convert": "srt", "dry_run": True},
             _ctx(lambda: SimulatedOcrEngine(read=_reader)))
    with pytest.raises(JobError, match="conversion inconnue"):
        ex.plan_all(info, convert="vtt")


def test_bluray_pass_sup_is_used_then_removed(tmp_path: Path, monkeypatch) -> None:
    from core.bluray_p7 import subtitles as p7_subtitles
    from core.bluray_p7.pgs import PgsDecodeError

    sup_bytes = _sup(tmp_path).read_bytes()
    info = _info(tmp_path / "playlist.mpls")
    prepared = SimpleNamespace(pgs_references={0: object()}, in_90k=0, out_90k=0, origin_90k=0, advance_ms=0)
    seen: list[Path] = []

    def write_sup(_reference, path, **_kwargs):
        seen.append(Path(path))
        Path(path).write_bytes(sup_bytes)

    monkeypatch.setattr(p7_subtitles, "write_sup", write_sup)
    output = tmp_path / "p7.srt"
    ex.extract(info, ex.plan_track(info, "s:0", convert="srt"), output, tools=ex.ExtractTools("ffmpeg"),
               run=lambda *_a: None, ocr=_session(), source=SimpleNamespace(prepared=prepared))
    assert output.read_text(encoding="utf-8") == _expected(_sup(tmp_path))
    assert seen and not seen[0].exists()

    def broken(_reference, path, **_kwargs):
        Path(path).write_bytes(b"PG")
        raise PgsDecodeError("segment tronqué")

    monkeypatch.setattr(p7_subtitles, "write_sup", broken)
    with pytest.raises(JobError, match="Extraction PGS") as caught:
        ex.extract(info, ex.plan_track(info, "s:0", convert="srt"), tmp_path / "p7b.srt",
                   tools=ex.ExtractTools("ffmpeg"), run=lambda *_a: None, ocr=_session(),
                   source=SimpleNamespace(prepared=prepared))
    assert caught.value.exit_code == EXIT_WORKFLOW and not list(tmp_path.glob("p7b*"))


def test_cancelled_extraction_leaves_nothing(tmp_path: Path) -> None:
    from core.runner import TaskCancelledError

    source = _sup(tmp_path)
    info = _info(source)
    with pytest.raises(TaskCancelledError):
        ex.extract(info, ex.plan_track(info, "s:0", convert="srt"), tmp_path / "c.srt",
                   tools=ex.ExtractTools("ffmpeg"), run=lambda *_a: None, ocr=_session(), cancelled=lambda: True)
    assert not list(tmp_path.glob("c.srt*"))


def test_language_edited_in_the_table_is_used(tmp_path: Path) -> None:
    info = _info(tmp_path / "piste.sup", language="und")
    plan = ex.plan_track(info, "s:0", convert="srt", language="fre")
    assert plan.language == "fre" and plan.default_name == "piste.fre.t0.srt"


def test_track_menu_toggles_the_output_conversion(qt_app, monkeypatch) -> None:
    import ui.panels.remux_panel.widgets.track_table as track_table_module
    from core.workflows.remux_models import TrackEntry
    from ui.panels.remux_panel.widgets.track_table import _TrackTable

    class FakeAction:
        def __init__(self, label: str) -> None:
            self.label, self.checked, self.enabled, self.tooltip = label, False, True, ""

        def setCheckable(self, _value: bool) -> None:  # noqa: N802 (API Qt)
            pass

        def setChecked(self, value: bool) -> None:  # noqa: N802
            self.checked = value

        def isChecked(self) -> bool:  # noqa: N802
            return self.checked

        def setEnabled(self, value: bool) -> None:  # noqa: N802
            self.enabled = value

        def setToolTip(self, text: str) -> None:  # noqa: N802
            self.tooltip = text

    menus: list[list[FakeAction]] = []
    wanted = ["Convertir en SRT par OCR à la sortie"]

    class FakeMenu:
        def __init__(self, *_args) -> None:
            self.actions: list[FakeAction] = []
            menus.append(self.actions)

        def addAction(self, label):  # noqa: N802
            self.actions.append(FakeAction(label))
            return self.actions[-1]

        def setToolTipsVisible(self, _value: bool) -> None:  # noqa: N802
            pass

        def exec(self, *_args):
            from core.i18n import translate_text

            action = next(item for item in self.actions if item.label == translate_text(wanted[0]))
            action.checked = not action.checked  # Qt bascule l'action cochable avant de la rendre
            return action

    monkeypatch.setattr(track_table_module, "QMenu", FakeMenu)
    table = _TrackTable()
    entry = TrackEntry(mkv_tid=3, track_type="subtitle", codec="hdmv_pgs_subtitle", display_info="",
                       language="fre", title="", orig_codec="hdmv_pgs_subtitle")
    table.append_tracks("#5588ff", [entry])
    table.set_ocr_conversion_provider(lambda _entry: "")
    changed: list[bool] = []
    table.order_changed.connect(lambda: changed.append(True))
    point = table.visualRect(table.model().index(0, 0)).center()
    table._on_context_menu(point)
    assert entry.subtitle_convert == "srt" and changed
    assert table.item(0, table.COL_CODEC).toolTip()  # picto « converti en SRT par OCR »
    from core.i18n import translate_text

    review = translate_text("Relire la conversion OCR…")
    assert review not in [action.label for action in menus[0]]  # relecture : piste convertie seulement
    reviews: list[object] = []
    table.ocr_review_requested.connect(reviews.append)
    wanted[0] = "Relire la conversion OCR…"
    table._on_context_menu(point)
    assert reviews == [entry] and entry.subtitle_convert == "srt"
    wanted[0] = "Convertir en SRT par OCR à la sortie"
    table.set_ocr_conversion_provider(lambda _entry: "extension OCR non installée (page Extensions)")
    table._on_context_menu(point)  # décochable même sans extension
    assert entry.subtitle_convert == "" and not table.item(0, table.COL_CODEC).toolTip()
    table.close()


def test_reviewed_texts_reach_the_extracted_srt(tmp_path: Path, monkeypatch) -> None:
    """Relecture OCR : corrections de l'élément (service), de la piste (plan) et du fichier JSON (CLI) ; sans
    conversion ou sur une pièce jointe : refus."""
    import argparse
    import json

    from cli.extract import add_extract_parser, build_request
    from core.service import ApiError

    source = _sup(tmp_path)
    key = next(cue.image for cue in load_bitmap_track(source).cues() if cue.image)
    monkeypatch.setattr(extract_ops.FileInspector, "inspect", lambda self, path: _info(source))
    request = {"source": str(source), "subtitle_convert": "srt",
               "items": [{"track": "s:0", "output": str(tmp_path / "o.srt"), "ocr_corrections": {key: "Relu."}}]}
    call(CATALOG, "media.extract", request, _ctx(lambda: SimulatedOcrEngine(read=_reader)))
    assert "Relu." in (tmp_path / "o.srt").read_text(encoding="utf-8")
    with pytest.raises(JobError, match="sans conversion"):
        ex.plan_track(_info(source), "s:0", corrections={key: "x"})
    with pytest.raises(ApiError, match="ocr_corrections"):
        call(CATALOG, "media.extract", {"source": str(source), "items": [
            {"attachment": "0", "ocr_corrections": {key: "x"}}]}, _ctx(lambda: SimulatedOcrEngine(read=_reader)))
    corrections = tmp_path / "relu.json"
    corrections.write_text(json.dumps({key: "Relu."}), encoding="utf-8")
    parser = argparse.ArgumentParser()
    add_extract_parser(parser.add_subparsers())
    args = parser.parse_args(["extract", "-i", "f.mkv", "--track", "s:0", "--subtitle-convert", "srt",
                              "--ocr-corrections", str(corrections)])
    assert build_request(args)["items"][0]["ocr_corrections"] == {key: "Relu."}
    args = parser.parse_args(["extract", "-i", "f.mkv", "--all", "--ocr-corrections", str(corrections)])
    with pytest.raises(JobError, match="une piste"):
        build_request(args)
