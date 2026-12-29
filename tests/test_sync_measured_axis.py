"""Axe de la piste mesurée d'un TS (``SyncCalibration.axis_lead_ms``) : consigné par les mesures, transposé pour les
autres pistes de la source, sans effet ailleurs."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.workflows.audio_sync import AudioSyncReviewRequired, AudioSyncTrack
from core.workflows.audio_sync_scan import AudioSyncScanner
from core.workflows.cadence import CadenceMismatch, CadenceType
from core.workflows.common.audio_timestamps import measured_axis_lead_ms, stream_axis_lead_ms
from core.workflows.physical_sync import played_pieces
from core.workflows.remux_mapping import track_sync_payload
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
from core.workflows.subtitle_sync_scan import SubtitleSyncScanner
from core.workflows.sync_calibration import SyncCalibration, SyncSegment, compose_calibrations
from core.workflows.sync_links import SyncLink, same_applied_sync
from core.workflows.sync_ownership import shifted
from core.workflows.sync_panel_state import SyncPanelState, SyncView, track_calibration
from tests.test_subtitle_sync_callers import _film, _srt

CUTS = SyncCalibration((SyncSegment(0, 400), SyncSegment(60_000, -1_600), SyncSegment(90_000, 300)), axis_lead_ms=120.0)
_PAL = CadenceMismatch(CadenceType.PAL_TO_FILM_23976, 25.0, 23.976, 24000.0 / 25025.0, speed_ratio="24000/25025")
TS = {"format": {"format_name": "mpegts", "start_time": "1.400000"},
      "streams": [{"index": 0, "start_time": "1.400000"}, {"index": 1, "start_time": "2.394000"}]}


@pytest.mark.parametrize("calibration", [CUTS, replace(CUTS, cadence_mismatch=_PAL)])
@pytest.mark.parametrize("lead", [0.0, 994.0, 5_120.0])
def test_a_transposed_calibration_places_the_same_file_instants(calibration, lead):
    moved = calibration.on_axis(lead)
    assert moved.axis_lead_ms == lead
    for instant in (5_200, 59_000, 61_000, 70_000, 89_000, 95_500, 200_000):  # instants du fichier
        assert moved.output_time_ms(instant - lead) == pytest.approx(calibration.output_time_ms(instant - 120))
    back = moved.on_axis(120.0)
    assert [segment.shift_ms for segment in back.segments] == pytest.approx([s.shift_ms for s in calibration.segments])
    assert [segment.start_ms for segment in back.segments] == pytest.approx([s.start_ms for s in calibration.segments])


def test_junctions_before_the_track_start_leave_the_segment_in_progress():
    moved = CUTS.on_axis(75_120.0)  # la piste démarre à 75 s de l'axe mesuré, dans le deuxième segment
    assert [(s.start_ms, s.shift_ms) for s in moved.segments] == [(0, 73_400), (15_000, 75_300)]


def test_an_unknown_axis_changes_nothing_and_the_field_stays_optional():
    plain = replace(CUTS, axis_lead_ms=None)
    assert "axis_lead_ms" not in plain.to_dict()
    assert SyncCalibration.from_dict(plain.to_dict()) == plain
    assert SyncCalibration.from_dict(json.loads(json.dumps(CUTS.to_dict()))) == CUTS
    assert CUTS.on_axis(None) is CUTS
    assert plain.on_axis(994.0).segments == plain.segments
    with pytest.raises(ValueError, match="Axe"):
        replace(CUTS, axis_lead_ms=float("nan"))


def test_the_axis_follows_the_composition_and_the_track_projection():
    reference = SyncCalibration((SyncSegment(0, 0), SyncSegment(30_000, 500)))
    assert compose_calibrations(CUTS, reference).axis_lead_ms == 120.0
    assert CUTS.for_track("subtitle").axis_lead_ms == 120.0


@pytest.mark.parametrize("cadence", [None, _PAL])
@pytest.mark.parametrize("lead", [2_900.0, 3_000.0, 4_000.0, 4_999.0, 5_000.0, 6_200.0])
def test_a_track_starting_in_a_removed_part_loses_it_too(cadence, lead):
    """Coupe de 2 s à 3 s de la piste mesurée : une piste qui y démarre reprend au même instant du fichier."""
    ratio = 1.0 if cadence is None else cadence.time_stretch_ratio
    cut = SyncCalibration((SyncSegment(0, 0), SyncSegment(3_000, -2_000 * ratio)), cadence_mismatch=cadence,
                          axis_lead_ms=0.0)
    moved = cut.on_axis(lead)
    for instant in (lead, lead + 40, 4_998, 5_001, 5_500, 9_000):
        if instant >= lead:
            assert moved.output_time_ms(instant - lead) == pytest.approx(cut.output_time_ms(instant)), instant
    played = [(a, b) for a, b in moved.intervals(0, 60_000)]
    assert played[0][0] == pytest.approx(cut.output_time_ms(lead))
    # Rien de la partie retirée n'est joué : même durée que celle de la piste mesurée depuis cet instant.
    assert (sum(b - a for a, b in played)
            == pytest.approx(sum(b - a for a, b in cut.intervals(lead, lead + 60_000))))


def test_a_track_starting_in_a_segment_entirely_removed_starts_with_the_next_one():
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(3_000, -5_000), SyncSegment(4_000, 1_000)),
                                  axis_lead_ms=0.0)
    moved = calibration.on_axis(3_500.0)
    assert [(start, stop) for start, stop, _index in moved.output_ranges()] == [(5_000, float("inf"))]
    assert moved.donor_time_ms(5_000) == pytest.approx(500)


INF = float("inf")


def _ranges(calibration):
    return [(start, stop) for start, stop, _index in calibration.output_ranges()]


@pytest.mark.parametrize("cadence", [None, _PAL])
def test_a_removed_start_never_comes_back_whatever_the_edit(cadence):
    """Début retiré = segment non joué, au décalage de la reprise : aucun réglage ne le rend, le départ réglé est vrai."""
    cut = SyncCalibration((SyncSegment(0, 250), SyncSegment(500, -1_350)), axis_lead_ms=0.0, cadence_mismatch=cadence)
    late = cut.on_axis(1_000.0)
    (start, _stop), = _ranges(late)
    head = late.segments[0]
    assert not head.played and head.shift_ms == late.segments[1].shift_ms
    for moved, delta in ((shifted(late, 60_040), 60_040), (late.with_segment_shift(0, 0), -head.shift_ms),
                         (late.with_segment_shift(1, 0), -head.shift_ms), (late.with_start_offset(0), -head.shift_ms),
                         (compose_calibrations(late, SyncCalibration.linear(40)), 40),
                         (late.with_edit(0, 500, silence=True), 500)):
        assert _ranges(moved) == [(pytest.approx(start + delta), INF)]
        assert moved.segments[0].shift_ms == moved.segments[1].shift_ms == pytest.approx(head.shift_ms + delta)
        assert SyncCalibration.from_dict(moved.to_dict()) == moved
        assert [piece.index for piece in played_pieces(moved)] == [1]
        assert list(moved.source_intervals(0, late.segments[1].start_ms - 1)) == []
    assert list(shifted(late, 60_040).source_intervals(-400, -100)) == []
    assert "retiré, reprise" in "\n".join(late.summary_lines())


def test_a_removed_start_is_extended_by_a_cut_and_given_back_with_its_junction():
    late = SyncCalibration((SyncSegment(0, 100, played=False), SyncSegment(1_000, 100)))
    longer = late.with_edit(1_100, 1_300, silence=False)
    assert longer.segments == (SyncSegment(0, -100, played=False), SyncSegment(1_200, -100))
    assert _ranges(late.without_junction(1)) == [(100, INF)] and late.without_junction(1).segments[0].played
    assert "played" not in SyncCalibration.linear(5).to_dict()["segments"][0]
    with pytest.raises(ValueError):
        SyncCalibration((SyncSegment(0, 0, played=False),))


def test_a_reference_starting_late_keeps_its_removed_start_through_a_composition():
    """Contenu de la cible placé sur le début retiré de la référence : absent de la sortie, comme lui."""
    reference = SyncCalibration((SyncSegment(0, -900, played=False), SyncSegment(1_000, -900)))
    for shift in (0, 300, -200):
        composed = compose_calibrations(SyncCalibration.linear(shift), reference)
        assert _ranges(composed) == [(100, INF)] and composed.segments[0].shift_ms == shift - 900
    # Coupes de la cible avant la reprise de la référence, puis exactement à la reprise.
    for junctions in ((500, 700), (300, 400, 600, 900), (500, 700, 1_000, 1_600), (1_000, 1_300)):
        target = SyncCalibration.linear(0)
        for start, stop in zip(junctions[::2], junctions[1::2]):
            target = target.with_edit(start, stop, silence=False)
        composed = compose_calibrations(target, reference)
        assert _ranges(composed) == [(100, INF)]
        for left in range(0, 2_000, 50):  # une réplique passe par la référence comme par la composition
            placed = [piece for a, b in target.intervals(left, left + 40) for piece in reference.intervals(a, b)]
            assert list(composed.intervals(left, left + 40)) == [pytest.approx(piece) for piece in placed]


def test_an_axis_is_kept_whole_only_by_a_track_starting_before_the_first_junction():
    """Une jonction antérieure au départ de la piste est absente de son axe : l'aller-retour ne la rend pas."""
    cut = SyncCalibration((SyncSegment(0, 250), SyncSegment(500, -1_350), SyncSegment(9_000, -900)),
                          axis_lead_ms=1_000.0)
    for lead, whole in ((0.0, True), (1_000.0, True), (1_499.0, True), (1_500.0, False), (3_500.0, False)):
        assert cut.keeps_axis(lead) is whole
        assert (cut.on_axis(lead).on_axis(1_000.0) == cut) is whole, lead
    assert cut.keeps_axis(None) and replace(cut, axis_lead_ms=None).keeps_axis(3_500.0)
    assert replace(SyncCalibration.linear(500), axis_lead_ms=0.0).keeps_axis(3_500.0)


def test_a_constant_offset_starts_from_each_track_own_start():
    """Contrat FFmpeg (une entrée par piste) : décalage constant jamais transposé d'une piste à l'autre."""
    constant = replace(SyncCalibration.linear(500), axis_lead_ms=120.0)
    assert constant.on_axis(994.0) == replace(constant, axis_lead_ms=994.0)
    assert constant.for_track("subtitle") == constant


def test_a_constant_measure_composed_with_a_cut_reference_follows_the_measured_track():
    """Mesure constante sur une piste d'un TS, référence ensuite coupée : la synchro devient une synchro à coupes."""
    reference = SyncCalibration((SyncSegment(0, 250), SyncSegment(3_000, 750)))
    composed = compose_calibrations(replace(SyncCalibration.linear(100), axis_lead_ms=1_000.0), reference)
    assert [(s.start_ms, s.shift_ms) for s in composed.segments] == [(0, 350), (2_900, 850)]
    assert [(s.start_ms, s.shift_ms) for s in composed.on_axis(2_000.0).segments] == [(0, 1_350), (1_900, 1_850)]


def test_the_same_segments_on_two_axes_are_two_syncs():
    assert same_applied_sync(CUTS, replace(CUTS))
    assert same_applied_sync(CUTS, replace(CUTS, axis_lead_ms=None))
    assert not same_applied_sync(CUTS, replace(CUTS, axis_lead_ms=994.0))


def test_each_track_reads_the_source_sync_on_its_own_axis():
    measured = TrackEntry(1, "audio", "AC3", "", "fra", "", axis_lead_ms=120.0)
    late = TrackEntry(2, "audio", "AC3", "", "eng", "", axis_lead_ms=994.0)
    matroska = TrackEntry(3, "audio", "AC3", "", "eng", "")
    config = RemuxConfig([SourceInput(Path("m.mkv"), 0, []), SourceInput(Path("d.ts"), 1, [measured, late, matroska])],
                         Path("o.mkv"), [], sync_calibrations={"1": CUTS.to_dict()})
    assert track_sync_payload(config, measured, 1) == CUTS.to_dict()
    assert track_sync_payload(config, late, 1) == CUTS.on_axis(994.0).to_dict()
    assert track_sync_payload(config, matroska, 1) == CUTS.to_dict()
    # Panneau : la piste héritière porte la copie de la calibration de sa source.
    late.sync_calibration = CUTS.to_dict()
    assert track_calibration(late) == CUTS.on_axis(994.0)
    assert track_sync_payload(config, late, 1) == CUTS.on_axis(994.0).to_dict()


def test_only_a_discontinuous_file_gives_its_tracks_their_own_axis():
    assert stream_axis_lead_ms("d.ts", TS, 1) == 994.0
    assert stream_axis_lead_ms("d.ts", TS, 0) == 0.0
    matroska = {**TS, "format": {"format_name": "matroska,webm", "start_time": "1.400000"}}
    assert stream_axis_lead_ms("d.mkv", matroska, 1) is None
    assert stream_axis_lead_ms("d.ts", {**TS, "format": {"format_name": "mpegts"}}, 1) is None


def test_the_measured_axis_is_probed_once_and_never_blocks_the_sync(tmp_path, monkeypatch):
    commands = []

    def run(command, **_kwargs):
        commands.append(command)
        return SimpleNamespace(stdout=json.dumps({**TS, "streams": TS["streams"][1:]}))

    monkeypatch.setattr("core.workflows.common.audio_timestamps.subprocess.run", run)
    assert measured_axis_lead_ms(tmp_path / "d.mkv", 1, "ffprobe") is None and not commands
    assert measured_axis_lead_ms(tmp_path / "d.ts", "0:a:0", "ffprobe") == 994.0
    assert commands[0][commands[0].index("-select_streams") + 1] == "a:0"

    def broken(*_args, **_kwargs):
        raise FileNotFoundError("ffprobe")

    monkeypatch.setattr("core.workflows.common.audio_timestamps.subprocess.run", broken)
    assert measured_axis_lead_ms(tmp_path / "d.ts", 1, "ffprobe") is None


def test_the_audio_scan_records_the_axis_even_on_a_sync_to_review(monkeypatch):
    monkeypatch.setattr("core.workflows.audio_sync_scan.measured_axis_lead_ms", lambda *_args: 994.0)
    reference, donor = AudioSyncTrack(Path("ref.mkv"), 1), AudioSyncTrack(Path("d.ts"), 2)
    plain = replace(CUTS, axis_lead_ms=None)
    scanner = AudioSyncScanner()
    monkeypatch.setattr(scanner, "_scan", lambda *_args, **_kwargs: plain)
    assert scanner.scan(reference, donor) == replace(plain, axis_lead_ms=994.0)
    monkeypatch.setattr(scanner, "_scan", lambda *_args, **_kwargs: SyncCalibration.linear(40))
    assert scanner.scan(reference, donor) == replace(SyncCalibration.linear(40), axis_lead_ms=994.0)

    def review(*_args, **_kwargs):
        raise AudioSyncReviewRequired("à relire", plain, [])

    monkeypatch.setattr(scanner, "_scan", review)
    with pytest.raises(AudioSyncReviewRequired) as caught:
        scanner.scan(reference, donor)
    assert caught.value.calibration == replace(plain, axis_lead_ms=994.0)


def test_the_subtitle_measurement_records_the_axis_of_its_target(tmp_path, monkeypatch):
    monkeypatch.setattr("core.workflows.subtitle_sync_scan.measured_axis_lead_ms", lambda *_args: 994.0)
    film = _film()
    reference = _srt(tmp_path / "ref.srt", film)
    cut = film[60][0]
    shifted = [(a + (0 if a < cut else 2_000), b + (0 if a < cut else 2_000), text) for a, b, text in film]
    scanner = SubtitleSyncScanner("ffmpeg", "ffprobe")
    alone = scanner.measure(reference, 0, _srt(tmp_path / "tgt.srt", shifted), 0)
    assert alone.calibration.cuts_count == 1 and alone.calibration.axis_lead_ms is None  # aucune autre piste
    recorded = scanner._on_measured_axis(alone, tmp_path / "d.ts", 3)
    assert recorded.calibration == replace(alone.calibration, axis_lead_ms=994.0)
    assert scanner._on_measured_axis(recorded, tmp_path / "d.ts", None) is recorded


def test_the_studio_shows_a_sister_track_on_its_own_axis():
    reference = TrackEntry(1, "audio", "AC3", "", "fra", "", file_id="a")
    measured = TrackEntry(1, "audio", "AC3", "", "fra", "", file_id="b", axis_lead_ms=120.0)
    late = TrackEntry(2, "audio", "AC3", "", "eng", "", file_id="b", axis_lead_ms=994.0)
    for track in (measured, late):
        track.sync_calibration = CUTS.to_dict()
    view = SyncView(SyncPanelState(tracks=(reference, measured, late), sources=("a", "b"),
                                   calibrations={"1": CUTS.to_dict()},
                                   links={"b": SyncLink("a", reference.entry_id, CUTS)}))
    assert view.relative_sync_calibration(measured, reference) == CUTS
    assert view.relative_sync_calibration(late, reference) == CUTS.on_axis(994.0) == view.output_calibration(late)
    # Face à la piste mesurée, dans son fichier : l'écart des deux départs, tel que la sortie le garde.
    apart = view.relative_sync_calibration(late, measured)
    assert apart.output_time_ms(5_000) == pytest.approx(5_874)
