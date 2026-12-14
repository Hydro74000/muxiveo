"""Axe temporel partagé des vues du Synchro Studio (``ui/widgets/timeline_axis.py``) : géométrie, zoom, défilement,
section, jonctions, tête de lecture, molette, souris et dessin."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QImage, QPainter, QWheelEvent
from PySide6.QtWidgets import QWidget

from ui.design_system import scale
from ui.widgets.timeline_axis import (
    GRAB_PX, MAX_ZOOM, TimelineAxis, choose_time_step, format_time_tick,
)


@pytest.fixture
def axis(qt_app):
    host = QWidget()
    host.resize(1000, 200)
    axis = TimelineAxis(host)
    axis.set_window(60_000.0, 20_000.0)
    yield axis
    host.close()


def _signals(axis: TimelineAxis) -> list[tuple]:
    log: list[tuple] = []
    axis.zoom_changed.connect(lambda *args: log.append(("zoom", *args)))
    axis.pan_changed.connect(lambda *args: log.append(("pan", *args)))
    axis.section_changed.connect(lambda *args: log.append(("section", *args)))
    return log


def _wheel(x: float, delta_y: int, modifiers=Qt.KeyboardModifier.NoModifier) -> QWheelEvent:
    return QWheelEvent(QPointF(x, 50), QPointF(x, 50), QPoint(0, 0), QPoint(0, delta_y), Qt.MouseButton.NoButton,
                       modifiers, Qt.ScrollPhase.NoScrollPhase, False)


def test_abscissa_and_time_convert_both_ways_under_zoom_and_pan(axis):
    assert axis.time_at_x(0) == 60_000.0 and axis.time_at_x(1000) == 80_000.0
    axis.set_zoom(4.0, 0.0)
    axis.set_pan_offset_ms(3_000.0)
    assert axis.visible_range() == (63_000.0, 68_000.0)
    for x in (0.0, 137.0, 999.0):
        assert axis.x_at_time(axis.time_at_x(x)) == pytest.approx(x)


def test_zoom_is_bounded_keeps_the_anchored_instant_and_signals_zoom_then_pan(axis):
    log = _signals(axis)
    anchored = axis.time_at_x(300)
    axis.set_zoom(5.0, 0.3)
    assert axis.time_at_x(300) == pytest.approx(anchored)
    assert [entry[0] for entry in log] == ["zoom", "pan"]
    assert log[0][1:] == (5.0, axis.pan_offset_ms)
    assert log[1][1:] == (axis.pan_offset_ms, 4_000.0, 20_000.0)
    axis.set_zoom(10_000.0)
    assert axis.zoom_factor == MAX_ZOOM
    axis.set_zoom(0.1)
    assert (axis.zoom_factor, axis.pan_offset_ms) == (1.0, 0.0)
    log.clear()
    axis.set_zoom(1.0)  # inchangé : aucun signal
    assert log == []
    axis.zoom_in()
    assert axis.zoom_factor == pytest.approx(1.5)
    axis.zoom_out()
    assert axis.zoom_factor == pytest.approx(1.0)


def test_pan_is_clamped_to_the_window_and_renormalised_by_a_new_window(axis):
    log = _signals(axis)
    axis.set_pan_offset_ms(5_000.0)  # sans zoom : rien à faire défiler
    assert axis.pan_offset_ms == 0.0 and log == []
    axis.set_zoom(2.0, 0.0)
    axis.set_pan_offset_ms(50_000.0)
    assert axis.pan_offset_ms == 10_000.0
    axis.set_window(0.0, 12_000.0)  # fenêtre plus courte : décalage ramené dans ses limites
    assert (axis.start_time_ms, axis.pan_offset_ms) == (0.0, 6_000.0)
    axis.reset_zoom()
    assert (axis.zoom_factor, axis.pan_offset_ms) == (1.0, 0.0)


def test_wheel_zooms_around_the_pointer_with_control_and_pans_only_when_zoomed(axis):
    assert not axis.wheel(_wheel(200, -120))  # sans zoom : la molette seule n'est pas consommée
    anchored = axis.time_at_x(200)
    assert axis.wheel(_wheel(200, 120, Qt.KeyboardModifier.ControlModifier))
    assert axis.zoom_factor == pytest.approx(1.25) and axis.time_at_x(200) == pytest.approx(anchored)
    before = axis.pan_offset_ms
    assert axis.wheel(_wheel(200, -120))
    assert axis.pan_offset_ms == pytest.approx(before + axis.visible_duration_ms * 0.12)


def test_section_edges_are_dragged_and_swap_when_they_cross(axis):
    log = _signals(axis)
    axis.set_section(66_000, 64_000)
    assert axis.section == (64_000.0, 66_000.0)
    end_x = axis.x_at_time(66_000.0)
    assert axis.section_edge_near(end_x + scale(GRAB_PX)) == 1
    assert axis.section_edge_near(end_x + scale(GRAB_PX) + 1) is None
    assert axis.press(Qt.MouseButton.LeftButton, QPointF(end_x, 50))
    assert axis.move(QPointF(axis.x_at_time(63_000.0), 50))  # fin glissée avant le début : bords échangés
    assert axis.section == (pytest.approx(63_000.0), 64_000.0)
    assert axis.release(Qt.MouseButton.LeftButton)
    assert log == [("section", pytest.approx(63_000.0), 64_000.0)]
    axis.set_section(None)
    assert axis.section is None and axis.section_edge_near(end_x) is None
    axis.set_section_kind("silence")
    assert axis.section_kind == "silence"
    axis.set_section_kind("autre")
    assert axis.section_kind == "cut"


def test_dragging_elsewhere_pans_and_hover_sets_the_cursor(axis):
    axis.set_zoom(4.0, 0.0)
    assert not axis.press(Qt.MouseButton.RightButton, QPointF(500, 50))
    assert axis.press(Qt.MouseButton.LeftButton, QPointF(500, 50)) and axis.is_panning
    assert axis.move(QPointF(400, 50))  # 100 px vers la gauche : la vue avance de 100 px de temps
    assert axis.pan_offset_ms == pytest.approx(100 * 5_000.0 / 1000)
    assert axis.release(Qt.MouseButton.LeftButton) and not axis.is_panning
    assert axis._host.cursor().shape() == Qt.CursorShape.OpenHandCursor
    assert not axis.release(Qt.MouseButton.LeftButton)
    axis.set_section(61_000, 62_000)
    assert not axis.move(QPointF(axis.x_at_time(61_000.0), 50))  # survol : non consommé, curseur de bord
    assert axis._host.cursor().shape() == Qt.CursorShape.SizeHorCursor


def test_junction_under_the_pointer(axis):
    axis.set_junctions([(65_000, 1), (70_000.0, 2)])
    assert axis.junctions == ((65_000.0, 1), (70_000.0, 2))
    assert axis.junction_near(axis.x_at_time(70_000.0) + 2) == 2
    assert axis.junction_near(axis.x_at_time(67_500.0)) is None


def test_painting_draws_ticks_junction_labels_and_the_playhead_only_when_visible(axis):
    drawn: list[str] = []

    class _Painter(QPainter):
        def drawText(self, *args):  # noqa: N802
            if isinstance(args[-1], str):
                drawn.append(args[-1])
            return super().drawText(*args)

    image = QImage(1000, 200, QImage.Format.Format_ARGB32)
    image.fill(0)
    axis.set_junctions([(65_000.0, 1), (90_000.0, 2)])
    axis.set_section(62_000, 63_000)
    axis.set_playhead(64_000)
    painter = _Painter(image)
    axis.paint_grid(painter, 1000, 200)
    axis.paint_section(painter, 1000, 200)
    axis.paint_junctions(painter, 200)
    axis.paint_playhead(painter, 1000, 200)
    painter.end()
    assert "01:00" in drawn and "01:18" in drawn  # graduations de 2 s
    assert "✂ 2 (01:05.000)" in drawn and not any(text.startswith("✂ 3") for text in drawn)
    assert image.pixelColor(axis.x_at_time(64_000.0), 1).red() == 255  # tête jaune
    axis.set_playhead(None)
    assert axis.playhead_ms is None


def test_tick_steps_and_labels():
    assert choose_time_step(20_000) == (2000.0, False)
    assert choose_time_step(5_000) == (1000.0, False)
    assert choose_time_step(1_000) == (200.0, True)
    assert choose_time_step(10) == (1.0, True)
    assert format_time_tick(5_000, False) == "5s"
    assert format_time_tick(65_000, False) == "01:05"
    assert format_time_tick(3_725_000, False) == "01:02:05"
    assert format_time_tick(65_250, True) == "01:05.250"
    assert format_time_tick(3_725_250, True) == "01:02:05.250"
