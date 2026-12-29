"""Synchro propre marquée (``TrackEntry.sync_own``) et application des mesures faites sur un sous-titre (lot A3)."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from tests._subtitle_measure import measured as fake_measure

from core.jobs.contract import validate_job_contract
from core.jobs.errors import JobError
from core.jobs.remux_config import apply_donor_calibration, apply_measured_sync
from core.jobs.schema import build_cli_json_schema
from core.profiles.selectors import apply_track_spec, remux_config_to_exact_job
from core.workflows.physical_sync import _follows_source_sync
from core.workflows.remux_mapping import track_sync_payload
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from core.workflows.sync_ownership import (
    SYNC_OWN_VALUES,
    MeasuredSync,
    apply_subtitle_measurement,
    subtitle_sync_eligible,
)

CUTS = SyncCalibration((SyncSegment(0, 400), SyncSegment(60_000, -1_600)))


def _donor(*, mirror_shift: int = 0) -> list[TrackEntry]:
    return [
        TrackEntry(0, "audio", "EAC3", "5.1", "fra", "VF", file_id="src1", time_shift_ms=mirror_shift),
        TrackEntry(1, "subtitle", "SUBRIP", "", "fra", "Complets", file_id="src1", orig_codec="subrip"),
        TrackEntry(2, "subtitle", "DVB", "", "fra", "Image", file_id="src1", orig_codec="dvb_subtitle"),
        TrackEntry(3, "subtitle", "ASS", "", "fra", "Forcés", file_id="src1", orig_codec="ass"),
    ]


def _sources(tmp_path: Path, donor: list[TrackEntry]) -> list[SourceInput]:
    master = [TrackEntry(0, "audio", "EAC3", "5.1", "eng", "VO", file_id="src0"),
              TrackEntry(1, "subtitle", "SUBRIP", "", "fra", "Réf.", file_id="src0", orig_codec="subrip")]
    return [SourceInput(tmp_path / "master.mkv", 0, master), SourceInput(tmp_path / "donor.mkv", 1, donor)]


def _job_apply(job, sources):
    def apply(calibration, index):
        if isinstance(calibration, MeasuredSync):
            job["sync_mode"], job["sync_calibrations"] = apply_measured_sync(
                calibration, sync_mode=job["sync_mode"], sources=sources, sync_subtitles="mirror",
                sync_calibrations=job.get("sync_calibrations"), source_index=index)
        else:
            job["sync_mode"], job["sync_calibrations"] = apply_donor_calibration(
                calibration, sync_mode=job["sync_mode"], sources=sources, sync_subtitles="mirror",
                sync_calibrations=job.get("sync_calibrations"), source_index=index)
    return apply


def _resolve_physical(monkeypatch, sources, specs, pairs, *, measure=0, order=None, calibrations=None):
    """`resolve_syncs` en physique (miroir), mesures simulées à ``measure`` ms ; rend la position de sortie (ms)
    d'une piste lue par la route."""
    from types import SimpleNamespace

    from core.jobs import source_sync
    from core.workflows.sync_ownership import output_position, position_config

    measured = measure if isinstance(measure, SyncCalibration) else SyncCalibration.linear(measure)
    monkeypatch.setattr(source_sync, "measure_pair", lambda *a, **k: measured)
    job: dict = {"sync_mode": "physical", "sync_subtitles": "mirror"}
    if calibrations:
        job["sync_calibrations"] = {key: value.to_dict() for key, value in calibrations.items()}
    source_sync.resolve_syncs(job, sources, specs, pairs, config=None, options=None,
                              logger=SimpleNamespace(emit=lambda *a, **k: None), apply=_job_apply(job, sources),
                              track_order=(lambda: order) if order is not None else None)
    config = position_config(RemuxConfig(sources, sources[0].path.with_name("o.mkv"), list(order or []),
                                         sync_mode="physical", sync_subtitles="mirror",
                                         sync_calibrations=job.get("sync_calibrations") or {}))

    def at(track):
        index = next(i for i, source in enumerate(sources) if any(t is track for t in source.tracks))
        return round(output_position(config, track, index).segments[0].shift_ms)
    return at


def test_marker_values_shared_with_contract():
    assert SYNC_OWN_VALUES == ("", "user", "protected")
    schema = build_cli_json_schema()
    assert schema["$defs"]["track_edit"]["properties"]["sync_own"]["enum"] == list(SYNC_OWN_VALUES)
    variant = schema["$defs"]["audio_variant"]["properties"]
    assert variant["sync_own"]["enum"] == list(SYNC_OWN_VALUES)
    job = {"sources": [{"path": "a.mkv"}], "output": "b.mkv",
           "tracks": [{"selector": {"source": 0, "type": "subtitle", "id": 1}, "sync_own": "autre"}]}
    with pytest.raises(JobError, match="sync_own"):
        validate_job_contract(job, require_version=False)
    job["tracks"][0]["sync_own"] = "user"
    validate_job_contract(job, require_version=False)


def test_eligibility_is_text_only_in_phase_a():
    tracks = _donor()
    assert [subtitle_sync_eligible(track) for track in tracks] == [False, True, False, True]


def test_subtitle_measurement_moves_text_subtitles_only_and_protects_bitmaps():
    tracks = _donor(mirror_shift=250)
    warnings: list[str] = []
    moved = apply_subtitle_measurement(MeasuredSync(CUTS, "subtitle", tracks[1]), tracks, warn=warnings.append,
                                       position=lambda track: SyncCalibration.linear(250),
                                       source_name="donor.mkv")
    audio, srt, pgs, ass = tracks
    assert moved == [srt, ass]
    assert audio.sync_own == "" and audio.time_shift_ms == 250 and audio.sync_calibration is None
    for track in (srt, ass):
        assert track.sync_own == "user" and track.sync_calibration == CUTS.for_track("subtitle").to_dict()
        assert track.time_shift_ms == 400
    # Image non éligible : coupes non recalables → position conservée (héritée de la source, constante : décalage
    # conteneur forcé), protégée, avertissement.
    assert pgs.sync_own == "protected" and SyncCalibration.from_dict(pgs.sync_calibration) == SyncCalibration.linear(250)
    assert pgs.sync_rewrite_mode == "offset" and len(warnings) == 1 and "#2" in warnings[0] and "donor.mkv" in warnings[0]


def test_constant_subtitle_measurement_forces_bitmap_container_offset_and_lifts_protection():
    tracks = _donor()
    tracks[2].sync_own, tracks[2].sync_calibration = "protected", SyncCalibration.linear(0).to_dict()
    apply_subtitle_measurement(MeasuredSync(SyncCalibration.linear(-700), "subtitle", tracks[1]), tracks)
    pgs = tracks[2]
    assert pgs.sync_own == "user" and pgs.time_shift_ms == -700 and pgs.sync_rewrite_mode == "offset"
    assert pgs.sync_calibration == SyncCalibration.linear(-700).to_dict()


def test_user_sync_of_neighbours_kept_but_designated_target_replaced():
    tracks = _donor()
    tracks[3].sync_own, tracks[3].sync_calibration, tracks[3].time_shift_ms = (
        "user", SyncCalibration.linear(0).to_dict(), 0)
    tracks[1].sync_own, tracks[1].sync_calibration = "user", SyncCalibration.linear(90).to_dict()
    # Cible choisie automatiquement (job) : sa synchro `user` est protégée comme celle des voisines.
    apply_subtitle_measurement(MeasuredSync(SyncCalibration.linear(500), "subtitle", tracks[1]), tracks)
    assert tracks[1].sync_calibration == SyncCalibration.linear(90).to_dict()
    # Cible désignée (studio, sélecteur explicite) : toujours recalée.
    apply_subtitle_measurement(MeasuredSync(SyncCalibration.linear(500), "subtitle", tracks[1], designated=True),
                               tracks)
    assert tracks[1].time_shift_ms == 500
    assert tracks[3].sync_calibration == SyncCalibration.linear(0).to_dict()  # voisine `user` : inchangée


def test_targets_limit_the_measurement():
    tracks = _donor()
    apply_subtitle_measurement(MeasuredSync(SyncCalibration.linear(500), "subtitle", tracks[1],
                                            targets=(tracks[1],)), tracks)
    assert tracks[1].time_shift_ms == 500
    assert not tracks[2].sync_own and not tracks[3].sync_own


def test_marked_own_sync_never_reads_source_calibration():
    tracks = _donor()
    config = RemuxConfig([SourceInput(Path("m.mkv"), 0, []), SourceInput(Path("d.mkv"), 1, tracks)], Path("o.mkv"),
                         [], sync_mode="physical", sync_subtitles="mirror",
                         sync_calibrations={"1": CUTS.to_dict()})
    srt = tracks[1]
    assert track_sync_payload(config, srt, 1) == CUTS.to_dict()  # héritière (règle historique)
    srt.sync_own = "user"
    assert track_sync_payload(config, srt, 1) is None  # propre sans calibration : son décalage seul
    srt.sync_calibration = CUTS.to_dict()
    # Égale à celle de la source : propre quand même, exclue du miroir de la préparation physique.
    assert not _follows_source_sync(config, srt, 1)
    srt.sync_own = ""
    assert _follows_source_sync(config, srt, 1)  # sans marqueur : règle historique (égalité)


def test_legacy_job_track_calibration_equal_to_source_still_applies_with_sync_subtitles_none():
    """Ancien job `sync_subtitles=none` : calibration de piste égale à celle de la source, `time_shift_ms=0`
    → recalage conservé au muxage (toute calibration de piste présente prime)."""
    tracks = _donor()
    tracks[1].sync_calibration = CUTS.to_dict()
    config = RemuxConfig([SourceInput(Path("m.mkv"), 0, []), SourceInput(Path("d.mkv"), 1, tracks)], Path("o.mkv"),
                         [], sync_mode="physical", sync_subtitles="none", sync_calibrations={"1": CUTS.to_dict()})
    assert track_sync_payload(config, tracks[1], 1) == CUTS.to_dict()
    assert track_sync_payload(config, tracks[3], 1) is None


def test_exact_job_round_trip_keeps_zero_own_sync_after_source_moves(tmp_path):
    tracks = _donor()
    srt = tracks[1]
    srt.sync_own, srt.sync_calibration = "user", SyncCalibration.linear(0).to_dict()
    sources = _sources(tmp_path, tracks)
    config = RemuxConfig(sources, tmp_path / "out.mkv", [(1, 0), (1, 1)], sync_mode="container",
                         sync_subtitles="mirror")
    job = remux_config_to_exact_job(config, identity_selectors=True)
    payload = next(item for item in job["tracks"] if item["selector"] == {"source": 1, "type": "subtitle", "id": 1})
    # Écrite même constante et égale à celle de la source (0 ms).
    assert payload["sync_own"] == "user" and payload["sync_calibration"] == SyncCalibration.linear(0).to_dict()
    validate_job_contract(job, require_version=False)
    # Réimport puis source déplacée : la piste propre reste à 0 ms, l'audio suit.
    fresh = _donor()
    apply_track_spec(fresh[1], payload)
    assert fresh[1].sync_own == "user"
    apply_donor_calibration(SyncCalibration.linear(800), sync_mode="container", sources=_sources(tmp_path, fresh),
                            sync_subtitles="mirror", source_index=1)
    assert fresh[0].time_shift_ms == 800 and fresh[1].time_shift_ms == 0 and fresh[3].time_shift_ms == 800


def test_marker_without_calibration_in_handwritten_job_is_its_offset():
    track = _donor()[1]
    apply_track_spec(track, {"time_shift_ms": 120, "sync_own": "user"})
    assert track.sync_calibration == SyncCalibration.linear(120).to_dict()


@pytest.mark.parametrize("sync_mode", ["container", "physical"])
def test_measured_on_subtitle_never_moves_audio_whatever_sync_subtitles(tmp_path, sync_mode):
    for sync_subtitles in ("mirror", "none"):
        tracks = _donor()
        sources = _sources(tmp_path, tracks)
        mode, calibrations = apply_measured_sync(
            MeasuredSync(CUTS, "subtitle", tracks[1]), sync_mode=sync_mode, sources=sources,
            sync_subtitles=sync_subtitles, sync_calibrations={"2": {"kept": True}})
        assert mode == sync_mode and calibrations == {"2": {"kept": True}}
        assert tracks[0].time_shift_ms == 0 and tracks[0].sync_calibration is None
        assert tracks[1].sync_own == "user" and tracks[3].sync_own == "user"
        assert tracks[2].sync_own == "protected"


def test_measured_on_audio_keeps_donor_calibration_rule(tmp_path):
    tracks = _donor()
    mode, calibrations = apply_measured_sync(MeasuredSync(SyncCalibration.linear(300), "audio", tracks[0]),
                                             sync_mode="container", sources=_sources(tmp_path, tracks),
                                             sync_subtitles="mirror")
    assert (mode, calibrations) == ("container", {})
    assert [track.time_shift_ms for track in tracks] == [300, 300, 300, 300]  # audio et sous-titres en miroir


def test_measured_on_audio_with_cuts_in_container_is_still_refused(tmp_path):
    tracks = _donor()
    with pytest.raises(JobError, match="coupures"):
        apply_measured_sync(MeasuredSync(CUTS, "audio", tracks[0]), sync_mode="container",
                            sources=_sources(tmp_path, tracks), sync_subtitles="mirror")


def test_resolve_syncs_applies_subtitle_measurement_to_subtitles_only(tmp_path):
    from types import SimpleNamespace

    from core.jobs import source_sync

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    job: dict = {"sync_mode": "container", "sync_subtitles": "none"}
    applied: list = []

    def apply(calibration, index):
        applied.append(calibration)
        job["sync_mode"], job["sync_calibrations"] = (
            apply_measured_sync(calibration, sync_mode=job["sync_mode"], sources=sources, sync_subtitles="none",
                                sync_calibrations=job.get("sync_calibrations"), source_index=index)
            if isinstance(calibration, MeasuredSync) else
            apply_donor_calibration(calibration, sync_mode=job["sync_mode"], sources=sources, sync_subtitles="none",
                                    sync_calibrations=job.get("sync_calibrations"), source_index=index))

    original = source_sync.measure_pair
    source_sync.measure_pair = lambda *a, **k: copy.deepcopy(CUTS)
    try:
        source_sync.resolve_syncs(job, sources, {1: {"reference": 0, "type": "subtitle", "track": "s:0"}}, [],
                                  config=None, options=None, logger=SimpleNamespace(emit=lambda *a, **k: None),
                                  apply=apply)
    finally:
        source_sync.measure_pair = original
    assert isinstance(applied[0], MeasuredSync) and applied[0].measured_track is tracks[1]
    assert tracks[0].time_shift_ms == 0 and tracks[1].sync_own == "user" and tracks[2].sync_own == "protected"
    assert job["sync_mode"] == "container" and not job.get("sync_calibrations")


def test_resolve_syncs_given_calibration_keeps_donor_rule(tmp_path):
    from types import SimpleNamespace

    from core.jobs.source_sync import resolve_syncs

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    applied: list = []
    resolve_syncs({"sync_subtitles": "mirror"}, sources,
                  {1: {"reference": 0, "type": "subtitle", "track": "s:0", "offset_ms": 300}}, [],
                  config=None, options=None, logger=SimpleNamespace(emit=lambda *a, **k: None),
                  apply=lambda calibration, index: applied.append(calibration))
    assert applied == [SyncCalibration.linear(300)]  # fournie : jamais réinterprétée comme une mesure


def test_track_level_sync_is_marked_user(tmp_path):
    from types import SimpleNamespace

    from core.jobs.source_sync import resolve_syncs

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    resolve_syncs({"sync_subtitles": "mirror"}, sources, {}, [({"sync": {"reference": 0, "offset_ms": 0}}, tracks[3])],
                  config=None, options=None, logger=SimpleNamespace(emit=lambda *a, **k: None),
                  apply=lambda *_a: None)
    assert tracks[3].sync_own == "user" and tracks[3].sync_calibration == SyncCalibration.linear(0).to_dict()


# ── Conteneur : session et job exact restaurés ─────────────────────────────────────────────────────────────

from tests.test_remux_sync_links import chain as chain  # noqa: E402  (fixture du panneau Conteneur)


@pytest.mark.parametrize("mode", ["container", "physical"])
def test_marked_own_sync_equal_to_source_survives_session_restore(chain, tmp_path, mode):
    """Piste propre à 0 ms dont la source est aussi à 0 ms : propre après restauration de la session (marqueur
    écrit), puis la source bouge sans elle."""
    from ui.panels.remux_panel.functions import workflow

    panel, _tracks, _logs = chain
    panel._output_edit.setText(str(tmp_path / "output.mkv"))
    config = panel.collect_config()
    config.sync_mode = mode
    audio = next(track for track in config.sources[1].tracks if track.is_audio)
    audio.sync_own, audio.sync_calibration = "user", SyncCalibration.linear(0).to_dict()
    workflow.restore(panel, config, [source.info for source in panel._source_files])
    restored = next(track for track in panel._track_table.current_tracks() if track.entry_id == audio.entry_id)
    assert restored.entry_id in panel._own_sync_entry_ids
    session = workflow._session_job(panel)
    payload = next(item for item in session["tracks"]
                   if item["selector"] == {"source": 1, "type": "audio", "id": restored.mkv_tid})
    assert payload["sync_own"] == "user" and payload["sync_calibration"] == SyncCalibration.linear(0).to_dict()
    workflow.restore(panel, panel.collect_config(), [source.info for source in panel._source_files],
                     session["_muxiveo_session"])
    restored = next(track for track in panel._track_table.current_tracks() if track.entry_id == audio.entry_id)
    panel._set_source_calibration(restored.file_id, SyncCalibration.linear(500))
    assert panel._track_calibration(restored) == SyncCalibration.linear(0)
    other = next(track for track in panel._track_table.current_tracks()
                 if track.file_id == restored.file_id and track.is_subtitle)
    assert panel._track_calibration(other) == SyncCalibration.linear(500)
    # Annulation de la synchro propre : marqueur retiré, la piste suit de nouveau sa source.
    panel._on_auto_sync_cancel_requested(restored)
    assert not next(track for track in panel.collect_config().sources[1].tracks
                    if track.entry_id == restored.entry_id).sync_own


def test_subtitle_edits_survive_the_session_document(chain, tmp_path):
    """Retouches d'une piste : écrites dans la session (JSON), relues à l'identique, gardées par le panneau restauré ;
    les autres pistes restent sans retouche."""
    import json

    from core.profiles.selectors import apply_track_spec
    from core.subtitles.cue_edits import CueEdits, CueGroup, CueKey, CueOrigin, CueResult
    from ui.panels.remux_panel.functions import workflow

    panel, _tracks, _logs = chain
    panel._output_edit.setText(str(tmp_path / "output.mkv"))
    config = panel.collect_config()
    subtitle = next(track for track in config.sources[1].tracks if track.is_subtitle)
    edits = CueEdits((CueGroup((CueOrigin(CueKey("bonjour", (1_000.0,)), 900.0),), (CueResult(0, 0, text="Salut"),)),))
    subtitle.subtitle_edits = edits
    workflow.restore(panel, config, [source.info for source in panel._source_files])
    session = json.loads(json.dumps(workflow._session_job(panel)))
    written = [item for item in session["tracks"] if "subtitle_edits" in item]
    assert [item["selector"]["id"] for item in written] == [subtitle.mkv_tid]
    config = panel.collect_config()
    reopened = next(track for track in config.sources[1].tracks if track.mkv_tid == subtitle.mkv_tid)
    reopened.subtitle_edits = None
    apply_track_spec(reopened, written[0])
    workflow.restore(panel, config, [source.info for source in panel._source_files], session["_muxiveo_session"])
    assert {track.entry_id: track.subtitle_edits for track in panel._track_table.current_tracks()
            if track.subtitle_edits} == {reopened.entry_id: edits}


def test_new_own_subtitle_at_zero_is_excluded_from_physical_mirror(tmp_path):
    from core.workflows.physical_sync import preparation_commands

    tracks = _donor()
    srt = tracks[1]
    srt.sync_own, srt.sync_calibration = "user", SyncCalibration.linear(0).to_dict()
    sources = _sources(tmp_path, tracks)
    config = RemuxConfig(sources, tmp_path / "out.mkv", [(1, 0), (1, 1)], sync_mode="physical",
                         sync_subtitles="mirror", sync_calibrations={"1": CUTS.to_dict()})
    prepared = {item.track.entry_id: applied
                for item, _path, _command, applied in preparation_commands(config, tmp_path, "ffmpeg")}
    assert prepared[tracks[0].entry_id].segments == CUTS.segments
    assert srt.entry_id not in prepared or prepared[srt.entry_id].segments == (SyncSegment(0, 0.0),)


# ── Relecture 1 : cible automatique, éligibilité, position miroir ─────────────────────────────────────────


def _resolve(tmp_path, tracks, spec, *, sync_mode="container", sync_subtitles="mirror", measured=CUTS):
    from types import SimpleNamespace

    from core.jobs import source_sync

    sources = _sources(tmp_path, tracks)
    job: dict = {"sync_mode": sync_mode, "sync_subtitles": sync_subtitles}
    applied: list = []

    def apply(calibration, index):
        applied.append(calibration)
        job["sync_mode"], job["sync_calibrations"] = (
            apply_measured_sync(calibration, sync_mode=job["sync_mode"], sources=sources, sync_subtitles=sync_subtitles,
                                sync_calibrations=job.get("sync_calibrations"), source_index=index)
            if isinstance(calibration, MeasuredSync) else
            apply_donor_calibration(calibration, sync_mode=job["sync_mode"], sources=sources,
                                    sync_subtitles=sync_subtitles, sync_calibrations=job.get("sync_calibrations"),
                                    source_index=index))

    original = source_sync.measure_pair
    source_sync.measure_pair = lambda *a, **k: copy.deepcopy(measured)
    try:
        source_sync.resolve_syncs(job, sources, {1: spec}, [], config=None, options=None,
                                  logger=SimpleNamespace(emit=lambda *a, **k: None), apply=apply)
    finally:
        source_sync.measure_pair = original
    return applied, job


def test_job_target_never_overwrites_a_user_sync(tmp_path):
    """Bloc `sync` d'un job, piste automatique ou sélecteur explicite : la cible garde sa synchro `user` (seule la
    cible du Synchro Studio est désignée)."""
    tracks = _donor()
    tracks[1].sync_own, tracks[1].sync_calibration, tracks[1].time_shift_ms = (
        "user", SyncCalibration.linear(765).to_dict(), 765)
    applied, _job = _resolve(tmp_path, tracks, {"reference": 0, "type": "subtitle"},
                             measured=SyncCalibration.linear(300))
    assert applied[0].measured_track is tracks[1] and not applied[0].designated
    assert tracks[1].time_shift_ms == 765 and tracks[3].time_shift_ms == 300
    applied, _job = _resolve(tmp_path, tracks, {"reference": 0, "type": "subtitle", "track": "s:0"},
                             measured=SyncCalibration.linear(300))
    assert applied[0].measured_track is tracks[1] and not applied[0].designated
    assert tracks[1].time_shift_ms == 765 and tracks[1].sync_own == "user"


def test_audio_measurement_reaches_apply_with_its_nature(tmp_path):
    tracks = _donor()
    applied, job = _resolve(tmp_path, tracks, {"reference": 0}, measured=SyncCalibration.linear(300))
    assert isinstance(applied[0], MeasuredSync) and applied[0].kind == "audio"
    assert [track.time_shift_ms for track in tracks] == [300, 300, 300, 300] and job["sync_mode"] == "container"


def test_automatic_subtitle_choice_skips_bitmaps_and_explicit_bitmap_is_diagnosed(tmp_path):
    from core.jobs.source_sync import measure_pair, pick_track

    pgs_first = [TrackEntry(2, "subtitle", "DVB", "", "fra", "Image", file_id="src1", orig_codec="dvb_subtitle"),
                 TrackEntry(1, "subtitle", "SUBRIP", "", "fra", "Texte", file_id="src1", orig_codec="subrip")]
    source = SourceInput(tmp_path / "d.mkv", 1, pgs_first)
    assert pick_track(source, None, kind="subtitle") is pgs_first[1]
    master = _sources(tmp_path, _donor())[0]
    with pytest.raises(JobError, match="image non pris en charge"):
        measure_pair(master, master.tracks[1], source, pgs_first[0], kind="subtitle", mode="auto", config=None,
                     options=None, logger=None)


def test_automatic_subtitle_choice_prefers_text_and_measures_an_explicit_pgs(tmp_path):
    """PGS et VobSub éligibles (lot B9) : le choix automatique prend le texte d'abord, un PGS désigné est mesuré ;
    la référence d'office suit la langue, puis la nature de la cible."""
    from core.jobs.source_sync import pick_track
    from core.workflows.sync_ownership import ensure_measurable, first_eligible_subtitle, reference_subtitle

    pgs = TrackEntry(2, "subtitle", "PGS", "", "fra", "Image", file_id="src1", orig_codec="hdmv_pgs_subtitle")
    srt = TrackEntry(1, "subtitle", "SUBRIP", "", "fra", "Texte", file_id="src1", orig_codec="subrip")
    source = SourceInput(tmp_path / "d.mkv", 1, [pgs, srt])
    assert pick_track(source, None, kind="subtitle") is srt
    assert first_eligible_subtitle([pgs]) is pgs
    ensure_measurable(pgs)  # aucun diagnostic
    vobsub = TrackEntry(3, "subtitle", "VOBSUB", "", "fra", "", file_id="src0", orig_codec="dvd_subtitle")
    english = TrackEntry(4, "subtitle", "PGS", "", "eng", "", file_id="src0", orig_codec="hdmv_pgs_subtitle")
    text = TrackEntry(5, "subtitle", "SUBRIP", "", "fra", "", file_id="src0", orig_codec="subrip")
    assert reference_subtitle([english, text, vobsub], pgs) is vobsub
    assert reference_subtitle([english, text, vobsub], srt) is text


def test_phase_a_job_reimported_recalibrates_a_protected_pgs_and_keeps_a_user_one(tmp_path):
    """Job exact de la phase A (PGS ``protected`` à +300 ms en décalage forcé, PGS ``user`` à 0 ms), exporté puis
    relu par le lecteur des pistes du job : le PGS protégé est recalé par la nouvelle mesure (synchro propre
    ``user``), le PGS ``user`` reste à 0 ms."""
    def pgs_tracks() -> list[TrackEntry]:
        return [TrackEntry(2, "subtitle", "PGS", "", "fra", "Image", file_id="src1", orig_codec="hdmv_pgs_subtitle"),
                TrackEntry(4, "subtitle", "PGS", "", "fra", "Image 2", file_id="src1",
                           orig_codec="hdmv_pgs_subtitle")]

    old = [*_donor()[:2], *pgs_tracks()]
    old[2].sync_own, old[2].time_shift_ms, old[2].sync_rewrite_mode = "protected", 300, "offset"
    old[2].sync_calibration = SyncCalibration.linear(300).to_dict()
    old[3].sync_own, old[3].sync_calibration = "user", SyncCalibration.linear(0).to_dict()
    config = RemuxConfig(_sources(tmp_path, old), tmp_path / "out.mkv", [(1, 0), (1, 1), (1, 2), (1, 4)],
                         sync_mode="container", sync_subtitles="mirror")
    job = remux_config_to_exact_job(config, identity_selectors=True)
    validate_job_contract(job, require_version=False)
    fresh = [*_donor()[:2], *pgs_tracks()]
    for track in fresh[2:]:
        payload = next(item for item in job["tracks"]
                       if item["selector"] == {"source": 1, "type": "subtitle", "id": track.mkv_tid})
        apply_track_spec(track, payload)
    protected, user = fresh[2:]
    assert protected.sync_own == "protected" and user.sync_own == "user"
    apply_measured_sync(MeasuredSync(CUTS, "subtitle", fresh[1]), sync_mode="container",
                        sources=_sources(tmp_path, fresh), sync_subtitles="mirror")
    assert protected.sync_own == "user" and SyncCalibration.from_dict(protected.sync_calibration) == CUTS
    assert protected.sync_rewrite_mode == ""  # décalage forcé de la protection levé avec elle
    assert user.sync_own == "user" and SyncCalibration.from_dict(user.sync_calibration) == SyncCalibration.linear(0)


def test_dynamic_sync_picks_eligible_subtitles(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from core.jobs import dynamic_sync

    seen: list = []
    monkeypatch.setattr(dynamic_sync, "measure_pair",
                        lambda ref, ref_track, target, target_track, **k: seen.append((ref_track, target_track)) or CUTS)
    master = [TrackEntry(0, "subtitle", "DVB", "", "fra", "", file_id="src0", orig_codec="dvb_subtitle"),
              TrackEntry(1, "subtitle", "SUBRIP", "", "fra", "", file_id="src0", orig_codec="subrip")]
    donor = [TrackEntry(0, "subtitle", "DVB", "", "fra", "", file_id="src1", orig_codec="dvb_subtitle"),
             TrackEntry(1, "subtitle", "ASS", "", "fra", "", file_id="src1", orig_codec="ass")]
    measured = dynamic_sync.perform_dynamic_sync(
        [SourceInput(tmp_path / "m.mkv", 0, master), SourceInput(tmp_path / "d.mkv", 1, donor)], [], None, None,
        SimpleNamespace(emit=lambda *a, **k: None))
    assert seen == [(master[1], donor[1])] and measured.measured_track is donor[1] and not measured.designated


def test_mirrored_pgs_is_recalibrated_by_a_subtitle_measurement(tmp_path):
    """Physique sans calibration de source : le PGS en miroir suit l'audio à +300 ms ; une mesure SRT à coupes le
    recale (synchro propre, étape native de la préparation), l'audio reste à sa place."""
    from core.workflows.physical_sync import PhysicalNativeStep, preparation_commands

    tracks = _donor(mirror_shift=300)
    tracks[2] = TrackEntry(2, "subtitle", "PGS", "", "fra", "Image", file_id="src1", orig_codec="hdmv_pgs_subtitle")
    sources = _sources(tmp_path, tracks)
    config = RemuxConfig(sources, tmp_path / "out.mkv", [(1, 0), (1, 1), (1, 2)], sync_mode="physical",
                         sync_subtitles="mirror")

    def pgs_preparation() -> tuple[int | None, object]:
        kept: dict = {}
        commands = preparation_commands(config, tmp_path, "ffmpeg", native=True, kept_offsets=kept)
        step = next((command for mapped, _out, command, _calibration in commands
                     if mapped.track is tracks[2]), None)
        return kept.get((1, tracks[2].entry_id)), step  # décalage conteneur natif, étape native

    assert pgs_preparation() == (300, None)
    apply_measured_sync(MeasuredSync(CUTS, "subtitle", tracks[1]), sync_mode="physical", sources=sources,
                        sync_subtitles="mirror")
    pgs = tracks[2]
    assert pgs.sync_own == "user" and SyncCalibration.from_dict(pgs.sync_calibration) == CUTS
    kept, step = pgs_preparation()
    assert kept is None and isinstance(step, PhysicalNativeStep) and step.calibration == CUTS
    assert tracks[0].time_shift_ms == 300


def test_hybrid_pair_with_profile_measures_once_after_filtering(tmp_path, monkeypatch):
    """Paire avec profil : aucune synchro du profil avant le filtrage ; la paire mesure seule (sous-titre éligible
    activé), les pistes sœurs n'héritent d'aucune mesure concurrente."""
    from types import SimpleNamespace

    from core.jobs.hybrid_pairs import HybridOptions, HybridSteps, prepare_pair
    from core.jobs.options import CommonOptions
    from core.workflows.hybrid import HybridPair

    master = [TrackEntry(0, "video", "HEVC", "", "und", "", file_id="src0"),
              TrackEntry(1, "audio", "EAC3", "5.1", "eng", "VO", file_id="src0"),
              TrackEntry(2, "subtitle", "SUBRIP", "", "eng", "Réf.", file_id="src0", orig_codec="subrip")]
    donor = [TrackEntry(0, "subtitle", "DVB", "", "fra", "Image", file_id="src1", orig_codec="dvb_subtitle"),
             TrackEntry(1, "subtitle", "SUBRIP", "", "eng", "EN", file_id="src1", orig_codec="subrip"),
             TrackEntry(2, "subtitle", "SUBRIP", "", "fra", "FR", file_id="src1", orig_codec="subrip"),
             TrackEntry(3, "subtitle", "SUBRIP", "", "spa", "ES", file_id="src1", orig_codec="subrip")]
    seen: dict = {}

    def build_profile(profile, **kwargs):
        seen["profile"], seen["options"] = profile, kwargs["options"]
        sources = [SourceInput(tmp_path / "m.mkv", 0, master), SourceInput(tmp_path / "d.mkv", 1, donor)]
        return RemuxConfig(sources, tmp_path / "o.mkv", [(0, 0), (0, 1), (1, 0), (1, 1), (1, 2), (1, 3)]), None

    measured: list = []
    monkeypatch.setattr("core.workflows.subtitle_sync_scan.SubtitleSyncScanner.measure",
                        fake_measure(lambda ref, ref_id, donor, target_id, **k: measured.append(target_id)
                                     or SyncCalibration.linear(700)))
    steps = HybridSteps(build=None, load_profile=lambda *_a: {"auto_sync": True, "sync": True, "rules": []},  # type: ignore[arg-type]
                        build_profile=build_profile, audio_scanner=None, run=None, preview=None)  # type: ignore[arg-type]
    options = HybridOptions(tmp_path, CommonOptions(auto_sync=True, sync_mode="container"), profile="p")
    pair = HybridPair(tmp_path / "m.mkv", tmp_path / "d.mkv", 1, 1)
    prepare_pair(pair, options, SimpleNamespace(tool_ffmpeg="ffmpeg", tool_ffprobe="ffprobe",  # type: ignore[arg-type]
                                                sync_cadence_auto_apply=True, sync_cadence_audio_method="auto"),
                 SimpleNamespace(emit=lambda *a, **k: None), steps)  # type: ignore[arg-type]
    assert "auto_sync" not in seen["profile"] and "sync" not in seen["profile"]
    assert not seen["options"].auto_sync and not seen["options"].calibration
    assert measured == [2]  # EN écarté (langue de la référence), PGS jamais choisi : FR
    assert [track.time_shift_ms for track in donor[2:]] == [700, 700]
    assert donor[2].sync_own == donor[3].sync_own == "user"


def test_container_zero_edit_and_protected_edit_are_user_provenance(chain, tmp_path):
    """Conteneur, sous-titres hors miroir : réglage à 0 ms → `user` exporté (calibration absente comprise) ; piste
    importée `protected` puis réglée à la main → `user`."""
    panel, tracks, _logs = chain
    panel._workflow_options["sync_subtitles"] = "none"
    panel._output_edit.setText(str(tmp_path / "output.mkv"))
    subtitle, other = tracks["B"][1], tracks["C"][1]
    other.sync_own, other.sync_calibration = "protected", SyncCalibration.linear(0).to_dict()
    panel._apply_track_only_sync(subtitle, tracks["A"][1], SyncCalibration.linear(0), "Synchro Studio", manual=True)
    panel._apply_track_only_sync(other, tracks["A"][1], SyncCalibration.linear(250), "Synchro Studio", manual=True)
    config = panel.collect_config()
    exported = {track.entry_id: track for source in config.sources for track in source.tracks}
    assert exported[subtitle.entry_id].sync_own == "user"
    assert exported[other.entry_id].sync_own == "user" and exported[other.entry_id].time_shift_ms == 250
    job = remux_config_to_exact_job(config, identity_selectors=True)
    payload = next(item for item in job["tracks"] if item["selector"] == {"source": 1, "type": "subtitle", "id": 2})
    assert payload["sync_own"] == "user" and payload["sync_calibration"] == SyncCalibration.linear(0).to_dict()
    # Marqueur et calibration écrits dès l'application (pas seulement reconstruits à l'export).
    assert subtitle.sync_own == "user" and subtitle.sync_calibration == SyncCalibration.linear(0).to_dict()
    # Synchro propre retirée : plus de marqueur.
    panel._release_track_sync(subtitle)
    assert not next(track for source in panel.collect_config().sources for track in source.tracks
                    if track.entry_id == subtitle.entry_id).sync_own


def test_given_offset_with_bitmap_only_reference_is_applied(tmp_path):
    """Calibration fournie (`offset_ms`) avec `type: subtitle` et un master dont le seul sous-titre est un PGS :
    aucune mesure, aucune piste lue, décalage appliqué (comme avant le lot)."""
    from types import SimpleNamespace

    from core.jobs.source_sync import resolve_syncs

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    sources[0].tracks[1] = TrackEntry(1, "subtitle", "DVB", "", "fra", "", file_id="src0",
                                      orig_codec="dvb_subtitle")
    applied: list = []
    resolve_syncs({"sync_subtitles": "mirror"}, sources, {1: {"reference": 0, "type": "subtitle", "offset_ms": 400}},
                  [], config=None, options=None, logger=SimpleNamespace(emit=lambda *a, **k: None),
                  apply=lambda calibration, index: applied.append(calibration))
    assert applied == [SyncCalibration.linear(400)]


def test_hybrid_pair_without_profile_builds_without_measuring(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from core.jobs.hybrid_pairs import HybridOptions, HybridSteps, prepare_pair
    from core.jobs.options import CommonOptions
    from core.workflows.hybrid import HybridPair

    seen: dict = {}
    master = [TrackEntry(1, "audio", "EAC3", "5.1", "eng", "VO", file_id="src0"),
              TrackEntry(2, "subtitle", "SUBRIP", "", "eng", "Réf.", file_id="src0", orig_codec="subrip")]
    donor = [TrackEntry(1, "subtitle", "SUBRIP", "", "fra", "FR", file_id="src1", orig_codec="subrip")]

    def build(job, config, options, logger):
        seen["options"] = options
        sources = [SourceInput(tmp_path / "m.mkv", 0, master), SourceInput(tmp_path / "d.mkv", 1, donor)]
        return RemuxConfig(sources, tmp_path / "o.mkv", [])

    monkeypatch.setattr("core.workflows.subtitle_sync_scan.SubtitleSyncScanner.measure",
                        fake_measure(SyncCalibration.linear(700)))
    steps = HybridSteps(build=build, load_profile=None, build_profile=None, audio_scanner=None,  # type: ignore[arg-type]
                        run=None, preview=None)  # type: ignore[arg-type]
    options = HybridOptions(tmp_path, CommonOptions(auto_sync=True, auto_sync_all=True, sync_mode="container"))
    prepare_pair(HybridPair(tmp_path / "m.mkv", tmp_path / "d.mkv", 1, 1), options,
                 SimpleNamespace(tool_ffmpeg="ffmpeg", tool_ffprobe="ffprobe",  # type: ignore[arg-type]
                                 sync_cadence_auto_apply=True, sync_cadence_audio_method="auto"),
                 SimpleNamespace(emit=lambda *a, **k: None), steps)  # type: ignore[arg-type]
    assert not seen["options"].auto_sync and not seen["options"].auto_sync_all and not seen["options"].calibration
    assert donor[0].time_shift_ms == 700 and donor[0].sync_own == "user"


# ── Relecture 3 ─────────────────────────────────────────────────────────────────────────────────────────


def test_protected_dvb_at_its_mirror_position_stays_preparable(tmp_path):
    """Physique, miroir, audio du donneur à +300 ms, calibration de source explicite à 0 : une mesure SRT à coupes
    protège le DVB à +300 ms (position du miroir) en décalage conteneur forcé ; la préparation physique ne tente plus
    de le réécrire."""
    from core.workflows.physical_sync import preparation_commands

    tracks = _donor(mirror_shift=300)
    sources = _sources(tmp_path, tracks)
    order = [(0, 0), (0, 1), (1, 0), (1, 1), (1, 2)]
    calibrations = {"1": SyncCalibration.linear(0).to_dict()}
    _mode, calibrations = apply_measured_sync(
        MeasuredSync(CUTS, "subtitle", tracks[1]), sync_mode="physical", sources=sources, sync_subtitles="mirror",
        sync_calibrations=calibrations, track_order=lambda: order)
    dvb = tracks[2]
    assert dvb.sync_own == "protected" and dvb.sync_rewrite_mode == "offset"
    assert SyncCalibration.from_dict(dvb.sync_calibration) == SyncCalibration.linear(300) and dvb.time_shift_ms == 300
    config = RemuxConfig(sources, tmp_path / "out.mkv", order, sync_mode="physical", sync_subtitles="mirror",
                         sync_calibrations=calibrations)
    prepared = [mapped.track for mapped, *_rest in preparation_commands(config, tmp_path, "ffmpeg")]
    assert dvb not in prepared and tracks[1] in prepared


@pytest.mark.parametrize(("case", "expected"), [("forced_offset", 0), ("audio_unmapped", 0)])
def test_protected_bitmap_keeps_the_position_the_preparation_gives(tmp_path, case, expected):
    """Physique, miroir, audio du donneur à +300 ms : la position conservée d'un sous-titre image non éligible protégé
    est celle que la préparation physique lui donne (mode « offset » → aucun miroir ; audio absent de la sortie →
    aucun miroir), jamais une règle réimplémentée."""
    from core.workflows.physical_sync import preparation_commands

    tracks = _donor(mirror_shift=300)
    sources = _sources(tmp_path, tracks)
    order = [(0, 0), (0, 1), (1, 0), (1, 1), (1, 2)]
    calibrations: dict = {}
    if case == "forced_offset":
        tracks[2].sync_rewrite_mode = "offset"
    else:
        order = [(0, 0), (0, 1), (1, 1), (1, 2)]
    config = RemuxConfig(sources, tmp_path / "out.mkv", order, sync_mode="physical", sync_subtitles="mirror",
                         sync_calibrations=calibrations)

    def pgs_offset() -> int:
        kept: dict = {}
        preparation_commands(config, tmp_path, "ffmpeg", native=True, kept_offsets=kept)
        return kept.get((1, tracks[2].entry_id), 0)

    assert pgs_offset() == expected
    _mode, config.sync_calibrations = apply_measured_sync(
        MeasuredSync(CUTS, "subtitle", tracks[1]), sync_mode="physical", sources=sources, sync_subtitles="mirror",
        sync_calibrations=calibrations, track_order=lambda: order)
    pgs = tracks[2]
    assert pgs.sync_own == "protected" and SyncCalibration.from_dict(pgs.sync_calibration) == SyncCalibration.linear(
        expected)
    assert pgs_offset() == expected and tracks[0].time_shift_ms == 300


def test_track_level_measurement_never_replaces_a_user_sync(tmp_path):
    """`tracks[].sync` mesuré sur une piste à synchro `user` : conservée, aucune mesure ; calibration fournie :
    appliquée."""
    from types import SimpleNamespace

    from core.jobs import source_sync

    tracks = _donor()
    tracks[1].sync_own, tracks[1].sync_calibration, tracks[1].time_shift_ms = (
        "user", SyncCalibration.linear(765).to_dict(), 765)
    sources = _sources(tmp_path, tracks)
    lines: list = []
    original = source_sync.measure_pair
    source_sync.measure_pair = lambda *a, **k: pytest.fail("aucune mesure attendue")
    try:
        source_sync.resolve_syncs({"sync_subtitles": "mirror"}, sources, {},
                                  [({"sync": {"reference": 0, "type": "subtitle"}}, tracks[1])], config=None,
                                  options=None, logger=SimpleNamespace(emit=lambda *a, **k: lines.append(a)),
                                  apply=lambda *_a: None)
    finally:
        source_sync.measure_pair = original
    assert tracks[1].time_shift_ms == 765 and tracks[1].sync_own == "user"
    assert any(level == "warning" and "conservée" in message for level, message in lines)
    source_sync.resolve_syncs({"sync_subtitles": "mirror"}, sources, {},
                              [({"sync": {"reference": 0, "offset_ms": 300}}, tracks[1])], config=None, options=None,
                              logger=SimpleNamespace(emit=lambda *a, **k: None), apply=lambda *_a: None)
    assert tracks[1].time_shift_ms == 300


def test_source_measurement_never_blocks_a_track_level_sync_of_the_same_job(tmp_path, monkeypatch):
    """`sources[1].sync` (mesure sur un sous-titre : SRT marqués `user`) puis `tracks[].sync` sur l'un d'eux : la
    mesure de piste s'applique (priorité de `tracks[].sync`)."""
    from types import SimpleNamespace

    from core.jobs import source_sync

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    results = iter([SyncCalibration.linear(300), SyncCalibration.linear(700)])
    monkeypatch.setattr(source_sync, "measure_pair", lambda *a, **k: next(results))
    job: dict = {"sync_mode": "container", "sync_subtitles": "mirror"}

    def apply(calibration, index):
        job["sync_mode"], job["sync_calibrations"] = apply_measured_sync(
            calibration, sync_mode=job["sync_mode"], sources=sources, sync_subtitles="mirror",
            sync_calibrations=job.get("sync_calibrations"), source_index=index)

    source_sync.resolve_syncs(job, sources, {1: {"reference": 0, "type": "subtitle"}},
                              [({"sync": {"reference": 0, "type": "subtitle"}}, tracks[3])], config=None,
                              options=None, logger=SimpleNamespace(emit=lambda *a, **k: None), apply=apply)
    assert tracks[1].time_shift_ms == 300 and tracks[3].time_shift_ms == 700


def test_job_reference_position_includes_the_physical_mirror(tmp_path, monkeypatch):
    """Physique, miroir : audio du master à +300 ms, son SRT (référence, sans calibration) sorti à +300 ms ; mesure
    0 ms entre deux SRT identiques → SRT donneur à +300 ms."""
    from types import SimpleNamespace

    from core.jobs import source_sync

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    sources[0].tracks[0].time_shift_ms = 300
    monkeypatch.setattr(source_sync, "measure_pair", lambda *a, **k: SyncCalibration.linear(0))
    job: dict = {"sync_mode": "physical", "sync_subtitles": "mirror"}

    def apply(calibration, index):
        job["sync_mode"], job["sync_calibrations"] = apply_measured_sync(
            calibration, sync_mode=job["sync_mode"], sources=sources, sync_subtitles="mirror",
            sync_calibrations=job.get("sync_calibrations"), source_index=index)

    source_sync.resolve_syncs(job, sources, {1: {"reference": 0, "type": "subtitle"}}, [], config=None,
                              options=None, logger=SimpleNamespace(emit=lambda *a, **k: None), apply=apply)
    assert tracks[1].time_shift_ms == 300 and tracks[1].sync_own == "user"


def test_auto_sync_marks_never_block_a_track_level_sync(tmp_path, monkeypatch):
    """`--auto-sync` (mesure sur un sous-titre, SRT marqué `user` avant `resolve_syncs`) puis `tracks[].sync` sur ce
    SRT : la mesure de piste s'applique (seules les synchros `user` reçues avec le job la bloquent)."""
    from types import SimpleNamespace

    from core.jobs import source_sync

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    received = {id(track) for source in sources for track in source.tracks if track.sync_own == "user"}
    apply_measured_sync(MeasuredSync(SyncCalibration.linear(300), "subtitle", tracks[1]), sync_mode="container",
                        sources=sources, sync_subtitles="mirror")
    assert tracks[1].sync_own == "user"
    monkeypatch.setattr(source_sync, "measure_pair", lambda *a, **k: SyncCalibration.linear(700))
    source_sync.resolve_syncs({"sync_mode": "container", "sync_subtitles": "mirror"}, sources, {},
                              [({"sync": {"reference": 0, "type": "subtitle"}}, tracks[1])], config=None,
                              options=None, logger=SimpleNamespace(emit=lambda *a, **k: None),
                              apply=lambda *_a: None, user_synced=received)
    assert tracks[1].time_shift_ms == 700


# ── Relecture 7 ─────────────────────────────────────────────────────────────────────────────────────────


def test_track_sync_of_a_mirror_feeding_audio_resolved_before_the_subtitle_reference(tmp_path, monkeypatch):
    """Physique, miroir : le SRT du master suit son audio (+300 ms) ; `tracks[].sync` sur cet audio (qui devient
    propre) est résolu **avant** la mesure du donneur calée sur ce SRT : celle-ci lit la position finale."""
    from types import SimpleNamespace

    from core.jobs import source_sync

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_audio = sources[0].tracks[0]
    master_audio.time_shift_ms = 300
    other = [TrackEntry(0, "audio", "EAC3", "5.1", "eng", "VO", file_id="src2")]
    sources.append(SourceInput(tmp_path / "other.mkv", 2, other))
    monkeypatch.setattr(source_sync, "measure_pair", lambda *a, **k: SyncCalibration.linear(0))
    job: dict = {"sync_mode": "physical", "sync_subtitles": "mirror"}

    def apply(calibration, index):
        job["sync_mode"], job["sync_calibrations"] = apply_measured_sync(
            calibration, sync_mode=job["sync_mode"], sources=sources, sync_subtitles="mirror",
            sync_calibrations=job.get("sync_calibrations"), source_index=index)

    source_sync.resolve_syncs(job, sources, {1: {"reference": 0, "type": "subtitle"}},
                              [({"sync": {"reference": 2, "offset_ms": 0}}, master_audio)], config=None, options=None,
                              logger=SimpleNamespace(emit=lambda *a, **k: None), apply=apply)
    from core.workflows.remux_models import RemuxConfig
    from core.workflows.sync_ownership import output_position, position_config

    config = position_config(RemuxConfig(sources, tmp_path / "o.mkv", [], sync_mode="physical",
                                         sync_subtitles="mirror", sync_calibrations=job.get("sync_calibrations") or {}))
    assert output_position(config, sources[0].tracks[1], 0) == output_position(config, tracks[1], 1)


@pytest.mark.parametrize("kind", ["subtitle", "audio"])
def test_auto_sync_measurement_composed_with_the_reference_position(tmp_path, kind):
    """`--auto-sync` / profil : mesure relative à la référence brute, composée avec sa position de sortie."""
    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    reference = sources[0].tracks[1 if kind == "subtitle" else 0]
    reference.sync_own, reference.sync_calibration, reference.time_shift_ms = (
        "user", SyncCalibration.linear(300).to_dict(), 300)
    target = tracks[1 if kind == "subtitle" else 0]
    apply_measured_sync(MeasuredSync(SyncCalibration.linear(0), kind, target, reference_track=reference),
                        sync_mode="container", sources=sources, sync_subtitles="mirror")
    assert target.time_shift_ms == 300


def test_auto_sync_all_with_a_subtitle_reference_measures_a_subtitle(tmp_path, monkeypatch):
    """Master sans audio (référence = SRT), donneur audio + SRT : la cible automatique est le SRT, jamais l'audio."""
    from types import SimpleNamespace

    from core.jobs import source_sync

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    sources[0].tracks[:] = [sources[0].tracks[1]]
    seen: list = []
    monkeypatch.setattr(source_sync, "measure_pair",
                        lambda ref, ref_track, target, target_track, **k: seen.append(target_track)
                        or SyncCalibration.linear(0))
    source_sync.resolve_syncs({"sync_mode": "container", "sync_subtitles": "mirror"}, sources, {1: {"reference": 0}},
                              [], config=None, options=None, logger=SimpleNamespace(emit=lambda *a, **k: None),
                              apply=lambda *_a: None)
    assert seen == [tracks[1]]


# ── Relecture 8 ─────────────────────────────────────────────────────────────────────────────────────────


def test_mirror_dependency_only_for_a_reference_placed_by_the_mirror(tmp_path, monkeypatch):
    """Physique, miroir : SRT du master `user` (+300 ms, hors miroir) ; donneur calé sur lui, audio du master calé
    sur le SRT donneur : aucune boucle (le SRT du master ne dépend pas de cet audio)."""
    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_audio, master_srt = sources[0].tracks
    master_srt.sync_own, master_srt.sync_calibration, master_srt.time_shift_ms = (
        "user", SyncCalibration.linear(300).to_dict(), 300)
    at = _resolve_physical(monkeypatch, sources, {1: {"reference": 0, "type": "subtitle"}},
                           [({"sync": {"reference": 1, "type": "subtitle"}}, master_audio)])
    assert at(master_srt) == at(tracks[1]) == at(master_audio) == 300


def test_auto_sync_reads_its_reference_after_the_track_syncs_placing_it(tmp_path):
    """`--auto-sync` (mesure 0 ms entre deux SRT) et `tracks[].sync` plaçant le SRT du master à +300 ms : la mesure
    automatique est appliquée après, face à la position finale (donneur à +300 ms)."""
    from types import SimpleNamespace

    from core.jobs import source_sync

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_audio, master_srt = sources[0].tracks
    job: dict = {"sync_mode": "container", "sync_subtitles": "mirror"}

    def apply(calibration, index):
        job["sync_mode"], job["sync_calibrations"] = apply_measured_sync(
            calibration, sync_mode=job["sync_mode"], sources=sources, sync_subtitles="mirror",
            sync_calibrations=job.get("sync_calibrations"), source_index=index)

    measured = MeasuredSync(SyncCalibration.linear(0), "subtitle", tracks[1], reference_track=master_srt)
    source_sync.resolve_syncs(job, sources, {}, [({"sync": {"reference": 0, "offset_ms": 300}}, master_srt)],
                              config=None, options=None, logger=SimpleNamespace(emit=lambda *a, **k: None),
                              apply=apply, premeasured={1: measured})
    assert master_srt.time_shift_ms == 300 and tracks[1].time_shift_ms == 300


def test_hybrid_matrix_composes_with_the_reference_position(tmp_path, monkeypatch):
    """Matrice : SRT du master placé à +300 ms (profil, synchro propre) ; mesure 40 ms entre SRT → donneur à
    +340 ms (axe de sortie)."""
    from tests.test_hybrid_sync_unavailable import _VIDEO, _prepare

    master_srt = TrackEntry(1, "subtitle", "SUBRIP", "", "fra", "", file_id="src0", orig_codec="subrip")
    master_srt.sync_own, master_srt.sync_calibration, master_srt.time_shift_ms = (
        "user", SyncCalibration.linear(300).to_dict(), 300)
    donor = [TrackEntry(0, "subtitle", "SUBRIP", "", "fra", "", file_id="src1", orig_codec="subrip")]
    config, _primary = _prepare(tmp_path, monkeypatch, [_VIDEO, master_srt], [donor])
    srt = config.sources[1].tracks[0]
    assert srt.sync_own == "user" and srt.time_shift_ms == 340


def test_hybrid_pair_composes_with_the_reference_position(tmp_path, monkeypatch):
    """Paire : SRT du master placé à +300 ms (synchro propre) ; mesure 700 ms entre SRT → donneur à +1 000 ms."""
    from types import SimpleNamespace

    from core.jobs.hybrid_pairs import HybridOptions, HybridSteps, prepare_pair
    from core.jobs.options import CommonOptions
    from core.workflows.hybrid import HybridPair

    master_srt = TrackEntry(2, "subtitle", "SUBRIP", "", "eng", "Réf.", file_id="src0", orig_codec="subrip")
    master_srt.sync_own, master_srt.sync_calibration, master_srt.time_shift_ms = (
        "user", SyncCalibration.linear(300).to_dict(), 300)
    master = [TrackEntry(1, "audio", "EAC3", "5.1", "eng", "VO", file_id="src0"), master_srt]
    donor = [TrackEntry(1, "subtitle", "SUBRIP", "", "fra", "FR", file_id="src1", orig_codec="subrip")]

    def build(job, config, options, logger):
        sources = [SourceInput(tmp_path / "m.mkv", 0, master), SourceInput(tmp_path / "d.mkv", 1, donor)]
        return RemuxConfig(sources, tmp_path / "o.mkv", [])

    monkeypatch.setattr("core.workflows.subtitle_sync_scan.SubtitleSyncScanner.measure",
                        fake_measure(SyncCalibration.linear(700)))
    steps = HybridSteps(build=build, load_profile=None, build_profile=None, audio_scanner=None,  # type: ignore[arg-type]
                        run=None, preview=None)  # type: ignore[arg-type]
    options = HybridOptions(tmp_path, CommonOptions(auto_sync=True, sync_mode="container"))
    prepare_pair(HybridPair(tmp_path / "m.mkv", tmp_path / "d.mkv", 1, 1), options,
                 SimpleNamespace(tool_ffmpeg="ffmpeg", tool_ffprobe="ffprobe",  # type: ignore[arg-type]
                                 sync_cadence_auto_apply=True, sync_cadence_audio_method="auto"),
                 SimpleNamespace(emit=lambda *a, **k: None), steps)  # type: ignore[arg-type]
    assert donor[0].time_shift_ms == 1000 and donor[0].sync_own == "user"


# ── Relecture 9 ─────────────────────────────────────────────────────────────────────────────────────────


def test_auto_sync_on_a_subtitle_never_makes_the_reference_audio_depend_on_it(tmp_path):
    """Master sans audio : `tracks[].sync` place son SRT à +300 ms face au FLAC du donneur ; `--auto-sync` mesure le
    SRT donneur sur ce SRT. La mesure ne déplace que les sous-titres du donneur : aucune boucle, FLAC en place."""
    from types import SimpleNamespace

    from core.jobs import source_sync

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_srt = sources[0].tracks[1]
    sources[0].tracks[:] = [master_srt]
    job: dict = {"sync_mode": "container", "sync_subtitles": "mirror"}

    def apply(calibration, index):
        job["sync_mode"], job["sync_calibrations"] = apply_measured_sync(
            calibration, sync_mode=job["sync_mode"], sources=sources, sync_subtitles="mirror",
            sync_calibrations=job.get("sync_calibrations"), source_index=index)

    measured = MeasuredSync(SyncCalibration.linear(0), "subtitle", tracks[1], reference_track=master_srt)
    pairs = [({"sync": {"reference": 1, "offset_ms": 300}}, master_srt)]
    nodes = source_sync._sync_nodes(sources, {}, pairs, {1: measured})
    assert source_sync.sync_order(nodes, sources) == ["t0", "s1"]
    source_sync.resolve_syncs(job, sources, {}, pairs, config=None, options=None,
                              logger=SimpleNamespace(emit=lambda *a, **k: None), apply=apply,
                              premeasured={1: measured})
    assert master_srt.time_shift_ms == 300 and tracks[1].time_shift_ms == 300
    assert tracks[0].time_shift_ms == 0


def test_offset_mode_reference_never_follows_the_mirror(tmp_path, monkeypatch):
    """Physique, miroir : SRT du master sans marqueur à 0 ms en mode « offset » (non préparé, hors miroir), audio du
    master à +300 ms ; donneur calé sur lui, audio du master calé sur le SRT donneur : aucune boucle."""
    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_audio, master_srt = sources[0].tracks
    master_srt.sync_rewrite_mode = "offset"
    master_audio.time_shift_ms = 300
    at = _resolve_physical(monkeypatch, sources, {1: {"reference": 0, "type": "subtitle"}},
                           [({"sync": {"reference": 1, "type": "subtitle"}}, master_audio)])
    assert at(master_srt) == at(tracks[1]) == at(master_audio) == 0


def test_negligible_threshold_applies_to_the_measured_gap(tmp_path, monkeypatch):
    """Référence placée à +4 ms, écart mesuré nul : la cible suit sa référence (+4 ms), jamais ramenée à zéro."""
    from types import SimpleNamespace

    from core.jobs import source_sync

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_srt = sources[0].tracks[1]
    master_srt.sync_own, master_srt.sync_calibration, master_srt.time_shift_ms = (
        "user", SyncCalibration.linear(4).to_dict(), 4)
    monkeypatch.setattr(source_sync, "measure_pair", lambda *a, **k: SyncCalibration.linear(2))
    job: dict = {"sync_mode": "container", "sync_subtitles": "mirror"}

    def apply(calibration, index):
        job["sync_mode"], job["sync_calibrations"] = apply_measured_sync(
            calibration, sync_mode=job["sync_mode"], sources=sources, sync_subtitles="mirror",
            sync_calibrations=job.get("sync_calibrations"), source_index=index)

    source_sync.resolve_syncs(job, sources, {1: {"reference": 0, "type": "subtitle"}}, [], config=None,
                              options=None, logger=SimpleNamespace(emit=lambda *a, **k: None), apply=apply)
    assert tracks[1].time_shift_ms == 4


# ── Relecture 10 ────────────────────────────────────────────────────────────────────────────────────────


def test_source_sync_never_depends_on_a_user_reference_it_keeps(tmp_path):
    """SRT du master calé sur le SRT donneur déjà `user` ; mesure de source du donneur calée sur le SRT du master :
    la mesure garde le SRT protégé en place, aucune boucle."""
    from core.jobs import source_sync

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    tracks[1].sync_own, tracks[1].sync_calibration, tracks[1].time_shift_ms = (
        "user", SyncCalibration.linear(200).to_dict(), 200)
    nodes = source_sync._sync_nodes(
        sources, {1: {"reference": 0, "type": "subtitle"}},
        [({"sync": {"reference": 1, "reference_track": 1, "type": "subtitle"}}, sources[0].tracks[1])])
    assert source_sync.sync_order(nodes, sources) == ["t0", "s1"]


def test_mirror_dependency_ignores_audio_outside_the_output(tmp_path, monkeypatch):
    """Physique, miroir : SRT donneur calé sur le SRT du master, audio du master (hors sortie, +300 ms) calé sur le
    SRT donneur : seul un audio muxé alimente le miroir, aucune boucle."""
    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_audio, master_srt = sources[0].tracks
    master_audio.time_shift_ms = 300
    order = [(0, master_srt.mkv_tid, master_srt.entry_id), (1, tracks[0].mkv_tid, tracks[0].entry_id),
             (1, tracks[1].mkv_tid, tracks[1].entry_id)]
    at = _resolve_physical(monkeypatch, sources, {1: {"reference": 0, "type": "subtitle"}},
                           [({"sync": {"reference": 1, "type": "subtitle"}}, master_audio)], order=order)
    assert at(master_srt) == at(tracks[1]) == 0


def test_provided_small_offset_composed_with_the_reference(tmp_path):
    """Calibration fournie : référence à +300 ms, `offset_ms: 4` → donneur à +304 ms (seuil sur la position)."""
    from types import SimpleNamespace

    from core.jobs import source_sync

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_audio = sources[0].tracks[0]
    master_audio.sync_own, master_audio.sync_calibration, master_audio.time_shift_ms = (
        "user", SyncCalibration.linear(300).to_dict(), 300)
    applied: list = []
    source_sync.resolve_syncs({"sync_mode": "container", "sync_subtitles": "mirror"}, sources,
                              {1: {"reference": 0, "offset_ms": 4}}, [], config=None, options=None,
                              logger=SimpleNamespace(emit=lambda *a, **k: None),
                              apply=lambda calibration, index: applied.append(calibration))
    assert [round(c.segments[0].shift_ms) for c in applied] == [304]


# ── Relecture 11 ────────────────────────────────────────────────────────────────────────────────────────


def test_ignored_track_measurement_never_enters_the_graph(tmp_path, monkeypatch):
    """SRT du master `user` (+200 ms) avec un `tracks[].sync` mesuré sur le SRT donneur, et `sources[1].sync` calé
    sur le SRT du master : la mesure du master est ignorée (aucune boucle), le donneur suit le master."""
    from types import SimpleNamespace

    from core.jobs import source_sync

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_srt = sources[0].tracks[1]
    master_srt.sync_own, master_srt.sync_calibration, master_srt.time_shift_ms = (
        "user", SyncCalibration.linear(200).to_dict(), 200)
    monkeypatch.setattr(source_sync, "measure_pair", lambda *a, **k: SyncCalibration.linear(100))
    job: dict = {"sync_mode": "container", "sync_subtitles": "mirror"}
    source_sync.resolve_syncs(job, sources, {1: {"reference": 0, "type": "subtitle"}},
                              [({"sync": {"reference": 1, "type": "subtitle"}}, master_srt)], config=None,
                              options=None, logger=SimpleNamespace(emit=lambda *a, **k: None),
                              apply=_job_apply(job, sources))
    assert master_srt.time_shift_ms == 200 and tracks[1].time_shift_ms == 300


@pytest.mark.parametrize("case", ["audio_user", "reference_outside"])
def test_mirror_dependency_only_for_audio_feeding_an_output_reference(tmp_path, monkeypatch, case):
    """Physique, miroir : audio du master déjà `user` (hors miroir), ou SRT de référence hors sortie : la synchro
    de cet audio calée sur le SRT donneur ne crée aucune boucle."""
    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_audio, master_srt = sources[0].tracks
    order = None
    if case == "audio_user":
        master_audio.sync_own, master_audio.sync_calibration, master_audio.time_shift_ms = (
            "user", SyncCalibration.linear(300).to_dict(), 300)
    else:
        order = [(0, master_audio.mkv_tid, master_audio.entry_id), (1, tracks[1].mkv_tid, tracks[1].entry_id)]
    at = _resolve_physical(monkeypatch, sources, {1: {"reference": 0, "type": "subtitle"}},
                           [({"sync": {"reference": 1, "type": "subtitle", "offset_ms": 50}}, master_audio)],
                           order=order)
    assert at(master_audio) == at(tracks[1]) + 50


def test_late_switch_to_physical_replays_the_reference_positions(tmp_path, monkeypatch):
    """Conteneur : SRT du master à 0 ms, son audio à +300 ms ; donneur 1 mesuré à +100 ms du SRT du master, puis la
    cadence fournie au donneur 2 fait passer le job en physique (le SRT du master prend le miroir, +300 ms) : le
    donneur 1 est recomposé à +400 ms, sans nouvelle mesure."""
    from dataclasses import replace
    from types import SimpleNamespace

    from core.jobs import source_sync
    from core.workflows.cadence import detect_cadence_from_metadata
    from core.workflows.sync_ownership import output_position, position_config

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    sources[0].tracks[0].time_shift_ms = 300
    other = [TrackEntry(0, "audio", "EAC3", "5.1", "deu", "DE", file_id="src2")]
    sources.append(SourceInput(tmp_path / "other.mkv", 2, other))
    measures: list = []
    monkeypatch.setattr(source_sync, "measure_pair",
                        lambda *a, **k: measures.append(1) or SyncCalibration.linear(100))
    cadence = replace(SyncCalibration.linear(0), cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"))
    job: dict = {"sync_mode": "container", "sync_subtitles": "mirror"}
    messages: list[str] = []
    source_sync.resolve_syncs(job, sources, {1: {"reference": 0, "type": "subtitle"},
                                             2: {"reference": 0, "calibration": cadence.to_dict()}}, [],
                              config=None, options=None,
                              logger=SimpleNamespace(emit=lambda level, message, *a, **k: messages.append(message)),
                              apply=_job_apply(job, sources))
    donor_lines = [message for message in messages if "sous-titres de donor.mkv" in message]
    assert donor_lines and all("+400 ms" in message for message in donor_lines)
    assert job["sync_mode"] == "physical" and len(measures) == 1
    config = position_config(RemuxConfig(sources, tmp_path / "o.mkv", [], sync_mode="physical",
                                         sync_subtitles="mirror", sync_calibrations=job["sync_calibrations"]))
    assert output_position(config, sources[0].tracks[1], 0).segments[0].shift_ms == 300
    assert output_position(config, tracks[1], 1).segments[0].shift_ms == 400


# ── Relecture 12 ────────────────────────────────────────────────────────────────────────────────────────


def test_reference_fixed_by_its_source_calibration_never_waits_for_the_mirror(tmp_path, monkeypatch):
    """Physique : calibration de source du master à +500 ms (SRT placé par elle, pas par le miroir) ; SRT donneur
    calé sur lui, audio du master calé sur le SRT donneur : aucune boucle."""
    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_audio, master_srt = sources[0].tracks
    at = _resolve_physical(monkeypatch, sources, {1: {"reference": 0, "type": "subtitle"}},
                           [({"sync": {"reference": 1, "type": "subtitle"}}, master_audio)],
                           calibrations={"0": SyncCalibration.linear(500)})
    assert at(master_srt) == at(tracks[1]) == at(master_audio) == 500


def test_mirror_left_by_a_track_sync_is_resolved_to_a_fixed_point(tmp_path, monkeypatch):
    """Physique : SRT du master à calibration historique 0 ms (celle de sa source) en miroir de son audio
    (+300 ms) ; donneur mesuré à +100 ms du SRT du master, audio du master calé sur le SRT donneur (devient propre,
    quitte le miroir : SRT du master à 0 ms) → donneur à +100 ms, audio à +100 ms."""
    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_audio, master_srt = sources[0].tracks
    master_audio.time_shift_ms = 300
    master_srt.sync_calibration = SyncCalibration.linear(0).to_dict()
    at = _resolve_physical(monkeypatch, sources, {1: {"reference": 0, "type": "subtitle"}},
                           [({"sync": {"reference": 1, "reference_track": 1, "offset_ms": 0}}, master_audio)],
                           measure=100, calibrations={"0": SyncCalibration.linear(0)})
    assert at(master_srt) == 0 and at(tracks[1]) == 100 and at(master_audio) == 100


def test_ignored_track_measurement_never_looks_for_a_reference(tmp_path, monkeypatch):
    """SRT du master `user` avec un bloc de mesure calé sur un donneur qui n'a qu'un PGS : bloc ignoré avant toute
    recherche de référence, aucune erreur."""
    from types import SimpleNamespace

    from core.jobs import source_sync

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    sources[1].tracks[:] = [tracks[2]]  # PGS seul
    master_srt = sources[0].tracks[1]
    master_srt.sync_own, master_srt.sync_calibration, master_srt.time_shift_ms = (
        "user", SyncCalibration.linear(200).to_dict(), 200)
    job: dict = {"sync_mode": "container", "sync_subtitles": "mirror"}
    source_sync.resolve_syncs(job, sources, {}, [({"sync": {"reference": 1, "type": "subtitle"}}, master_srt)],
                              config=None, options=None, logger=SimpleNamespace(emit=lambda *a, **k: None),
                              apply=_job_apply(job, sources))
    assert master_srt.time_shift_ms == 200


# ── Relecture 13 ────────────────────────────────────────────────────────────────────────────────────────


def _third_source(tmp_path, sources, index=2):
    track = TrackEntry(0, "audio", "EAC3", "5.1", "deu", "DE", file_id=f"src{index}")
    sources.append(SourceInput(tmp_path / f"other{index}.mkv", index, [track]))
    return track


def test_track_sync_equal_to_a_replayed_source_measurement_is_kept(tmp_path, monkeypatch):
    """Physique : mesure de source du donneur (+100 ms du SRT du master, en miroir de son audio à +300 ms) et bloc
    de piste fixant le SRT donneur à +400 ms face à une autre source ; l'audio du master devient propre (quitte le
    miroir) : la mesure est recomposée (+100 ms pour l'ASS), le SRT donneur garde son bloc (+400 ms)."""
    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_audio, master_srt = sources[0].tracks
    master_audio.time_shift_ms = 300
    _third_source(tmp_path, sources)
    at = _resolve_physical(monkeypatch, sources, {1: {"reference": 0, "type": "subtitle"}},
                           [({"sync": {"reference": 2, "offset_ms": 400}}, tracks[1]),
                            ({"sync": {"reference": 2, "offset_ms": 0}}, master_audio)], measure=100)
    assert at(master_srt) == 0 and at(tracks[1]) == 400 and at(tracks[3]) == 100


def test_sync_moving_its_own_reference_reaches_the_final_position(tmp_path, monkeypatch):
    """Physique : SRT du master en miroir de son audio (+300 ms) ; l'audio calé à +50 ms de ce SRT devient propre
    (le SRT revient à 0 ms) : audio à +50 ms de la position finale du SRT."""
    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_audio, master_srt = sources[0].tracks
    master_audio.time_shift_ms = 300
    at = _resolve_physical(monkeypatch, sources, {},
                           [({"sync": {"reference": 0, "reference_track": 1, "offset_ms": 50}}, master_audio)])
    assert at(master_srt) == 0 and at(master_audio) == 50


def test_independent_syncs_first_so_a_cadence_switches_to_physical_early(tmp_path, monkeypatch):
    """Conteneur : s1 (coupes) dépend de s2 ; s3 (cadence) impose le physique : ordre s2, s3, s1, accepté."""
    from dataclasses import replace
    from types import SimpleNamespace

    from core.jobs import source_sync
    from core.workflows.cadence import detect_cadence_from_metadata

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    _third_source(tmp_path, sources, 2)
    _third_source(tmp_path, sources, 3)
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, 500)))
    cadence = replace(SyncCalibration.linear(0), cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"))
    specs = {1: {"reference": 2, "calibration": cuts.to_dict()}, 2: {"reference": 0, "offset_ms": 10},
             3: {"reference": 0, "calibration": cadence.to_dict()}}
    assert source_sync.sync_order(source_sync._sync_nodes(sources, specs, []), sources) == ["s2", "s3", "s1"]
    job: dict = {"sync_mode": "container", "sync_subtitles": "mirror"}
    source_sync.resolve_syncs(job, sources, specs, [], config=None, options=None,
                              logger=SimpleNamespace(emit=lambda *a, **k: None), apply=_job_apply(job, sources))
    assert job["sync_mode"] == "physical" and set(job["sync_calibrations"]) == {"1", "2", "3"}


def test_historic_track_calibration_never_moved_by_its_source_sync(tmp_path, monkeypatch):
    """Physique : SRT du master à calibration de piste historique +500 ms (sans marqueur, prime au muxage) ; donneur
    calé sur ce SRT, master calé sur l'audio du donneur : aucune boucle."""
    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_srt = sources[0].tracks[1]
    master_srt.sync_calibration = SyncCalibration.linear(500).to_dict()
    at = _resolve_physical(monkeypatch, sources, {1: {"reference": 0, "reference_track": 1, "offset_ms": 0},
                                                  0: {"reference": 1, "offset_ms": 0}}, [])
    assert at(master_srt) == 500 and at(tracks[0]) == 500


# ── Relecture 14 ────────────────────────────────────────────────────────────────────────────────────────


def test_protected_bitmap_reference_never_waits_for_a_subtitle_measurement(tmp_path, monkeypatch):
    """SRT du master placé à +50 ms du PGS donneur ; donneur mesuré sur ce SRT avec coupes : le PGS reste à 0 ms
    (protégé), aucune boucle."""
    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_srt = sources[0].tracks[1]
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, 500)))
    at = _resolve_physical(monkeypatch, sources, {1: {"reference": 0, "type": "subtitle"}},
                           [({"sync": {"reference": 1, "reference_track": 2, "offset_ms": 50}}, master_srt)],
                           measure=cuts)
    assert at(tracks[2]) == 0 and at(master_srt) == 50 and at(tracks[1]) == 50


def test_provided_cuts_wait_for_an_independent_cadence(tmp_path):
    """Conteneur : s1 (coupes) et s2 (cadence) calés sur le master, sans dépendance : la cadence passe d'abord et
    impose le physique, les coupes sont acceptées."""
    from dataclasses import replace
    from types import SimpleNamespace

    from core.jobs import source_sync
    from core.workflows.cadence import detect_cadence_from_metadata

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    _third_source(tmp_path, sources, 2)
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, 500)))
    cadence = replace(SyncCalibration.linear(0), cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"))
    specs = {1: {"reference": 0, "calibration": cuts.to_dict()}, 2: {"reference": 0, "calibration": cadence.to_dict()}}
    job: dict = {"sync_mode": "container", "sync_subtitles": "mirror"}
    source_sync.resolve_syncs(job, sources, specs, [], config=None, options=None,
                              logger=SimpleNamespace(emit=lambda *a, **k: None), apply=_job_apply(job, sources))
    assert job["sync_mode"] == "physical" and set(job["sync_calibrations"]) == {"1", "2"}


def test_hybrid_matrix_places_measurements_in_the_final_mode(tmp_path, monkeypatch):
    """Matrice en conteneur : audio du master à +300 ms (profil), SRT du master à 0 ms ; donneur 1 (SRT) mesuré à
    +100 ms du SRT du master, donneur 2 (audio) avec cadence → physique : le SRT du master prend le miroir
    (+300 ms), le donneur 1 sort à +400 ms."""
    from dataclasses import replace

    from core.workflows.cadence import detect_cadence_from_metadata
    from core.workflows.sync_ownership import output_position, position_config
    from tests.test_hybrid_sync_unavailable import _VIDEO, _prepare

    master_audio = TrackEntry(1, "audio", "EAC3", "5.1", "eng", "", file_id="src0", time_shift_ms=300)
    master_srt = TrackEntry(2, "subtitle", "SUBRIP", "", "eng", "", file_id="src0", orig_codec="subrip")
    donor_srt = [TrackEntry(0, "subtitle", "SUBRIP", "", "fra", "", file_id="src1", orig_codec="subrip")]
    donor_audio = [TrackEntry(0, "audio", "AC3", "", "eng", "", file_id="src2")]
    cadence = replace(SyncCalibration.linear(0), cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"))
    config, _primary = _prepare(tmp_path, monkeypatch, [_VIDEO, master_audio, master_srt], [donor_srt, donor_audio],
                                sync_mode="container", audio_calibration=cadence,
                                subtitle_calibration=SyncCalibration.linear(100))
    assert config.sync_mode == "physical" and config.sources[0].tracks[2].enabled
    positions = position_config(config)
    assert round(output_position(positions, config.sources[0].tracks[2], 0).segments[0].shift_ms) == 300
    assert round(output_position(positions, config.sources[1].tracks[0], 1).segments[0].shift_ms) == 400


# ── Relecture 15 ────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("case", ["file", "cadence_on_cuts"])
def test_provided_cuts_never_refused_before_a_provided_cadence(tmp_path, case):
    """Conteneur : coupes fournies par fichier JSON, ou cadence calée sur la source à coupes : le job sera physique,
    résolu en physique dès le départ, coupes acceptées."""
    import json
    from dataclasses import replace
    from types import SimpleNamespace

    from core.jobs import source_sync
    from core.workflows.cadence import detect_cadence_from_metadata

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    _third_source(tmp_path, sources, 2)
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, 500)))
    cuts_file = tmp_path / "cuts.json"
    cuts_file.write_text(json.dumps(cuts.to_dict()), encoding="utf-8")
    cadence = replace(SyncCalibration.linear(0), cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"))
    if case == "file":
        specs = {1: {"reference": 0, "calibration": str(cuts_file)},
                 2: {"reference": 0, "calibration": cadence.to_dict()}}
    else:
        specs = {1: {"reference": 0, "calibration": cuts.to_dict()},
                 2: {"reference": 1, "calibration": cadence.to_dict()}}
    job: dict = {"sync_mode": "container", "sync_subtitles": "mirror"}
    source_sync.resolve_syncs(job, sources, specs, [], config=None, options=None,
                              logger=SimpleNamespace(emit=lambda *a, **k: None), apply=_job_apply(job, sources))
    assert job["sync_mode"] == "physical" and set(job["sync_calibrations"]) == {"1", "2"}


def test_offset_mode_reference_never_moved_by_a_constant_physical_source_sync(tmp_path, monkeypatch):
    """Physique : SRT du master en mode « offset » à +300 ms, donneur calé à +100 ms de lui, master calé à +50 ms de
    l'audio donneur : SRT à +300 ms, audio donneur à +400 ms, audio master à +450 ms."""
    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_audio, master_srt = sources[0].tracks
    master_srt.sync_rewrite_mode, master_srt.time_shift_ms = "offset", 300
    at = _resolve_physical(monkeypatch, sources, {1: {"reference": 0, "reference_track": 1, "offset_ms": 100},
                                                  0: {"reference": 1, "offset_ms": 50}}, [])
    assert at(master_srt) == 300 and at(tracks[0]) == 400 and at(master_audio) == 450


def test_slow_convergence_is_never_reported_as_a_loop(tmp_path, monkeypatch):
    """Physique : PGS donneur à +100 ms, master calé à −10 ms de ce PGS, sous-titres donneurs mesurés à +9 ms du SRT
    du master : le PGS perd 1 ms par passe puis se stabilise (seuil de 5 ms), jamais annoncé en boucle."""
    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    tracks[2].time_shift_ms = 100
    tracks[2].sync_own = "protected"
    at = _resolve_physical(monkeypatch, sources, {0: {"reference": 1, "reference_track": 2, "offset_ms": -10},
                                                  1: {"reference": 0, "type": "subtitle"}}, [], measure=9)
    assert at(tracks[2]) == at(sources[0].tracks[1]) + 9


# ── Relecture 16 ────────────────────────────────────────────────────────────────────────────────────────


def test_provided_cadence_cancelled_by_its_reference_keeps_container_mode(tmp_path):
    """Audio du master à cadence propre ; cadence fournie au donneur réciproque : composée, elle s'annule. Le job
    reste en conteneur (jamais de bascule anticipée en physique)."""
    from dataclasses import replace
    from types import SimpleNamespace

    from core.jobs import source_sync
    from core.workflows.cadence import detect_cadence_from_metadata
    from core.workflows.sync_calibration import compose_calibrations

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_audio = sources[0].tracks[0]
    forward = replace(SyncCalibration.linear(0), cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"))
    backward = replace(SyncCalibration.linear(0), cadence_mismatch=detect_cadence_from_metadata("25/1", "24000/1001"))
    assert not compose_calibrations(backward, forward).converts_audio
    master_audio.sync_own, master_audio.sync_calibration = "user", forward.to_dict()
    job: dict = {"sync_mode": "container", "sync_subtitles": "mirror"}
    source_sync.resolve_syncs(job, sources, {1: {"reference": 0, "calibration": backward.to_dict()}}, [],
                              config=None, options=None, logger=SimpleNamespace(emit=lambda *a, **k: None),
                              apply=_job_apply(job, sources))
    assert job["sync_mode"] == "container"


# ── Relecture 17 ────────────────────────────────────────────────────────────────────────────────────────


def test_cuts_left_after_a_cancelled_cadence_wait_for_a_later_physical_switch(tmp_path):
    """Conteneur : donneur 1 = coupes + cadence inverse de celle du master (composée : coupes seules) ; donneur 2
    calé sur lui avec une cadence : le physique est imposé ensuite, les coupes sont acceptées."""
    from dataclasses import replace
    from types import SimpleNamespace

    from core.jobs import source_sync
    from core.workflows.cadence import detect_cadence_from_metadata

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    _third_source(tmp_path, sources, 2)
    master_audio = sources[0].tracks[0]
    forward = replace(SyncCalibration.linear(0), cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"))
    backward = detect_cadence_from_metadata("25/1", "24000/1001")
    master_audio.sync_own, master_audio.sync_calibration = "user", forward.to_dict()
    cuts_back = replace(SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, 500))), cadence_mismatch=backward)
    specs = {1: {"reference": 0, "calibration": cuts_back.to_dict()},
             2: {"reference": 1, "calibration": forward.to_dict()}}
    job: dict = {"sync_mode": "container", "sync_subtitles": "mirror"}
    source_sync.resolve_syncs(job, sources, specs, [], config=None, options=None,
                              logger=SimpleNamespace(emit=lambda *a, **k: None), apply=_job_apply(job, sources))
    assert job["sync_mode"] == "physical" and set(job["sync_calibrations"]) == {"1", "2"}


def test_container_start_never_reports_a_loop_a_physical_switch_lifts(tmp_path, monkeypatch):
    """Cas « offset » de la relecture 15 démarré en conteneur avec une cadence indépendante : aucune boucle, positions
    physiques finales (SRT +300 ms, audio donneur +400 ms, audio master +450 ms)."""
    from dataclasses import replace
    from types import SimpleNamespace

    from core.jobs import source_sync
    from core.workflows.cadence import detect_cadence_from_metadata
    from core.workflows.sync_ownership import output_position, position_config

    tracks = _donor()
    sources = _sources(tmp_path, tracks)
    master_audio, master_srt = sources[0].tracks
    master_srt.sync_rewrite_mode, master_srt.time_shift_ms = "offset", 300
    _third_source(tmp_path, sources, 2)
    cadence = replace(SyncCalibration.linear(0), cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"))
    specs = {1: {"reference": 0, "reference_track": 1, "offset_ms": 100}, 0: {"reference": 1, "offset_ms": 50},
             2: {"reference": 0, "calibration": cadence.to_dict()}}
    job: dict = {"sync_mode": "container", "sync_subtitles": "mirror"}
    source_sync.resolve_syncs(job, sources, specs, [], config=None, options=None,
                              logger=SimpleNamespace(emit=lambda *a, **k: None), apply=_job_apply(job, sources))
    assert job["sync_mode"] == "physical"
    config = position_config(RemuxConfig(sources, tmp_path / "o.mkv", [], sync_mode="physical",
                                         sync_subtitles="mirror", sync_calibrations=job["sync_calibrations"]))

    def at(track, index):
        return round(output_position(config, track, index).segments[0].shift_ms)

    assert at(master_srt, 0) == 300 and at(tracks[0], 1) == 400 and at(master_audio, 0) == 450
