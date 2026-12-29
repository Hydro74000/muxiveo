"""Décision de synchro détachée du panneau Conteneur : l'aperçu donne l'état de la validation réelle, sans rien modifier
ni signaler (``core/workflows/sync_panel_state.py``)."""

from __future__ import annotations

import ast
import copy
import dataclasses
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.i18n import translate_text
from core.workflows import sync_panel_state
from core.workflows.cadence import detect_cadence_from_metadata
from core.workflows.remux_models import TrackEntry
from core.workflows.sync_calibration import SyncCalibration, SyncSegment, compose_calibrations
from core.workflows.sync_ownership import SYNC_OWN_PROTECTED, SYNC_REWRITE_MODE_OFFSET, shifted
from core.workflows.sync_panel_state import (
    KIND_MANUAL, KIND_REVIEW, ORIGIN_MANUAL, ORIGIN_MEASUREMENT, ORPHAN_MEASURE_WARNING, ChapterEffect, LogEffect,
    StudioAction, SyncPanelState, SyncView, decide,
)

_CUTS = SyncCalibration((SyncSegment(0, 400), SyncSegment(60_000, -1_500)))


@pytest.fixture
def panel_env(qt_app, tmp_path):
    """Trois sources A, B, C (audio #1, SRT #2 ; PGS #3 dans B) ; journal capturé."""
    from core.config import AppConfig
    from tests.test_remux import _COLOR_A, _audio, _file_info, _subtitle, _track
    from ui.panels.remux_panel import RemuxPanel, SourceFile

    panel = RemuxPanel(AppConfig())
    tracks: dict[str, list[TrackEntry]] = {}
    for name in ("A", "B", "C"):
        path = tmp_path / f"{name}.mkv"
        path.touch()
        entries = [_track(1, "audio", file_id=name), _track(2, "subtitle", codec="SRT", file_id=name)]
        entries[1].orig_codec = "subrip"
        subs = [_subtitle(index=2)]
        if name == "B":
            entries.append(_track(3, "subtitle", codec="DVB", file_id=name))
            entries[2].orig_codec = "dvb_subtitle"
            subs.append(_subtitle(index=3, codec="dvb_subtitle"))
        info = _file_info(path=path, audios=[_audio(index=1)], subs=subs)
        panel._source_files.append(SourceFile(id=name, path=path, color=_COLOR_A, info=info, tracks=entries))
        panel._source_names[name] = f"{name}.mkv"
        panel._source_colors[name] = _COLOR_A
        panel._track_table.append_tracks(_COLOR_A, entries)
        tracks[name] = entries
    logs: list[tuple[str, str]] = []
    panel.log_message.connect(lambda level, text: logs.append((level, text)))
    yield panel, tracks, logs
    panel.close()


def _track_fields(track: TrackEntry) -> tuple:
    return (track.entry_id, track.time_shift_ms, track.sync_calibration, track.sync_own, track.sync_rewrite_mode,
            track.enabled, track.language, track.title, track.remove_closed_captions, track.subtitle_edits)


def _live_tracks(panel) -> list[TrackEntry]:
    """Pistes vivantes du tableau, lues sans ``current_tracks`` (qui y reporte les valeurs saisies)."""
    from PySide6.QtCore import Qt

    table = panel._track_table
    return [table.item(row, table.COL_CHECK).data(Qt.ItemDataRole.UserRole) for row in range(table.rowCount())]


def _snapshot(panel) -> tuple:
    """Tout ce qu'une synchro modifie dans le panneau, lu sur les objets vivants."""
    return copy.deepcopy((
        [_track_fields(track) for track in _live_tracks(panel)],
        panel._workflow_options, panel._source_sync_offsets_ms, panel._sync_links, panel._track_sync_links,
        panel._own_sync_entry_ids, panel._auto_sync_entry_ids, panel._policy_offset_ids, panel._subtitle_sync_sources,
        panel._chapter_sync_cancelled_source_ids, panel._cadence_declined_source_ids, panel._source_reference_ids,
        panel._last_reference_ids, panel._audio_sync_results, panel._cadence_pending, panel._mirror_snapshot,
        panel._removed_reference_equivalents,
        {entry_id: _track_fields(track) for entry_id, track in panel._removed_reference_tracks.items()},
    ))


def _live_positions(panel) -> dict[str, SyncCalibration]:
    return {track.entry_id: panel._output_calibration(track) for track in panel._track_table.current_tracks()
            if track.track_type in {"audio", "subtitle"}}


def _checked(panel, apply, action: StudioAction):
    """Aperçu puis validation (``apply``) de la même action : mêmes positions, et aucun effet de l'aperçu."""
    before = _snapshot(panel)
    preview = panel.preview_sync_positions(action)
    assert _snapshot(panel) == before
    decision = apply(action)
    live = _live_positions(panel)
    assert dict(preview.tracks) == live
    assert preview.target == live[action.entry_id]
    if action.reference_id in live:
        assert preview.reference == live[action.reference_id]
    audio = {track.entry_id for track in panel._track_table.current_tracks() if track.is_audio}
    assert dict(preview.audio) == {entry_id: live[entry_id] for entry_id in audio}
    # État décidé écrit tel quel dans le panneau.
    state = panel._capture_sync_state()
    assert [_track_fields(track) for track in state.tracks] == [_track_fields(track) for track in decision.state.tracks]
    for name in ("calibrations", "source_offsets_ms", "links", "track_links", "own_ids", "auto_ids", "policy_offset_ids",
                 "subtitle_sources", "chapter_cancelled_ids", "cadence_declined_ids", "source_reference_ids",
                 "last_reference_ids", "audio_results", "followed_mirrors"):
        assert getattr(state, name) == getattr(decision.state, name), name
    return preview, decision


def _validated_like_preview(panel, action: StudioAction):
    return _checked(panel, panel._apply_sync_action, action)


def _watch(panel, monkeypatch) -> list[tuple]:
    """Actions construites par les vrais parcours du panneau : chacune est aperçue puis validée (``_checked``) ;
    retourne les (action, aperçu, décision) vus."""
    apply, seen = panel._apply_sync_action, []

    def checked(action):
        preview, decision = _checked(panel, apply, action)
        seen.append((action, preview, decision))
        return decision

    monkeypatch.setattr(panel, "_apply_sync_action", checked)
    return seen


def _studio(panel, monkeypatch, target, reference, result: SyncCalibration | None, *, action: str = ORIGIN_MANUAL,
            review=(), quick: bool = False, declined: bool = False) -> None:
    """Parcours réel du Synchro Studio ouvert à la main, dialogue remplacé ; ``result`` absent : validé tel quel."""
    from PySide6.QtWidgets import QDialog

    from ui.panels.remux_panel.widgets import sync_studio_dialog as studio_module

    class _Dialog:
        review_ranges_ms, result_action, quick_validated, cadence_declined = review, action, quick, declined

        def __init__(self, *_a, **kwargs):
            self.calibration = result if result is not None else kwargs["calibration"]

        def exec(self):
            return QDialog.DialogCode.Accepted

        def result_calibration(self):
            return self.calibration, round(self.calibration.segments[0].shift_ms)

    monkeypatch.setattr(studio_module, "SyncStudioDialog", _Dialog)
    monkeypatch.setattr("ui.panels.remux_panel.panel._AudioSyncReferenceDialog", lambda choices, **_k: SimpleNamespace(
        exec=lambda: QDialog.DialogCode.Accepted, selected_entry=lambda: reference))
    panel._on_sync_studio_requested(target)


def _own(panel, track: TrackEntry, shift_ms: int) -> None:
    """Synchro propre saisie par l'utilisateur."""
    track.sync_own, track.sync_calibration = "user", _linear(shift_ms).to_dict()
    panel._own_sync_entry_ids.add(track.entry_id)
    panel._track_table.update_time_shift(track.entry_id, shift_ms)


def _linear(shift_ms: float) -> SyncCalibration:
    return SyncCalibration.linear(shift_ms)


# ── Aperçu = validation réelle ──────────────────────────────────────────────────────────────────────────────────────


def test_mirror_between_sources_moves_the_whole_source(panel_env):
    panel, tracks, _logs = panel_env
    audio, srt, _pgs = tracks["B"]
    ref = tracks["A"][1]
    panel._apply_source_sync_offset("A", 250)
    preview, decision = _validated_like_preview(panel, StudioAction(srt.entry_id, _linear(600), ref.entry_id))
    assert decision.outcome.route == "source"
    assert preview.target == _linear(850) and preview.reference == _linear(250)
    assert preview.audio[audio.entry_id] == _linear(850)  # l'audio suit le sous-titre en miroir


def test_own_sync_at_zero_leaves_its_source(panel_env):
    panel, tracks, _logs = panel_env
    audio, srt, _pgs = tracks["B"]
    panel._apply_source_sync_offset("B", 300)
    _own(panel, srt, 0)
    action = StudioAction(srt.entry_id, _linear(0), tracks["A"][1].entry_id, shown=_linear(80))
    preview, decision = _validated_like_preview(panel, action)
    assert decision.outcome.route == "own"
    assert preview.target == _linear(0) and preview.audio[audio.entry_id] == _linear(300)
    assert decision.state.track(srt.entry_id).sync_own == "user"


def test_reference_of_the_same_file_releases_the_loop(panel_env):
    panel, tracks, logs = panel_env
    audio, srt, pgs = tracks["B"]
    panel._apply_source_sync_offset("B", 1_000)
    # PGS recalé à partir du SRT, puis SRT recalé à partir du PGS : boucle, le recalage du PGS est retiré.
    panel._apply_sync_action(StudioAction(pgs.entry_id, _linear(40), srt.entry_id))
    assert panel._track_sync_links[pgs.entry_id].reference_entry_id == srt.entry_id
    preview, decision = _validated_like_preview(panel, StudioAction(srt.entry_id, _linear(-70), pgs.entry_id))
    assert decision.outcome.route == "track" and set(panel._track_sync_links) == {srt.entry_id}
    assert preview.reference == _linear(1_000) and preview.target == _linear(930)  # P_ref après libération
    assert preview.audio[audio.entry_id] == _linear(1_000)
    assert ("INFO", translate_text(
        "La piste de référence #{reference} était recalée à partir de la piste #{target} : son recalage est retiré, "
        "le nouveau prime.", reference=3, target=2)) in logs


def test_loop_between_sources_previews_the_released_reference(panel_env):
    panel, tracks, _logs = panel_env
    a_srt, b_srt = tracks["A"][1], tracks["B"][1]
    panel._apply_sync_action(StudioAction(a_srt.entry_id, _linear(500), b_srt.entry_id))
    assert panel._sync_links["A"].reference_file_id == "B"
    preview, _decision = _validated_like_preview(panel, StudioAction(b_srt.entry_id, _linear(-200), a_srt.entry_id))
    assert preview.reference == _linear(0) and preview.target == _linear(-200)
    assert "A" not in panel._sync_links and panel._sync_links["B"].reference_file_id == "A"


def test_chain_follows_the_intermediate_source(panel_env):
    panel, tracks, _logs = panel_env
    (a_audio, a_srt), (b_audio, b_srt, _pgs), (c_audio, c_srt) = tracks["A"], tracks["B"], tracks["C"]
    panel._apply_sync_action(StudioAction(b_srt.entry_id, _linear(100), a_srt.entry_id))
    panel._apply_sync_action(StudioAction(c_audio.entry_id, _linear(20), b_audio.entry_id))
    # B déplacée : C, liée à l'audio de B, suit dans l'aperçu comme dans la validation.
    preview, _decision = _validated_like_preview(panel, StudioAction(b_srt.entry_id, _linear(700), a_srt.entry_id))
    assert preview.audio[a_audio.entry_id] == _linear(0)
    assert preview.audio[b_audio.entry_id] == _linear(700) and preview.audio[c_audio.entry_id] == _linear(720)
    assert preview.tracks[c_srt.entry_id] == _linear(720)


def _removed_variant(panel, monkeypatch, tracks, *, follows: bool) -> str:
    """Variante de l'audio de A (source à +150 ms), sur laquelle B a été mesurée, puis retirée. ``follows`` : la piste
    d'origine, recalée seule, ne peut pas la remplacer, le lien de B suit encore la position de sa source."""
    a_audio, b_audio = tracks["A"][0], tracks["B"][0]
    panel._apply_source_sync_offset("A", 150)
    panel.add_audio_track_variant(a_audio, entry_id="variante", codec="aac", bitrate_kbps=192)
    variant = next(track for track in _live_tracks(panel) if track.entry_id == "variante")
    panel._on_audio_sync_done(b_audio.entry_id, "variante", 20, .95, None)
    if follows:
        _studio(panel, monkeypatch, a_audio, variant, _linear(200))
    panel.remove_audio_track_variant("variante")
    return "variante"


@pytest.mark.parametrize("own", [False, True])
def test_removed_reference_keeps_the_position_of_its_source(panel_env, monkeypatch, own):
    panel, tracks, _logs = panel_env
    b_audio, srt, _pgs = tracks["B"]
    removed = _removed_variant(panel, monkeypatch, tracks, follows=True)
    assert panel._sync_links["B"].reference_entry_id == removed and panel._source_calibration("A") == _linear(150)
    if own:
        _own(panel, srt, 10)
    seen, finished = _watch(panel, monkeypatch), []
    panel.subtitle_sync_finished.connect(lambda ok, _meta: finished.append(ok))
    panel._on_subtitle_sync_done(srt.entry_id, removed, 90, .95, None)
    ((_action, preview, decision),) = seen
    assert finished == [True] and decision.outcome.reference_id == removed
    assert decision.outcome.route == ("own" if own else "source")
    assert preview.reference == _linear(150) and preview.target == _linear(240)
    assert preview.audio[b_audio.entry_id] == _linear(170 if own else 240)


@pytest.mark.parametrize("own", [False, True])
def test_pitch_analysis_survives_a_removed_reference(panel_env, qt_app, monkeypatch, own):
    """Mesure à conversion « Auto » validée face à une référence retirée : une piste du même flux porte l'analyse, la
    synchro reste calée sur la position de la référence retirée (celle de sa source)."""
    from core.workflows.audio_sync_scan import AudioSyncScanner

    panel, tracks, _logs = panel_env
    a_audio, b_audio = tracks["A"][0], tracks["B"][0]
    removed = _removed_variant(panel, monkeypatch, tracks, follows=True)
    if own:
        _own(panel, b_audio, 10)
    submitted: list = []
    monkeypatch.setattr(panel._executor, "submit", lambda fn, *_a: submitted.append(fn))
    monkeypatch.setattr(AudioSyncScanner, "resolve_cadence_method", lambda _self, _reference, _target, calibration, **_k: (
        replace(calibration, cadence_audio_method="asetrate", cadence_method_auto=True)))
    measured = SyncCalibration((SyncSegment(0, 90),), cadence_audio_method="auto",
                               cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"))
    assert measured.cadence_method_undecided
    if own:  # synchro propre : gardée par le studio, une mesure rattacherait la piste à sa source
        panel._apply_sync_action(StudioAction(b_audio.entry_id, measured, removed))
    else:
        panel._on_audio_sync_done(b_audio.entry_id, removed, 90, .95, measured)
    assert list(panel._cadence_pending.values()) == [
        (b_audio.entry_id, a_audio.entry_id, f"track:{b_audio.entry_id}" if own else "B")]
    submitted.pop()()
    qt_app.processEvents()
    assert not panel._cadence_pending
    expected = compose_calibrations(replace(measured, cadence_audio_method="asetrate", cadence_method_auto=True),
                                    _linear(150))
    applied = panel._track_calibration(b_audio) if own else panel._source_calibration("B")
    assert applied.segments == expected.segments and applied.cadence_audio_method == "asetrate"


def test_removed_reference_is_replaced_by_its_equivalent(panel_env, monkeypatch):
    panel, tracks, _logs = panel_env
    a_audio, b_audio = tracks["A"][0], tracks["B"][0]
    removed = _removed_variant(panel, monkeypatch, tracks, follows=False)
    seen = _watch(panel, monkeypatch)
    panel._on_audio_sync_done(b_audio.entry_id, removed, 90, .95, None)
    ((_action, preview, decision),) = seen
    assert decision.outcome.reference_id == a_audio.entry_id == panel._sync_links["B"].reference_entry_id
    assert preview.reference == _linear(150) and preview.target == _linear(240)
    assert panel._audio_sync_results[b_audio.entry_id] == (a_audio.entry_id, False)


@pytest.mark.parametrize("scope", ["audio", "subtitle"])
def test_orphan_measure_is_discarded_by_the_preview_and_the_validation(panel_env, monkeypatch, scope):
    panel, tracks, logs = panel_env
    target = tracks["B"][0 if scope == "audio" else 1]
    panel._apply_source_sync_offset("B", 60)
    seen, finished = _watch(panel, monkeypatch), []
    getattr(panel, f"{scope}_sync_finished").connect(lambda ok, _meta: finished.append(ok))
    before = _snapshot(panel)
    getattr(panel, f"_on_{scope}_sync_done")(target.entry_id, "inconnue", 900, .95, None)
    ((_action, preview, decision),) = seen
    assert decision.outcome.orphan and not decision.outcome.applied
    assert preview.reference is None and preview.target == _linear(60)
    assert finished == [False] and _snapshot(panel) == before
    assert [entry for entry in logs if entry[0] == "WARN"] == [("WARN", translate_text(ORPHAN_MEASURE_WARNING))]


def test_physical_mirror_places_the_subtitles_like_the_route(panel_env):
    panel, tracks, _logs = panel_env
    audio, srt, _pgs = tracks["B"]
    panel._workflow_options["sync_mode"] = "physical"
    preview, _decision = _validated_like_preview(panel, StudioAction(audio.entry_id, _linear(333),
                                                                     tracks["A"][0].entry_id))
    assert preview.tracks[srt.entry_id] == _linear(333)


def test_released_physical_mirror_keeps_a_small_manual_shift(panel_env):
    """Préparation physique : la boucle libérée déplace le miroir de la référence ; la cible, posée à −4 ms à la main sur
    cette position, n'est pas recalculée ensuite (elle passerait pour négligeable)."""
    panel, tracks, _logs = panel_env
    (a_audio, _a_srt), (b_audio, *_rest) = tracks["A"], tracks["B"]
    panel._workflow_options["sync_mode"] = "physical"
    panel._rebuild_preview()  # miroirs d'origine relevés
    panel._apply_sync_action(StudioAction(b_audio.entry_id, _linear(120), a_audio.entry_id))
    preview, decision = _validated_like_preview(panel, StudioAction(a_audio.entry_id, _linear(-4), b_audio.entry_id))
    assert preview.reference == _linear(0) and preview.target == _linear(-4)
    assert dict(decision.followed_mirrors) == panel._sync_view().mirror_offsets() == panel._mirror_snapshot
    assert not panel._sync_view().changed_mirrors()


def test_mirror_moved_by_an_own_audio_is_followed_in_the_preview(panel_env):
    """Audio qui portait le miroir de B recalé seul dans son fichier : le SRT de B passe au décalage de l'audio suivant,
    C (liée à ce SRT) suit déjà dans l'aperçu."""
    from tests.test_remux import _COLOR_A, _track

    panel, tracks, _logs = panel_env
    b_audio, b_srt, _pgs = tracks["B"]
    second = _track(4, "audio", file_id="B")
    panel._source_files[1].tracks.append(second)
    panel._track_table.append_tracks(_COLOR_A, [second])
    panel._workflow_options["sync_mode"] = "physical"
    panel._track_table.update_time_shift(b_audio.entry_id, 100)
    panel._track_table.update_time_shift(second.entry_id, 40)
    panel._rebuild_preview()
    panel._apply_sync_action(StudioAction(tracks["C"][1].entry_id, _linear(1_000), b_srt.entry_id))
    assert panel._source_calibration("C") == _linear(1_100)
    preview, _decision = _validated_like_preview(panel, StudioAction(b_audio.entry_id, _linear(7), second.entry_id))
    assert preview.target == _linear(47) and preview.tracks[b_srt.entry_id] == _linear(40)
    assert preview.audio[tracks["C"][0].entry_id] == _linear(1_040)


def test_changed_relative_calibration_with_cuts(panel_env):
    panel, tracks, _logs = panel_env
    panel._apply_source_sync_offset("A", -120)
    preview, decision = _validated_like_preview(panel, StudioAction(tracks["C"][1].entry_id, _CUTS,
                                                                    tracks["A"][1].entry_id))
    assert [segment.shift_ms for segment in preview.target.segments] == [280, -1_620]
    assert decision.outcome.calibration == panel._source_calibration("C")


@pytest.mark.parametrize(("lead", "route", "resumed"), [(300.0, "source", 750), (1_000.0, "own", 750),
                                                        (2_500.0, "own", 1_150)])
def test_edit_on_a_track_starting_after_a_cut_of_its_source_leaves_the_source_whole(panel_env, lead, route, resumed):
    """Pistes d'un TS : la coupe à 500 ms précède le départ du SRT, son axe n'en garde rien. Édité, il l'est seul ; une
    mesure faite sur lui vaut toujours pour toute la source."""
    panel, tracks, _logs = panel_env
    (audio, srt, _pgs), (a_audio, a_srt) = tracks["B"], tracks["A"]
    audio.axis_lead_ms, srt.axis_lead_ms = 0.0, lead
    cuts = SyncCalibration((SyncSegment(0, 250), SyncSegment(500, -1_350)), axis_lead_ms=0.0)
    panel._apply_sync_action(StudioAction(audio.entry_id, cuts, a_audio.entry_id))
    shown = panel._relative_sync_calibration(srt, a_srt)
    assert shown.output_ranges()[-1][0] == resumed
    edited = StudioAction(srt.entry_id, shifted(shown, 40), a_srt.entry_id, shown=shown)
    measured = decide(panel._capture_sync_state(), replace(edited, origin=ORIGIN_MEASUREMENT))
    assert measured.outcome.route == "source"
    preview, decision = _validated_like_preview(panel, edited)
    assert decision.outcome.route == route
    assert preview.target.output_ranges()[-1][0] == resumed + 40
    assert [segment.shift_ms for segment in preview.audio[audio.entry_id].segments] == (
        [290, -1_310] if route == "source" else [250, -1_350])


# ── Règle neutre, revue, mesure ─────────────────────────────────────────────────────────────────────────────────────


def test_unchanged_manual_does_nothing_but_an_unchanged_review_applies(panel_env):
    panel, tracks, _logs = panel_env
    b_audio, srt, pgs = tracks["B"]
    a_audio, a_srt = tracks["A"]
    panel._on_audio_sync_done(b_audio.entry_id, a_audio.entry_id, 600, 0.95, None)
    shown = panel._relative_sync_calibration(srt, a_srt)
    assert shown == _linear(600)
    state = panel._capture_sync_state()
    manual = StudioAction(srt.entry_id, shown, a_srt.entry_id, shown=shown, kind=KIND_MANUAL)
    neutral = decide(state, manual)
    assert neutral.outcome.route == "unchanged" and neutral.state.links == state.links
    assert [_track_fields(track) for track in neutral.state.tracks] == [_track_fields(track) for track in state.tracks]
    assert [effect.message for effect in neutral.effects if isinstance(effect, LogEffect)] == [
        translate_text("Synchro Studio : aucune modification, synchro inchangée.")]
    review = StudioAction(srt.entry_id, shown, a_srt.entry_id, shown=shown, kind=KIND_REVIEW)
    applied = decide(state, review)
    assert applied.outcome.route == "source" and applied.state.links["B"].measured_kind == "subtitle"
    assert applied.state.track(pgs.entry_id).sync_rewrite_mode == SYNC_REWRITE_MODE_OFFSET
    assert neutral.state.track(pgs.entry_id).sync_rewrite_mode != SYNC_REWRITE_MODE_OFFSET
    _validated_like_preview(panel, manual)
    assert panel._sync_links["B"].measured_kind == "audio"
    _validated_like_preview(panel, review)
    assert panel._sync_links["B"].measured_kind == "subtitle"


@pytest.mark.parametrize("origin", [ORIGIN_MANUAL, ORIGIN_MEASUREMENT])
def test_two_subtitles_of_the_same_file_realign_the_target_alone(panel_env, origin):
    panel, tracks, _logs = panel_env
    audio, srt, pgs = tracks["B"]
    panel._apply_source_sync_offset("B", 500)
    action = StudioAction(srt.entry_id, _linear(80), pgs.entry_id, origin=origin, scope="subtitle")
    preview, decision = _validated_like_preview(panel, action)
    assert decision.outcome.route == "track" and "B" not in panel._sync_links
    assert preview.target == _linear(580)
    assert preview.reference == _linear(500) and preview.audio[audio.entry_id] == _linear(500)
    assert not any(isinstance(effect, ChapterEffect) for effect in decision.effects)  # chapitres à leur position
    assert panel._source_sync_offsets_ms["B"] == 500


@pytest.mark.parametrize("scope", ["audio", "subtitle"])
def test_negligible_measure_between_tracks_of_the_same_file_changes_nothing(panel_env, scope):
    panel, tracks, _logs = panel_env
    _audio, srt, pgs = tracks["B"]
    panel._apply_source_sync_offset("B", 500)
    action = StudioAction(srt.entry_id, _linear(3), pgs.entry_id, origin=ORIGIN_MEASUREMENT, scope=scope)
    preview, decision = _validated_like_preview(panel, action)
    assert preview.target == _linear(500) and decision.outcome.negligible and not decision.outcome.applied
    assert not panel._track_sync_links and not panel._own_sync_entry_ids
    # Le même écart réglé à la main vaut toujours : aucun seuil.
    preview, _decision = _validated_like_preview(panel, StudioAction(srt.entry_id, _linear(3), pgs.entry_id))
    assert preview.target == _linear(503)


@pytest.mark.parametrize("origin", [ORIGIN_MANUAL, ORIGIN_MEASUREMENT])
def test_cut_measure_protects_the_bitmap_of_the_source(panel_env, origin):
    """Mesure du studio à coupes, sans jonction à relire : PGS protégé à sa position, simulation = validation."""
    panel, tracks, logs = panel_env
    audio, srt, pgs = tracks["B"]
    panel._apply_source_sync_offset("B", 200)
    action = StudioAction(srt.entry_id, _CUTS, tracks["A"][1].entry_id, kind=KIND_MANUAL, origin=origin,
                          scope="subtitle")
    preview, decision = _validated_like_preview(panel, action)
    assert preview.target.segments == _CUTS.segments and preview.audio[audio.entry_id].segments == _CUTS.segments
    assert preview.tracks[pgs.entry_id] == _linear(200)
    protected = decision.state.track(pgs.entry_id)
    assert protected.sync_own == SYNC_OWN_PROTECTED and protected.sync_rewrite_mode == SYNC_REWRITE_MODE_OFFSET
    assert any(level == "WARN" and "#3" in text for level, text in logs)


# ── Parcours réels du panneau ───────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("subtitles", ["mirror", "none"])
@pytest.mark.parametrize("mode", ["container", "physical"])
@pytest.mark.parametrize("caller", ["studio_audio", "studio_subtitle", "studio_measure", "audio", "subtitle"])
def test_every_validation_path_matches_its_preview(panel_env, monkeypatch, caller, mode, subtitles):
    """Studio (réglage, mesure) et mesures du clic droit : même action pour l'aperçu et la validation, référence
    décalée, audio en ``container`` / ``physical``, sous-titres en miroir ou non ; coupes puis décalage constant."""
    panel, tracks, _logs = panel_env
    (a_audio, a_srt), (b_audio, b_srt, _pgs) = tracks["A"], tracks["B"]
    panel._workflow_options.update(sync_mode=mode, sync_subtitles=subtitles)
    panel._rebuild_preview()
    panel._apply_source_sync_offset("A", 250)
    audio = caller in {"audio", "studio_audio"}
    target, reference = (b_audio, a_audio) if audio else (b_srt, a_srt)
    origin = ORIGIN_MEASUREMENT if caller in {"audio", "subtitle", "studio_measure"} else ORIGIN_MANUAL
    seen = _watch(panel, monkeypatch)
    for calibration in (_CUTS, _linear(-320)):
        if caller.startswith("studio"):
            _studio(panel, monkeypatch, target, reference, calibration, action=origin)
        else:
            getattr(panel, f"_on_{caller}_sync_done")(target.entry_id, reference.entry_id, 0, .9, calibration)
        action, preview, decision = seen[-1]
        assert (action.origin, action.scope, action.studio) == (
            origin, "audio" if audio else "subtitle", caller.startswith("studio"))
        position = panel._output_calibration(reference).segments[0].shift_ms
        assert [segment.shift_ms for segment in preview.target.segments] == [
            segment.shift_ms + position for segment in calibration.segments]
        assert decision.outcome.applied
        # Sous-titre hors miroir : lui seul ; sinon toute sa source.
        assert decision.outcome.route == ("source" if audio or subtitles == "mirror" else "own")
    assert len(seen) == 2


def test_studio_measurement_keeps_its_origin(panel_env, monkeypatch):
    """Mesure du studio qui retrouve la calibration affichée : appliquée (nature du lien, sous-titres image placés par la
    politique) ; même calibration réglée à la main : rien."""
    panel, tracks, _logs = panel_env
    (a_audio, a_srt), (b_audio, srt, pgs) = tracks["A"], tracks["B"]
    panel._on_audio_sync_done(b_audio.entry_id, a_audio.entry_id, 600, .95, None)
    seen = _watch(panel, monkeypatch)
    _studio(panel, monkeypatch, srt, a_srt, None)
    assert seen[-1][2].outcome.route == "unchanged" and panel._sync_links["B"].measured_kind == "audio"
    _studio(panel, monkeypatch, srt, a_srt, None, action=ORIGIN_MEASUREMENT)
    assert seen[-1][2].outcome.route == "source" and panel._sync_links["B"].measured_kind == "subtitle"
    assert pgs.sync_rewrite_mode == SYNC_REWRITE_MODE_OFFSET
    # Décalage de 3 ms : réglé à la main il vaut, mesuré il est négligeable.
    _studio(panel, monkeypatch, srt, a_srt, _linear(3))
    assert srt.time_shift_ms == 3
    _studio(panel, monkeypatch, srt, a_srt, _linear(4), action=ORIGIN_MEASUREMENT)
    assert seen[-1][2].outcome.negligible and srt.time_shift_ms == 0


@pytest.mark.parametrize(("action", "shift"), [(ORIGIN_MEASUREMENT, 0), (ORIGIN_MANUAL, 3)])
@pytest.mark.parametrize("scope", ["audio", "subtitle"])
def test_proposal_edited_in_the_studio_is_a_manual_setting(panel_env, monkeypatch, scope, action, shift):
    """Proposition relue dans le studio : retouchée à +3 ms, elle est appliquée telle quelle ; mesurée à +3 ms, elle
    reste négligeable."""
    from PySide6.QtWidgets import QDialog

    panel, tracks, _logs = panel_env
    index = 0 if scope == "audio" else 1
    target, reference = tracks["B"][index], tracks["A"][index]
    dialog = SimpleNamespace(result_action=action, cadence_declined=False, exec=lambda: QDialog.DialogCode.Accepted,
                             result_calibration=lambda: (_linear(3), 3))
    monkeypatch.setattr(panel, "_confirm_coherent_sync", lambda *_a: "review")
    monkeypatch.setattr(panel, "_sync_studio_dialog", lambda *_a, **_k: dialog)
    seen = _watch(panel, monkeypatch)
    getattr(panel, f"_on_{scope}_sync_review")(target.entry_id, reference.entry_id, _linear(400), ((0.0, 1_000.0),))
    ((seen_action, _preview, decision),) = seen
    assert (seen_action.origin, seen_action.kind, seen_action.studio) == (action, KIND_REVIEW, False)
    assert target.time_shift_ms == shift and decision.outcome.negligible is (shift == 0)


def test_dialog_tells_whether_its_result_was_edited(qt_app, tmp_path, offline_studio):
    """Vrai dialogue : proposition = mesure ; retouche = réglage ; réinitialisation = provenance d'ouverture."""
    for ranges, opened in ((((0.0, 1_000.0),), ORIGIN_MEASUREMENT), ((), ORIGIN_MANUAL)):
        dialog = offline_studio(
            target_entry=TrackEntry(3, "subtitle", "SubRip", "", "fre", "", file_id="B"),
            target_source_path=tmp_path / "b.mkv", target_stream_index=3,
            reference_entry=TrackEntry(2, "subtitle", "SubRip", "", "fre", "", file_id="A"),
            reference_source_path=tmp_path / "a.mkv", reference_stream_index=2,
            calibration=_linear(400), review_ranges_ms=ranges)
        try:
            assert dialog.result_action == opened
            dialog.spin_shift.setValue(403.0)
            assert dialog.result_action == ORIGIN_MANUAL and dialog.result_calibration()[1] == 403
            dialog._reset_shifts()
            assert dialog.result_action == opened and dialog.result_calibration()[1] == 400
        finally:
            dialog.close()


@pytest.fixture
def offline_studio(monkeypatch):
    """Vrai dialogue du Synchro Studio, sans lecture de média."""
    from ui.panels.remux_panel.widgets.sync_studio_dialog import SyncStudioDialog

    monkeypatch.setattr(SyncStudioDialog, "_load_segment_audio_async", lambda *_a, **_k: None)
    monkeypatch.setattr(SyncStudioDialog, "_resolve_cadence_method", lambda *_a, **_k: None)
    return SyncStudioDialog


def test_reset_drops_the_proposal_measured_in_the_studio(panel_env, monkeypatch, offline_studio):
    """Studio ouvert à la main, mesure à relire puis « Réinitialiser » et validation : rien n'est appliqué."""
    from PySide6.QtWidgets import QDialog

    panel, tracks, _logs = panel_env
    a_srt, (b_audio, srt, _pgs) = tracks["A"][1], tracks["B"]
    panel._on_audio_sync_done(b_audio.entry_id, tracks["A"][0].entry_id, 600, .95, None)
    seen, dialogs = _watch(panel, monkeypatch), []

    def validated_after_reset(dialog):
        quick = dataclasses.replace(_CUTS, quick_check=True)
        dialog._on_auto_sync_review(quick, ((58_000.0, 62_000.0),), "junctions")
        assert dialog.review_ranges_ms and dialog.result_action == ORIGIN_MEASUREMENT and dialog.quick_validated
        dialog._reset_shifts()
        dialogs.append((dialog.review_ranges_ms, dialog.result_action, dialog.quick_validated))
        dialog.close()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(offline_studio, "exec", validated_after_reset)
    monkeypatch.setattr(panel, "_subtitle_sync_reference_choices", lambda _entry: [("A", a_srt)])
    monkeypatch.setattr(panel, "_same_source_reference_choices", lambda _entry: [])
    links = dict(panel._sync_links)
    panel._on_sync_studio_requested(srt)
    assert dialogs == [((), ORIGIN_MANUAL, False)]
    ((action, _preview, decision),) = seen
    assert action.kind == KIND_MANUAL and decision.outcome.route == "unchanged" and panel._sync_links == links


def test_reset_restores_the_proposal_the_studio_was_opened_with(qt_app, tmp_path, offline_studio):
    dialog = offline_studio(
        target_entry=TrackEntry(3, "subtitle", "SubRip", "", "fre", "", file_id="B"),
        target_source_path=tmp_path / "b.mkv", target_stream_index=3,
        reference_entry=TrackEntry(2, "subtitle", "SubRip", "", "fre", "", file_id="A"),
        reference_source_path=tmp_path / "a.mkv", reference_stream_index=2,
        calibration=_linear(400), review_ranges_ms=((0.0, 1_000.0),), review_kind="junctions", review_details="résumé")
    try:
        message = dialog._review_message
        dialog._on_auto_sub_sync_ready(_linear(90))
        assert dialog.review_ranges_ms == ()
        dialog._reset_shifts()
        assert dialog.review_ranges_ms == ((0.0, 1_000.0),) and dialog.result_action == ORIGIN_MEASUREMENT
        assert dialog._review_message == message == dialog.listen_status.text() and message.endswith("résumé")
    finally:
        dialog.close()


@pytest.mark.parametrize("choice", ["apply", "review"])
@pytest.mark.parametrize("scope", ["audio", "subtitle"])
def test_proposal_against_a_removed_reference_is_still_offered(panel_env, monkeypatch, scope, choice):
    """Référence retirée pendant l'analyse, encore suivie par le lien de la source : la proposition se valide comme une
    mesure définitive, à la position de la source de la référence."""
    from PySide6.QtWidgets import QDialog

    from ui.panels.remux_panel.widgets import sync_studio_dialog as studio_module

    panel, tracks, _logs = panel_env
    target = tracks["B"][0 if scope == "audio" else 1]
    removed = _removed_variant(panel, monkeypatch, tracks, follows=True)
    panel._apply_source_sync_offset("A", 200)  # la source de la référence bouge après son retrait
    opened: list[dict] = []

    class _Dialog:
        result_action, cadence_declined = ORIGIN_MEASUREMENT, False

        def __init__(self, **kwargs):
            opened.append(kwargs)

        def exec(self):
            return QDialog.DialogCode.Accepted

        def result_calibration(self):
            return _linear(90), 90

    monkeypatch.setattr(studio_module, "SyncStudioDialog", _Dialog)
    proposed: list[SyncCalibration] = []
    monkeypatch.setattr(panel, "_confirm_coherent_sync", lambda target_, reference, measured, *_a: (
        proposed.append(panel._proposed_sync(target_, reference, measured)) or choice))
    seen, finished = _watch(panel, monkeypatch), []
    getattr(panel, f"{scope}_sync_finished").connect(lambda ok, _meta: finished.append(ok))
    getattr(panel, f"_on_{scope}_sync_review")(target.entry_id, removed, _linear(90), ((0.0, 1_000.0),))
    ((_action, preview, decision),) = seen
    assert finished == [True] and decision.outcome.reference_id == removed
    assert preview.target == _linear(290) and [cal.segments for cal in proposed] == [_linear(290).segments]
    assert [kwargs["reference_source_path"].name for kwargs in opened] == (["A.mkv"] if choice == "review" else [])


@pytest.mark.parametrize(("origin", "shift", "applied"), [
    (ORIGIN_MEASUREMENT, 80, True), (ORIGIN_MEASUREMENT, 3, False), (ORIGIN_MANUAL, 80, True), (ORIGIN_MANUAL, 3, True),
])
def test_right_click_result_in_the_file_realigns_the_target_alone(panel_env, monkeypatch, origin, shift, applied):
    """Mesure ou proposition retouchée face à une piste du même fichier : la cible seule, jamais sa source."""
    from tests.test_remux import _COLOR_A, _track

    panel, tracks, _logs = panel_env
    b_audio, b_srt, _pgs = tracks["B"]
    second = _track(4, "audio", file_id="B")
    panel._source_files[1].tracks.append(second)
    panel._track_table.append_tracks(_COLOR_A, [second])
    seen = _watch(panel, monkeypatch)
    panel._on_audio_sync_done(b_audio.entry_id, second.entry_id, shift, .95, None, origin=origin)
    assert seen[-1][2].outcome.route == "track" and seen[-1][2].outcome.applied is applied
    assert [track.time_shift_ms for track in (b_audio, second, b_srt)] == [shift if applied else 0, 0, 0]


def test_cuts_starting_at_zero_stay_cancelable_and_remembered(panel_env, monkeypatch):
    """Coupes au départ à 0 ms : synchro active, annulable, sa mesure mémorisée (synchro approfondie)."""
    panel, tracks, _logs = panel_env
    a_audio, (b_audio, b_srt, pgs) = tracks["A"][0], tracks["B"]
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(60_000, -1_500)))
    _watch(panel, monkeypatch)
    panel._on_audio_sync_done(b_audio.entry_id, a_audio.entry_id, 0, .95, cuts)
    assert b_audio.time_shift_ms == 0 and panel._audio_sync_results == {b_audio.entry_id: (a_audio.entry_id, False)}
    assert {b_audio.entry_id, b_srt.entry_id} <= panel._auto_sync_entry_ids
    assert panel._track_table._has_cancelable_auto_sync(b_audio)
    panel._on_auto_sync_cancel_requested(b_audio)
    assert not panel._auto_sync_entry_ids and not panel._audio_sync_results
    assert not panel._track_table._has_cancelable_auto_sync(b_audio) and not pgs.sync_own


def test_measure_without_scope_follows_the_type_of_its_target(panel_env):
    """Mesure d'un SRT à synchro propre, sans portée : parcours des sous-titres (elle ne rejoint pas sa source)."""
    panel, tracks, _logs = panel_env
    srt = tracks["B"][1]
    _own(panel, srt, 100)
    state = panel._capture_sync_state()
    action = StudioAction(srt.entry_id, _linear(600), tracks["A"][1].entry_id, origin=ORIGIN_MEASUREMENT, studio=False)
    implied = decide(state, action)
    explicit = decide(state, dataclasses.replace(action, scope="subtitle"))
    assert implied.outcome == explicit.outcome and implied.outcome.route == "own"
    assert implied.state == explicit.state and implied.state.track(srt.entry_id).sync_own == "user"
    assert implied.positions.audio[tracks["B"][0].entry_id] == _linear(0)


@pytest.mark.parametrize("caller", ["studio", "measure"])
def test_realignment_in_the_file_forgets_the_last_external_measure(panel_env, monkeypatch, caller):
    from tests.test_remux import _COLOR_A, _track

    panel, tracks, _logs = panel_env
    a_audio, b_audio = tracks["A"][0], tracks["B"][0]
    second = _track(4, "audio", file_id="B")
    panel._source_files[1].tracks.append(second)
    panel._track_table.append_tracks(_COLOR_A, [second])
    quick = dataclasses.replace(_linear(600), quick_check=True)
    panel._on_audio_sync_done(b_audio.entry_id, a_audio.entry_id, 600, .95, quick)
    assert panel._audio_sync_results == {b_audio.entry_id: (a_audio.entry_id, True)}
    _watch(panel, monkeypatch)
    if caller == "studio":
        _studio(panel, monkeypatch, b_audio, second, _linear(45))
    else:
        panel._on_audio_sync_done(b_audio.entry_id, second.entry_id, 45, .95, None)
    assert b_audio.time_shift_ms == 645 and panel._audio_sync_results == {}


def test_removed_target_decides_nothing(panel_env):
    panel, tracks, logs = panel_env
    before = _snapshot(panel)
    decision = panel._apply_sync_action(StudioAction("absente", _linear(50), tracks["A"][1].entry_id))
    assert decision.outcome.route == "" and decision.positions.target is None
    assert _snapshot(panel) == before and not logs


# ── Aperçu sans mutation ni signal ──────────────────────────────────────────────────────────────────────────────────


def test_preview_neither_mutates_nor_signals(panel_env, monkeypatch):
    from PySide6.QtCore import SignalInstance

    panel, tracks, logs = panel_env
    (a_audio, a_srt), (b_audio, srt, pgs), _c = tracks["A"], tracks["B"], tracks["C"]
    panel._on_audio_sync_done(b_audio.entry_id, a_audio.entry_id, 600, 0.95, None)
    logs.clear()
    before, called = _snapshot(panel), []

    def spy(owner, name):
        monkeypatch.setattr(owner, name, lambda *_a, **_k: called.append(name))

    for name in dir(type(panel)):
        if isinstance(getattr(panel, name, None), SignalInstance) and name not in {"destroyed", "log_message"}:
            getattr(panel, name).connect(lambda *_a, _name=name: called.append(_name))
    for name in ("_apply_sync_decision", "_update_chapters_from_sources", "_sync_selected_chapters_after_source_offset_change",
                 "_forget_analyses", "_schedule_cadence_method", "_rebuild_preview", "_emit_signals",
                 "_refresh_sync_action_buttons"):
        spy(panel, name)
    chapters = panel._chapter_panel
    for name in dir(type(chapters)):
        if isinstance(getattr(chapters, name, None), SignalInstance) and name != "destroyed":
            getattr(chapters, name).connect(lambda *_a, _name=name: called.append(_name))
    for name in ("update_time_shift", "refresh_all_entries_info"):
        spy(panel._track_table, name)
    for action in (
        StudioAction(srt.entry_id, _CUTS, a_srt.entry_id),
        StudioAction(srt.entry_id, _linear(45), pgs.entry_id),
        StudioAction(b_audio.entry_id, _linear(-900), a_audio.entry_id, origin=ORIGIN_MEASUREMENT, scope="audio"),
        StudioAction(a_srt.entry_id, _linear(70), srt.entry_id, kind=KIND_REVIEW, cadence_declined=True),
    ):
        assert panel.preview_sync_positions(action) is not None
    assert called == [] and logs == [] and _snapshot(panel) == before


def test_decision_leaves_the_captured_state_untouched(panel_env):
    panel, tracks, _logs = panel_env
    state = panel._capture_sync_state()
    frozen = copy.deepcopy([_track_fields(track) for track in state.tracks])
    decision = decide(state, StudioAction(tracks["B"][1].entry_id, _CUTS, tracks["A"][1].entry_id))
    assert [_track_fields(track) for track in state.tracks] == frozen
    assert not state.links and not state.calibrations and not state.own_ids
    assert decision.state.links["B"].relative == _CUTS
    with pytest.raises(TypeError):
        decision.state.links["B"] = None  # état décidé en lecture seule
    # État capturé détaché du panneau : une piste modifiée ensuite ne le change pas.
    tracks["B"][0].time_shift_ms = 4_321
    assert state.track(tracks["B"][0].entry_id).time_shift_ms != 4_321


def test_capture_leaves_the_edited_cells_out_of_the_live_tracks(panel_env):
    """Titre saisi avec des espaces, langue et case modifiées sans être encore reportés : l'aperçu les lit sur des
    copies, les pistes du tableau gardent leurs valeurs."""
    from PySide6.QtCore import Qt

    panel, tracks, _logs = panel_env
    srt, table = tracks["B"][1], panel._track_table
    row = next(row for row in range(table.rowCount())
               if table.item(row, table.COL_CHECK).data(Qt.ItemDataRole.UserRole) is srt)
    table.blockSignals(True)
    table.item(row, table.COL_TITLE).setText("  Forcés  ")
    table.item(row, table.COL_LANG).setText("eng")
    table.item(row, table.COL_CHECK).setCheckState(Qt.CheckState.Unchecked)
    table.blockSignals(False)
    values = (srt.title, srt.language, srt.enabled)
    assert values != ("Forcés", "eng", False)
    before = _snapshot(panel)
    captured = panel._capture_sync_state().track(srt.entry_id)
    panel.preview_sync_positions(StudioAction(srt.entry_id, _linear(600), tracks["A"][1].entry_id))
    assert captured is not srt and (captured.title, captured.language, captured.enabled) == ("Forcés", "eng", False)
    assert (srt.title, srt.language, srt.enabled) == values and _snapshot(panel) == before


def test_captured_state_is_deeply_frozen(panel_env, monkeypatch):
    """Calibrations à coupes préexistantes (piste, source, piste retirée) modifiées en place après la capture : ni
    l'état capturé ni l'état décidé ne changent."""
    panel, tracks, _logs = panel_env
    removed = _removed_variant(panel, monkeypatch, tracks, follows=True)
    c_srt = tracks["C"][1]
    panel._on_subtitle_sync_done(c_srt.entry_id, tracks["A"][1].entry_id, 0, .95, _CUTS)
    gone = panel._removed_reference_tracks[removed]
    gone.sync_calibration = _CUTS.to_dict()
    state = panel._capture_sync_state()
    decided = decide(state, StudioAction(tracks["B"][1].entry_id, _linear(30), tracks["A"][1].entry_id)).state
    calibrations = panel._workflow_options["sync_calibrations"]
    assert calibrations["2"]["segments"] and c_srt.sync_calibration["segments"]

    def values(frozen: SyncPanelState) -> list:
        return copy.deepcopy([dict(frozen.calibrations), frozen.track(c_srt.entry_id).sync_calibration,
                              frozen.removed_reference_tracks[removed].sync_calibration])

    expected = values(state), values(decided)
    for calibration in (calibrations["2"], c_srt.sync_calibration, gone.sync_calibration):
        calibration["segments"].clear()
    assert (values(state), values(decided)) == expected
    # L'état décidé n'est pas non plus partagé avec l'état capturé.
    state.track(c_srt.entry_id).sync_calibration["segments"].clear()
    assert values(decided) == expected[1]


def test_decided_state_carries_the_followed_mirrors(panel_env):
    """Décisions enchaînées sur l'état décidé : le miroir physique déjà suivi ne l'est pas une seconde fois."""
    panel, tracks, _logs = panel_env
    (a_audio, _a_srt), (b_audio, b_srt, _pgs), (c_audio, c_srt) = tracks["A"], tracks["B"], tracks["C"]
    panel._workflow_options["sync_mode"] = "physical"
    panel._rebuild_preview()
    panel._apply_sync_action(StudioAction(c_srt.entry_id, _linear(1_000), b_srt.entry_id))
    first = decide(panel._capture_sync_state(), StudioAction(b_audio.entry_id, _linear(120), a_audio.entry_id))
    assert first.state.followed_mirrors == first.followed_mirrors and not SyncView(first.state).changed_mirrors()
    assert first.positions.audio[c_audio.entry_id] == _linear(1_120)
    second = decide(first.state, StudioAction(a_audio.entry_id, _linear(0), shown=_linear(0)))
    assert second.positions.tracks == first.positions.tracks


def test_panel_writes_the_sync_only_through_the_decision():
    """Champs de synchro des pistes : écrits par ``_apply_sync_decision`` seul (marqueur de synchro propre aussi relevé
    par ``_reflect_own_sync_markers``) ; liens et décalages de source jamais modifiés ailleurs qu'au retrait, à la
    remise à zéro et à la création du panneau."""
    from ui.panels.remux_panel import panel as panel_module

    fields = {
        "time_shift_ms": {"_apply_sync_decision"}, "sync_calibration": {"_apply_sync_decision"},
        "sync_own": {"_apply_sync_decision", "_reflect_own_sync_markers"},
    }
    kept = {"__init__", "_reset_to_sources", "_prune_track_sync_links"}
    containers = {"_source_sync_offsets_ms", "_sync_links", "_track_sync_links"}
    mutators = {"pop", "popitem", "clear", "update", "setdefault"}
    written: list[tuple[str, str]] = []
    tree = ast.parse(Path(panel_module.__file__).read_text(encoding="utf-8"))
    for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
        for node in ast.walk(function):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
                if function.name not in fields.get(node.attr, kept if node.attr in containers else {function.name}):
                    written.append((function.name, node.attr))
            owner = None
            if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
                owner = node.value
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in mutators:
                owner = node.func.value
            if isinstance(owner, ast.Attribute) and owner.attr in containers and function.name not in kept:
                written.append((function.name, owner.attr))
    assert written == []


def test_module_has_no_qt_dependency():
    tree = ast.parse(Path(sync_panel_state.__file__).read_text(encoding="utf-8"))
    modules = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    modules |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not any(name.split(".")[0] in {"PySide6", "ui", "cli"} for name in modules)
    assert decide(SyncPanelState(), StudioAction("x", _linear(0))).positions.tracks == {}
