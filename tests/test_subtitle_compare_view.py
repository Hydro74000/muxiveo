"""Vue des répliques du Synchro Studio (``ui/widgets/subtitle_compare_view.py``) : placement de la cible sous coupes
et cadence, motifs des liens, seuil d'affichage, hachures, densité, gestes et signaux, zoom borné à 5 min."""

from __future__ import annotations

import numpy as np
import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QContextMenuEvent, QImage, QPainter, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import ui.widgets.subtitle_compare_view as view_mod
from core.i18n import translate_text
from core.subtitles.cues import SubtitleCue
from core.subtitles.match import CuePair
from core.workflows.cadence import CadenceMismatch, CadenceType
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from ui.widgets.subtitle_compare_view import (
    MAX_VISIBLE_MS, MIN_VISIBLE_MS, SubtitleCompareView, TargetPiece, link_style,
)


def _cue(index: int, start: float, end: float, text: str = "", track: str = "t") -> SubtitleCue:
    return SubtitleCue(start, end, text or f"Réplique {index}", cue_id=(track, index))


def _pair(ref: int, target: int, delta: float = 0.0) -> CuePair:
    return CuePair((("r", ref),), (("t", target),), delta, delta, 1.0, "text")


@pytest.fixture
def view(qt_app):
    widget = SubtitleCompareView()
    widget.resize(1000, widget.minimumHeight())
    yield widget
    widget.close()


def _film(count: int = 20, step: float = 3_000.0, offset: float = 0.0):
    reference = [_cue(i, 1_000 + i * step, 1_000 + i * step + 2_000, track="r") for i in range(count)]
    target = [_cue(i, 1_000 + i * step + offset, 1_000 + i * step + 2_000 + offset) for i in range(count)]
    return reference, target


def _at(view: SubtitleCompareView, lane: str, moment: float) -> QPoint:
    return QPoint(int(view.axis.x_at_time(moment)), view.lane_rects()[lane].center().y())


# ── Placement ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_target_is_placed_piece_by_piece_by_the_calibration_with_cuts_and_cadence(view):
    target = [_cue(0, 5_000, 7_000), _cue(1, 21_000, 23_000), _cue(2, 22_200, 23_800), _cue(3, 30_000, 31_000)]
    view.set_cues([_cue(0, 5_000, 7_000, track="r")], target)
    # Source de 22 s à 24 s retirée (jonction de sortie à 22 s) : la réplique à cheval est rognée, celle de la coupe
    # disparaît.
    cut = SyncCalibration((SyncSegment(0, 0), SyncSegment(22_000, -2_000)))
    view.set_calibration(cut)
    expected = sorted((TargetPiece(cue.cue_id, a, b, source) for cue in target
                       for a, b, source in cut.source_intervals(cue.start_ms, cue.end_ms)),
                      key=lambda piece: (piece.out_start_ms, piece.out_end_ms))
    assert view.target_pieces() == tuple(expected)
    assert ("t", 2) not in {piece.cue_id for piece in view.target_pieces()}  # entièrement dans la coupe
    assert [(p.out_start_ms, p.out_end_ms) for p in view.target_pieces() if p.cue_id == ("t", 1)] == [
        (21_000.0, 22_000.0)]
    assert [moment for moment, _index in view.axis.junctions] == [22_000.0]
    # Silence inséré à 20 s : la réplique à cheval est jouée en deux morceaux de même identifiant.
    silence = SyncCalibration.linear(0).with_edit(22_000, 25_000, silence=True)
    view.set_calibration(silence)
    assert [(p.out_start_ms, p.out_end_ms) for p in view.target_pieces() if p.cue_id == ("t", 1)] == [
        (21_000.0, 22_000.0), (25_000.0, 26_000.0)]
    # Cadence 25 → 23,976 et décalage de 40 ms : temps mis à l'échelle.
    mismatch = CadenceMismatch(CadenceType.PAL_TO_FILM_23976, 25.0, 23.976, 24000.0 / 25025.0)
    view.set_calibration(SyncCalibration((SyncSegment(0, 40),), cadence_mismatch=mismatch))
    first = view.target_pieces()[0]
    assert first.out_start_ms == pytest.approx(5_000 * mismatch.time_stretch_ratio + 40)


def test_pair_offsets_follow_the_calibration_and_vanish_when_the_target_is_not_played(view):
    reference, target = _film(offset=500.0)
    view.set_cues(reference, target)
    pair = _pair(3, 3, 500.0)
    view.set_pairs([pair])
    assert view.pair_delta_ms(pair) == pytest.approx(500.0)
    view.set_calibration(SyncCalibration.linear(-480))
    assert view.pair_delta_ms(pair) == pytest.approx(20.0)
    start = target[3].start_ms
    view.set_calibration(SyncCalibration((SyncSegment(0, 0), SyncSegment(start - 100, -5_000))))
    assert view.pair_delta_ms(pair) is None and view.visible_links() == []


# ── Motifs ──────────────────────────────────────────────────────────────────────────────────────────────────────

def test_link_pattern_is_readable_without_colour():
    frame = 1001 / 24
    assert [link_style(delta, frame) for delta in (0, 41, -41, 42, 120, -121, 400)] == [
        "fine", "fine", "fine", "dashed", "dashed", "thick", "thick"]


def test_more_than_sixty_visible_links_keep_only_those_beyond_one_frame(view):
    reference, target = _film(count=80, step=3_000.0)
    shifted = [cue if cue.cue_id[1] < 70 else SubtitleCue(cue.start_ms + 50, cue.end_ms + 50, cue.text,
                                                          cue_id=cue.cue_id) for cue in target]
    view.set_cues(reference, shifted)
    view.set_pairs([_pair(i, i) for i in range(80)])
    assert view.axis.visible_duration_ms >= 240_000  # toute la paire visible (≤ 5 min)
    links = view.visible_links()
    assert [(pair.reference_ids[0][1], style) for pair, style in links] == [(i, "dashed") for i in range(70, 80)]
    view.set_pairs([_pair(i, i) for i in range(60)])
    assert len(view.visible_links()) == 60


def test_unmatched_cues_are_hatched_with_a_dotted_border_and_narrow_text_is_hidden(view, monkeypatch):
    boxes: list[tuple[int, Qt.BrushStyle, Qt.PenStyle]] = []
    texts: list[str] = []

    class _Painter(QPainter):
        def drawRoundedRect(self, rect, *args):  # noqa: N802
            boxes.append((rect.left(), self.brush().style(), self.pen().style()))
            return super().drawRoundedRect(rect, *args)

        def drawText(self, *args):  # noqa: N802
            if isinstance(args[-1], str):
                texts.append(args[-1])
            return super().drawText(*args)

    monkeypatch.setattr(view_mod, "QPainter", _Painter)
    reference = [_cue(0, 1_000, 6_000, "Large et appariée", track="r"), _cue(1, 8_000, 8_050, "Étroite", track="r")]
    view.set_cues(reference, [_cue(0, 1_000, 6_000, "Cible large")])
    view.set_pairs([_pair(0, 0)])
    view.render(QImage(1000, view.height(), QImage.Format.Format_ARGB32))
    styles = {left: (brush, pen) for left, brush, pen in boxes}
    assert styles[int(view.axis.x_at_time(1_000))] == (Qt.BrushStyle.SolidPattern, Qt.PenStyle.SolidLine)
    assert styles[int(view.axis.x_at_time(8_000))] == (Qt.BrushStyle.BDiagPattern, Qt.PenStyle.DotLine)
    assert "Large et appariée" in texts and "Cible large" in texts and "Étroite" not in texts


# ── Densité ─────────────────────────────────────────────────────────────────────────────────────────────────────

def test_density_bar_marks_cues_junctions_large_offsets_and_review_zones_and_jumps(view):
    reference, target = _film(count=100, step=4_000.0)
    view.set_cues(reference, target)
    view.set_calibration(SyncCalibration((SyncSegment(0, 0), SyncSegment(200_000, 150))))
    view.set_pairs([_pair(10, 10), _pair(80, 80)])
    view.set_review_ranges([(199_000.0, 201_000.0)])
    marks = view.density_marks()
    assert marks["reference"][:2] == [1_000.0, 5_000.0] and len(marks["target"]) == 100
    assert marks["junctions"] == [200_150.0]
    assert marks["large_deltas"] == [reference[80].start_ms]  # 150 ms > 120 ms
    assert marks["review"] == [(199_000.0, 201_000.0)]
    jumps: list[float] = []
    view.jumped.connect(jumps.append)
    density = view.lane_rects()["density"]
    QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=QPoint(400, density.center().y()))
    assert jumps == [pytest.approx(view.axis.window_duration_ms * 0.4)]
    start, end = view.axis.visible_range()
    assert (start + end) / 2 == pytest.approx(jumps[0], abs=1.0)


# ── Gestes et signaux ───────────────────────────────────────────────────────────────────────────────────────────

def test_dragging_the_target_lane_emits_the_wanted_shift_and_elsewhere_pans(view):
    reference, target = _film(count=200, step=3_000.0)
    view.set_cues(reference, target)
    view.axis.set_zoom(view.axis.zoom_bounds()[0] * 4)
    shifts: list[float] = []
    view.shift_dragged.connect(shifts.append)
    lane = view.lane_rects()["target"].center().y()
    QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=QPoint(500, lane))
    QTest.mouseMove(view, QPoint(600, lane))
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=QPoint(600, lane))
    assert shifts == [pytest.approx(100 * view.axis.visible_duration_ms / 1000, abs=0.01)]
    pan = view.axis.pan_offset_ms
    lane = view.lane_rects()["reference"].center().y()
    QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=QPoint(500, lane))
    QTest.mouseMove(view, QPoint(400, lane))
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=QPoint(400, lane))
    assert view.axis.pan_offset_ms == pytest.approx(pan + 100 * view.axis.visible_duration_ms / 1000)
    assert len(shifts) == 1


def test_click_double_click_and_context_menu_report_the_pair_under_the_pointer(view):
    reference, target = _film(offset=40.0)
    view.set_cues(reference, target)
    pair = _pair(4, 4, 40.0)
    view.set_pairs([pair])
    selected: list[object] = []
    activated: list[object] = []
    menus: list[tuple] = []
    view.pair_selected.connect(selected.append)
    view.pair_activated.connect(activated.append)
    view.context_requested.connect(lambda *args: menus.append(args))
    middle = (reference[4].start_ms + reference[4].end_ms) / 2
    QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=_at(view, "reference", middle))
    assert selected == [pair] and view.selected_pair == pair
    QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=_at(view, "target", target[4].start_ms + 500))
    assert selected == [pair, pair]
    QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=_at(view, "reference", reference[6].start_ms + 500))
    assert selected[-1] is None and view.selected_pair is None  # réplique sans couple : sélection levée
    QTest.mouseDClick(view, Qt.MouseButton.LeftButton, pos=_at(view, "target", target[4].start_ms + 500))
    assert activated == [pair]
    point = _at(view, "reference", middle)
    QApplication.sendEvent(view, QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point, view.mapToGlobal(point)))
    assert menus[-1][0] == pytest.approx(middle, abs=view.axis.visible_duration_ms / 1000) and menus[-1][2] == pair
    links = view.lane_rects()["links"]
    x_ref, x_target, _delta = view._link_ends(pair)
    assert view.hit(QPointF((x_ref + x_target) / 2, links.center().y())).pair == pair


def test_control_wheel_zoom_is_bounded_between_two_seconds_and_five_minutes(view):
    reference, target = _film(count=2_400, step=3_000.0)  # 2 h
    view.set_cues(reference, target)
    assert view.axis.visible_duration_ms == pytest.approx(MAX_VISIBLE_MS)

    def wheel(delta: int) -> None:
        QApplication.sendEvent(view, QWheelEvent(QPointF(300, 40), QPointF(300, 40), QPoint(0, 0), QPoint(0, delta),
                                                 Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier,
                                                 Qt.ScrollPhase.NoScrollPhase, False))

    wheel(-120)
    assert view.axis.visible_duration_ms == pytest.approx(MAX_VISIBLE_MS)
    for _ in range(60):
        wheel(120)
    assert view.axis.visible_duration_ms == pytest.approx(MIN_VISIBLE_MS)


def test_tooltip_gives_full_text_times_and_offset(view):
    reference, target = _film(offset=12.0)
    view.set_cues(reference, target)
    view.set_pairs([_pair(2, 2, 12.0)])
    text = view.tooltip_text(_at(view, "target", target[2].start_ms + 300))
    assert "Réplique 2" in text and translate_text("Écart : {delta} ms", delta="+12") in text
    assert "00:07.012 → 00:09.012" in text
    assert translate_text("Non appariée") in view.tooltip_text(_at(view, "reference", reference[5].start_ms + 300))
    assert view.tooltip_text(QPoint(5, view.lane_rects()["links"].center().y())) == ""


def test_audio_lane_is_shown_with_its_envelope_and_can_be_hidden(view):
    height = view.minimumHeight()
    view.set_audio(np.ones(16_000 * 10, dtype=np.float32), 16_000, 0.0)
    assert view.audio_visible and "audio" in view.lane_rects() and view.minimumHeight() > height
    view.resize(1000, view.minimumHeight())
    view.render(QImage(1000, view.height(), QImage.Format.Format_ARGB32))
    view.set_audio_visible(False)
    assert "audio" not in view.lane_rects() and view.minimumHeight() == height
