"""Retouches faites sur la frise des répliques : bords d'une bulle, réplique déplacée seule, butées, aimants, priorités
(``ui/widgets/subtitle_compare_view.py``) et leur passage par le Synchro Studio."""
from __future__ import annotations

from dataclasses import replace

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QContextMenuEvent, QImage, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from core.i18n import translate_text
from core.subtitles.cue_edits import CueEdits, EditedTrack
from core.subtitles.cues import SubtitleCue
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests.test_service_subtitle_ops import _film as _film_srt
from tests.test_subtitle_compare_gestures import _BLANK, _LEFT, _NONE, _drag, _show
from tests.test_subtitle_compare_view import _at, _cue, _film, _pair
from tests.test_sync_studio_subtitles import _settled, _wait, studio  # noqa: F401
from ui.widgets.subtitle_compare_view import SubtitleCompareView

_ALT, _SHIFT, _CTRL = (Qt.KeyboardModifier.AltModifier, Qt.KeyboardModifier.ShiftModifier,
                       Qt.KeyboardModifier.ControlModifier)


class _Retouch:
    """Frise retouchable : retouches émises rendues à la vue comme le fait le studio, autres gestes relevés."""

    def __init__(self, view: SubtitleCompareView, target, *, composed: bool = True) -> None:
        self.view, self.source, self.composed = view, tuple(target), composed
        self.edits, self.count, self.refused = CueEdits(), 0, []
        self.others: list[object] = []
        view.edits_changed.connect(self._apply)
        view.edit_refused.connect(self.refused.append)
        for signal in (view.calibration_edited, view.shift_dragged):
            signal.connect(lambda *values: self.others.append(values))
        self._push()

    def _apply(self, edits: CueEdits) -> None:
        self.edits, self.count = edits, self.count + 1
        self._push()

    def _push(self) -> None:
        track = EditedTrack(self.source, self.edits, composed=self.composed)
        self.view.set_target_cues(track.cues, track)

    def spans(self) -> list[tuple[float, float]]:
        return [(round(cue.start_ms), round(cue.end_ms)) for cue in self.view.cues("target")]


@pytest.fixture
def view(qt_app):
    widget = SubtitleCompareView()
    widget.resize(1000, widget.minimumHeight())
    _show(widget, *_film())  # répliques de 2 s toutes les 3 s (1–3 s, 4–6 s…), 20 ms par pixel
    yield widget
    widget.close()


@pytest.fixture
def retouch(view):
    return _Retouch(view, _film()[1])


#: Réplique lointaine : fenêtre assez longue pour 20 ms par pixel.
_FAR = _cue(9, 50_000, 51_000)


def _spans(**changed: tuple[float, float]) -> list[tuple[float, float]]:
    spans = [(1_000 + rank * 3_000, 3_000 + rank * 3_000) for rank in range(20)]
    for name, span in changed.items():
        spans[int(name[1:])] = span
    return spans


# ── Gestes ──────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(("moment", "pixels", "expected"), [
    (4_000, -25, (3_500, 6_000)),   # début avancé : blanc écrasé
    (4_000, 25, (4_500, 6_000)),    # début retardé : blanc créé
    (6_000, 25, (4_000, 6_500)),
    (6_000, -25, (4_000, 5_500)),
    (4_000, -200, (3_000, 6_000)),  # butée : fin de la réplique précédente
    (6_000, 200, (4_000, 7_000)),   # butée : début de la suivante
    (4_000, 200, (5_960, 6_000)),   # durée minimale : 40 ms sans vidéo
])
def test_an_edge_changes_one_cue_and_nothing_else(view, retouch, moment, pixels, expected):
    _drag(view, _at(view, "target", moment), pixels, _ALT)
    assert retouch.count == 1 and retouch.others == [] and retouch.spans() == _spans(_1=expected)


def test_minimum_duration_is_one_video_frame(view, retouch):
    view.set_frame_duration_ms(100.0)
    _drag(view, _at(view, "target", 6_000), -200, _ALT)
    assert retouch.spans()[1] == (4_000, 4_100)


def test_the_preview_shows_what_the_release_applies(view, retouch):
    before = view.target_pieces()
    start = _at(view, "target", 6_000)
    _drag(view, start, 100, _ALT, release=False)
    assert view.placed_spans("target")[("t", 1)] == (4_000, 7_000) and retouch.count == 0
    assert view._limit_ms == 7_000 and translate_text("Butée : réplique voisine ou jonction") in view.gesture_text
    assert "3.00" in view.gesture_text  # durée obtenue
    others = {piece.cue_id: piece for piece in view.target_pieces() if piece.cue_id != ("t", 1)}
    assert others == {piece.cue_id: piece for piece in before if piece.cue_id != ("t", 1)}
    view.render(QImage(1000, view.height(), QImage.Format.Format_ARGB32))
    QTest.mouseMove(view, start)
    QTest.mouseRelease(view, _LEFT, _NONE, start)  # revenu au départ : rien
    assert retouch.count == 0 and view.target_pieces() == before and view.gesture_text == ""


def test_a_cue_moves_alone_when_chosen(view, retouch):
    middle = _at(view, "target", 5_000)
    _drag(view, middle, 25, _ALT)  # par défaut : elle et la suite, une synchro
    assert retouch.count == 0 and len(retouch.others) == 1
    view.move_alone = True
    _drag(view, middle, 25, _ALT)
    assert retouch.count == 1 and len(retouch.others) == 1 and retouch.spans() == _spans(_1=(4_500, 6_500))
    _drag(view, _at(view, "target", 5_500), 200, _ALT)
    assert retouch.spans()[1] == (5_000, 7_000)  # butée, durée gardée


def test_a_blank_cuts_the_drag_and_the_edges_it_creates(view, retouch):
    """Réplique 3 (10–12 s) coupée par un blanc à 11 s : seuls ses deux vrais bords se saisissent, elle ne se déplace pas
    au-delà de la jonction."""
    view.set_calibration(SyncCalibration((SyncSegment(0, 0), SyncSegment(11_000, 1_000))))
    assert view._cue_edge_at(QPointF(_at(view, "target", 10_000)))[1] == "start"
    assert view._cue_edge_at(QPointF(_at(view, "target", 11_000))) is None
    assert view._cue_edge_at(QPointF(_at(view, "target", 12_000))) is None
    _drag(view, _at(view, "target", 13_000), -25, _ALT)
    assert retouch.spans()[3] == (10_000, 11_500)
    # Début coupé par la synchro : aucune poignée de ce côté, réplique impossible à déplacer seule.
    view.move_alone = True
    view.set_calibration(SyncCalibration.linear(-1_500))  # 1–3 s : début rogné par zéro
    pos = _at(view, "target", 700)
    assert view._cue_edge_at(QPointF(_at(view, "target", 0))) is None
    assert view._edit_at(QPointF(pos), "target", _NONE)[0] == "fixed"
    assert translate_text("Réplique coupée par la synchro : elle ne se déplace pas seule") in view.tooltip_text(pos)
    count = retouch.count
    _drag(view, pos, 50, _ALT)
    assert retouch.count == count and retouch.others == []


def test_cadence_and_offset_are_undone_in_the_file_times(view, retouch):
    from core.workflows.cadence import CadenceMismatch, CadenceType

    slow = CadenceMismatch(CadenceType.PAL_TO_FILM_23976, 25.0, 23.976, 24000.0 / 25025.0)
    calibration = SyncCalibration((SyncSegment(0, 40),), cadence_mismatch=slow)
    view.set_calibration(calibration)
    end = calibration.output_time_ms(6_000)
    _drag(view, _at(view, "target", end), 20, _ALT)
    moved = view.cues("target")[1]
    assert moved.start_ms == 4_000 and calibration.output_time_ms(moved.end_ms) == pytest.approx(end + 400, abs=0.01)


def test_edges_snap_to_the_paired_reference_and_the_playhead(view, qt_app):
    reference, target = _film()
    reference[1] = replace(reference[1], start_ms=3_600, end_ms=6_300)
    _show(view, reference, target)
    retouch = _Retouch(view, target)
    view.set_pairs([_pair(1, 1)])
    _drag(view, _at(view, "target", 4_000), -18)  # −360 ms : aimanté à −400
    assert retouch.spans()[1] == (3_600, 6_000)
    view.set_pairs([])
    view.set_playhead_pos_ms(6_200)
    _drag(view, _at(view, "target", 6_000), 12)  # 240 ms : tête de lecture
    assert retouch.spans()[1] == (3_600, 6_200)


def test_gesture_priorities_around_an_edge(view, retouch):
    """Blanc de 9,5 à 11,5 s, puis réplique 3 à 12 s ; blanc accolé à une réplique."""
    view.set_calibration(SyncCalibration((SyncSegment(0, 0), SyncSegment(9_000, 1_000))))  # blanc 9–10 s, accolé à 7–9 s
    inside, outside = _at(view, "target", 9_000), _at(view, "target", 9_000)
    inside.setX(inside.x() - 3)
    outside.setX(outside.x() + 3)
    assert view._edit_at(QPointF(inside), "target", _NONE)[0] == "row"
    assert view._edit_at(QPointF(outside), "target", _NONE)[0] == "zone"
    QTest.mouseClick(view, _LEFT, _NONE, _at(view, "target", 9_500))  # blanc choisi : ses poignées d'abord
    assert view._edit_at(QPointF(inside), "target", _NONE)[0] == "zone"
    edge = QPointF(_at(view, "target", 4_000))
    assert view._edit_at(edge, "target", _CTRL)[0] == ""  # tout le segment
    assert view._edit_at(edge, "target", _SHIFT)[0] == "create"
    view.can_edit = lambda: False
    assert view._edit_at(edge, "target", _NONE)[0] == ""


def test_a_cut_between_two_touching_cues_can_still_be_chosen(view, retouch):
    """Coupe de 6 à 7 s entre 4–6 et 7–9 s : le milieu de son repère est à elle, les côtés aux deux répliques."""
    view.set_calibration(SyncCalibration((SyncSegment(0, 0), SyncSegment(6_000, -1_000))))
    mark = QPointF(_at(view, "target", 6_000))
    kinds = [view._edit_at(mark + QPointF(shift, 0), "target", _NONE) for shift in (-5, 0, 5)]
    assert [kind for kind, _what in kinds] == ["row", "zone", "row"]
    assert [kinds[0][1][1], kinds[2][1][1]] == ["end", "start"]
    assert view.tooltip_text(mark) == view.zones.tooltip(kinds[1][1][0])
    assert translate_text("Glisser : change la fin de cette réplique, rien d'autre") in view.tooltip_text(
        mark - QPointF(5, 0))
    QTest.mouseClick(view, _LEFT, _NONE, mark.toPoint())
    assert view.zones.selected == kinds[1][1][0]


def test_the_length_shown_is_the_one_played(view, retouch):
    """Réplique 4–6 s, coupe de 5 à 5,5 s, fin prolongée de 400 ms : 1,90 s jouées."""
    view.set_calibration(SyncCalibration((SyncSegment(0, 0), SyncSegment(5_000, -500))))
    _drag(view, _at(view, "target", 5_500), 20, _ALT, release=False)
    assert translate_text("durée {length} s", length="1.90") in view.gesture_text


def test_narrow_cues_have_no_edge_but_a_click_still_selects(view, retouch):
    view.set_visible_duration(60_000)
    view.axis.set_pan_offset_ms(0)
    view.resize(600, view.height())  # 2 s = 20 px
    assert view._edit_at(QPointF(_at(view, "target", 4_000)), "target", _NONE)[0] == "cue"
    view.resize(1000, view.height())
    view.set_visible_duration(20_000)
    view.axis.set_pan_offset_ms(0)
    view.set_pairs([_pair(1, 1)])
    selected: list[object] = []
    view.pair_selected.connect(selected.append)
    QTest.mouseClick(view, _LEFT, _NONE, _at(view, "target", 4_000))
    assert selected == [view.selected_pair] and view.selected_pair is not None and retouch.count == 0


def _hover(view, moment: float) -> None:
    pos = QPointF(_at(view, "target", moment))
    QApplication.sendEvent(view, QMouseEvent(QEvent.Type.MouseMove, pos, QPointF(view.mapToGlobal(pos)),
                                             Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, _NONE))


def test_hovering_an_edge_shows_it(view, retouch):
    _hover(view, 6_000)
    assert view._hovered_edge_ms == 6_000 and view.cursor().shape() == Qt.CursorShape.SizeHorCursor
    assert translate_text("Glisser : change la fin de cette réplique, rien d'autre") in view.tooltip_text(
        _at(view, "target", 5_950))
    view.render(QImage(1000, view.height(), QImage.Format.Format_ARGB32))
    _hover(view, 5_000)
    assert view._hovered_edge_ms is None and view.cursor().shape() == Qt.CursorShape.SizeAllCursor


def test_overlapping_and_nested_cues(view):
    """Panneau de 1 à 9 s sur un dialogue de 4 à 6 s : aucun ne retient l'autre."""
    target = [_cue(0, 1_000, 9_000), _cue(1, 4_000, 6_000), _FAR]
    _show(view, [], target)
    retouch = _Retouch(view, target)
    _drag(view, _at(view, "target", 5_990), 50, _ALT)
    assert retouch.spans() == [(1_000, 9_000), (4_000, 7_000), (50_000, 51_000)]


def test_twins_are_retimed_together(view):
    """Même texte deux fois au même instant (ombre et corps d'un ASS) : une seule réplique à l'écran, deux au fichier."""
    twins = [_cue(0, 1_000, 3_000, "Titre"), _cue(1, 1_010, 3_000, "Titre"), _cue(2, 5_000, 6_000), _FAR]
    _show(view, [], twins)
    retouch = _Retouch(view, twins)
    _drag(view, _at(view, "target", 2_990), 50, _ALT)
    assert retouch.spans() == [(1_000, 4_000), (5_000, 6_000), (50_000, 51_000)] and len(retouch.edits.groups) == 1


def test_an_incomplete_image_is_left_alone(view):
    """État d'écran incomplet gardé en image : aucune poignée, raison dite ; converti en texte : comme les autres."""
    target = [replace(_cue(rank, 1_000 + rank * 3_000, 3_000 + rank * 3_000), image=f"i{rank}", complete=rank != 1)
              for rank in range(3)] + [_FAR]
    _show(view, [], target)
    retouch = _Retouch(view, target, composed=False)
    view.move_alone = True
    assert view._cue_edge_at(QPointF(_at(view, "target", 4_000))) is None
    assert translate_text("Image incomplète dans le fichier : réplique non modifiable") in view.tooltip_text(
        _at(view, "target", 5_000))
    _drag(view, _at(view, "target", 7_000), -25, _ALT)
    assert retouch.spans() == [(1_000, 3_000), (4_000, 6_000), (6_500, 9_000), (50_000, 51_000)]
    converted = _Retouch(view, target)
    _drag(view, _at(view, "target", 4_000), -25, _ALT)
    assert converted.spans()[1] == (3_500, 6_000)


def test_screen_states_tell_whether_they_are_complete():
    from types import SimpleNamespace

    from core.subtitles.pgs import screen_state_cues

    states = [SimpleNamespace(start_ns=0, end_ns=1, position="bottom", forced=False, key="k", complete=value)
              for value in (True, False)]
    assert [cue.complete for cue in screen_state_cues(states)] == [True, False] and SubtitleCue(0, 1).complete


def test_without_an_editable_track_nothing_changes(view):
    view.move_alone, view.retouch_notice = True, "ailleurs"
    pos = _at(view, "target", 4_000)
    assert view._edit_at(QPointF(pos), "target", _NONE)[0] == "cue"
    assert view.tooltip_text(_at(view, "target", 5_000)).endswith("ailleurs")


def test_right_click_tells_the_cue_to_restore(view, retouch):
    _drag(view, _at(view, "target", 4_000), -25, _ALT)
    pos = _at(view, "target", 5_000)
    view.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, view.mapToGlobal(pos)))
    assert view.context_row is not None and view.context_row.edited
    assert translate_text("Retouchée (clic droit : rétablir)") in view.tooltip_text(pos)
    retouch._apply(view.track.restored([view.context_row]))
    assert retouch.edits == CueEdits() and retouch.spans() == _spans()


def test_replaced_cues_drop_the_gesture(view, retouch):
    start = _at(view, "target", 4_000)
    _drag(view, start, -25, _ALT, release=False)
    view.set_calibration(_BLANK)  # mesure terminée pendant le geste
    QTest.mouseRelease(view, _LEFT, _NONE, start)
    assert retouch.count == 0 and retouch.spans() == _spans()


# ── Studio ──────────────────────────────────────────────────────────────────────────────────────────────────────
def _drag_in(dialog, moment: float, delta_ms: float) -> None:
    view = dialog.cues.view
    view.resize(1000, view.height())
    dialog.cues.show_moment(moment)
    start = _at(view, "target", moment)
    _drag(view, start, round(delta_ms / view.axis.visible_duration_ms * view.width()), _ALT)


def _menu(dialog, monkeypatch, moment: float, label: str) -> list[str]:
    view = dialog.cues.view
    dialog.cues.show_moment(moment)
    seen: list[str] = []

    def choose(menu, _pos):
        seen.extend(action.text() for action in menu.actions() if action.text())
        return next((action for action in menu.actions() if action.text() == translate_text(label)), None)

    monkeypatch.setattr(dialog, "_exec_menu", choose)
    pos = _at(view, "target", moment)
    view.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, view.mapToGlobal(pos)))
    return seen


def test_studio_records_each_gesture_and_restores(studio, qt_app, monkeypatch):  # noqa: F811
    film = _film_srt()
    dialog = studio(film, film)
    start, end, _text = film[5]
    _drag_in(dialog, end, 300)
    assert len(dialog.edits.groups) == 1 and dialog.changes == [] and dialog.btn_undo.isEnabled()
    first = dialog.edits
    dialog._move_buttons[1].click()
    assert dialog.cues.view.move_alone
    _drag_in(dialog, (film[9][0] + film[9][1]) / 2, -400)
    assert len(dialog.edits.groups) == 2 and dialog.changes == []
    _wait(qt_app, lambda: _settled(dialog))
    assert len(dialog.cues.pairs) == len(film)
    assert translate_text("Rétablir cette réplique") not in _menu(dialog, monkeypatch, film[7][0] + 200, "")
    _menu(dialog, monkeypatch, (film[9][0] + film[9][1]) / 2, "Rétablir cette réplique")
    assert dialog.edits == first
    dialog.btn_undo.click()
    assert len(dialog.edits.groups) == 2
    _menu(dialog, monkeypatch, film[2][0] + 200, "Rétablir toutes les répliques retouchées")
    assert not dialog.edits and dialog.current_calibration.segments[0].shift_ms == 0


def test_an_image_whose_place_is_taken_is_not_restored(studio, monkeypatch):  # noqa: F811
    """Piste image : une seule à la fois, la rétablir sous une autre la ferait disparaître de la sortie."""
    film = _film_srt()
    dialog = studio(film, film)
    track = EditedTrack((_cue(0, 4_000, 6_000), _cue(1, 7_000, 9_000)), composed=False)
    for index, span in enumerate(((1_000, 3_000), (4_000, 6_000))):
        edits = track.retimed(track.rows[index], start_ms=span[0], end_ms=span[1])
        track = EditedTrack(track.source, edits, composed=False)
    dialog.edits = track.edits
    dialog._restore_row(track, track.rows[0])
    assert dialog.edits == track.edits and dialog.listen_status.text() == translate_text(
        "Une autre réplique retouchée occupe sa place : la déplacer ou la rétablir d'abord.")
    after = EditedTrack(track.source, track.restored([track.rows[1]]), composed=False)
    assert [cue.start_ms for cue in after.cues] == [1_000, 7_000]
    assert not after.restored([after.rows[0]]) and not track.restored(track.rows)


def test_studio_that_only_syncs_offers_no_edit(studio, monkeypatch):  # noqa: F811
    film = _film_srt()
    dialog = studio(film, film, cue_edits=False)
    view = dialog.cues.view
    assert view.track is None and dialog._move_buttons == [] and view.retouch_notice in view.tooltip_text(
        _at(view, "target", film[0][0] + 200))
    _drag_in(dialog, film[5][1] - 100, 300)
    assert not dialog.edits and dialog.changes  # glisser une réplique : la suite, une synchro


def test_scope_line_follows_the_choice(studio):  # noqa: F811
    film = _film_srt()
    dialog = studio(film, film, edit_scope=lambda _dialog: "audio")
    dialog._refresh_edit_scope()
    whole = dialog.scope_lbl.text()
    dialog._move_buttons[1].click()
    alone = dialog.scope_lbl.text()
    dialog._move_buttons[0].click()
    assert alone and alone != whole == dialog.scope_lbl.text()
