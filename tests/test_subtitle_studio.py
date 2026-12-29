"""Éditeur des répliques dans l'interface : widget, dialogue du Synchro Studio, page « Sous-titres Studio », piste du
Conteneur."""
from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QItemSelectionModel
from PySide6.QtWidgets import QDialog

from core.ocr import engine as ocr_engine
from core.ocr.engine import OcrSession, SimulatedOcrEngine
from core.runner import TaskSignals
from core.subtitles import store as store_module
from core.subtitles.cue_edits import CueEdits, CueGroup, CueKey, CueOrigin, CuePlan
from core.subtitles.editor_source import EditorSource
from core.subtitles.sources import load_bitmap_track
from core.workflows.cue_gestures import MIN_CUE_MS
from core.workflows.sync_calibration import SyncCalibration
from tests.test_ocr_text import _reader, _session, _sup
from tests.test_sync_panel_state import panel_env  # noqa: F401
from ui.dialogs.subtitle_editor_dialog import SubtitleEditorDialog
from ui.panels import subtitle_studio as page_module
from ui.panels.remux_panel.models import CueEditRequest
from ui.panels.subtitle_studio import SubtitleStudio
from ui.widgets.subtitle_editor import SubtitleEditor

_EDITS = CueEdits((CueGroup((CueOrigin(CueKey("bonjour", (1_000.0,))),)),))

def _wait(app, predicate, timeout_s: float = 15.0) -> None:
    end = time.monotonic() + timeout_s
    while not predicate():
        assert time.monotonic() < end, "délai dépassé"
        app.processEvents()
        time.sleep(0.005)

def _srt(path: Path, *texts: str) -> Path:
    """Répliques de 2 s toutes les 4 s, première à 1 s."""
    path.write_text("".join(f"{rank + 1}\n00:00:{4 * rank + 1:02},000 --> 00:00:{4 * rank + 3:02},000\n{text}\n\n"
                            for rank, text in enumerate(texts)), encoding="utf-8")
    return path

def _text(path: Path) -> EditorSource:
    return EditorSource(path, 0, "subrip")

def _image(path: Path) -> EditorSource:
    return EditorSource(path, 0, "hdmv_pgs_subtitle", "fre")

@pytest.fixture
def ocr(monkeypatch):
    """Extension OCR simulée : « lit » les lignes de ``_sup``."""
    monkeypatch.setattr(ocr_engine, "installed_engine_factory", lambda: lambda: SimulatedOcrEngine(read=_reader))
    monkeypatch.setattr(page_module, "conversion_unavailable",
                        lambda language, _translate: "" if language in ("fre", "eng") else "sans modèle")
    monkeypatch.setattr(page_module, "recognized_languages", lambda: ("eng", "fre"))

@pytest.fixture
def editor(qt_app):
    widget = SubtitleEditor()

    def opened(source: EditorSource, plan: CuePlan = CuePlan(), **options) -> SubtitleEditor:
        widget.open(source, plan, **options)
        _wait(qt_app, lambda: widget.loaded)
        return widget

    yield opened
    widget.shutdown().shutdown(wait=True)
    widget.deleteLater()

def _texts(widget: SubtitleEditor) -> list[str]:
    assert widget.editor is not None
    return [line.text for line in widget.editor.lines if not line.deleted]

def _listed(widget: SubtitleEditor) -> list[str]:
    return [line.text for row in range(widget._model.rowCount()) if (line := widget._model.line_at(row)) is not None]

def _pick(widget: SubtitleEditor, *rows: int) -> None:
    model = widget._table.selectionModel()
    flags = QItemSelectionModel.SelectionFlag
    model.setCurrentIndex(widget._model.index(rows[-1], 0), flags.ClearAndSelect | flags.Rows)
    for row in rows:
        model.select(widget._model.index(row, 0), flags.Select | flags.Rows)

# ── Widget ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_text_track_is_edited_cue_by_cue(editor, tmp_path):
    widget = editor(_text(_srt(tmp_path / "t.srt", "Bonjour Paul.", "Tu viens ? Oui.", "Non.")))
    _pick(widget, 0)
    widget._text.setPlainText("Bonsoir Paul.")
    assert _texts(widget)[0] == "Bonsoir Paul." and widget.plan.edits
    _pick(widget, 1)
    cursor = widget._text.textCursor()
    cursor.setPosition(len("Tu viens ?"))
    widget._text.setTextCursor(cursor)
    widget._split_button.click()
    assert _texts(widget) == ["Bonsoir Paul.", "Tu viens ?", "Oui.", "Non."]
    _pick(widget, 1, 2)
    widget._merge_button.click()
    assert [text.split() for text in _texts(widget)][1] == ["Tu", "viens", "?", "Oui."]
    _pick(widget, 2)
    widget._delete_button.click()
    assert len(_texts(widget)) == 2
    widget._restore_button.click()
    assert _texts(widget)[-1] == "Non."
    widget._restore_all_button.click()
    assert _texts(widget) == ["Bonjour Paul.", "Tu viens ? Oui.", "Non."] and not widget.plan
    widget.undo()
    assert _texts(widget)[0] == "Bonsoir Paul."

def test_emptied_part_of_a_split_stays_until_the_typing_ends(editor, tmp_path, qt_app):
    widget = editor(_text(_srt(tmp_path / "t.srt", "AB CD", "Fin.")))
    _pick(widget, 0)
    cursor = widget._text.textCursor()
    cursor.setPosition(2)
    widget._text.setTextCursor(cursor)
    widget._split_button.click()
    split = widget.plan
    _pick(widget, 0)
    widget._text.setPlainText("")
    assert widget.current.deleted and widget._text.isEnabled() and _texts(widget) == ["CD", "Fin."]
    widget._text.setPlainText("xy")
    assert _texts(widget) == ["xy", "CD", "Fin."] and widget.current.text == "xy"
    widget.undo()
    assert widget.plan == split  # une seule étape
    _pick(widget, 0)
    widget._text.setPlainText("")
    _pick(widget, 1)  # autre réplique choisie : la partie vidée part, le choix reste
    assert widget.current.text == "CD"
    _wait(qt_app, lambda: not widget.editor.emptied)
    assert widget.current.text == "CD" and _listed(widget) == ["CD", "Fin."]
    widget._text.setPlainText("CDE")
    assert _texts(widget) == ["CDE", "Fin."]

def test_times_are_typed_on_the_output_axis(editor, tmp_path):
    widget = editor(_text(_srt(tmp_path / "t.srt", "Un.", "Deux.")), calibration=SyncCalibration.linear(500))
    _pick(widget, 0)
    assert widget._start.text() == "00:01.500"
    widget._end.setText("00:00:04.000")
    widget._end.setModified(True)
    widget._end.editingFinished.emit()
    assert widget.editor is not None
    assert widget.editor.lines[0].placed == ((1_500.0, 4_000.0),) and widget.editor.lines[0].row.cue.end_ms == 3_500.0
    before = widget.plan
    widget._end.setText("n'importe quoi")
    widget._end.setModified(True)
    widget._end.editingFinished.emit()
    assert widget.plan == before and widget._end.text() == "00:04.000"

def test_search_replaces_one_then_every_match(editor, tmp_path):
    widget = editor(_text(_srt(tmp_path / "t.srt", "Paul est là.", "Non.", "paul ? Paul !")))
    _pick(widget, 1)
    widget._query.setText("paul")  # la frappe mène à la première suivante
    assert widget.current is not None and widget.current.text == "paul ? Paul !"
    widget._find_button.click()
    assert widget.current.text == "Paul est là."
    widget._find_button.click()
    widget._replacement.setText("Jean")
    widget._replace_button.click()
    assert _texts(widget) == ["Paul est là.", "Non.", "Jean ? Jean !"]
    widget._replace_all_button.click()
    assert _texts(widget)[0] == "Jean est là."
    widget.undo()
    assert _texts(widget)[0] == "Paul est là." and widget.current.text == "Paul est là."  # réplique changée montrée

def test_converted_track_shows_images_and_corrects_every_appearance(editor, ocr, tmp_path):
    source = _image(_sup(tmp_path))
    keys = {cue.start_ms: cue.image for cue in load_bitmap_track(source.path).cues()}
    widget = editor(source, CuePlan(converted=True, corrections=((keys[1000.0], "Salut."),)))
    assert _texts(widget) == ["Salut.", "Où étiez-vous ?", "", "Pardon ?"]
    widget._filter_combo.setCurrentIndex(widget._filter_combo.findData("doubtful"))
    assert _listed(widget) == ["", "Pardon ?"]  # image sans texte, caractère sous 0,5
    _pick(widget, 0)
    widget._text.setPlainText("Chut.")
    assert "Chut." in _listed(widget)  # corrigée : reste à l'écran sous le filtre
    assert dict(widget.plan.corrections) == {keys[1000.0]: "Salut.", keys[6000.0]: "Chut."} and not widget.plan.edits

def test_track_kept_as_images_only_changes_its_times(editor, tmp_path):
    widget = editor(_image(_sup(tmp_path)))
    _pick(widget, 0)
    assert not widget._text.isEnabled() or widget._text.isReadOnly()
    assert not widget._split_button.isEnabled()
    widget._delete_button.click()
    assert widget.editor is not None and widget.editor.lines[0].deleted and widget.plan.edits

def test_track_is_released_once_whatever_the_order(qt_app, ocr, tmp_path, monkeypatch):
    """Piste image épinglée par le fil de travail : rendue une seule fois, fermée avant ou après la lecture, ou détruite
    sans fermeture."""
    unpins: list[object] = []
    real = store_module.shared_store()
    unpin = real.unpin
    monkeypatch.setattr(real, "unpin", lambda key: (unpins.append(key), unpin(key)))
    gate, reading = threading.Event(), threading.Event()

    def slow_engine():
        reading.set()  # piste lue et épinglée, reconnaissance pas encore faite
        gate.wait(5)
        return SimulatedOcrEngine(read=_reader)

    source, plan = _image(_sup(tmp_path)), CuePlan(converted=True)
    early = SubtitleEditorDialog(None, source, plan, session=OcrSession(slow_engine))
    assert reading.wait(5) and not early.accept_button.isEnabled()
    early.reject()
    gate.set()
    early.editor.shutdown().shutdown(wait=True)
    assert len(unpins) == 1
    loaded = SubtitleEditorDialog(None, source, plan, session=_session())
    _wait(qt_app, loaded.accept_button.isEnabled)
    loaded.accept()
    loaded.editor.shutdown().shutdown(wait=True)
    assert len(unpins) == 2
    destroyed = SubtitleEditorDialog(None, source, plan, session=_session())
    _wait(qt_app, lambda: destroyed.editor.loaded)
    executor = destroyed.editor._resources.executor
    destroyed.deleteLater()  # détruit sans fermeture
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    _wait(qt_app, lambda: len(unpins) == 3)
    with pytest.raises(RuntimeError):
        executor.submit(print)

# ── Dialogue du Synchro Studio ──────────────────────────────────────────────────────────────────────────────────
def test_studio_draft_takes_the_edited_plan(qt_app, ocr, tmp_path, monkeypatch):
    from core.workflows.listen_placement import ListenPlan
    from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
    from ui.dialogs import subtitle_editor_dialog
    from ui.panels.remux_panel.widgets.sync_studio_dialog import SyncStudioDialog

    source = _sup(tmp_path)
    entry = TrackEntry(0, "subtitle", "PGS", "", "fre", "", orig_codec="hdmv_pgs_subtitle", subtitle_convert="srt")
    dialog = SyncStudioDialog(entry, source, 0, None, None, None)
    seen: list[CuePlan] = []

    def validated(self) -> int:
        _wait(qt_app, lambda: self.editor.loaded)
        seen.append(self.plan)
        _pick(self.editor, 0)
        self.editor._text.setPlainText("Salut.")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(subtitle_editor_dialog.SubtitleEditorDialog, "exec", validated)
    try:
        _wait(qt_app, lambda: bool(dialog._tgt_cues))
        dialog.btn_edit_cues.click()
        assert dialog.corrections and dialog.corrections[0][1] == "Salut." and not entry.subtitle_corrections
        dialog.btn_edit_cues.click()  # rouvert : le brouillon, pas la piste
        assert seen[0].corrections == () and seen[1].corrections == dialog.corrections
        dialog._undo_edit()
        assert not dialog.corrections
        # Aperçu : sortie prévue si le brouillon et ces répliques étaient validés.
        assert dialog._cue_listen_plan(CuePlan()) is None
        config = RemuxConfig([SourceInput(source, 0, [entry])], tmp_path / "s.mkv", [])
        dialog._listen_plan = lambda _dialog: ListenPlan(config, target=(0, entry.entry_id))
        shown = dialog._cue_listen_plan(CuePlan(_EDITS))
        assert shown.config.sources[0].tracks[0].subtitle_edits == _EDITS and not entry.subtitle_edits
    finally:
        dialog.close()
        _wait(qt_app, lambda: dialog._shutdown.done.is_set())

# ── Page « Sous-titres Studio » ─────────────────────────────────────────────────────────────────────────────────
class _Container:
    """Conteneur vu par la page."""

    def __init__(self) -> None:
        self.requests: dict[str, CueEditRequest] = {}
        self.exports: list[tuple] = []
        self.signals: TaskSignals | None = None

    def add(self, source: EditorSource, plan: CuePlan = CuePlan(), entry_id: str = "e") -> CueEditRequest:
        request = CueEditRequest(entry_id, SimpleNamespace(path=source.path), source, plan,  # type: ignore[arg-type]
                                 SyncCalibration.linear(500), MIN_CUE_MS)
        self.requests[entry_id] = request
        return request

    def apply(self, entry_id: str, plan: CuePlan) -> bool:
        if entry_id not in self.requests:
            return False
        self.requests[entry_id] = replace(self.requests[entry_id], plan=plan)
        return True

    def export(self, *args) -> TaskSignals | None:
        self.exports.append(args)
        return self.signals

@pytest.fixture
def studio(qt_app):
    container = _Container()
    page = SubtitleStudio(SimpleNamespace(tool_ffmpeg="ffmpeg", tool_ffprobe="ffprobe", tool_mediainfo="mediainfo"),
                          lookup=lambda entry_id: container.requests.get(entry_id), apply=container.apply,
                          export=container.export)
    page._ask = lambda: pytest.fail("question inattendue")  # type: ignore[method-assign]
    yield page, container
    page._ask = lambda: "drop"  # type: ignore[method-assign]
    page.close()
    _wait(qt_app, page._shutdown.done.is_set)
    page.close()
    page.deleteLater()

def _edit_first(page: SubtitleStudio, text: str) -> None:
    _pick(page.editor, 0)
    page.editor._text.setPlainText(text)

def test_container_track_is_validated_then_followed(qt_app, studio, tmp_path):
    page, container = studio
    back: list[bool] = []
    page.container_requested.connect(lambda: back.append(True))
    request = container.add(_text(_srt(tmp_path / "t.srt", "Un.", "Deux.")))
    assert page.open_request(request)
    _wait(qt_app, lambda: page.editor.loaded)
    page.show()
    assert page.editor.editor.lines[0].placed == ((1_500.0, 3_500.0),)  # horaires de la sortie
    assert not page._validate_button.isEnabled() and not page.pending and page._track_combo.isHidden()
    _edit_first(page, "Une.")
    assert page.pending and page._validate_button.isEnabled()
    page._validate_button.click()
    assert back == [True] and container.requests["e"].plan.edits and not page.pending
    page.hide()
    page.show()  # rien n'a changé : pas de relecture
    assert page.editor.loaded
    container.requests["e"] = replace(container.requests["e"], calibration=SyncCalibration.linear(900))
    page.hide()
    page.show()  # synchro changée entre-temps : piste relue
    _wait(qt_app, lambda: page.editor.loaded)
    assert page.editor.editor.lines[0].placed[0][0] == 1_900.0 and _texts(page.editor) == ["Une.", "Deux."]
    container.requests.clear()
    page.hide()
    page.show()
    assert page._request is None and not page.editor.loaded

@pytest.mark.parametrize("choice, left, kept", [("keep", True, True), ("drop", True, False), ("stay", False, False)])
def test_leaving_a_container_track_asks_once(qt_app, studio, tmp_path, choice, left, kept):
    page, container = studio
    page.open_request(container.add(_text(_srt(tmp_path / "t.srt", "Un."))))
    _wait(qt_app, lambda: page.editor.loaded)
    assert page.confirm_leave()  # rien à garder : aucune question
    _edit_first(page, "Une.")
    page._ask = lambda: choice
    assert page.confirm_leave() is left and bool(container.requests["e"].plan.edits) is kept
    assert page.pending is not left
    if choice == "stay":
        assert _texts(page.editor) == ["Une."]

def test_video_preview_reads_the_output_of_the_track(qt_app, studio, tmp_path, monkeypatch):
    """Piste du Conteneur : sortie qu'il prévoit ; fichier ouvert directement : ce fichier, relu à chaque ouverture."""
    from core.inspector import SubtitleTrack

    page, container = studio
    asked: list[tuple[str, CuePlan]] = []
    page._listen = lambda entry_id, plan: asked.append((entry_id, plan))
    page.open_request(container.add(_text(_srt(tmp_path / "t.srt", "Un."))))
    _wait(qt_app, lambda: page.editor.loaded)
    plan = CuePlan(_EDITS)
    assert page._preview_plan(plan) is None and asked == [("e", plan)]
    built: list[tuple[str, int]] = []
    monkeypatch.setattr(page_module, "file_listen_plan", lambda info, stream: built.append((info.path.name, stream))
                        or SimpleNamespace(with_cues=lambda cues: (info.path.name, cues)))
    _inspected(monkeypatch, SubtitleTrack(0, "subrip", "fre", None))
    for name in ("a.srt", "b.srt"):
        page.load_file(_srt(tmp_path / name, "Un."))
        _wait(qt_app, lambda name=name: page.editor.loaded and page._source.path.name == name)
        assert [page._preview_plan(cues) for cues in (plan, CuePlan())] == [(name, plan), (name, CuePlan())]
    assert built == [("a.srt", 0), ("b.srt", 0)] and len(asked) == 1

def test_removed_track_keeps_its_cues_for_an_export(qt_app, studio, tmp_path):
    page, container = studio
    page.open_request(container.add(_text(_srt(tmp_path / "t.srt", "Un."))))
    _wait(qt_app, lambda: page.editor.loaded)
    _edit_first(page, "Une.")
    container.requests.clear()
    assert not page.validate() and _texts(page.editor) == ["Une."]
    assert not page.export() and container.exports[0][2] == page.editor.plan
    assert container.exports[0][3] == SyncCalibration.linear(500)

def _inspected(monkeypatch, *tracks) -> None:
    class Inspector:
        def __init__(self, *_a, **_k) -> None:
            pass

        def inspect(self, path):
            return SimpleNamespace(path=path, subtitle_tracks=list(tracks), ffprobe_json=None, mediainfo_json=None)

    monkeypatch.setattr(page_module, "FileInspector", Inspector)
    monkeypatch.setattr(page_module, "subtitle_element_count", lambda *_a: None)

def test_file_opened_directly_is_exported_on_its_own_axis(qt_app, studio, tmp_path, monkeypatch):
    from core.inspector import SubtitleTrack

    page, container = studio
    _inspected(monkeypatch, SubtitleTrack(5, "dvb_subtitle", "fre", None), SubtitleTrack(0, "subrip", "fre", "VF"))
    page.load_file(_srt(tmp_path / "t.srt", "Un."))
    _wait(qt_app, lambda: page.editor.loaded)
    assert page._track_combo.count() == 1 and page._validate_button.isHidden() and page._convert_box.isHidden()
    _edit_first(page, "Une.")
    assert page.pending and page.confirm_leave()  # reste à l'écran : aucune question en changeant de page
    container.signals = TaskSignals()
    page._export_button.click()
    assert container.exports[-1][3] is None and page.pending  # pas encore écrit
    container.signals.finished.emit("")
    _wait(qt_app, lambda: not page.pending)
    _edit_first(page, "Deux.")
    page._ask = lambda: "stay"
    other = _srt(tmp_path / "u.srt", "Autre.")
    page.load_file(other)
    assert _texts(page.editor) == ["Deux."] and page._path_edit.text().endswith("t.srt") and not page.confirm_close()
    assert not page.open_request(container.add(_text(other)))
    page._ask = lambda: "drop"
    page.load_file(other)
    _wait(qt_app, lambda: page.editor.loaded)
    assert _texts(page.editor) == ["Autre."] and page._source.path == other

def test_late_export_never_keeps_another_file(qt_app, studio, tmp_path, monkeypatch):
    from core.inspector import SubtitleTrack

    page, container = studio
    container.signals = TaskSignals()
    _inspected(monkeypatch, SubtitleTrack(0, "subrip", "fre", None))
    page.load_file(_srt(tmp_path / "a.srt", "Un.", "Deux."))
    _wait(qt_app, lambda: page.editor.loaded)
    _edit_first(page, "Autre.")
    page._export_button.click()
    page._ask = lambda: "drop"  # type: ignore[method-assign]
    page.load_file(_srt(tmp_path / "b.srt", "Un.", "Deux."))
    _wait(qt_app, lambda: page.editor.loaded and page._source.path.name == "b.srt")
    _edit_first(page, "Autre.")
    container.signals.finished.emit("")
    qt_app.processEvents()
    assert page.pending

def test_image_export_keeps_the_unwritten_corrections_pending(qt_app, studio, ocr, tmp_path, monkeypatch):
    from core.inspector import SubtitleTrack

    page, container = studio
    container.signals = TaskSignals()
    _inspected(monkeypatch, SubtitleTrack(0, "hdmv_pgs_subtitle", "fre", None))
    page.load_file(_sup(tmp_path))
    _wait(qt_app, lambda: page.editor.loaded)
    page._convert_box.click()
    _wait(qt_app, lambda: page.editor.loaded)
    _edit_first(page, "Corrigé.")
    page._convert_box.click()
    _wait(qt_app, lambda: page.editor.loaded)
    page._export_button.click()  # .sup : la correction n'y est pas
    container.signals.finished.emit("")
    qt_app.processEvents()
    assert page.pending
    page._convert_box.click()
    _wait(qt_app, lambda: page.editor.loaded)
    page._export_button.click()
    container.signals.finished.emit("")
    qt_app.processEvents()
    assert not page.pending

def test_image_file_is_converted_in_the_chosen_language(qt_app, studio, ocr, tmp_path, monkeypatch):
    from core.inspector import SubtitleTrack

    page, _container = studio
    _inspected(monkeypatch, SubtitleTrack(0, "hdmv_pgs_subtitle", None, None))
    page.load_file(_sup(tmp_path))
    _wait(qt_app, lambda: page.editor.loaded)
    assert not page._convert_box.isHidden() and not page._convert_box.isEnabled()  # langue inconnue
    _pick(page.editor, 0)
    page.editor._delete_button.click()
    french = page._language_combo.findData("fre")
    page._language_combo.setCurrentIndex(french)
    page._language_combo.activated.emit(french)
    assert page._convert_box.isEnabled()
    page._convert_box.click()
    _wait(qt_app, lambda: page.editor.loaded)
    assert page.editor.plan.converted and _texts(page.editor) == ["Où étiez-vous ?", "", "Pardon ?"]  # retouche gardée
    page._convert_box.click()
    _wait(qt_app, lambda: page.editor.loaded)
    assert not page.editor.plan.converted and page.editor.plan.edits

def test_failed_recognition_can_be_turned_off(qt_app, studio, ocr, tmp_path, monkeypatch):
    def broken():
        raise ocr_engine.OcrError("moteur cassé")

    page, container = studio
    logs: list[tuple[str, str]] = []
    page.log_message.connect(lambda *args: logs.append(args))
    monkeypatch.setattr(ocr_engine, "installed_engine_factory", lambda: broken)
    page.open_request(container.add(_image(_sup(tmp_path)), CuePlan(converted=True)))
    _wait(qt_app, lambda: bool(logs))
    assert logs[0][0] == "ERROR" and not page._export_button.isEnabled() and page._convert_box.isEnabled()
    page._convert_box.click()
    _wait(qt_app, lambda: page.editor.loaded)
    assert page.pending and page._validate_button.isEnabled()  # piste gardée en image : à valider

def test_unknown_files_are_refused(qt_app, studio, tmp_path, monkeypatch):
    page, _container = studio
    page.load_file(tmp_path / "absent.srt")
    assert "absent.srt" in page._status.text() and page._source is None
    _inspected(monkeypatch)
    page.load_file(_srt(tmp_path / "vide.srt", "Un."))
    _wait(qt_app, lambda: "vide.srt" in page._status.text() and page._token and page._info is not None)
    assert page._track_combo.isHidden() and not page._export_button.isEnabled()

def test_narrow_page_stacks_the_detail_under_the_list(qt_app, studio):
    page, _container = studio
    page.resize(1_400, 800)
    page.show()
    table, text = page.editor._table, page.editor._text
    qt_app.processEvents()
    assert table.mapTo(page, table.rect().topRight()).x() < text.mapTo(page, text.rect().topLeft()).x()
    page.resize(560, 600)
    qt_app.processEvents()
    assert table.mapTo(page, table.rect().bottomLeft()).y() < text.mapTo(page, text.rect().topLeft()).y()


# ── Conteneur ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_container_opens_and_keeps_the_plan(panel_env):  # noqa: F811
    panel, tracks, logs = panel_env
    entry = tracks["B"][1]
    entry.time_shift_ms = 250
    requests: list[CueEditRequest] = []
    panel.cue_editor_requested.connect(requests.append)
    panel._track_table.cue_editor_requested.emit(entry)
    (request,) = requests
    assert request.entry_id == entry.entry_id and request.source == EditorSource(
        panel._source_files[1].path, 2, "subrip", entry.language or "", request.source.element_count)
    assert request.calibration.segments[0].shift_ms == 250 and request.plan == CuePlan.of(entry)
    changed: list[bool] = []
    panel._track_table.order_changed.connect(lambda: changed.append(True))
    logs.clear()
    assert panel.apply_cue_plan(entry.entry_id, CuePlan(_EDITS))
    assert entry.subtitle_edits == _EDITS and not entry.subtitle_convert and logs[0][0] == "INFO"
    assert panel.cue_edit_request(entry.entry_id).plan == CuePlan(_EDITS)
    assert panel.apply_cue_plan(entry.entry_id, CuePlan(converted=True, corrections=(("a", "Oui."),)))
    assert entry.subtitle_edits is None and entry.subtitle_convert == "srt" and entry.subtitle_corrections == {"a": "Oui."}
    panel.apply_cue_plan(entry.entry_id, CuePlan(corrections=(("a", "Oui."),)))
    assert not entry.subtitle_convert
    assert panel.cue_edit_request(entry.entry_id).plan.corrections == (("a", "Oui."),)  # gardés pour une conversion
    assert not panel.apply_cue_plan("absente", CuePlan()) and panel.cue_edit_request("absente") is None

def test_export_from_the_page_writes_the_planned_output(panel_env, tmp_path, monkeypatch):  # noqa: F811
    from core.inspector import SubtitleTrack
    from tests.test_remux import _file_info
    from ui.panels.remux_panel import panel as panel_module

    panel, _tracks, _logs = panel_env
    source, output = _srt(tmp_path / "t.srt", "Un."), tmp_path / "sortie.srt"
    info = _file_info(path=source, audios=[], subs=[SubtitleTrack(0, "subrip", "fre", None)])
    monkeypatch.setattr(panel_module.QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(output), ""))
    done: list[object] = []
    signals = panel.export_cues(info, _text(source), CuePlan(), SyncCalibration.linear(500))
    assert signals is not None
    signals.connect_terminal(finished=lambda *_a: done.append(True), failed=lambda *args: done.append(args), direct=True)
    end = time.monotonic() + 20
    while not done and time.monotonic() < end:
        QCoreApplication.processEvents()
        time.sleep(0.01)
    assert done == [True] and "00:00:01,500 --> 00:00:03,500" in output.read_text(encoding="utf-8")
    panel._operation_start_guard = lambda: False
    assert panel.export_cues(info, _text(source), CuePlan(), None) is None

def test_main_window_opens_the_page_and_guards_it():
    from ui.main_window import MainWindow

    assert MainWindow.startup_page_index("subtitles") == 8
    shown: list[int] = []
    panel = SimpleNamespace(open_request=lambda request: request == "oui", confirm_leave=lambda: True,
                            confirm_close=lambda: False)
    window = SimpleNamespace(_subtitle_panel=panel, _PAGE_INDEX_BY_PANEL_KEY=MainWindow._PAGE_INDEX_BY_PANEL_KEY,
                             _show_page=shown.append)
    MainWindow._open_subtitle_studio(window, "non")
    MainWindow._open_subtitle_studio(window, "oui")
    assert shown == [8] and MainWindow._subtitles_allow_leave(window) and not MainWindow._closing_allowed(window)
    window._shutdown = object()
    assert not MainWindow._subtitles_allow_leave(window)
