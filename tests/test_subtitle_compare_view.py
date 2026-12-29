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
    MATCHED, MAX_VISIBLE_MS, MIN_VISIBLE_MS, UNMATCHED, UNPLACED, CuePiece, SubtitleCompareView, link_style,
)
from ui.widgets.timeline_axis import format_time_tick
from ui.widgets.waveform_view import column_peaks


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
    expected = sorted((CuePiece(cue.cue_id, a, b, source) for cue in target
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
    removed = SyncCalibration((SyncSegment(0, 0), SyncSegment(start - 100, -5_000)))
    view.set_calibration(removed)
    assert view.pair_delta_ms(pair) is None and view.visible_links() == []
    # Couple gardé, état explicite : quadrillé, info-bulle, aucun double-clic ; il revient avec une autre synchro.
    assert view.cue_state("reference", ("r", 3)) == UNPLACED and not view.is_matched("reference", ("r", 3))
    assert view.cue_state("reference", ("r", 4)) == UNMATCHED
    activated: list[object] = []
    view.pair_activated.connect(activated.append)
    point = _at(view, "reference", reference[3].start_ms + 500)
    assert translate_text("Cible non jouée sous cette synchro") in view.tooltip_text(point)
    QTest.mouseDClick(view, Qt.MouseButton.LeftButton, pos=point)
    assert activated == []
    assert view.density_marks()["large_deltas"] == []
    view.set_calibration(SyncCalibration.linear(0))
    assert view.cue_state("reference", ("r", 3)) == MATCHED and view.pair_delta_ms(pair) == pytest.approx(500.0)
    QTest.mouseDClick(view, Qt.MouseButton.LeftButton, pos=point)
    assert activated == [pair]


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
    view.shift_dragged.connect(lambda shift, _segment: shifts.append(shift))
    lane = view.lane_rects()["target"].center().y()
    QTest.mousePress(view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, QPoint(500, lane))
    QTest.mouseMove(view, QPoint(600, lane))
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, QPoint(600, lane))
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
    (_p, _s, line), = view._link_lines(links)
    assert view.hit(line.center()).pair == pair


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


# ── Relecture n° 1 : sélection, gestes, liens, morceaux, bornes ────────────────────────────────────────────────

def _wide(view: SubtitleCompareView, cues_ref, cues_target) -> None:
    """Fenêtre de plus de 5 min (réplique lointaine) : vue au zoom minimal, 5 min sur 1 000 px (300 ms/px)."""
    view.set_cues(cues_ref + [_cue(999, 400_000, 401_000, track="r")], cues_target + [_cue(999, 400_000, 401_000)])
    assert view.axis.visible_duration_ms == pytest.approx(MAX_VISIBLE_MS)
    assert view.axis.visible_range()[0] == 0.0  # nouvelles répliques : vue au début


def test_the_cue_under_the_pointer_wins_over_a_neighbour_within_the_pixel_tolerance(view):
    _wide(view, [_cue(0, 0, 2_000, "A", track="r"), _cue(1, 2_100, 3_900, "B", track="r")],
          [_cue(0, 0, 2_000, "A"), _cue(1, 2_100, 3_900, "B")])
    view.set_pairs([_pair(0, 0), _pair(1, 1)])
    for lane in ("reference", "target"):
        y = view.lane_rects()[lane].center().y()
        assert view.hit(QPointF(view.axis.x_at_time(1_500), y)).cue.text == "A"
        assert view.hit(QPointF(view.axis.x_at_time(2_300), y)).cue.text == "B"
        # Entre les deux : la plus proche par ses bords, dans la tolérance.
        assert view.hit(QPointF(view.axis.x_at_time(2_070), y)).cue.text == "B"
        assert view.hit(QPointF(view.axis.x_at_time(2_020), y)).cue.text == "A"
        assert view.hit(QPointF(view.axis.x_at_time(20_000), y)).cue is None
    assert view.hit(QPointF(view.axis.x_at_time(1_500), view.lane_rects()["target"].center().y())).pair == _pair(0, 0)


def test_a_click_that_moves_less_than_the_drag_threshold_selects_without_panning(view):
    reference, target = _film(count=200, step=3_000.0)
    view.set_cues(reference, target)
    view.set_pairs([_pair(i, i) for i in range(200)])
    view.axis.set_pan_offset_ms(30_000)
    pan = view.axis.pan_offset_ms
    selected: list[object] = []
    view.pair_selected.connect(selected.append)
    y = view.lane_rects()["reference"].center().y()
    x = int(view.axis.x_at_time(reference[100].start_ms + 1_000))
    small = QApplication.startDragDistance() - 1
    QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=QPoint(x, y))
    QTest.mouseMove(view, QPoint(x + small, y))
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=QPoint(x + small, y))
    assert view.axis.pan_offset_ms == pan and selected == [_pair(100, 100)]
    # Au-delà du seuil : défilement seul, depuis le point de pression.
    QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=QPoint(x, y))
    QTest.mouseMove(view, QPoint(x - 40, y))
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=QPoint(x - 40, y))
    assert view.axis.pan_offset_ms == pytest.approx(pan + 40 * view.axis.visible_duration_ms / 1000)
    assert selected == [_pair(100, 100)] and not view.axis.is_panning


def test_a_section_edge_is_grabbed_before_any_other_gesture(view):
    reference, target = _film(count=20)
    view.set_cues(reference, target)
    view.set_pairs([_pair(i, i) for i in range(20)])
    view.axis.set_section(10_000.0, 20_000.0)
    sections: list[tuple] = []
    selected: list[object] = []
    shifts: list[float] = []
    view.axis.section_changed.connect(lambda *args: sections.append(args))
    view.pair_selected.connect(selected.append)
    view.shift_dragged.connect(lambda shift, _segment: shifts.append(shift))
    for lane in ("reference", "target"):
        y = view.lane_rects()[lane].center().y()
        x = int(round(view.axis.x_at_time(view.axis.section[0])))
        QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=QPoint(x, y))
        QTest.mouseMove(view, QPoint(x - 20, y))
        QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=QPoint(x - 20, y))
    assert len(sections) == 2 and view.axis.section[0] < 10_000.0
    assert selected == [] and shifts == []


def test_a_link_is_hit_where_it_is_drawn_even_when_steep(view):
    reference = [_cue(0, 5_000, 6_000, track="r")]
    view.set_cues(reference, [_cue(0, 9_000, 10_000)])
    pair = _pair(0, 0, 4_000.0)
    view.set_pairs([pair])
    view.axis.set_zoom(view.axis.zoom_bounds()[1])  # 2 s visibles : lien très incliné
    view.axis.set_pan_offset_ms(6_000)
    view.axis.set_zoom(view.axis.window_duration_ms / 8_000)
    view.axis.set_pan_offset_ms(3_000)
    links = view.lane_rects()["links"]
    (_p, style, line), = view._link_lines(links)
    assert style == "thick" and abs(line.x2() - line.x1()) > 10 * links.height()
    assert view.hit(line.center()).pair == pair
    assert view.hit(QPointF(line.x2() - 1, links.bottom())).pair == pair
    assert view.hit(QPointF(line.x1(), links.bottom())).pair is None


def test_tooltip_of_a_piece_split_by_a_silence_gives_that_piece_times(view):
    view.set_cues([_cue(0, 7_000, 9_000, track="r")], [_cue(0, 7_000, 9_000, "Coupée")])
    view.set_calibration(SyncCalibration.linear(0).with_edit(7_500, 8_500, silence=True))
    first, second = view.target_pieces()
    assert (first.out_start_ms, first.out_end_ms, second.out_start_ms) == (7_000.0, 7_500.0, 8_500.0)
    y = view.lane_rects()["target"].center().y()
    text = view.tooltip_text(QPointF(view.axis.x_at_time(9_000), y))
    assert f"{format_time_tick(8_500, True)} → {format_time_tick(second.out_end_ms, True)}" in text
    assert view.hit(QPointF(view.axis.x_at_time(7_200), y)).piece == first


def test_a_window_just_beyond_five_minutes_still_shows_five_minutes_at_most(qt_app):
    view = SubtitleCompareView()
    view.resize(1000, view.minimumHeight())
    view.set_window(0, 300_010)
    assert view.axis.visible_duration_ms <= MAX_VISIBLE_MS + 1e-6
    view.axis.zoom_out()
    assert view.axis.visible_duration_ms <= MAX_VISIBLE_MS + 1e-6
    view.close()


def test_time_labels_are_rounded_before_being_split():
    assert format_time_tick(1_999.8, True) == "00:02.000"
    assert format_time_tick(59_999.6, True) == "01:00.000"
    assert format_time_tick(3_599_999.7, True) == "01:00:00.000"
    assert format_time_tick(1_500, False) == "1s" and format_time_tick(61_000, False) == "01:01"
    assert format_time_tick(7_012.4, True) == "00:07.012"


def _naive_peaks(raw, rate, origin, t_start, t_end, width):
    """Oracle direct : colonne ``c`` = échantillons ``⌊c·n/w⌋`` à ``⌊(c+1)·n/w⌋`` (au moins un) de la plage,
    silence hors du tampon."""
    idx_start, idx_end = int((t_start - origin) / 1000.0 * rate), int((t_end - origin) / 1000.0 * rate)
    n = idx_end - idx_start
    peaks = np.zeros(width, dtype=np.float32)
    if n <= 0:
        return peaks
    for column in range(width):
        low = idx_start + column * n // width
        high = max(idx_start + (column + 1) * n // width, low + 1)
        inside = raw[max(0, low):max(0, min(len(raw), high))]
        peaks[column] = np.abs(inside).max() if len(inside) else 0.0
    return peaks


def test_column_peaks_match_proportional_columns_without_allocating_the_gap():
    import tracemalloc

    rng = np.random.default_rng(7)
    raw = rng.uniform(-1, 1, 16_000 * 10).astype(np.float32)
    for _ in range(400):
        origin = float(rng.uniform(-20_000, 20_000))
        start = float(rng.uniform(-30_000, 40_000))
        end = start + float(rng.choice([5.0, 50.0, 900.0, 4_000.0, 25_000.0, 90_000.0]))
        width = int(rng.choice([1, 7, 300, 980, 1000]))
        assert np.array_equal(column_peaks(raw, 16_000, origin, start, end, width),
                              _naive_peaks(raw, 16_000, origin, start, end, width))
    tracemalloc.start()
    try:
        far = column_peaks(raw, 16_000, 0.0, 7_000_000.0, 7_300_000.0, 1000)  # deux heures plus loin
        _, peak_far = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        whole = column_peaks(raw, 16_000, 0.0, 0.0, 7_200_000.0, 1000)  # tampon au début d'une plage de 2 h
        _, peak_whole = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert not far.any() and peak_far < 1_000_000
    assert whole[:2].any() and not whole[2:].any() and peak_whole < 4_000_000


def test_column_peaks_draw_each_attack_at_its_time_up_to_the_right_edge():
    rate, width = 16_000, 980
    raw = np.zeros(rate * 2, dtype=np.float32)
    pulses_ms = (0.0, 735.0, 1_500.0, 1_950.0, 1_980.0, 1_995.0)
    for pulse in pulses_ms:
        raw[int(pulse * rate / 1000):int((pulse + 5) * rate / 1000)] = 1.0
    peaks = column_peaks(raw, rate, 0.0, 0.0, 2_000.0, width)
    lit = set(np.flatnonzero(peaks).tolist())
    expected = {int(pulse / 2_000 * width) for pulse in pulses_ms}
    assert expected <= lit and all(min(abs(x - c) for c in expected) <= 3 for x in lit)
    # Même attaque dans une vue décalée et à une autre origine : même colonne relative.
    shifted = column_peaks(raw, rate, 10_000.0, 10_500.0, 12_500.0, width)
    assert int((1_950 - 500) / 2_000 * width) in set(np.flatnonzero(shifted).tolist())


def test_reference_can_be_projected_by_its_position_or_hidden(view):
    reference = [_cue(0, 4_000, 6_000, "Avant", track="r"), _cue(1, 9_000, 11_000, "Pendant", track="r")]
    view.set_cues(reference, [_cue(0, 4_000, 6_000), _cue(1, 15_000, 17_000)])
    view.set_pairs([_pair(0, 0), _pair(1, 1)])
    # Position absolue (Hybrid) : silence de 5 s inséré à 10 s dans la référence.
    view.set_reference_calibration(SyncCalibration.linear(0).with_edit(10_000, 15_000, silence=True))
    assert [(p.cue_id, p.out_start_ms, p.out_end_ms) for p in view.reference_pieces()] == [
        (("r", 0), 4_000.0, 6_000.0), (("r", 1), 9_000.0, 10_000.0), (("r", 1), 15_000.0, 16_000.0)]
    assert view.pair_delta_ms(_pair(1, 1)) == pytest.approx(6_000.0)
    assert view.density_marks()["reference"] == [4_000.0, 9_000.0, 15_000.0]
    y = view.lane_rects()["reference"].center().y()
    assert view.hit(QPointF(view.axis.x_at_time(15_500), y)).cue.text == "Pendant"
    height = view.minimumHeight()
    view.set_reference_visible(False)
    assert set(view.lane_rects()) == {"target", "ticks", "density"} and view.visible_links() == []
    assert view.minimumHeight() < height and view.hit(QPointF(10, 5)).lane == "target"
    view.resize(1000, view.minimumHeight())
    view.render(QImage(1000, view.height(), QImage.Format.Format_ARGB32))


def test_cues_outside_the_view_are_never_hit_even_within_the_tolerance(view):
    reference, target = _film(count=300, step=3_000.0)  # fenêtre de 15 min, 5 min visibles (300 ms/px)
    view.set_cues(reference, target)
    view.set_pairs([_pair(i, i) for i in range(300)])
    # Réplique 100 finie 100 ms avant la vue, 101 commençant 900 ms après son début : au bord gauche, 100 est la
    # plus proche par ses bords (400 ms contre 600 ms) mais invisible.
    view.axis.set_pan_offset_ms(reference[100].end_ms + 100)
    activated: list[object] = []
    view.pair_activated.connect(activated.append)
    for lane in ("reference", "target"):
        y = view.lane_rects()[lane].center().y()
        assert view.hit(QPointF(1, y)).cue.cue_id[1] == 101
        assert "Réplique 101" in view.tooltip_text(QPointF(1, y))
        QTest.mouseDClick(view, Qt.MouseButton.LeftButton, pos=QPoint(1, y))
    assert activated == [_pair(101, 101), _pair(101, 101)]
    # Bord droit : réplique commençant 100 ms après la vue, la précédente finie 900 ms avant sa fin.
    start, end = view.axis.visible_range()
    after = next(cue for cue in reference if cue.start_ms > end + 1_000)
    view.axis.set_pan_offset_ms(after.start_ms - 100 - view.axis.visible_duration_ms)
    for lane in ("reference", "target"):
        found = view.hit(QPointF(view.width() - 1, view.lane_rects()[lane].center().y()))
        assert found.cue.cue_id[1] == after.cue_id[1] - 1


def test_right_click_in_the_density_bar_targets_the_whole_window_scale(view):
    reference, target = _film(count=2_400, step=3_000.0)  # 2 h, 5 min visibles
    view.set_cues(reference, target)
    view.axis.set_pan_offset_ms(600_000)
    menus: list[tuple] = []
    jumps: list[float] = []
    view.context_requested.connect(lambda *args: menus.append(args))
    view.jumped.connect(jumps.append)
    density = view.lane_rects()["density"]
    point = QPoint(750, density.center().y())
    QApplication.sendEvent(view, QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point, view.mapToGlobal(point)))
    assert menus[-1][0] == pytest.approx(view.axis.window_duration_ms * 0.75) and menus[-1][2] is None
    QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=point)
    assert jumps == [pytest.approx(menus[-1][0])]
    # Ailleurs : échelle de la plage visible (zoom et défilement compris).
    point = QPoint(250, view.lane_rects()["reference"].center().y())
    QApplication.sendEvent(view, QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point, view.mapToGlobal(point)))
    start, end = view.axis.visible_range()
    assert menus[-1][0] == pytest.approx(start + 0.25 * (end - start))


def test_a_calibration_that_enlarges_the_window_keeps_the_visible_start_and_duration(view):
    reference, target = _film(count=300, step=3_000.0)
    view.set_cues(reference, target)
    assert view.axis.visible_range() == (0.0, MAX_VISIBLE_MS)
    view.set_calibration(SyncCalibration.linear(30_000))
    assert view.axis.visible_range() == pytest.approx((0.0, MAX_VISIBLE_MS))
    view.axis.set_pan_offset_ms(300_000)
    view.set_calibration(SyncCalibration.linear(60_000))
    assert view.axis.visible_range() == pytest.approx((300_000.0, 600_000.0))
    # Zoomé à 60 s : la durée visible reste 60 s quand la fenêtre grandit.
    view.axis.set_zoom(view.axis.window_duration_ms / 60_000)
    start = view.axis.visible_range()[0]
    view.set_calibration(SyncCalibration.linear(90_000))
    assert view.axis.visible_range() == pytest.approx((start, start + 60_000.0))


def test_new_cues_open_at_the_start_even_in_an_imposed_window(qt_app):
    view = SubtitleCompareView()
    view.resize(1000, view.minimumHeight())
    view.set_window(0, 7_200_000)
    view.axis.set_pan_offset_ms(3_000_000)
    reference, target = _film(count=20)
    view.set_cues(reference, target)
    assert view.axis.window_duration_ms == 7_200_000
    assert view.axis.visible_range() == pytest.approx((0.0, MAX_VISIBLE_MS))
    view.close()


def test_fractional_positions_use_one_lane_convention_for_jump_menu_and_hit(view):
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QMouseEvent

    reference, target = _film(count=2_400, step=3_000.0)
    view.set_cues(reference, target)
    view.axis.set_pan_offset_ms(600_000)
    density = view.lane_rects()["density"]
    jumps: list[float] = []
    view.jumped.connect(jumps.append)

    def press(point: QPointF) -> None:
        global_point = QPointF(view.mapToGlobal(point.toPoint()))
        for kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
            QApplication.sendEvent(view, QMouseEvent(kind, point, global_point, Qt.MouseButton.LeftButton,
                                                     Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))

    above, inside = QPointF(750, density.top() - 1 / 3), QPointF(750, density.top() + 1 / 3)
    assert view.lane_at(above) == "ticks" and view.lane_at(inside) == "density"
    assert view.time_at(above) == pytest.approx(view.axis.time_at_x(750))
    press(above)
    assert jumps == []
    press(inside)
    assert jumps == [pytest.approx(view.time_at(inside))]
    assert jumps[0] == pytest.approx(view.axis.window_duration_ms * 0.75)
    # Aucune bande morte entre deux couloirs.
    links = view.lane_rects()["links"]
    assert view.lane_at(QPointF(10, links.top() + links.height() - 0.5)) == "links"
    assert view.hit(QPointF(10, links.top() - 0.5)).lane == "reference"


def test_many_small_calibration_steps_never_drift_the_visible_duration(view):
    reference, target = _film(count=78, step=3_000.0)  # fenêtre ≈ 240 s, entièrement visible
    view.set_cues(reference, target)
    visible = view.axis.visible_duration_ms
    for step in range(1, 101):
        view.set_calibration(SyncCalibration.linear(step * 10))
        assert view.axis.visible_duration_ms == pytest.approx(visible, abs=1e-6)
    # Zoomé à 60 s dans une fenêtre plus longue : 1 000 ajustements de 1 ms.
    long_reference, long_target = _film(count=300, step=3_000.0)
    view.set_cues(long_reference, long_target)
    view.axis.set_zoom(view.axis.window_duration_ms / 60_000)
    start = view.axis.visible_range()[0]
    for step in range(1, 1_001):
        view.set_calibration(SyncCalibration.linear(step))
    assert view.axis.visible_range() == pytest.approx((start, start + 60_000.0), abs=1e-6)


def test_moving_an_imposed_window_repaints_what_the_pointer_hits(view, monkeypatch):
    view.set_cues([_cue(0, 10_000, 20_000, "A", track="r"), _cue(1, 70_000, 80_000, "B", track="r")], [])
    view.set_window(0, 60_000)
    y = view.lane_rects()["reference"].center().y()
    assert view.hit(QPointF(view.axis.x_at_time(15_000), y)).cue.text == "A"
    repaints: list[int] = []
    monkeypatch.setattr(view, "update", lambda *args: repaints.append(1))
    view.set_window(60_000, 60_000)  # origine seule : zoom et défilement inchangés
    assert repaints  # redessin demandé : l'image suit ce que le pointeur touche
    assert view.hit(QPointF(view.width() * 15_000 / 60_000, y)).cue.text == "B"


@pytest.mark.parametrize("lane", ["target", "reference"])
def test_a_gesture_ends_where_the_button_is_released(view, lane):
    reference, target = _film(count=200, step=3_000.0)  # 5 min visibles sur 1 000 px : 300 ms/px
    view.set_cues(reference, target)
    view.axis.set_pan_offset_ms(30_000)
    per_px = view.axis.visible_duration_ms / 1000
    y = view.lane_rects()[lane].center().y()
    shifts: list[float] = []
    view.shift_dragged.connect(lambda shift, _segment: shifts.append(shift))

    def gesture(moves: list[int], release: int) -> float:
        """Décalage émis (cible) ou défilement obtenu (référence) par le geste."""
        pan, emitted = view.axis.pan_offset_ms, len(shifts)
        keys = Qt.KeyboardModifier.ControlModifier if lane == "target" else Qt.KeyboardModifier.NoModifier  # tout le segment
        QTest.mousePress(view, Qt.MouseButton.LeftButton, keys, QPoint(500, y))
        for x in moves:
            QTest.mouseMove(view, QPoint(x, y))
        QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=QPoint(release, y))
        if lane == "target":
            return shifts[-1] if len(shifts) > emitted else 0.0
        return pan - view.axis.pan_offset_ms

    assert gesture([480], 470) == pytest.approx(-30 * per_px)  # dernier mouvement à 480, relâché à 470
    assert gesture([480], 500) == pytest.approx(0.0)  # revenu au point de départ : rien
    assert gesture([], 470) == pytest.approx(-30 * per_px)  # relâché sans mouvement, au-delà du seuil
    if lane == "target":
        assert len(shifts) == 2



@pytest.mark.parametrize("lane", ["reference", "target"])
def test_a_section_edge_never_moves_without_a_horizontal_displacement(view, lane):
    reference, target = _film(count=100, step=3_000.0)
    view.set_cues(reference, target)
    view.axis.set_section(150_000.0, 210_000.0)
    changes: list[tuple] = []
    view.axis.section_changed.connect(lambda *args: changes.append(args))
    y = view.lane_rects()[lane].center().y()
    x = int(round(view.axis.x_at_time(150_000))) + 4  # saisie décentrée, dans la tolérance
    QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=QPoint(x, y))
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=QPoint(x, y + 1))
    assert view.axis.section == (150_000.0, 210_000.0) and changes == []
    # Dernier mouvement et relâchement à la même abscisse : un seul changement.
    QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=QPoint(x, y))
    QTest.mouseMove(view, QPoint(x - 10, y))
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=QPoint(x - 10, y + 2))
    assert len(changes) == 1 and view.axis.section[0] < 150_000.0


def test_column_peaks_keep_the_most_negative_integer_sample():
    raw = np.zeros(16_000, dtype=np.int16)
    raw[8_000] = -32_768
    peaks = column_peaks(raw, 16_000, 0.0, 0.0, 1_000.0, 100)
    assert peaks.max() == pytest.approx(32_768.0) and peaks.dtype == np.float32



def test_text_of_a_cue_whose_start_left_the_view_stays_readable(view, monkeypatch):
    texts: dict[str, int] = {}

    class _Painter(QPainter):
        def drawText(self, *args):  # noqa: N802
            if isinstance(args[-1], str) and hasattr(args[0], "left"):
                texts[args[-1]] = args[0].left()
            return super().drawText(*args)

    monkeypatch.setattr(view_mod, "QPainter", _Painter)
    view.set_cues([_cue(0, 1_000, 7_000, "Longue réplique", track="r")], [_cue(0, 1_000, 7_000, "Cible longue")])
    view.axis.set_zoom(view.axis.window_duration_ms / 2_000)  # 2 s visibles
    view.axis.set_pan_offset_ms(3_000)  # 3–5 s : réplique sur toute la largeur, début hors de la vue
    view.render(QImage(1000, view.height(), QImage.Format.Format_ARGB32))
    # Texte posé dans la partie visible (avant : à gauche de la vue, donc invisible).
    assert 0 <= texts["Longue réplique"] < 20 and 0 <= texts["Cible longue"] < 20


# ── Commandes du Synchro Studio ─────────────────────────────────────────────────────────────────────────────────

def test_dragging_a_segment_moves_it_and_what_follows_only(view):
    """Cible saisie après une jonction : segment signalé, ce qui précède reste en place pendant le glisser."""
    reference, target = _film(count=20)
    view.set_cues(reference, target)
    view.set_calibration(SyncCalibration((SyncSegment(0, 0), SyncSegment(30_500, 200))))
    view.set_pairs([_pair(i, i) for i in range(20)])
    grabbed: list[tuple[float, int]] = []
    view.shift_dragged.connect(lambda shift, segment: grabbed.append((shift, segment)))
    lane = view.lane_rects()["target"].center().y()
    x = int(view.axis.x_at_time(45_000))
    QTest.mousePress(view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, QPoint(x, lane))
    QTest.mouseMove(view, QPoint(x + 100, lane))
    links = {pair.reference_ids[0][1]: line.dx() for pair, _style, line in view._link_lines(view.lane_rects()["links"])}
    assert links[3] == pytest.approx(0.0) and links[15] > 95
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=QPoint(x + 100, lane))
    assert grabbed == [(pytest.approx(100 * view.axis.visible_duration_ms / 1000, abs=0.01), 1)]
    x = int(view.axis.x_at_time(5_000))
    QTest.mousePress(view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, QPoint(x, lane))
    QTest.mouseMove(view, QPoint(x + 50, lane))
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=QPoint(x + 50, lane))
    assert grabbed[1][1] == 0


def test_view_is_centred_on_a_moment_with_a_chosen_duration(view):
    view.set_cues(*_film(count=200))
    view.set_visible_duration(30_000)
    view.center_on(120_000)
    assert view.axis.visible_range() == (pytest.approx(105_000), pytest.approx(135_000))
    view.center_on(0)  # jamais avant le début
    assert view.axis.visible_range() == (pytest.approx(0), pytest.approx(30_000))
    view.set_visible_duration(1)
    assert view.axis.visible_duration_ms == MIN_VISIBLE_MS


def test_played_spans_join_the_pieces_of_a_cue(view):
    view.set_cues([_cue(0, 1_000, 2_000, track="r")], [_cue(0, 9_000, 11_000), _cue(1, 12_000, 13_000)])
    view.set_calibration(SyncCalibration.linear(0).with_edit(10_000, 15_000, silence=True))
    assert view.placed_spans("target") == {("t", 0): (9_000, 16_000), ("t", 1): (17_000, 18_000)}
    assert view.placed_spans("reference") == {("r", 0): (1_000, 2_000)}


def test_message_and_cues_placed_elsewhere_are_drawn(view):
    view.set_cues(*_film())

    def image() -> QImage:
        shot = QImage(view.size(), QImage.Format.Format_RGB32)
        view.render(shot)
        return shot

    plain = image()
    view.set_elsewhere_ranges([(1_000, 30_000)])
    assert view.density_marks()["elsewhere"] == [(1_000.0, 30_000.0)]
    marked = image()
    density, lane = view.lane_rects()["density"], view.lane_rects()["target"]
    assert marked.copy(density) != plain.copy(density) and marked.copy(lane) == plain.copy(lane)
    view.set_elsewhere_ranges([])
    view.set_message("Lecture")
    assert view.message == "Lecture" and image() != plain
    view.set_message("")
    assert image() == plain


def test_drag_started_before_a_replaced_sync_is_dropped(view):
    """Mesure terminée pendant un glisser (coupures remplacées) : le geste ne vaut plus, aucun décalage demandé."""
    view.set_cues(*_film())
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(6_000, 500)))
    view.set_calibration(cuts)
    shifts, pairs = [], []
    view.shift_dragged.connect(lambda delta, segment: shifts.append((delta, segment)))
    view.pair_selected.connect(pairs.append)
    start = _at(view, "target", 12_000)
    for moved_first in (True, False):
        view.set_calibration(cuts)
        QTest.mousePress(view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, start)
        if moved_first:
            QTest.mouseMove(view, start + QPoint(80, 0))
        view.set_calibration(SyncCalibration.linear(40))
        QTest.mouseMove(view, start + QPoint(120, 0))
        QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=start + QPoint(120, 0))
        assert shifts == [] and pairs == []
    QTest.mousePress(view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, start)  # geste suivant : normal
    view.set_calibration(SyncCalibration.linear(40))  # même synchro : le geste reste valable
    QTest.mouseMove(view, start + QPoint(120, 0))
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=start + QPoint(120, 0))
    assert len(shifts) == 1 and shifts[0][1] == 0
