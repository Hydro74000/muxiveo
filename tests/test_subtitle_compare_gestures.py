"""Gestes de synchro de la frise des répliques : poignées et corps des blancs et des coupes, réplique et sa suite,
zones dessinées, aimants, butées, priorités (``ui/widgets/subtitle_compare_view.py``, ``ui/widgets/sync_zones.py``)."""
from __future__ import annotations

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QContextMenuEvent, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from core.i18n import translate_text
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests.test_subtitle_compare_view import _at, _film, _pair
from ui.widgets.subtitle_compare_view import SubtitleCompareView
from ui.widgets.sync_zones import BLANK, CUT, zones_of

_LEFT = Qt.MouseButton.LeftButton
_NONE, _ALT = Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.AltModifier
_SHIFT, _CTRL = Qt.KeyboardModifier.ShiftModifier, Qt.KeyboardModifier.ControlModifier
#: Répliques de 2 s toutes les 3 s (1–3 s, 4–6 s…) : blanc de 2 s à 9,5 s ; coupe de 9,5 à 11,5 s.
_BLANK = SyncCalibration((SyncSegment(0, 0), SyncSegment(9_500, 2_000)))
_CUT = SyncCalibration((SyncSegment(0, 0), SyncSegment(9_500, -2_000)))


class _Edits(list):
    """Calibrations émises, rendues à la vue comme le fait le studio ; décalages de segment et couples choisis."""

    def __init__(self, view: SubtitleCompareView) -> None:
        super().__init__()
        self.view, self.shifts, self.selected = view, [], []
        view.calibration_edited.connect(self._apply)
        view.shift_dragged.connect(lambda delta, segment: self.shifts.append((delta, segment)))
        view.pair_selected.connect(self.selected.append)

    def _apply(self, calibration: SyncCalibration) -> None:
        self.append(calibration)
        self.view.set_calibration(calibration)


@pytest.fixture
def view(qt_app):
    widget = SubtitleCompareView()
    widget.resize(1000, widget.minimumHeight())
    _show(widget, *_film())
    yield widget
    widget.close()


def _show(view, reference, target) -> None:
    """Répliques affichées depuis le début, 20 ms par pixel."""
    view.set_cues(reference, target)
    view.set_visible_duration(20_000)
    view.axis.set_pan_offset_ms(0)


def _drag(view, start: QPoint, pixels: int, keys=_NONE, *, release: bool = True) -> None:
    QTest.mousePress(view, _LEFT, keys, start)
    for step in (pixels // 2, pixels):
        QTest.mouseMove(view, start + QPoint(step, 0)) if keys == _NONE else _move(view, start + QPoint(step, 0), keys)
    if release:
        QTest.mouseRelease(view, _LEFT, keys, start + QPoint(pixels, 0))


def _move(view, pos: QPoint, keys) -> None:
    """Mouvement avec touches tenues (``QTest.mouseMove`` n'en transmet pas)."""
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QMouseEvent

    QApplication.sendEvent(view, QMouseEvent(QEvent.Type.MouseMove, QPointF(pos), QPointF(view.mapToGlobal(pos)),
                                             _LEFT, _LEFT, keys))


def _ranges(calibration: SyncCalibration):
    return [(round(j.output_ms, 3), round(j.removed_ms, 3), round(j.silence_ms, 3)) for j in calibration.junctions()
            if j.removed_ms > 0.01 or j.silence_ms > 0.01]


def _starts(view) -> dict[int, float]:
    return {piece.cue_id[1]: piece.out_start_ms for piece in reversed(view.target_pieces())}


def _band(view, zone, moment: float) -> QPoint:
    return QPoint(int(view.axis.x_at_time(moment)), view.zones.cut_band(zone, view.lane_rects()).center().y())


# ── Zones ───────────────────────────────────────────────────────────────────────────────────────────────────────

def test_zones_are_those_of_the_calibration():
    assert [(z.kind, z.start_ms, z.end_ms) for z in zones_of(_BLANK)] == [(BLANK, 9_500, 11_500)]
    assert [(z.kind, z.start_ms, z.end_ms) for z in zones_of(_CUT)] == [(CUT, 9_500, 11_500)]
    assert [(z.kind, z.start_ms, z.end_ms) for z in zones_of(SyncCalibration.linear(800))] == [(BLANK, 0, 800)]
    assert zones_of(SyncCalibration.linear(-800)) == []  # début rogné : pas une zone


@pytest.mark.parametrize(("moment", "expected"), [
    (11_500, (9_500, 0, 3_000)),   # bord droit : le blanc s'allonge, la suite recule
    (9_500, (10_500, 0, 1_000)),   # bord gauche : ce qui précède est joué plus longtemps, la suite ne bouge pas
    (10_500, (10_500, 0, 2_000)),  # corps : même durée, plus loin
])
def test_a_blank_is_resized_by_its_edges_and_moved_by_its_body(view, moment, expected):
    view.set_calibration(_BLANK)
    edits = _Edits(view)
    _drag(view, _at(view, "target", moment), 50, _ALT)
    assert len(edits) == 1 and _ranges(edits[0]) == [expected]
    assert view.zones.selected is not None and view.zones.selected.start_ms == expected[0]
    assert edits.shifts == [] and edits.selected == []


def test_a_chosen_cut_shows_its_removed_part_and_its_handles(view):
    view.set_calibration(_CUT)
    edits = _Edits(view)
    mark = _at(view, "target", 9_500)
    QTest.mouseClick(view, _LEFT, _NONE, mark)
    zone = view.zones.selected
    assert zone is not None and zone.kind == CUT and edits == []
    assert [text for _a, _b, text in view._removed_cues()] == ["Réplique 3"]
    view.render(QImage(1000, view.height(), QImage.Format.Format_ARGB32))
    _drag(view, _band(view, zone, 11_500), 50, _ALT)  # davantage retiré après
    assert _ranges(edits[-1]) == [(9_500, 3_000, 0)]
    _drag(view, _band(view, view.zones.selected, 9_500), 100, _ALT)  # moins retiré avant
    assert _ranges(edits[-1]) == [(11_500, 1_000, 0)]
    _drag(view, _band(view, view.zones.selected, 12_000), -50, _ALT)  # même durée, plus tôt
    assert _ranges(edits[-1]) == [(10_500, 1_000, 0)] and len(edits) == 3
    QTest.keyClick(view, Qt.Key.Key_Delete)
    assert _ranges(edits[-1]) == [] and view.zones.selected is None and view.zones.zones == []


def test_the_start_blank_only_has_a_right_edge(view):
    view.set_calibration(SyncCalibration.linear(2_000))
    edits = _Edits(view)
    _drag(view, _at(view, "target", 2_000), -50, _ALT)
    assert [segment.shift_ms for segment in edits[-1].segments] == [1_000]
    before = len(edits)
    view.zones.selected = view.zones.zones[0]
    QTest.keyClick(view, Qt.Key.Key_Delete)
    _drag(view, _at(view, "target", 500), 100)  # corps du blanc de début : ne se déplace pas
    assert len(edits) == before


def test_a_cut_against_a_blank_stays_reachable(view):
    """Coupe et blanc au même instant : le repère de la coupe garde le clic, le blanc son bord droit et son corps."""
    view.set_calibration(_CUT.with_junction(_CUT.junctions()[1], silence_ms=3_000))
    assert [(zone.kind, zone.start_ms) for zone in view.zones.zones] == [(CUT, 9_500), (BLANK, 9_500)]
    edits = _Edits(view)
    QTest.mouseClick(view, _LEFT, _NONE, _at(view, "target", 9_500))
    assert view.zones.selected is not None and view.zones.selected.kind == CUT and edits == []


# ── Répliques ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_cue_moves_with_everything_after_it(view):
    edits = _Edits(view)
    before = _starts(view)
    _drag(view, _at(view, "target", 11_000), 40, _ALT, release=False)
    shown = _starts(view)
    assert edits == [] and shown[3] == before[3] + 800 and shown[2] == before[2]  # aperçu en direct
    assert view.gesture_text == "+800 ms"
    view.render(QImage(1000, view.height(), QImage.Format.Format_ARGB32))
    QTest.mouseRelease(view, _LEFT, _ALT, _at(view, "target", 11_000) + QPoint(40, 0))
    after = _starts(view)
    assert len(edits) == 1 and view.gesture_text == ""
    assert all(after[rank] == before[rank] + (800 if rank >= 3 else 0) for rank in before)


def test_a_cue_stops_against_the_previous_one(view):
    edits = _Edits(view)
    start = _at(view, "target", 11_000)
    _drag(view, start, -90, _ALT, release=False)  # 1 800 ms demandés, 1 000 ms libres
    assert view.gesture_text == f"-1000 ms · {translate_text('Butée : réplique précédente')}"
    assert view._limit_ms == pytest.approx(9_000)
    QTest.mouseRelease(view, _LEFT, _ALT, start - QPoint(90, 0))
    assert _starts(view)[3] == pytest.approx(9_000) and _ranges(edits[0]) == [(9_000, 1_000, 0)]


def test_a_gesture_back_to_its_start_changes_nothing(view):
    edits = _Edits(view)
    start = _at(view, "target", 11_000)
    QTest.mousePress(view, _LEFT, _NONE, start)
    QTest.mouseMove(view, start + QPoint(60, 0))
    QTest.mouseRelease(view, _LEFT, _NONE, start)
    assert edits == [] and edits.shifts == [] and _starts(view)[3] == 10_000 and view.zones.zones == []


def test_a_cue_brought_back_to_its_start_is_not_snapped(view):
    """Repère à 40 ms (2 px) : le pointeur revenu à son point de départ n'y saute pas."""
    reference, target = _film()
    _show(view, reference, target)
    view.set_calibration(SyncCalibration.linear(40))
    edits = _Edits(view)
    start = _at(view, "target", 5_040)
    QTest.mousePress(view, _LEFT, _NONE, start)
    QTest.mouseMove(view, start + QPoint(50, 0))
    QTest.mouseMove(view, start)
    QTest.mouseRelease(view, _LEFT, _NONE, start)
    assert edits == []


def test_a_sync_replaced_during_the_gesture_drops_it(view):
    edits = _Edits(view)
    start = _at(view, "target", 11_000)
    for create in (False, True):
        view.set_calibration(SyncCalibration.linear(0))
        view.set_create_kind(CUT if create else "")
        QTest.mousePress(view, _LEFT, _NONE, start)
        QTest.mouseMove(view, start + QPoint(60, 0))
        view.set_calibration(SyncCalibration.linear(40))
        QTest.mouseMove(view, start + QPoint(90, 0))
        QTest.mouseRelease(view, _LEFT, _NONE, start + QPoint(90, 0))
        assert edits == [] and _starts(view)[3] == 10_040 and view.axis.section is None


# ── Aimants ─────────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_cue_snaps_to_its_reference_and_alt_frees_it(view):
    reference, target = _film(offset=-700.0)
    _show(view, reference, target)
    view.set_pairs([_pair(i, i, -700.0) for i in range(20)])
    edits = _Edits(view)
    start = _at(view, "target", target[3].start_ms + 1_000)
    _drag(view, start, 33)  # 660 ms : à 2 px de la référence
    assert _starts(view)[3] == pytest.approx(reference[3].start_ms)
    view.set_calibration(SyncCalibration.linear(0))
    _drag(view, start, 33, _ALT)
    assert _starts(view)[3] == pytest.approx(target[3].start_ms + 660) and len(edits) == 2


def test_a_blank_edge_snaps_what_follows_to_its_reference(view):
    reference, target = _film()
    _show(view, reference, target)
    view.set_pairs([_pair(i, i) for i in range(20)])
    view.set_calibration(_BLANK)
    _Edits(view)
    _drag(view, _at(view, "target", 11_500), -98)  # 1 960 ms : la suite retrouve sa place, le blanc disparaît
    assert view.zones.zones == [] and _starts(view)[5] == pytest.approx(reference[5].start_ms)


def test_a_cue_snaps_to_the_playhead(view):
    view.axis.set_playhead(12_000.0)
    _Edits(view)
    _drag(view, _at(view, "target", 11_000), 98)
    assert _starts(view)[3] == pytest.approx(12_000)


# ── Zones dessinées ─────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("armed", "keys", "expected"), [
    (CUT, _NONE, (10_000, 1_000, 0)), (BLANK, _NONE, (10_000, 0, 1_000)),
    ("", _SHIFT, (10_000, 1_000, 0)), ("", _SHIFT | _CTRL, (10_000, 0, 1_000)),
])
def test_a_zone_is_drawn_by_the_button_or_the_keys(view, armed, keys, expected):
    edits, armings = _Edits(view), []
    view.create_kind_changed.connect(armings.append)
    view.set_create_kind(armed)
    _drag(view, _at(view, "target", 10_000), 50, keys)
    assert [_ranges(edit) for edit in edits] == [[pytest.approx(expected, abs=20)]]
    assert view.axis.section is None and edits.shifts == []
    assert armings == ([armed, ""] if armed else [])  # désarmé après une zone
    assert view.zones.selected is not None


def test_a_click_with_an_armed_zone_only_disarms_it(view):
    edits = _Edits(view)
    view.set_create_kind(BLANK)
    QTest.mouseClick(view, _LEFT, _NONE, _at(view, "target", 11_000))
    assert edits == [] and view._create_kind == ""


# ── Priorités et gestes inchangés ───────────────────────────────────────────────────────────────────────────────

def test_other_gestures_are_unchanged(view):
    view.set_pairs([_pair(i, i) for i in range(20)])
    edits = _Edits(view)
    QTest.mouseClick(view, _LEFT, _NONE, _at(view, "target", 11_000))
    assert edits.selected == [_pair(3, 3)]
    pan = view.axis.pan_offset_ms
    _drag(view, _at(view, "reference", 11_000), -50)
    assert view.axis.pan_offset_ms > pan
    view.axis.set_pan_offset_ms(0)
    _drag(view, _at(view, "target", 9_500), 50)  # fond du couloir : tout le segment
    _drag(view, _at(view, "target", 11_000), 50, _CTRL)  # sur une réplique : tout le segment aussi
    assert edits.shifts == [(pytest.approx(1_000), 0)] * 2 and edits == []


def test_a_section_edge_wins_over_a_blank_edge(view):
    view.set_calibration(_BLANK)
    edits = _Edits(view)
    view.axis.set_section(11_500, 13_000)
    _drag(view, _at(view, "target", 11_500), 25)
    assert edits == [] and view.axis.section[0] == pytest.approx(12_000, abs=25)


def test_nothing_is_edited_when_the_sync_is_set_elsewhere(view):
    view.set_calibration(_CUT)
    view.can_edit = lambda: False
    edits = _Edits(view)
    view.zones.selected = view.zones.zones[0]
    QTest.keyClick(view, Qt.Key.Key_Delete)
    _drag(view, _band(view, view.zones.selected, 11_500), 50)
    _drag(view, _at(view, "target", 5_000), 50)
    assert edits == []


def test_right_click_and_tooltips_describe_the_zone(view):
    view.set_calibration(_CUT)
    mark = _at(view, "target", 9_500)
    QApplication.sendEvent(view, QContextMenuEvent(QContextMenuEvent.Reason.Mouse, mark, view.mapToGlobal(mark)))
    assert view.context_zone is not None and view.context_zone.kind == CUT
    assert "2 s" in view.tooltip_text(mark)
    assert translate_text("Glisser : déplace cette réplique et toute la suite") in view.tooltip_text(
        _at(view, "target", 5_000))
    # Réplique antérieure au départ de sa source : seule la piste entière peut bouger.
    reference, target = _film(offset=-3_000.0)
    _show(view, reference, target)
    view.set_calibration(SyncCalibration.linear(3_000))
    assert translate_text("Glisser : déplace toute la piste (réplique antérieure au départ de sa source)") in (
        view.tooltip_text(_at(view, "target", 1_500)))
