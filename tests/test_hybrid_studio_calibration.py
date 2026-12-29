"""Hybrid Studio : état de synchro du plan (``HybridPlanSync``) et aller-retour du Synchro Studio (lot A3)."""

from __future__ import annotations

import copy
import json

import pytest
from PySide6.QtWidgets import QTableWidgetItem

from core.config import AppConfig
from core.profiles.selectors import apply_track_spec, remux_config_to_exact_job
from core.workflows.hybrid_matrix import (
    MatrixEpisode,
    plan_sync_of,
    project_plan_sync,
    store_plan_calibration,
    store_plan_measurement,
    store_plan_track_calibration,
)
from core.workflows.remux_mapping import track_sync_payload
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
from core.workflows.sync_calibration import SyncCalibration, SyncSegment, compose_calibrations
from core.workflows.sync_ownership import MeasuredSync, StudioResult, shifted
from ui.panels.hybrid_studio import HybridStudio
from ui.panels.remux_panel.widgets.sync_studio_dialog import SyncStudioDialog


def _wait(app, predicate, timeout_ms: int = 5000) -> None:
    from PySide6.QtCore import QElapsedTimer

    timer = QElapsedTimer()
    timer.start()
    while not predicate() and timer.elapsed() < timeout_ms:
        app.processEvents()


@pytest.fixture
def panel(qt_app, monkeypatch):
    monkeypatch.setattr(SyncStudioDialog, "_load_segment_audio_async", lambda *_a: None)
    studio = HybridStudio(AppConfig())
    yield studio
    studio.close()
    _wait(qt_app, lambda: studio._shutdown.done.is_set())
    qt_app.processEvents()


def _own(track: TrackEntry, calibration: SyncCalibration) -> TrackEntry:
    track.sync_own, track.sync_calibration = "user", calibration.to_dict()
    track.time_shift_ms = round(calibration.segments[0].shift_ms)
    return track


def _config(tmp_path, *, mode="container", sync_subtitles="mirror", master_position=None, donor_shift=0,
            donor_calibration=None) -> RemuxConfig:
    master_audio = TrackEntry(0, "audio", "EAC3", "5.1", "eng", "VO", file_id="src0")
    master_sub = TrackEntry(1, "subtitle", "SUBRIP", "", "fra", "Réf.", file_id="src0", orig_codec="subrip")
    if master_position is not None:
        _own(master_audio, master_position)
        _own(master_sub, master_position)
    donor = [
        TrackEntry(0, "audio", "EAC3", "5.1", "fra", "VF", file_id="src1"),
        TrackEntry(1, "subtitle", "SUBRIP", "", "fra", "Complets", file_id="src1", orig_codec="subrip"),
        TrackEntry(2, "subtitle", "DVB", "", "fra", "Image", file_id="src1", orig_codec="dvb_subtitle"),
    ]
    sources = [SourceInput(tmp_path / "master.mkv", 0, [master_audio, master_sub]),
               SourceInput(tmp_path / "donor.mkv", 1, donor)]
    config = RemuxConfig(sources, tmp_path / "output.mkv", [(0, 0), (1, 0), (1, 1), (1, 2)], sync_mode=mode,
                         sync_subtitles=sync_subtitles, crossfade_ms=0)
    if donor_calibration is not None:
        store_plan_calibration(config, 1, donor_calibration)
    elif donor_shift:
        store_plan_calibration(config, 1, SyncCalibration.linear(donor_shift))
    return config


def _open(panel, config, *, target_type="audio", reference_type="audio"):
    panel.jobs[0] = (config, None)
    panel.matrix_episodes = [MatrixEpisode()]
    panel.table.setRowCount(1)
    panel.table.setItem(0, 3, QTableWidgetItem("Prêt"))
    panel.table.selectRow(0)
    target = next(i for i in range(panel.sync_target.count())
                  if panel.sync_target.itemData(i)[1].track_type == target_type
                  and panel.sync_target.itemData(i)[1].orig_codec != "dvb_subtitle")
    panel.sync_target.setCurrentIndex(target)
    reference = next(i for i in range(panel.sync_reference.count())
                     if panel.sync_reference.itemData(i).track_type == reference_type)
    panel.sync_reference.setCurrentIndex(reference)
    panel._show_sync_editor()
    return panel._sync_editor


def _donor_position(config, index):
    track = config.sources[1].tracks[index]
    payload = track_sync_payload(config, track, 1)
    return (SyncCalibration.from_dict(payload).for_track(track.track_type) if payload is not None
            else SyncCalibration.linear(track.time_shift_ms))


def test_linear_master_position_round_trip_is_exact(panel, tmp_path):
    config = _config(tmp_path, master_position=SyncCalibration.linear(500), donor_shift=800)
    editor = _open(panel, config)
    assert editor.spin_shift.value() == 300  # R = C − décalage de la référence, calculé une fois
    editor.spin_shift.setValue(350)
    assert config.sources[1].tracks[0].time_shift_ms == 850
    editor.spin_shift.setValue(300)  # deux éditions successives : C = R + décalage, jamais depuis le dernier C
    assert config.sources[1].tracks[0].time_shift_ms == 800
    assert config.sources[1].tracks[0].sync_own == ""  # héritière : calibration de sa source


def test_non_linear_master_opens_in_absolute_position(panel, tmp_path):
    master = SyncCalibration((SyncSegment(0, -5000), SyncSegment(10_000, 5000)))
    config = _config(tmp_path, mode="physical", master_position=master, donor_shift=800)
    editor = _open(panel, config)
    assert editor.spin_shift.value() == 800  # R = C, axe de sortie
    assert editor._position_notice
    editor.spin_shift.setValue(900)
    stored = SyncCalibration.from_dict(config.sync_calibrations["1"])
    assert stored.segments == (SyncSegment(0, 900),)  # décalage seul, aucune coupe induite


def test_measurement_relative_to_raw_master_is_converted_once_in_absolute_mode(panel, tmp_path):
    """Master insérant un silence de 5 s à 10 s, pistes identiques : la mesure (0 ms, relative à la référence
    brute) devient la position du master ; la cible se tait pendant le silence ; l'audio du donneur ne bouge pas."""
    master = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, 5000)))
    config = _config(tmp_path, mode="physical", master_position=master, donor_shift=120)
    editor = _open(panel, config, target_type="subtitle", reference_type="subtitle")
    editor._on_auto_sub_sync_ready(SyncCalibration.linear(0))
    target = config.sources[1].tracks[1]
    expected = compose_calibrations(SyncCalibration.linear(0), master).for_track("subtitle")
    assert target.sync_own == "user" and SyncCalibration.from_dict(target.sync_calibration).segments == expected.segments
    assert SyncCalibration.from_dict(config.sync_calibrations["1"]).segments == (SyncSegment(0, 120),)
    # Image : coupes non recalables → position conservée et protégée.
    assert config.sources[1].tracks[2].sync_own == "protected"
    assert _donor_position(config, 2).segments == (SyncSegment(0, 120),)
    # Édition manuelle suivante : sur la position absolue (déjà convertie), sans recomposition.
    editor.spin_shift.setValue(50)
    assert SyncCalibration.from_dict(target.sync_calibration).segments[0].shift_ms == 50


def test_subtitle_measurement_in_studio_moves_subtitles_only(panel, tmp_path):
    config = _config(tmp_path, donor_shift=250)
    editor = _open(panel, config, target_type="subtitle", reference_type="subtitle")
    editor._on_auto_sub_sync_ready(SyncCalibration.linear(-400))
    tracks = config.sources[1].tracks
    assert tracks[0].time_shift_ms == 250 and tracks[0].sync_own == ""  # audio en miroir : inchangé
    assert tracks[1].sync_own == "user" and tracks[1].time_shift_ms == -400
    assert tracks[2].sync_own == "user" and tracks[2].sync_rewrite_mode == "offset" and tracks[2].time_shift_ms == -400


def test_undone_measurement_gives_the_whole_plan_back(panel, tmp_path):
    """Annuler une mesure de sous-titres : toutes les pistes qu'elle a réglées reviennent, synchro propre comprise ;
    un réglage suivant déplace de nouveau la source entière ; Rétablir rend la mesure."""
    from core.workflows.hybrid_matrix import plan_sync_of

    config = _config(tmp_path, donor_shift=120)
    editor = _open(panel, config, target_type="subtitle", reference_type="subtitle")
    fields = lambda: [(t.time_shift_ms, t.sync_own, t.sync_calibration) for t in config.sources[1].tracks]  # noqa: E731
    start, plan = fields(), plan_sync_of(config)
    editor._on_auto_sub_sync_ready(SyncCalibration.linear(400))
    measured = fields()
    assert measured[1][:2] == measured[2][:2] == (400, "user") and measured[0] == start[0]
    editor._undo_edit()
    assert fields() == start and plan_sync_of(config) == plan and editor.spin_shift.value() == 120
    editor._redo_edit()
    assert fields() == measured
    editor._undo_edit()
    editor.spin_shift.setValue(150)
    assert [track.time_shift_ms for track in config.sources[1].tracks[:2]] == [150, 150]
    assert config.sources[1].tracks[1].sync_own == "" and panel.matrix_episodes[0].shift_ms == 150
    editor._undo_edit()
    assert fields() == start


@pytest.mark.parametrize("sync_subtitles", ["mirror", "none"])
def test_manual_edit_of_subtitle_target(panel, tmp_path, sync_subtitles):
    config = _config(tmp_path, sync_subtitles=sync_subtitles, donor_shift=250)
    editor = _open(panel, config, target_type="subtitle", reference_type="subtitle")
    editor.spin_shift.setValue(600)
    audio, srt = config.sources[1].tracks[:2]
    if sync_subtitles == "mirror":
        # Cible héritière : calibration de sa source (comportement actuel).
        assert audio.time_shift_ms == 600 and srt.time_shift_ms == 600 and srt.sync_own == ""
    else:
        # Hors miroir : synchro propre du sous-titre, l'audio garde sa position.
        assert audio.time_shift_ms == 250 and srt.sync_own == "user" and srt.time_shift_ms == 600


def test_own_track_at_zero_survives_donor_edits_and_pitch_resolution(tmp_path):
    config = _config(tmp_path, mode="physical", donor_shift=300)
    srt = config.sources[1].tracks[1]
    store_plan_track_calibration(config, 1, srt, SyncCalibration.linear(0))
    edited = SyncCalibration((SyncSegment(0, 300), SyncSegment(60_000, 900)), cadence_audio_method="auto")
    store_plan_calibration(config, 1, edited)
    resolved = edited.__class__(edited.segments, cadence_audio_method="asetrate")
    store_plan_calibration(config, 1, resolved)  # méthode tranchée (resolve_plan_cadence_methods)
    assert srt.sync_own == "user" and SyncCalibration.from_dict(srt.sync_calibration) == SyncCalibration.linear(0)
    assert track_sync_payload(config, srt, 1) == SyncCalibration.linear(0).to_dict()
    assert config.sync_calibrations["1"] == resolved.to_dict()


def test_own_zero_exported_reimported_then_source_moved(tmp_path):
    config = _config(tmp_path)
    store_plan_track_calibration(config, 1, config.sources[1].tracks[1], SyncCalibration.linear(0))
    job = remux_config_to_exact_job(config, identity_selectors=True)
    payload = next(item for item in job["tracks"] if item["selector"] == {"source": 1, "type": "subtitle", "id": 1})
    assert payload["sync_own"] == "user" and payload["sync_calibration"] == SyncCalibration.linear(0).to_dict()
    fresh = _config(tmp_path)
    apply_track_spec(fresh.sources[1].tracks[1], json.loads(json.dumps(payload)))
    store_plan_calibration(fresh, 1, SyncCalibration.linear(700))
    assert fresh.sources[1].tracks[1].time_shift_ms == 0 and fresh.sources[1].tracks[0].time_shift_ms == 700


def test_mirror_subtitle_keeps_full_source_calibration_with_pitch(tmp_path):
    pitched = SyncCalibration((SyncSegment(0, 100), SyncSegment(30_000, 400)), cadence_pitch_factor=1.04)
    config = _config(tmp_path, mode="physical", donor_calibration=pitched)
    srt = config.sources[1].tracks[1]
    # Calibration de source complète gardée (recomposition) ; projection sur la piste à la lecture.
    assert srt.sync_calibration == pitched.to_dict() and srt.sync_own == ""
    assert _donor_position(config, 1) == pitched.for_track("subtitle")


def test_plan_sync_projection_is_a_fixed_point_and_keeps_two_donors(tmp_path):
    config = _config(tmp_path, mode="physical", donor_shift=300)
    donor2 = [TrackEntry(0, "audio", "EAC3", "5.1", "fra", "VF2", file_id="src2")]
    config.sources.append(SourceInput(tmp_path / "donor2.mkv", 2, donor2))
    store_plan_calibration(config, 2, SyncCalibration((SyncSegment(0, 25), SyncSegment(400_000, 250))))
    store_plan_track_calibration(config, 1, config.sources[1].tracks[1], SyncCalibration.linear(0))
    before = copy.deepcopy(config)
    project_plan_sync(config, plan_sync_of(config))
    assert config == before
    assert SyncCalibration.from_dict(config.sync_calibrations["1"]) == SyncCalibration.linear(300)


def test_store_plan_measurement_on_audio_is_source_calibration(tmp_path):
    config = _config(tmp_path)
    store_plan_measurement(config, 1, MeasuredSync(SyncCalibration.linear(-90), "audio", config.sources[1].tracks[0]))
    assert [track.time_shift_ms for track in config.sources[1].tracks] == [-90, -90, -90]
    assert all(not track.sync_own for track in config.sources[1].tracks)


# ── Relecture 1 : état conservé, audio jamais déplacé par une mesure sous-titre, mode absolu ──────────────


def test_subtitle_measurement_never_moves_two_audios_at_different_offsets(tmp_path):
    """Donneur à deux audios (+100, +450 sans marqueur) : une mesure sur le SRT laisse chacun à sa position."""
    config = _config(tmp_path)
    tracks = config.sources[1].tracks
    tracks.insert(1, TrackEntry(3, "audio", "AC3", "2.0", "fra", "VF2", file_id="src1"))
    tracks[0].time_shift_ms, tracks[1].time_shift_ms, tracks[2].time_shift_ms = 100, 450, 100
    store_plan_measurement(config, 1, MeasuredSync(SyncCalibration.linear(-300), "subtitle", tracks[2]))
    assert [tracks[0].time_shift_ms, tracks[1].time_shift_ms] == [100, 450]
    assert tracks[2].sync_own == "user" and tracks[2].time_shift_ms == -300


def test_plan_sync_state_kept_when_the_only_heir_becomes_own(tmp_path):
    """Conteneur, donneur SRT seul à +800 : sa synchro propre (+500) ne fait pas perdre la calibration de source."""
    config = _config(tmp_path)
    config.sources[1].tracks[:] = [TrackEntry(1, "subtitle", "SUBRIP", "", "fra", "", file_id="src1",
                                              orig_codec="subrip")]
    store_plan_calibration(config, 1, SyncCalibration.linear(800))
    store_plan_track_calibration(config, 1, config.sources[1].tracks[0], SyncCalibration.linear(500))
    assert plan_sync_of(config).sources[1] == SyncCalibration.linear(800)
    assert config.sources[1].tracks[0].time_shift_ms == 500
    # Champs modifiés hors de l'état : état relu dans le plan (jamais d'état périmé).
    config.sources[1].tracks[0].sync_calibration = SyncCalibration.linear(42).to_dict()
    assert plan_sync_of(config).tracks[(1, config.sources[1].tracks[0].entry_id)][0] == SyncCalibration.linear(42)


def test_historic_unmarked_track_calibration_survives_editing_another_donor(tmp_path):
    """Calibration de piste historique (sans marqueur) d'une piste en miroir du donneur 1, prioritaire au muxage :
    gardée quand le donneur 2 est réglé."""
    config = _config(tmp_path, mode="physical", donor_shift=300)
    config.sources.append(SourceInput(tmp_path / "donor2.mkv", 2,
                                      [TrackEntry(0, "audio", "EAC3", "5.1", "fra", "VF2", file_id="src2")]))
    config.hybrid_sync = None
    srt = config.sources[1].tracks[1]
    historic = SyncCalibration((SyncSegment(0, 120), SyncSegment(20_000, 220))).to_dict()
    srt.sync_calibration, srt.sync_own = historic, ""
    store_plan_calibration(config, 2, SyncCalibration.linear(60))
    assert srt.sync_calibration == historic and track_sync_payload(config, srt, 1) == historic
    assert config.sync_calibrations["1"] == SyncCalibration.linear(300).to_dict()


@pytest.mark.parametrize("sync_subtitles", ["mirror", "none"])
def test_subtitles_only_donor(panel, tmp_path, sync_subtitles):
    """Donneur composé uniquement de sous-titres : miroir → calibration de la source ; hors miroir → synchro propre ;
    mesure du studio → sous-titres seuls (PGS : décalage conteneur forcé)."""
    config = _config(tmp_path, sync_subtitles=sync_subtitles)
    del config.sources[1].tracks[0]
    config.track_order = [(0, 0), (1, 1), (1, 2)]
    editor = _open(panel, config, target_type="subtitle", reference_type="subtitle")
    editor.spin_shift.setValue(600)
    srt, pgs = config.sources[1].tracks
    if sync_subtitles == "mirror":
        assert plan_sync_of(config).sources[1] == SyncCalibration.linear(600)
        assert srt.time_shift_ms == pgs.time_shift_ms == 600 and not srt.sync_own
    else:
        assert srt.sync_own == "user" and srt.time_shift_ms == 600 and pgs.time_shift_ms == 0
    editor._on_auto_sub_sync_ready(SyncCalibration.linear(-200))
    assert srt.sync_own == "user" and srt.time_shift_ms == -200
    assert pgs.sync_own == "user" and pgs.sync_rewrite_mode == "offset" and pgs.time_shift_ms == -200


def test_studio_measurement_replaces_the_designated_target_user_sync(panel, tmp_path):
    config = _config(tmp_path, donor_shift=250)
    srt = config.sources[1].tracks[1]
    store_plan_track_calibration(config, 1, srt, SyncCalibration.linear(90))
    editor = _open(panel, config, target_type="subtitle", reference_type="subtitle")
    editor._on_auto_sub_sync_ready(SyncCalibration.linear(400))
    assert srt.time_shift_ms == 400 and config.sources[1].tracks[0].time_shift_ms == 250


def test_absolute_mode_projects_reference_cues_and_review_ranges(panel, tmp_path):
    """Master à silence de 5 s inséré à 10 s : réplique de référence brute à 11 s affichée à 16 s ; zones à relire
    d'une mesure (relatives à la référence brute) converties."""
    from core.subtitles.cues import SubtitleCue

    master = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, 5000)))
    config = _config(tmp_path, mode="physical", master_position=master, donor_shift=120)
    editor = _open(panel, config, target_type="subtitle", reference_type="subtitle")
    editor._on_subtitles_ready([SubtitleCue(11_000, 12_000, "Réf."), SubtitleCue(2_000, 3_000, "Avant")], [])
    texts = {cue.cue_id: cue.text for cue in editor.cues.view.cues("reference")}
    assert [(piece.out_start_ms, piece.out_end_ms, texts[piece.cue_id])
            for piece in editor.cues.view.reference_pieces()] == [(2000.0, 3000.0, "Avant"), (16_000.0, 17_000.0, "Réf.")]
    editor._on_auto_sync_review(SyncCalibration.linear(0), ((11_000.0, 13_000.0),))
    assert editor.review_ranges_ms == ((16_000.0, 18_000.0),)


def test_pitch_resolution_by_plan_keeps_own_track(tmp_path, monkeypatch):
    """Méthode « auto » tranchée par ``resolve_plan_cadence_methods`` (analyse simulée) : seule la calibration de
    la source change, la piste propre à 0 ms reste."""
    from dataclasses import replace
    from types import SimpleNamespace

    from core.workflows import hybrid_matrix
    from core.workflows.cadence import detect_cadence_from_metadata

    config = _config(tmp_path, mode="physical")
    srt = config.sources[1].tracks[1]
    store_plan_track_calibration(config, 1, srt, SyncCalibration.linear(0))
    cadence = detect_cadence_from_metadata("25", "23.976")
    assert cadence is not None
    store_plan_calibration(config, 1, SyncCalibration((SyncSegment(0, 300),), cadence_mismatch=cadence,
                                                      cadence_audio_method="auto", cadence_method_auto=True))
    assert hybrid_matrix.plan_needs_cadence_method(config)
    monkeypatch.setattr(hybrid_matrix, "_resolve_cadence_method",
                        lambda _r, _d, calibration, *_a: replace(calibration, cadence_audio_method="asetrate"))
    resolved = hybrid_matrix.resolve_plan_cadence_methods(config, "ffmpeg", "ffprobe", None,
                                                          SimpleNamespace(emit=lambda *a, **k: None), "E01")
    for key, calibration in resolved.items():  # comme `prepare_episodes` et le Hybrid Studio
        store_plan_calibration(config, int(key), calibration)
    assert not hybrid_matrix.plan_needs_cadence_method(config)
    assert SyncCalibration.from_dict(config.sync_calibrations["1"]).cadence_audio_method == "asetrate"
    assert srt.sync_own == "user" and SyncCalibration.from_dict(srt.sync_calibration) == SyncCalibration.linear(0)
    assert track_sync_payload(config, srt, 1) == SyncCalibration.linear(0).to_dict()


# ── Relecture 2 ─────────────────────────────────────────────────────────────────────────────────────────


def test_physical_mirror_pgs_is_recalibrated_by_the_subtitle_measurement(tmp_path):
    """Physique, miroir, audio du donneur à +300 ms sans calibration de source : la mesure SRT à coupes recale aussi
    le PGS (lot B9 : synchro propre, étape native), l'audio reste à +300 ms."""
    from core.workflows.physical_sync import PhysicalNativeStep, preparation_commands

    config = _config(tmp_path, mode="physical")
    audio, srt, _image = config.sources[1].tracks
    pgs = TrackEntry(2, "subtitle", "PGS", "", "fra", "Image", file_id="src1", orig_codec="hdmv_pgs_subtitle")
    config.sources[1].tracks[2] = pgs
    audio.time_shift_ms = 300
    config.hybrid_sync = None
    cuts = SyncCalibration((SyncSegment(0, 400), SyncSegment(60_000, -1_600)))
    store_plan_measurement(config, 1, MeasuredSync(cuts, "subtitle", srt))
    assert pgs.sync_own == "user" and SyncCalibration.from_dict(pgs.sync_calibration) == cuts
    kept: dict = {}
    steps = [command for mapped, _out, command, _calibration in preparation_commands(
        config, tmp_path, "ffmpeg", native=True, kept_offsets=kept) if mapped.track is pgs]
    assert (1, pgs.entry_id) not in kept and isinstance(steps[0], PhysicalNativeStep)
    assert _donor_position(config, 0).segments[0].shift_ms == 300  # audio inchangé


def test_subtitle_measurement_keeps_container_mode_and_master_cuts(tmp_path):
    master_cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(30_000, 200)))
    config = _config(tmp_path, donor_shift=250)
    config.sync_calibrations["0"] = master_cuts.to_dict()
    config.hybrid_sync = None
    store_plan_measurement(config, 1, MeasuredSync(SyncCalibration.linear(-400), "subtitle",
                                                   config.sources[1].tracks[1]))
    assert config.sync_mode == "container" and config.sync_calibrations == {"0": master_cuts.to_dict()}
    assert config.sources[1].tracks[0].time_shift_ms == 250 and config.sources[1].tracks[1].time_shift_ms == -400


def test_studio_opens_historic_own_calibration_as_own(panel, tmp_path):
    """SRT sans marqueur à calibration propre (+120 ms) dans une source à +300 ms : le studio l'ouvre à +120 ms et
    une édition ne touche que lui."""
    config = _config(tmp_path, donor_shift=300)
    srt = config.sources[1].tracks[1]
    srt.sync_calibration, srt.sync_own, srt.time_shift_ms = SyncCalibration.linear(120).to_dict(), "", 120
    config.hybrid_sync = None
    editor = _open(panel, config, target_type="subtitle", reference_type="subtitle")
    assert editor.spin_shift.value() == 120
    editor.spin_shift.setValue(150)
    assert srt.sync_own == "user" and srt.time_shift_ms == 150
    assert config.sources[1].tracks[0].time_shift_ms == 300


def test_bitmap_target_never_proposed_and_subtitle_sync_disabled(panel, tmp_path):
    config = _config(tmp_path)
    tracks = config.sources[1].tracks
    tracks[:] = [tracks[2], tracks[1]]  # PGS avant le SRT, aucun audio
    config.track_order = [(0, 0), (1, 2), (1, 1)]
    panel.jobs[0] = (config, None)
    panel.matrix_episodes = [MatrixEpisode()]
    panel.table.setRowCount(1)
    panel.table.setItem(0, 3, QTableWidgetItem("Prêt"))
    panel.table.selectRow(0)
    panel._sync_job_key = None
    panel.select_waveform()
    assert panel.sync_target.currentData()[1] is tracks[1]
    pgs_index = next(i for i in range(panel.sync_target.count()) if panel.sync_target.itemData(i)[1] is tracks[0])
    panel.sync_target.setCurrentIndex(pgs_index)
    reference = next(i for i in range(panel.sync_reference.count())
                     if panel.sync_reference.itemData(i).track_type == "subtitle")
    panel.sync_reference.setCurrentIndex(reference)
    panel._show_sync_editor()
    editor = panel._sync_editor
    assert not editor.btn_auto_sub_sync.isEnabled()
    editor._set_auto_sync_buttons_enabled(True)
    assert not editor.btn_auto_sub_sync.isEnabled()
    editor._run_auto_subtitle_sync()
    assert not editor._is_sub_sync_running


def test_review_range_across_an_added_silence_stays_split(panel, tmp_path):
    master = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, 5000)))
    config = _config(tmp_path, mode="physical", master_position=master, donor_shift=120)
    editor = _open(panel, config, target_type="subtitle", reference_type="subtitle")
    editor._on_auto_sync_review(SyncCalibration.linear(0), ((9_000.0, 11_000.0),))
    assert editor.review_ranges_ms == ((9_000.0, 10_000.0), (15_000.0, 16_000.0))


# ── Relecture 3 ─────────────────────────────────────────────────────────────────────────────────────────


def test_unmapped_audio_never_places_the_mirrored_bitmap(tmp_path):
    """Physique, miroir, audio du donneur à +300 ms absent de la sortie : le PGS sort à 0 ; une mesure SRT à coupes
    le protège à 0 (l'état dérivé ne prend jamais le décalage d'une piste absente)."""
    from core.workflows.physical_sync import preparation_commands

    config = _config(tmp_path, mode="physical")
    audio, srt, pgs = config.sources[1].tracks
    audio.time_shift_ms = 300
    config.track_order = [(0, 0), (1, 1), (1, 2)]
    config.hybrid_sync = None

    def pgs_offset() -> int:
        kept: dict = {}
        preparation_commands(config, tmp_path, "ffmpeg", native=True, kept_offsets=kept)
        return kept.get((1, pgs.entry_id), 0)

    assert pgs_offset() == 0
    cuts = SyncCalibration((SyncSegment(0, 400), SyncSegment(60_000, -1_600)))
    store_plan_measurement(config, 1, MeasuredSync(cuts, "subtitle", srt))
    assert pgs.sync_own == "protected" and SyncCalibration.from_dict(pgs.sync_calibration) == SyncCalibration.linear(0)
    assert pgs_offset() == 0 and _donor_position(config, 0) == SyncCalibration.linear(300)


def test_master_without_audio_defaults_to_an_eligible_reference(panel, tmp_path):
    config = _config(tmp_path)
    master = config.sources[0].tracks
    master[:] = [TrackEntry(2, "subtitle", "DVB", "", "fra", "Image", file_id="src0", orig_codec="dvb_subtitle"),
                 master[1]]
    config.track_order = [(0, 2), (0, 1), (1, 0), (1, 1)]
    panel.jobs[0] = (config, None)
    panel.matrix_episodes = [MatrixEpisode()]
    panel.table.setRowCount(1)
    panel.table.setItem(0, 3, QTableWidgetItem("Prêt"))
    panel.table.selectRow(0)
    panel._sync_job_key = None
    panel.select_waveform()
    assert panel.sync_reference.currentData() is master[1]


def test_measurement_on_one_donor_never_moves_another_donor(tmp_path):
    """Physique, miroir : donneur B à calibration de source 0 ms, audio de sortie à +300 ms (miroir du PGS) ; une
    mesure SRT à coupes sur le donneur A laisse toutes les pistes de B à leur position de sortie."""
    from core.workflows.hybrid_matrix import _output_positions
    from core.workflows.physical_sync import preparation_commands

    config = _config(tmp_path, mode="physical")
    donor_b = [TrackEntry(0, "audio", "EAC3", "5.1", "spa", "VE", file_id="src2", time_shift_ms=300),
               TrackEntry(1, "subtitle", "PGS", "", "spa", "Image", file_id="src2", orig_codec="hdmv_pgs_subtitle")]
    config.sources.append(SourceInput(tmp_path / "donor_b.mkv", 2, donor_b))
    config.track_order = [*config.track_order, (2, 0), (2, 1)]
    config.sync_calibrations = {"2": SyncCalibration.linear(0).to_dict()}
    config.hybrid_sync = None

    def offsets() -> dict:
        kept: dict = {}
        preparation_commands(config, tmp_path, "ffmpeg", native=True, kept_offsets=kept)
        return kept

    before, positions = offsets(), _output_positions(config)
    cuts = SyncCalibration((SyncSegment(0, 400), SyncSegment(60_000, -1_600)))
    store_plan_measurement(config, 1, MeasuredSync(cuts, "subtitle", config.sources[1].tracks[1]))
    after = _output_positions(config)
    assert all(after[key] == positions[key] for key in positions if key[0] == 2)
    assert offsets().get((2, donor_b[1].entry_id)) == before.get((2, donor_b[1].entry_id))


def test_container_copy_of_a_mapped_track_counts_as_mapped(tmp_path):
    """Conteneur : seul flux donneur de sortie = SRT `user` à +100 ms (copié par le muxage), audio à +300 ms
    absent de la sortie : l'état dérivé ne prend jamais la calibration de source de l'audio omis."""
    from core.workflows.hybrid_matrix import _derive_plan_sync

    config = _config(tmp_path)
    audio, srt, _pgs = config.sources[1].tracks
    audio.time_shift_ms = 300
    srt.sync_own, srt.sync_calibration, srt.time_shift_ms = "user", SyncCalibration.linear(100).to_dict(), 0
    config.track_order = [(0, 0, config.sources[0].tracks[0].entry_id), (1, 1, srt.entry_id)]
    config.hybrid_sync = None
    plan = _derive_plan_sync(config)
    assert 1 not in plan.sources
    assert plan.tracks[(1, audio.entry_id)][0] == SyncCalibration.linear(300)


# ── Relecture 5 ─────────────────────────────────────────────────────────────────────────────────────────


def _second_donor(config, tmp_path, tracks):
    config.sources.append(SourceInput(tmp_path / "donor_b.mkv", 2, tracks))
    config.track_order = [*config.track_order, *((2, track.mkv_tid) for track in tracks)]
    config.hybrid_sync = None


def test_own_track_with_divergent_fields_never_moved_by_another_donor(tmp_path):
    """PGS `user` du donneur B en mode « offset », décalage +100 ms mais calibration +500 ms : sorti à +100 ms,
    il y reste après une mesure SRT sur le donneur A."""
    from core.workflows.hybrid_matrix import _output_positions

    config = _config(tmp_path, mode="physical")
    pgs = TrackEntry(0, "subtitle", "DVB", "", "spa", "Image", file_id="src2", orig_codec="dvb_subtitle",
                     time_shift_ms=100, sync_rewrite_mode="offset")
    pgs.sync_own, pgs.sync_calibration = "user", SyncCalibration.linear(500).to_dict()
    _second_donor(config, tmp_path, [pgs])
    before = _output_positions(config)[(2, pgs.entry_id)]
    assert before == SyncCalibration.linear(100).to_dict()
    cuts = SyncCalibration((SyncSegment(0, 400), SyncSegment(60_000, -1_600)))
    store_plan_measurement(config, 1, MeasuredSync(cuts, "subtitle", config.sources[1].tracks[1]))
    assert _output_positions(config)[(2, pgs.entry_id)] == before and pgs.sync_own == "user"


def test_mirrored_bitmap_fixed_by_projection_stays_recalable(tmp_path):
    """Donneur B : source à 0 ms, audio de sortie à +300 ms (miroir du PGS), SRT ; l'état dérivé fixe le PGS sans
    marqueur `user` : une mesure constante sur le SRT de B le recale (décalage conteneur forcé)."""
    config = _config(tmp_path, mode="physical")
    donor_b = [TrackEntry(0, "audio", "EAC3", "5.1", "spa", "VE", file_id="src2", time_shift_ms=300),
               TrackEntry(1, "subtitle", "SUBRIP", "", "spa", "ES", file_id="src2", orig_codec="subrip"),
               TrackEntry(2, "subtitle", "DVB", "", "spa", "Image", file_id="src2", orig_codec="dvb_subtitle")]
    _second_donor(config, tmp_path, donor_b)
    config.sync_calibrations = {"2": SyncCalibration.linear(0).to_dict()}
    store_plan_measurement(config, 2, MeasuredSync(SyncCalibration.linear(650), "subtitle", donor_b[1]))
    assert donor_b[1].time_shift_ms == 650 and donor_b[1].sync_own == "user"
    assert donor_b[2].sync_own == "user" and donor_b[2].time_shift_ms == 650
    assert donor_b[2].sync_rewrite_mode == "offset"


def test_unmapped_variant_with_shared_row_id_of_another_source_is_not_mapped(tmp_path):
    from core.workflows.hybrid_matrix import _derive_plan_sync

    config = _config(tmp_path)
    audio, srt, _pgs = config.sources[1].tracks
    audio.time_shift_ms = 300
    master_audio = config.sources[0].tracks[0]
    audio.entry_id = master_audio.entry_id  # même identifiant de ligne, autre source
    config.track_order = [(0, 0, master_audio.entry_id), (1, 1, srt.entry_id)]
    config.hybrid_sync = None
    assert 1 not in _derive_plan_sync(config).sources


def test_studio_reference_position_includes_the_physical_mirror(panel, tmp_path):
    """Physique, miroir : audio du master à +300 ms sans calibration, SRT du master (référence) sorti à +300 ms par
    miroir ; mesure 0 ms entre deux SRT identiques → SRT donneur à +300 ms (avec sa référence)."""
    config = _config(tmp_path, mode="physical")
    master_audio = config.sources[0].tracks[0]
    master_audio.time_shift_ms = 300
    config.track_order = [(0, 0), (0, 1), (1, 0), (1, 1), (1, 2)]
    config.hybrid_sync = None
    editor = _open(panel, config, target_type="subtitle", reference_type="subtitle")
    editor._on_auto_sub_sync_ready(SyncCalibration.linear(0))
    srt = config.sources[1].tracks[1]
    assert srt.sync_own == "user" and srt.time_shift_ms == 300


# ── Relecture 6 ─────────────────────────────────────────────────────────────────────────────────────────


def test_studio_opens_an_own_offset_target_at_its_output_position(panel, tmp_path):
    """Physique : SRT `user` en mode « offset », décalage +100 ms, calibration +500 ms → sorti à +100 ms ; le studio
    l'ouvre à +100 ms et +100 ms d'édition le portent à +200 ms."""
    from core.workflows.hybrid_matrix import _output_positions

    config = _config(tmp_path, mode="physical")
    srt = config.sources[1].tracks[1]
    srt.sync_own, srt.sync_calibration, srt.time_shift_ms = "user", SyncCalibration.linear(500).to_dict(), 100
    srt.sync_rewrite_mode = "offset"
    config.hybrid_sync = None
    editor = _open(panel, config, target_type="subtitle", reference_type="audio")
    assert editor.spin_shift.value() == 100
    editor.spin_shift.setValue(200)
    assert _output_positions(config)[(1, srt.entry_id)] == SyncCalibration.linear(200).to_dict()


# ── Relecture 7 ─────────────────────────────────────────────────────────────────────────────────────────


def test_offset_heir_target_opens_and_edits_at_its_output_position(panel, tmp_path):
    """Physique, source à +500 ms, SRT héritier forcé en mode « offset » (sorti à 0 ms) : le studio l'ouvre à 0 et
    une édition à +100 ms ne touche que lui (l'audio garde +500 ms)."""
    from core.workflows.hybrid_matrix import _output_positions

    config = _config(tmp_path, mode="physical", donor_shift=500)
    audio, srt, _pgs = config.sources[1].tracks
    srt.sync_rewrite_mode = "offset"
    config.hybrid_sync = None
    positions = _output_positions(config)
    assert positions[(1, srt.entry_id)] == SyncCalibration.linear(0).to_dict()
    editor = _open(panel, config, target_type="subtitle", reference_type="audio")
    assert editor.spin_shift.value() == 0
    editor.spin_shift.setValue(100)
    after = _output_positions(config)
    assert after[(1, srt.entry_id)] == SyncCalibration.linear(100).to_dict()
    assert SyncCalibration.from_dict(after[(1, audio.entry_id)]).segments[0].shift_ms == 500


def test_row_summary_lists_own_tracks(panel, tmp_path):
    from core.i18n import translate_text
    from core.workflows.hybrid_matrix import store_plan_track_calibration

    config = _config(tmp_path, donor_shift=300)
    srt = config.sources[1].tracks[1]
    store_plan_track_calibration(config, 1, srt, SyncCalibration.linear(700))
    panel.table.setRowCount(1)
    panel.table.setItem(0, 3, QTableWidgetItem(""))
    panel._show_row_sync(0, config, SyncCalibration.linear(300))
    item = panel.table.item(0, 3)
    assert translate_text("{count} piste(s) à synchro propre", count=1) in item.text()
    assert "+700.0 ms" in item.toolTip()


# ── Relecture 8 ─────────────────────────────────────────────────────────────────────────────────────────


def test_offset_heir_target_from_zero_follows_its_source(panel, tmp_path):
    """Physique, source et SRT en mode « offset » à 0 ms : le SRT hérite du décalage constant de sa source (la
    projection le porte sur son décalage) ; une édition à +100 ms place la source et le SRT ensemble, jamais l'audio
    seul."""
    from core.workflows.hybrid_matrix import _output_positions

    config = _config(tmp_path, mode="physical")
    audio, srt, _pgs = config.sources[1].tracks
    srt.sync_rewrite_mode = "offset"
    config.hybrid_sync = None
    editor = _open(panel, config, target_type="subtitle", reference_type="audio")
    assert editor.spin_shift.value() == 0
    editor.spin_shift.setValue(100)
    after = _output_positions(config)
    assert SyncCalibration.from_dict(after[(1, srt.entry_id)]).segments[0].shift_ms == 100
    assert SyncCalibration.from_dict(after[(1, audio.entry_id)]).segments[0].shift_ms == 100


def test_row_summary_of_a_donor_whose_tracks_are_all_own(panel, tmp_path):
    from core.workflows.hybrid_matrix import store_plan_track_calibration

    config = _config(tmp_path)
    config.sources[1].tracks[:] = [config.sources[1].tracks[1]]  # SRT seul
    config.track_order = [(0, 0), (1, 1)]
    store_plan_track_calibration(config, 1, config.sources[1].tracks[0], SyncCalibration.linear(700))
    panel.table.setRowCount(1)
    panel.table.setItem(0, 3, QTableWidgetItem(""))
    panel._show_row_sync(0, config, SyncCalibration.linear(300))
    assert panel.table.item(0, 3).text().startswith("+700.0 ms")
    panel._show_row_sync(0, config, None)
    assert panel.table.item(0, 3).text().startswith("+700.0 ms")


# ── Relecture 9 ─────────────────────────────────────────────────────────────────────────────────────────


def test_offset_heir_keeps_a_linear_source_position(tmp_path):
    """Physique : SRT en mode « offset » héritant d'une source à deux segments (+500 ms d'abord) ; la dernière coupe
    retirée (source linéaire +500 ms), le SRT reste à +500 ms (la préparation ne lit que son décalage)."""
    from core.workflows.sync_ownership import output_position, position_config

    config = _config(tmp_path, mode="physical",
                     donor_calibration=SyncCalibration((SyncSegment(0, 500), SyncSegment(10_000, 1500))))
    srt = config.sources[1].tracks[1]
    srt.sync_rewrite_mode = "offset"
    store_plan_calibration(config, 1, SyncCalibration.linear(500))
    assert output_position(position_config(config), srt, 1).segments[0].shift_ms == 500


def test_row_summary_of_a_mixed_donor_never_shows_a_stale_measurement(panel, tmp_path):
    """Audio hérité à 0 ms, SRT mesuré à +300 ms puis réédité à +700 ms : la cellule montre la source (0 ms), pas
    la mesure périmée ; l'info-bulle détaille le SRT."""
    from core.workflows.hybrid_matrix import store_plan_track_calibration

    config = _config(tmp_path)
    store_plan_track_calibration(config, 1, config.sources[1].tracks[1], SyncCalibration.linear(700))
    panel.table.setRowCount(1)
    panel.table.setItem(0, 3, QTableWidgetItem(""))
    panel._show_row_sync(0, config, SyncCalibration.linear(300))
    item = panel.table.item(0, 3)
    assert item.text().startswith("+0.0 ms") and "+700.0 ms" in item.toolTip()


# ── Relecture 10 ────────────────────────────────────────────────────────────────────────────────────────


def test_row_summary_drops_the_cadence_of_a_stale_measurement(panel, tmp_path):
    """Mesure initiale avec cadence, SRT réédité sans cadence (seule piste qui la portait) : plus d'alerte."""
    from dataclasses import replace

    from core.workflows.cadence import detect_cadence_from_metadata
    from core.workflows.hybrid_matrix import store_plan_track_calibration

    config = _config(tmp_path)
    store_plan_track_calibration(config, 1, config.sources[1].tracks[1], SyncCalibration.linear(700))
    primary = replace(SyncCalibration.linear(300),
                      cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"))
    panel.table.setRowCount(1)
    panel.table.setItem(0, 3, QTableWidgetItem(""))
    panel._show_row_sync(0, config, primary)
    item = panel.table.item(0, 3)
    assert not item.text().startswith("⚠️")
    assert primary.cadence_mismatch.description not in item.toolTip()


# ── Relecture 11 ────────────────────────────────────────────────────────────────────────────────────────


def test_row_summary_reports_the_cadence_of_an_own_track(panel, tmp_path):
    """Audio hérité à 0 ms, SRT propre à +300 ms avec conversion de cadence : l'alerte la signale."""
    from dataclasses import replace

    from core.workflows.cadence import detect_cadence_from_metadata
    from core.workflows.hybrid_matrix import store_plan_track_calibration

    config = _config(tmp_path)
    own = replace(SyncCalibration.linear(300), cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"))
    store_plan_track_calibration(config, 1, config.sources[1].tracks[1], own)
    panel.table.setRowCount(1)
    panel.table.setItem(0, 3, QTableWidgetItem(""))
    panel._show_row_sync(0, config, None)
    item = panel.table.item(0, 3)
    assert item.text().startswith("⚠️") and own.cadence_mismatch.description in item.toolTip()


def test_a_sister_track_of_a_transport_stream_still_edits_its_source(panel, tmp_path):
    """Synchro mesurée sur une piste d'un TS : le studio l'affiche sur l'axe de la piste choisie et l'édition reste
    celle de la source (piste jamais détachée)."""
    cuts = SyncCalibration((SyncSegment(0, 250), SyncSegment(3_000, 750)), axis_lead_ms=1_000.0)
    config = _config(tmp_path)
    measured, late = config.sources[1].tracks[:2]
    measured.axis_lead_ms, late.axis_lead_ms = 1_000.0, 2_000.0
    late.track_type, late.orig_codec = "audio", ""
    store_plan_calibration(config, 1, cuts)
    for track in (measured, late):
        assert HybridStudio._studio_target_follows_source(config, 1, track)
        assert (HybridStudio._studio_target_position(config, 1, track, None).segments
                == cuts.on_axis(track.axis_lead_ms).segments == _donor_position(config, track.mkv_tid).segments)
    shown = HybridStudio._studio_target_position(config, 1, late, None)
    store_plan_calibration(config, 1, shifted(shown, 40))
    assert not late.sync_own and not measured.sync_own
    assert [segment.shift_ms for segment in _donor_position(config, 0).segments] == [290, 790]
    assert [segment.start_ms for segment in _donor_position(config, 0).segments] == [0, 3_000]


@pytest.mark.parametrize("lead", [1_000.0, 2_500.0])
def test_a_track_starting_after_a_cut_of_its_source_is_edited_alone(panel, tmp_path, lead):
    """Coupe antérieure au départ de la piste choisie : son axe n'en garde rien, la source reste entière."""
    cuts = SyncCalibration((SyncSegment(0, 250), SyncSegment(500, -1_350)), axis_lead_ms=0.0)
    config = _config(tmp_path)
    measured, late = config.sources[1].tracks[:2]
    measured.axis_lead_ms, late.axis_lead_ms = 0.0, lead
    late.track_type, late.orig_codec = "audio", ""
    store_plan_calibration(config, 1, cuts)
    before = _donor_position(config, late.mkv_tid)
    shown = HybridStudio._studio_target_position(config, 1, late, None)
    assert shown.output_ranges() == before.output_ranges()
    panel.jobs[0] = (config, None)
    panel._apply_studio_result(0, 1, late, config, StudioResult(shifted(shown, 40)))
    assert _donor_position(config, measured.mkv_tid).segments == cuts.segments and not measured.sync_own
    moved = _donor_position(config, late.mkv_tid).output_ranges()
    assert late.sync_own and [start for start, _stop, _index in moved] == [
        start + 40 for start, _stop, _index in before.output_ranges()]
