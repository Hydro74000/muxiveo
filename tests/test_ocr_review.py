"""Relecture de la conversion OCR (lot B14, étape 4b) : images à relire, corrections fusionnées, dialogue, entrées du
Conteneur et du Synchro Studio."""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.subtitles.ocr_review import ReviewItem, merged_corrections, review_items
from core.subtitles.sources import load_bitmap_track
from tests.test_ocr_text import _session, _sup


def _wait(app, predicate, timeout_s: float = 10.0) -> None:
    end = time.monotonic() + timeout_s
    while not predicate():
        assert time.monotonic() < end, "délai dépassé"
        app.processEvents()
        time.sleep(0.01)


def test_items_follow_the_first_appearance_of_each_image(tmp_path: Path) -> None:
    items = review_items(load_bitmap_track(_sup(tmp_path)), _session(), "fre")
    assert [(item.start_ms, item.lines, item.doubtful) for item in items] == [
        (1000.0, ("Bonjour.",), False), (3000.0, ("Où étiez-vous ?",), False), (6000.0, (), True),  # sans texte
        (8000.0, ("Pardon ?",), True)]  # caractère sous 0,5


def test_merged_corrections_keep_only_real_changes() -> None:
    items = [ReviewItem("a", 0, 1, 1, ("Bonjour.",), 0.9), ReviewItem("b", 2, 3, 1, (), 0.0),
             ReviewItem("c", 4, 5, 1, ("Pardon ?",), 0.3)]
    existing = {"a": "Salut.", "z": "Autre piste"}
    edited = {"a": " Bonjour. ", "b": "", "c": "Pardon ?\n\n (Bas) "}
    # a : revenu au texte reconnu → correction retirée ; b : image vide laissée vide → rien ; c : corrigée ;
    # z : clé non relue ici, gardée.
    assert merged_corrections(existing, items, edited) == {"c": "Pardon ?\n(Bas)", "z": "Autre piste"}
    assert merged_corrections({}, items, {"a": ""}) == {"a": ""}  # réplique supprimée


def test_dialog_lists_the_cues_to_review_and_returns_the_corrections(qt_app, tmp_path: Path) -> None:
    from ui.dialogs.ocr_review_dialog import OcrReviewDialog

    source = _sup(tmp_path)
    keys = {cue.start_ms: cue.image for cue in load_bitmap_track(source).cues()}
    dialog = OcrReviewDialog(None, path=source, stream=None, language="fre", corrections={keys[1000.0]: "Salut."},
                             ffmpeg="ffmpeg", ffprobe="ffprobe", session_factory=_session)
    try:
        _wait(qt_app, lambda: dialog._list.count() > 0)
        # À relire : la correction existante, l'image sans texte, la réplique douteuse.
        assert [dialog._list.item(row).data(256) for row in range(dialog._list.count())] == [
            keys[1000.0], keys[6000.0], keys[8000.0]]
        assert dialog._editor.toPlainText() == "Salut."
        dialog._restore_recognized()  # retour au texte reconnu : correction retirée
        dialog._list.setCurrentRow(2)
        dialog._editor.setPlainText("Pardon ?")  # douteuse confirmée telle quelle : aucune correction
        dialog._list.setCurrentRow(1)
        dialog._editor.setPlainText("Chut.")
        dialog._only_doubtful.setChecked(False)
        assert dialog._list.count() == 4
        dialog._list.setCurrentRow(1)  # « Où étiez-vous ? »
        dialog._remove.click()
        assert dialog.corrections() == {keys[3000.0]: "", keys[6000.0]: "Chut."}
    finally:
        dialog.reject()


def test_converted_track_menu_and_panel_keep_the_review(qt_app, monkeypatch) -> None:
    from ui.dialogs import ocr_review_dialog
    from ui.panels.remux_panel.panel import RemuxPanel

    class Fake:
        DialogCode = SimpleNamespace(Accepted=1)

        def __init__(self, _parent, **kwargs) -> None:
            self.kwargs = kwargs

        def exec(self) -> int:
            return 1

        def corrections(self) -> dict[str, str]:
            return {"k": "Relu."}

        def deleteLater(self) -> None:  # noqa: N802 (API Qt)
            deleted.append(True)

    deleted: list[bool] = []
    monkeypatch.setattr(ocr_review_dialog, "OcrReviewDialog", Fake)
    entry = SimpleNamespace(file_id="src", mkv_tid=3, language="fre", subtitle_corrections={})
    logs: list[tuple[str, str]] = []
    changed: list[bool] = []
    fake = SimpleNamespace(
        _find_source=lambda _id: SimpleNamespace(path=Path("/films/a.mkv")),
        _config=SimpleNamespace(tool_ffmpeg="ffmpeg", tool_ffprobe="ffprobe"),
        log_message=SimpleNamespace(emit=lambda *args: logs.append(args)),
        _on_track_order_changed=lambda: changed.append(True))
    RemuxPanel._on_ocr_review_requested(fake, entry)
    assert entry.subtitle_corrections == {"k": "Relu."} and changed and logs[0][0] == "INFO"
    RemuxPanel._on_ocr_review_requested(fake, entry)  # inchangée : rien à rebâtir
    assert len(changed) == 1 and deleted == [True, True]  # dialogue détruit après chaque relecture


def test_track_is_released_whatever_the_order_of_closing_and_loading(qt_app, tmp_path: Path, monkeypatch) -> None:
    """Piste épinglée par le fil de travail : rendue une fois, que le dialogue soit fermé avant la fin du chargement,
    après, ou détruit sans fermeture ; Entrée valide, jamais « Texte reconnu »."""
    import threading

    from core.subtitles import store as store_module
    from ui.dialogs.ocr_review_dialog import OcrReviewDialog

    unpins: list[object] = []
    real = store_module.shared_store()
    monkeypatch.setattr(real, "unpin", lambda key: unpins.append(key))
    from core.ocr.engine import OcrSession, SimulatedOcrEngine
    from tests.test_ocr_text import _reader

    gate, reading = threading.Event(), threading.Event()

    def slow_engine():
        reading.set()  # piste lue et épinglée, OCR pas encore fait
        gate.wait(5)
        return SimulatedOcrEngine(read=_reader)

    source = _sup(tmp_path)
    early = OcrReviewDialog(None, path=source, stream=None, language="fre", corrections={}, ffmpeg="ffmpeg",
                            ffprobe="ffprobe", session_factory=lambda: OcrSession(slow_engine))
    assert reading.wait(5)
    early.reject()  # fermé pendant l'OCR : le fil de travail rend la piste
    gate.set()
    early._holder.executor.shutdown(wait=True)
    assert len(unpins) == 1
    loaded = OcrReviewDialog(None, path=source, stream=None, language="fre", corrections={}, ffmpeg="ffmpeg",
                             ffprobe="ffprobe", session_factory=_session)
    _wait(qt_app, lambda: loaded._list.count() > 0)
    assert loaded._accept.isDefault() and not loaded._restore.autoDefault()
    loaded.reject()
    assert len(unpins) == 2  # une restitution par dialogue, aucune en double
    destroyed = OcrReviewDialog(None, path=source, stream=None, language="fre", corrections={}, ffmpeg="ffmpeg",
                                ffprobe="ffprobe", session_factory=_session)
    _wait(qt_app, lambda: destroyed._list.count() > 0)
    from PySide6.QtCore import QCoreApplication, QEvent

    resources = destroyed._holder
    key = next(cue.image for cue in load_bitmap_track(source).cues() if cue.image)
    assert resources.images.knows(key)
    destroyed.deleteLater()  # détruit sans fermeture
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    _wait(qt_app, lambda: len(unpins) == 3)
    assert not resources.images.knows(key)  # images lâchées, exécuteur arrêté
    with pytest.raises(RuntimeError):
        resources.executor.submit(print)


def test_panel_survives_a_dialog_destroyed_during_its_modal_loop(qt_app, monkeypatch) -> None:
    """Panneau détruit pendant la boucle modale (dialogue détruit avec lui) : retour de ``exec`` sans erreur, piste
    inchangée."""
    import shiboken6
    from PySide6.QtCore import QObject

    from ui.dialogs import ocr_review_dialog
    from ui.panels.remux_panel.panel import RemuxPanel

    class Doomed(QObject):
        DialogCode = SimpleNamespace(Accepted=1)

        def __init__(self, _parent, **_kwargs) -> None:
            super().__init__()

        def exec(self) -> int:
            shiboken6.delete(self)
            return 1

    monkeypatch.setattr(ocr_review_dialog, "OcrReviewDialog", Doomed)
    entry = SimpleNamespace(file_id="src", mkv_tid=3, language="fre", subtitle_corrections={})
    fake = SimpleNamespace(
        _find_source=lambda _id: SimpleNamespace(path=Path("/films/a.mkv")),
        _config=SimpleNamespace(tool_ffmpeg="ffmpeg", tool_ffprobe="ffprobe"),
        log_message=SimpleNamespace(emit=lambda *_a: None), _on_track_order_changed=lambda: None)
    RemuxPanel._on_ocr_review_requested(fake, entry)
    assert entry.subtitle_corrections == {}
