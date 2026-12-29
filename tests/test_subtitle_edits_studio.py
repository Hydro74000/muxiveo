"""Retouches des répliques dans la synchro du Conteneur : décision à part de la calibration, mesure et appariement sur
les répliques prévues, brouillon du Synchro Studio."""
from __future__ import annotations

from dataclasses import replace

import pytest

from core.i18n import translate_text
from core.subtitles.cue_edits import CueEdits, CueGroup, CueKey, CueOrigin, CuePlan, EditedTrack
from core.subtitles.cues import SubtitleCue, SubtitleCueTrack, read_subtitle_cues
from core.workflows.remux_models import TrackEntry
from core.workflows.subtitle_sync_scan import SubtitleSyncScanner, SubtitleTrackInfo
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from core.workflows.sync_ownership import SYNC_OWN_USER, StudioResult
from core.workflows.sync_panel_state import (
    ORIGIN_MEASUREMENT, ORPHAN_MEASURE_WARNING, LogEffect, StudioAction, measured_action, studio_action,
)
from tests.test_service_subtitle_ops import _film, _srt
from tests.test_sync_panel_state import _snapshot, _validated_like_preview, panel_env  # noqa: F401
from tests.test_sync_studio_subtitles import _menu_choice, _settled, _wait, studio  # noqa: F401
from ui.panels.remux_panel.widgets.sync_studio_dialog import SyncStudioDialog

_EDITS = CueEdits((CueGroup((CueOrigin(CueKey("bonjour", (1_000.0,))),)),))
_LOST = CueEdits((CueGroup((CueOrigin(CueKey("absente", (7_000.0,))),)),))


def _retimed(path, rank: int, *, end_ms: float) -> CueEdits:
    track = EditedTrack.of(read_subtitle_cues(path, 0, codec="subrip"))
    return track.retimed(track.rows[rank], end_ms=end_ms)


# ── Répliques prévues ───────────────────────────────────────────────────────────────────────────────────────────
def _images(*rows: tuple[str, str]) -> SubtitleCueTrack:
    cues = tuple(SubtitleCue(1_000.0 * rank, 1_000.0 * rank + 500, text, cue_id=("p", rank), plain=text,
                             lines=(text,) if text else (), image=image) for rank, (image, text) in enumerate(rows, 1))
    return SubtitleCueTrack("bitmap", "hdmv_pgs_subtitle", "fre", None, cues)


def test_plan_of_a_converted_track_corrects_then_edits_its_cues():
    track = _images(("a", "Bonjuor"), ("b", "Bruit"), ("c", ""), ("a", "Bonjuor"))
    entry = TrackEntry(3, "subtitle", "PGS", "", "fre", "", subtitle_convert="srt",
                       subtitle_corrections={"a": "Bonjour\nà tous", "b": ""})
    plan = CuePlan.of(entry)
    view = plan.view(track)
    entry.subtitle_edits = view.with_text(view.rows[3], "Bonsoir")
    shown = CuePlan.of(entry).applied(track)
    # Correction partout où l'image revient, image effacée par la relecture retirée, image non lue gardée, retouche d'une
    # seule apparition.
    assert [(cue.image, cue.text) for cue in shown.cues] == [("a", "Bonjour\nà tous"), ("c", ""), ("a", "Bonsoir")]
    entry.subtitle_convert = ""  # gardée en image : ni correction, ni texte ; rien de perdu
    kept = CuePlan.of(entry).applied(track)
    assert [(cue.image, cue.text, cue.start_ms) for cue in kept.cues] == [
        (cue.image, cue.text, cue.start_ms) for cue in track.cues]


def test_track_without_edits_is_read_as_is():
    track = _images(("a", "Oui"))
    entry = TrackEntry(3, "subtitle", "PGS", "", "fre", "", subtitle_corrections={"a": "Non"})
    assert not CuePlan.of(entry) and CuePlan.of(entry).applied(track) is track and CuePlan.of(None).applied(track) is track


# ── Mesure ──────────────────────────────────────────────────────────────────────────────────────────────────────
def _measured_info(edits: CueEdits | None) -> SubtitleTrackInfo:
    return SubtitleTrackInfo.of(TrackEntry(0, "subtitle", "SRT", "", "fra", "", orig_codec="subrip", subtitle_edits=edits))


def test_measure_reads_the_edited_cues(tmp_path):
    film = _film()
    reference, target = _srt(tmp_path / "r.srt", film), _srt(tmp_path / "t.srt", film)
    track = EditedTrack.of(read_subtitle_cues(target, 0, codec="subrip"))
    edits = track.without_rows(track.rows[:3])
    edits = CueEdits((*edits.groups, *_LOST.groups))
    measurement = SubtitleSyncScanner().measure(reference, 0, target, 0, reference=_measured_info(None),
                                                target=_measured_info(edits))
    assert len(measurement.pairs) == len(film) - 3 and measurement.calibration.segments[0].shift_ms == 0
    assert any("00:00:07" in warning and "introuvable" in warning for warning in measurement.warnings)
    comparison = SubtitleSyncScanner().compare(reference, 0, target, 0, SyncCalibration.linear(0),
                                               reference=_measured_info(edits), target=_measured_info(edits))
    assert len(comparison.pairs) == len(film) - 3 and len(comparison.warnings) == 1


def test_fallback_and_acoustic_measures_use_the_edited_cues(tmp_path, monkeypatch):
    """Ni la corrélation ni la branche acoustique ne relisent le fichier d'origine d'une piste retouchée."""
    film = _film(6)
    target = _srt(tmp_path / "t.srt", film)
    edits = _retimed(target, 0, end_ms=film[0][0] + 300)
    scanner, seen = SubtitleSyncScanner(), []
    historic = SubtitleSyncScanner.historic_cues
    monkeypatch.setattr(SubtitleSyncScanner, "historic_cues",
                        lambda self, path, stream=None: seen.append(path.name) or historic(self, path, stream))

    def acoustic(_self, _source, _stream, cues, **_kwargs):
        seen.append(cues[0].end_ms - cues[0].start_ms)
        return SyncCalibration.linear(40), 0.9

    monkeypatch.setattr(SubtitleSyncScanner, "acoustic_calibration", acoustic)
    measurement = scanner.measure(tmp_path / "a.mkv", 1, target, 0, target=_measured_info(edits), is_ref_sub=False)
    assert seen == [300.0] and measurement.warnings == ()
    seen.clear()
    scanner.measure(tmp_path / "a.mkv", 1, target, 0, target=_measured_info(None), is_ref_sub=False)
    assert seen[0] == "t.srt"  # sans retouche : entrée historique inchangée
    seen.clear()
    scanner.measure(_srt(tmp_path / "r.srt", film), 0, target, 0, reference=_measured_info(None),
                    target=_measured_info(edits))
    assert seen == ["r.srt"]  # trop peu de répliques : corrélation


# ── Décision ────────────────────────────────────────────────────────────────────────────────────────────────────
def _prepare(panel, tracks, case: str) -> tuple[TrackEntry, TrackEntry | None]:
    target = tracks["B"][1]
    if case == "own":
        target.sync_own, target.sync_calibration = SYNC_OWN_USER, SyncCalibration.linear(80).to_dict()
        panel._own_sync_entry_ids.add(target.entry_id)
        return target, tracks["A"][1]
    if case == "linked":
        panel._apply_sync_action(StudioAction(entry_id=target.entry_id, measured=SyncCalibration.linear(120),
                                              reference_id=tracks["A"][1].entry_id))
        return target, tracks["A"][1]
    return target, {"inherited": tracks["A"][1], "same_file": tracks["B"][2], "no_reference": None}[case]


@pytest.mark.parametrize("case", ["inherited", "own", "linked", "same_file", "no_reference"])
def test_edits_alone_change_nothing_else(panel_env, case):  # noqa: F811
    panel, tracks, logs = panel_env
    target, reference = _prepare(panel, tracks, case)
    panel._chapter_panel.apply_time_offset = pytest.fail
    shown = panel._relative_sync_calibration(target, reference)

    def action(edits):
        return studio_action(target.entry_id, StudioResult(shown, scope="subtitle", edits=edits), shown=shown,
                             reference_id=reference.entry_id if reference is not None else "", cadence_declined=False)

    before = _snapshot(panel)
    logs.clear()
    _preview, decision = _validated_like_preview(panel, action(_EDITS))
    assert decision.outcome.route == "edits" and all(isinstance(effect, LogEffect) for effect in decision.effects)
    assert target.subtitle_edits == _EDITS and len(logs) == 1
    target.subtitle_edits = None
    assert _snapshot(panel) == before
    target.subtitle_edits = _EDITS
    _preview, decision = _validated_like_preview(panel, action(CueEdits()))
    assert decision.outcome.route == "edits" and target.subtitle_edits is None and _snapshot(panel) == before


def test_untouched_edits_keep_the_neutral_rule(panel_env):  # noqa: F811
    panel, tracks, _logs = panel_env
    target, reference = tracks["B"][1], tracks["A"][1]
    target.subtitle_edits = _EDITS
    shown = SyncCalibration.linear(0)
    for edits in (None, _EDITS):
        decision = panel._apply_sync_action(studio_action(
            target.entry_id, StudioResult(shown, scope="subtitle", edits=edits), shown=shown,
            reference_id=reference.entry_id))
        assert decision.outcome.route == "unchanged" and target.subtitle_edits == _EDITS


def test_edits_and_sync_are_both_applied(panel_env):  # noqa: F811
    panel, tracks, _logs = panel_env
    target, reference = tracks["B"][1], tracks["A"][1]
    result = StudioResult(SyncCalibration.linear(300), ORIGIN_MEASUREMENT, "subtitle", _EDITS)
    _preview, decision = _validated_like_preview(
        panel, measured_action(target.entry_id, result, reference_id=reference.entry_id, confidence=1.0))
    assert decision.outcome.route == "source" and target.subtitle_edits == _EDITS
    assert [track.time_shift_ms for track in tracks["B"][:2]] == [300, 300]
    assert [track.subtitle_edits for track in tracks["B"]] == [None, _EDITS, None]


def test_edits_survive_a_measure_without_reference(panel_env):  # noqa: F811
    """Référence retirée : la mesure est écartée, pas le travail fait sur les répliques."""
    panel, tracks, logs = panel_env
    target = tracks["B"][1]
    decision = panel._apply_sync_action(studio_action(
        target.entry_id, StudioResult(SyncCalibration.linear(300), scope="subtitle", edits=_EDITS),
        shown=SyncCalibration.linear(0), reference_id="disparue"))
    assert decision.outcome.orphan and target.subtitle_edits == _EDITS and target.time_shift_ms == 0
    assert any(translate_text(ORPHAN_MEASURE_WARNING) in text for _level, text in logs)


# ── Studio ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_draft_edits_follow_undo_and_keep_the_view(studio, qt_app):  # noqa: F811
    film = _film()
    dialog = studio(film, film)
    dialog.cues.show_moment(film[10][0])
    shown, token = dialog.axis.visible_range(), dialog._pairing_token
    pair = next(pair for pair in dialog.cues.pairs if pair.target_ids[0][1] == 10)
    dialog.cues._on_view_pair_selected(pair)
    edits = _retimed(dialog.target_source_path, 10, end_ms=film[10][1] + 700)
    dialog.apply_edits(edits)
    assert dialog.edits == edits and dialog.axis.visible_range() == shown and not dialog.changes
    assert dialog._pairing_token == token + 1 and pair not in dialog.cues.pairs  # couple d'une réplique remplacée
    assert len(dialog.cues.pairs) == len(film) - 1
    edited = next(cue for cue in dialog.cues.view.cues("target") if cue.start_ms == film[10][0])
    assert edited.end_ms == film[10][1] + 700 and edited in dialog.listen._cues[1]
    _wait(qt_app, lambda: _settled(dialog))
    assert len(dialog.cues.pairs) == len(film) and any(edited.cue_id in pair.target_ids for pair in dialog.cues.pairs)
    dialog.spin_shift.setValue(200)
    dialog.btn_undo.click()
    assert dialog.edits == edits and dialog.current_calibration.segments[0].shift_ms == 0
    dialog.btn_undo.click()
    assert not dialog.edits and not dialog.btn_undo.isEnabled() and dialog.result_action == "manual"
    assert {round(cue.end_ms) for cue in dialog.cues.view.cues("target")} == {end for _a, end, _t in film}
    dialog.btn_redo.click()
    assert dialog.edits == edits


def test_every_cue_deleted_then_restored(studio, qt_app):  # noqa: F811
    film = _film(25)
    dialog = studio(film, film)
    track = EditedTrack.of(read_subtitle_cues(dialog.target_source_path, 0, codec="subrip"))
    dialog.apply_edits(track.without_rows(track.rows))
    _wait(qt_app, lambda: _settled(dialog))
    assert not dialog.cues.view.cues("target") and not dialog.cues.pairs
    dialog.btn_undo.click()
    _wait(qt_app, lambda: _settled(dialog))
    assert len(dialog.cues.pairs) == len(film)


def test_measure_of_other_cues_is_discarded(studio, qt_app):  # noqa: F811
    film = _film()
    dialog = studio(film, [(a + 400, b + 400, text) for a, b, text in film])
    edits = _retimed(dialog.target_source_path, 0, end_ms=film[0][0] + 900)
    dialog._run_auto_subtitle_sync()
    dialog.apply_edits(edits)  # avant le résultat
    _wait(qt_app, lambda: not dialog._is_sub_sync_running)
    assert dialog.listen_status.text() == translate_text(
        "Répliques retouchées pendant l'analyse : résultat écarté, relancer la synchro.")
    assert dialog.current_calibration.segments[0].shift_ms == 0
    dialog._run_auto_subtitle_sync()
    _wait(qt_app, lambda: not dialog._is_sub_sync_running)
    assert dialog.current_calibration.segments[0].shift_ms == -400 and dialog.edits == edits


def test_ignored_pair_of_an_edited_cue_is_forgotten(studio, qt_app, monkeypatch):  # noqa: F811
    film = _film()
    dialog = studio(film, film)
    pair = next(pair for pair in dialog.cues.pairs if pair.target_ids[0][1] == 4)
    _menu_choice(dialog, monkeypatch, pair, "Ignorer ce couple")
    assert len(dialog.cues.own_ignored()) == 1
    dialog.apply_edits(_retimed(dialog.target_source_path, 4, end_ms=film[4][1] + 200))
    _wait(qt_app, lambda: _settled(dialog))
    assert not dialog.cues.own_ignored() and len(dialog.cues.pairs) == len(film)


def test_edit_the_reading_cannot_apply_is_reported(studio, monkeypatch):  # noqa: F811
    film = _film()
    dialog = studio(film, film)
    assert not dialog.cue_status.isVisibleTo(dialog)
    dialog.apply_edits(_LOST)
    assert dialog.cue_status.isVisibleTo(dialog) and "00:00:07" in dialog.cue_status.text()
    dialog.btn_undo.click()
    assert not dialog.cue_status.isVisibleTo(dialog)


@pytest.mark.parametrize("accepted", [True, False])
def test_container_studio_writes_the_edits_on_the_track(qt_app, panel_env, tmp_path, monkeypatch, accepted):  # noqa: F811
    """Validation : retouches de la piste seule, relues à la réouverture ; annulation : rien."""
    from PySide6.QtWidgets import QDialog

    panel, tracks, _logs = panel_env
    film = _film()
    for name in ("A", "B"):
        panel._find_source(name).path = _srt(tmp_path / f"{name}.srt", film)
        tracks[name][1].mkv_tid = 0
    reference, target = tracks["A"][1], tracks["B"][1]
    monkeypatch.setattr(panel, "_subtitle_sync_reference_choices", lambda _entry: [("A", reference)])
    monkeypatch.setattr(panel, "_same_source_reference_choices", lambda _entry: [])
    edits = _retimed(tmp_path / "B.srt", 3, end_ms=film[3][1] + 250)
    opened: list[CueEdits] = []
    before = _snapshot(panel)

    def execute(dialog):
        _wait(qt_app, lambda: _settled(dialog))
        opened.append(dialog.edits)
        dialog.apply_edits(edits)
        assert _snapshot(panel) == before  # brouillon : la piste n'est touchée qu'à la validation
        plan = dialog._read_listen_plan()
        assert plan is None or plan.track(plan.target)[1].subtitle_edits == edits
        dialog.close()
        _wait(qt_app, lambda: dialog._shutdown.done.is_set())
        return QDialog.DialogCode.Accepted if accepted else QDialog.DialogCode.Rejected

    monkeypatch.setattr(SyncStudioDialog, "exec", execute)
    panel._on_sync_studio_requested(target)
    assert target.subtitle_edits == (edits if accepted else None)
    if accepted:
        before = _snapshot(panel)
        panel._on_sync_studio_requested(target)
        assert opened == [CueEdits(), edits] and target.subtitle_edits == edits
    else:
        assert _snapshot(panel) == before


def test_proposal_edited_in_the_studio_keeps_both(panel_env, monkeypatch):  # noqa: F811
    """Synchro à valider relue dans le studio : calibration et retouches appliquées ensemble."""
    from PySide6.QtWidgets import QDialog

    panel, tracks, _logs = panel_env
    target, reference = tracks["B"][1], tracks["A"][1]
    measured = SyncCalibration((SyncSegment(0, 40), SyncSegment(100_000, 1_040)))

    class Dialog:
        result_action, cadence_declined, edits = ORIGIN_MEASUREMENT, False, _EDITS

        def exec(self):
            return QDialog.DialogCode.Accepted

        def result_calibration(self):
            return measured, 40

    monkeypatch.setattr(panel, "_sync_studio_dialog", lambda *_a, **_k: Dialog())
    panel._review_sync_proposal(target, reference, measured, ((90_000.0, 110_000.0),), subtitle=True)
    assert target.subtitle_edits == _EDITS and panel._output_calibration(target).segments == measured.segments


def test_corrected_texts_refresh_the_planned_cues(qt_app, tmp_path, monkeypatch):
    """Piste image convertie : textes relus dans l'éditeur visibles aussitôt, annulables, gardés par la validation
    seulement ; texte prévu montré avec l'image."""
    monkeypatch.setattr(SyncStudioDialog, "_load_cues_async", lambda _self: None)
    entry = TrackEntry(0, "subtitle", "PGS", "", "fre", "", orig_codec="hdmv_pgs_subtitle", subtitle_convert="srt")
    dialog = SyncStudioDialog(entry, tmp_path / "t.sup", 0, None, None, None)
    try:
        assert dialog.listen.cue_screen.converted == (False, True)
        cues = list(_images(("a", "Corigé"), ("b", "Autre")).cues)
        dialog._cue_role_status.emit({"tgt": ("", cues, None)})
        assert [cue.text for cue in dialog.cues.view.cues("target")] == ["Corigé", "Autre"]
        dialog.apply_edits(dialog.edits, (("a", "Corrigé"),))
        assert [cue.text for cue in dialog.listen._cues[1]] == ["Corrigé", "Autre"] and dialog._tgt_cues is cues
        assert dialog.corrections == (("a", "Corrigé"),) and not entry.subtitle_corrections
        dialog._undo_edit()
        assert [cue.text for cue in dialog.cues.view.cues("target")] == ["Corigé", "Autre"]
    finally:
        dialog.close()
        _wait(qt_app, lambda: dialog._shutdown.done.is_set())


def test_converted_cue_shows_its_text_away_from_its_image(qt_app):
    from ui.widgets.cue_screen import CueScreen

    screen = CueScreen()
    screen.set_video_mode(True)
    screen.resize(640, screen.height())
    cue = replace(_images(("a", "Texte prévu")).cues[0], position="bottom")

    def painted() -> tuple[bool, bool]:
        """Quelque chose de dessiné dans le tiers haut, dans le tiers bas."""
        image = screen.grab().toImage()
        third, background = image.height() // 3, image.pixel(1, image.height() - 1)
        rows = [any(image.pixel(x, y) != background for x in range(image.width())) for y in range(image.height())]
        return any(rows[:third]), any(rows[-third:])

    screen.show_cues([], [cue])
    assert painted() == (False, False)  # piste gardée en image : son texte reconnu n'est pas ce que la sortie montrera
    screen.converted = (False, True)
    assert painted() == (True, False)
    screen.show_cues([], [replace(cue, position="top")])
    assert painted() == (False, True)
