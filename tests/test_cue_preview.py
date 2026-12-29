"""Aperçu d'une réplique dans l'éditeur (``ui/widgets/cue_preview.py``) : images et extraits demandés au bon moment,
lecture, retour à l'image ; sortie prévue fournie par le Conteneur et la page « Sous-titres Studio »."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage

from core.subtitles.cue_edits import CueEdits, CueGroup, CueKey, CueOrigin, CuePlan
from core.subtitles.cues import SubtitleCue
from core.workflows.cue_preview import CuePicture, Moment, shown_cues
from core.workflows.listen_placement import ListenPlacement, ListenPlan
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests.test_sync_panel_state import panel_env  # noqa: F401
from ui.widgets import cue_preview as module
from ui.widgets.cue_preview import CuePreview

_EDITS = CueEdits((CueGroup((CueOrigin(CueKey("bonjour", (1_000.0,))),)),))
_CUES = [SubtitleCue(5_000, 6_000, "Bonjour."), SubtitleCue(5_500, 9_000, "En même temps."),
         SubtitleCue(20_000, 21_000, "Plus tard.")]


def _wait(app, predicate, timeout_s: float = 10.0) -> None:
    end = time.monotonic() + timeout_s
    while not predicate():
        assert time.monotonic() < end, "délai dépassé"
        app.processEvents()
        time.sleep(0.002)


def _pause(app, seconds: float = 0.06) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.002)


class _Player(QObject):
    position_changed = Signal(float)
    finished = Signal()
    failed = Signal(str)

    def __init__(self, _parent, ffmpeg: str) -> None:
        super().__init__()
        self.ffmpeg, self.played, self.stopped = ffmpeg, [], 0

    def play(self, path, *, video_sink=None) -> None:
        self.played.append((Path(path).name, video_sink is not None))

    def stop(self) -> None:
        self.stopped += 1

    release = stop


class _Renderer:
    """Rendus retenus tant que ``gate`` est fermée ; la sortie avance la piste d'une seconde."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.asked, self.closed = folder, [], 0
        self.gate, self.error = threading.Event(), None
        self.gate.set()
        image = QImage(64, 36, QImage.Format.Format_RGB888)
        image.fill(0x808080)
        assert image.save(str(folder / "still.png"))

    def _made(self, kind: str, plan: ListenPlan, moment: Moment, cancel: threading.Event, **found) -> CuePicture:
        self.asked.append((kind, moment.start_ms, cancel))
        assert self.gate.wait(10)
        if self.error is not None:
            raise self.error
        placement = ListenPlacement(SyncCalibration.linear(1_000))
        return CuePicture(placement, moment.output(placement)[0], display=(64, 36), **found)

    def still(self, plan, moment, cancel) -> CuePicture:
        return self._made("still", plan, moment, cancel, path=self.folder / "still.png")

    def excerpt(self, plan, moment, cancel) -> CuePicture:
        return self._made("excerpt", plan, moment, cancel, path=self.folder / "x.mkv", duration_ms=5_000,
                          sound=self.folder / "x.wav")

    def close(self) -> None:
        self.closed += 1

    @property
    def kinds(self) -> list[str]:
        return [kind for kind, _start, _cancel in self.asked]


@pytest.fixture
def preview(qt_app, french_messages, tmp_path, monkeypatch):
    renderer = _Renderer(tmp_path)
    monkeypatch.setattr(module, "_DELAY_MS", 5)
    monkeypatch.setattr(module, "ExcerptPlayer", _Player)
    monkeypatch.setattr(module, "CuePreviewRenderer", lambda _ffmpeg, _ffprobe: renderer)
    executor = ThreadPoolExecutor(max_workers=2)
    widget = CuePreview(None, executor)  # type: ignore[arg-type]
    widget.renderer = renderer  # type: ignore[attr-defined]
    plan = ListenPlan(RemuxConfig(sources=[], output=tmp_path / "o.mkv", track_order=[]))
    widget.open(lambda _cues: plan, ffmpeg="ffmpeg", ffprobe="ffprobe", images=None)
    yield widget
    renderer.gate.set()
    widget.close_track()
    executor.shutdown(wait=True)
    assert renderer.closed == 1
    widget.deleteLater()


def _show(widget: CuePreview, rank: int = 0, plan: CuePlan = CuePlan(), cues=_CUES) -> None:
    widget.show_cue(rank, Moment(cues[rank].start_ms, cues[rank].end_ms), plan, cues)


def _displayed(widget: CuePreview) -> list[str]:
    return [cue.text for cue in widget.picture._cues[1]]


def test_picture_follows_the_cue_and_its_times(qt_app, preview) -> None:
    renderer = preview.renderer
    _show(preview)
    _wait(qt_app, lambda: preview._still is not None)
    assert renderer.kinds == ["still"] and preview.picture._frame is not None and _displayed(preview) == ["Bonjour."]
    # Texte retouché : montré aussitôt, même image.
    typed = [SubtitleCue(5_000, 6_000, "Bonsoir."), *_CUES[1:]]
    _show(preview, cues=typed)
    assert _displayed(preview) == ["Bonsoir."] and preview.picture._frame is not None
    _pause(qt_app)
    assert renderer.kinds == ["still"]
    # Début déplacé : autre image, l'ancienne gardée en attendant.
    moved = [SubtitleCue(5_600, 6_000, "Bonsoir."), *_CUES[1:]]
    _show(preview, cues=moved)
    assert _displayed(preview) == ["Bonsoir.", "En même temps."] and preview.picture._frame is not None
    _wait(qt_app, lambda: preview._run is None and len(renderer.asked) == 2)
    assert renderer.asked[-1][1] == 5_600
    # Autre réplique : jamais l'image de la précédente.
    renderer.gate.clear()
    _show(preview, 2, cues=moved)
    assert preview.picture._frame is None and _displayed(preview) == ["Plus tard."]
    renderer.gate.set()
    _wait(qt_app, lambda: preview._still is not None)
    preview.show_cue(None, None, CuePlan(), ())
    assert not preview.button.isEnabled() and not _displayed(preview)


def test_late_picture_of_another_cue_is_dropped(qt_app, preview) -> None:
    renderer = preview.renderer
    renderer.gate.clear()
    _show(preview)
    _wait(qt_app, lambda: renderer.asked)
    _show(preview, 2)
    assert renderer.asked[0][2].is_set()
    renderer.gate.set()
    _wait(qt_app, lambda: preview._still is not None)
    assert preview._still.start_ms == 21_000 and _displayed(preview) == ["Plus tard."]


def test_undone_times_never_leave_the_picture_of_the_abandoned_ones(qt_app, preview) -> None:
    renderer = preview.renderer
    _show(preview)
    _wait(qt_app, lambda: preview._still is not None)
    renderer.gate.clear()
    preview.show_cue(0, Moment(6_000, 7_000), CuePlan(), _CUES)
    _wait(qt_app, lambda: len(renderer.asked) == 2)
    _show(preview)  # annulation pendant le rendu
    assert renderer.asked[1][2].is_set()
    renderer.gate.set()
    _pause(qt_app)
    assert preview._still.start_ms == 6_000 and preview.picture._frame is not None and len(renderer.asked) == 2


def test_cues_are_taken_on_the_output_and_at_its_written_times() -> None:
    cut = ListenPlacement(SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, -180_000))))
    cues = [SubtitleCue(9_000, 10_000, "A."), SubtitleCue(190_000, 191_000, "B.")]
    assert [(low, high, cue.text) for low, high, cue in shown_cues(cut, cues, 7_000, 12_000)] == [
        (2_000, 3_000, "A."), (3_000, 4_000, "B.")]
    # ASS écrit à 10 ms près : réplique réduite à 4 ms jamais écrite, départ arrondi comme à l'écriture.
    early = ListenPlacement(SyncCalibration.linear(-2_996))
    assert shown_cues(early, [SubtitleCue(1_000, 3_000, "x")], 0, 1_000, 10) == []
    assert len(shown_cues(early, [SubtitleCue(1_000, 3_000, "x")], 0, 1_000)) == 1
    moment, late = Moment(5_004, 6_000, 10), ListenPlacement(SyncCalibration.linear(2))
    at_ms = moment.output(late)[0]
    assert at_ms == 5_010 and shown_cues(late, [SubtitleCue(5_004, 6_000, "x")], at_ms, at_ms + 1, 10)[0][0] == 0


def test_excerpt_plays_then_gives_the_picture_back(qt_app, preview) -> None:
    renderer, player = preview.renderer, preview.player
    _show(preview)
    _wait(qt_app, lambda: preview._still is not None)
    preview.button.click()
    assert preview.button.text() == "Arrêter"
    _wait(qt_app, lambda: player.played)
    assert renderer.kinds == ["still", "excerpt"] and player.played[0][0] == "x.mkv"
    # L'extrait du rendu simulé commence à la réplique : 6 s sur la sortie.
    assert _displayed(preview) == ["Bonjour."]
    player.position_changed.emit(600.0)
    assert _displayed(preview) == ["Bonjour.", "En même temps."]
    # Texte retouché pendant la lecture : suivi, rien de relancé.
    _show(preview, cues=[_CUES[0], SubtitleCue(5_500, 9_000, "Autre."), _CUES[2]])
    player.position_changed.emit(700.0)
    assert _displayed(preview) == ["Bonjour.", "Autre."] and len(renderer.asked) == 2
    player.finished.emit()
    assert preview.button.text() == "Lire l'extrait" and preview.picture._frame is not None
    assert _displayed(preview) == ["Bonjour."]
    _pause(qt_app)
    assert renderer.kinds == ["still", "excerpt"]
    # Autre réplique choisie pendant la lecture : arrêtée.
    preview.toggle()
    _wait(qt_app, lambda: len(player.played) == 2)
    stopped = player.stopped
    _show(preview, 2)
    assert player.stopped == stopped + 1 and preview.button.text() == "Lire l'extrait"


def test_refused_pictures_leave_the_sound(qt_app, preview) -> None:
    player = preview.player
    _show(preview)
    preview.toggle()
    _wait(qt_app, lambda: player.played)
    if not player.played[0][1]:
        pytest.skip("Qt Multimedia absent")
    player.failed.emit("format inconnu")
    assert player.played == [("x.mkv", True), ("x.wav", False)] and "format inconnu" in preview._message.text()
    player.failed.emit("aucun son")
    assert preview.button.text() == "Lire l'extrait" and "aucun son" in preview._message.text()


def test_failures_and_missing_output_are_told(qt_app, preview) -> None:
    preview.renderer.error = RuntimeError("panne")
    _show(preview)
    _wait(qt_app, lambda: "panne" in preview._message.text())
    assert _displayed(preview) == ["Bonjour."] and preview.button.isEnabled()
    preview.renderer.error = None
    preview._read_plan = lambda _plan: None
    preview.toggle()
    assert "n'est plus dans la sortie" in preview._message.text() and preview.button.text() == "Lire l'extrait"


def test_nothing_is_rendered_unseen(qt_app, preview) -> None:
    renderer = preview.renderer
    preview.hide()
    _show(preview)
    _pause(qt_app)
    assert not renderer.asked
    preview.show()
    _wait(qt_app, lambda: preview._still is not None)
    preview.toggle()
    _wait(qt_app, lambda: preview.player.played)
    stopped = preview.player.stopped
    preview.hide()
    assert preview.player.stopped == stopped + 1
    preview.show()
    preview.enabled_box.setChecked(False)
    _show(preview, 2)
    _pause(qt_app)
    assert renderer.kinds == ["still", "excerpt"] and preview.picture.isHidden() and preview.button.isHidden()
    preview.enabled_box.setChecked(True)
    _wait(qt_app, lambda: len(renderer.asked) == 3)


def test_plan_writes_the_cues_of_the_target_only(tmp_path) -> None:
    tracks = [TrackEntry(mkv_tid=index, track_type="subtitle", codec="hdmv_pgs_subtitle", display_info="",
                         language="fre", title="", entry_id=name) for index, name in enumerate("ab")]
    config = RemuxConfig(sources=[SourceInput(path=tmp_path / "s.mkv", file_index=0, tracks=tracks)],
                         output=tmp_path / "o.mkv", track_order=[(0, 0, "a"), (0, 1, "b")])
    before = ListenPlan(config, target=(0, "b"))
    after = before.with_cues(CuePlan(_EDITS, True, (("k", "Texte"),)))
    other, target = after.config.sources[0].tracks
    assert other is tracks[0] and tracks[1].subtitle_edits is None
    assert (target.subtitle_edits, target.subtitle_convert, target.subtitle_corrections) == (_EDITS, "srt", {"k": "Texte"})
    kept = after.with_cues(CuePlan()).config.sources[0].tracks[1]
    assert (kept.subtitle_edits, kept.subtitle_convert, kept.subtitle_corrections) == (None, "", {})


def test_container_gives_the_output_as_it_is_set(panel_env) -> None:  # noqa: F811
    panel, tracks, _logs = panel_env
    target = tracks["A"][1]
    plan = panel.cue_listen_plan(target.entry_id, CuePlan(_EDITS))
    assert plan is not None and plan.target is not None
    written = plan.track(plan.target)[1]
    assert written.entry_id == target.entry_id and written.subtitle_edits == _EDITS
    assert not target.subtitle_edits  # rien d'appliqué
    assert panel.cue_listen_plan("retirée", CuePlan()) is None
