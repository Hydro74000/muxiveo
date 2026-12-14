"""Décision de synchro détachée du panneau Conteneur : l'aperçu donne l'état de la validation réelle, sans rien modifier
ni signaler (``core/workflows/sync_panel_state.py``)."""

from __future__ import annotations

import ast
import copy
from pathlib import Path

import pytest

from core.i18n import translate_text
from core.workflows import sync_panel_state
from core.workflows.remux_models import TrackEntry
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from core.workflows.sync_ownership import SYNC_OWN_PROTECTED, SYNC_REWRITE_MODE_OFFSET
from core.workflows.sync_panel_state import (
    KIND_MANUAL, KIND_REVIEW, ORIGIN_MANUAL, ORIGIN_MEASUREMENT, ChapterEffect, LogEffect, StudioAction, SyncPanelState,
    decide,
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
            entries.append(_track(3, "subtitle", codec="PGS", file_id=name))
            entries[2].orig_codec = "hdmv_pgs_subtitle"
            subs.append(_subtitle(index=3, codec="hdmv_pgs_subtitle"))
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
    return (track.entry_id, track.time_shift_ms, track.sync_calibration, track.sync_own, track.sync_rewrite_mode)


def _snapshot(panel) -> tuple:
    """Tout ce qu'une synchro modifie dans le panneau."""
    return copy.deepcopy((
        [_track_fields(track) for track in panel._track_table.current_tracks()],
        panel._workflow_options, panel._source_sync_offsets_ms, panel._sync_links, panel._track_sync_links,
        panel._own_sync_entry_ids, panel._auto_sync_entry_ids, panel._policy_offset_ids, panel._subtitle_sync_sources,
        panel._chapter_sync_cancelled_source_ids, panel._cadence_declined_source_ids, panel._source_reference_ids,
        panel._last_reference_ids, panel._removed_reference_tracks, panel._audio_sync_results,
        panel._cadence_pending,
    ))


def _live_positions(panel) -> dict[str, SyncCalibration]:
    return {track.entry_id: panel._output_calibration(track) for track in panel._track_table.current_tracks()
            if track.track_type in {"audio", "subtitle"}}


def _validated_like_preview(panel, action: StudioAction):
    """Aperçu puis validation de la même action : mêmes positions, et aucun effet de l'aperçu."""
    before = _snapshot(panel)
    preview = panel.preview_sync_positions(action)
    assert _snapshot(panel) == before
    decision = panel._apply_sync_action(action)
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
                 "last_reference_ids"):
        assert getattr(state, name) == getattr(decision.state, name), name
    return preview, decision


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
    srt.sync_own, srt.sync_calibration = "user", _linear(0).to_dict()
    panel._own_sync_entry_ids.add(srt.entry_id)
    panel._track_table.update_time_shift(srt.entry_id, 0)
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


def test_removed_reference_keeps_the_position_of_its_source(panel_env):
    panel, tracks, _logs = panel_env
    b_audio = tracks["B"][0]
    removed = copy.copy(tracks["A"][1])
    removed.entry_id = "retirée"
    panel._apply_source_sync_offset("A", 150)
    panel._removed_reference_tracks[removed.entry_id] = removed
    action = StudioAction(tracks["B"][1].entry_id, _linear(90), removed.entry_id, kind=KIND_REVIEW,
                          origin=ORIGIN_MEASUREMENT, scope="subtitle")
    preview, _decision = _validated_like_preview(panel, action)
    assert preview.reference == _linear(150) and preview.target == _linear(240)
    assert preview.audio[b_audio.entry_id] == _linear(240)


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
                 "_forget_source_analyses", "_schedule_cadence_method", "_rebuild_preview", "_emit_signals",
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


def test_module_has_no_qt_dependency():
    tree = ast.parse(Path(sync_panel_state.__file__).read_text(encoding="utf-8"))
    modules = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    modules |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not any(name.split(".")[0] in {"PySide6", "ui", "cli"} for name in modules)
    assert decide(SyncPanelState(), StudioAction("x", _linear(0))).positions.tracks == {}
