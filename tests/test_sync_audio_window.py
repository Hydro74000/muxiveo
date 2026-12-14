"""Rendu d'une fenêtre de la sortie : plan à l'échantillon et commande (aucun processus)."""
from __future__ import annotations

import math
import random
import re
from fractions import Fraction
from pathlib import Path

import pytest

from core.workflows.cadence import detect_cadence_from_metadata, filter_time_stretch, filter_time_stretch_exact
from core.workflows.physical_sync import cadence_chain, played_pieces
from core.workflows.sync_audio_window import PREROLL_S, SamplePiece, WindowTrack, sample_plan, window_audio_command
from core.workflows.sync_calibration import SyncCalibration, SyncSegment

RATE = 48_000
_CUTS = SyncCalibration((SyncSegment(0, 300), SyncSegment(10_000, 2_300), SyncSegment(20_000, -700)))
_PAL = detect_cadence_from_metadata(24000 / 1001, 25.0)


def _command(calibration: SyncCalibration, start_ms: float, duration_ms: float = 15_000, *, rate: int = RATE,
             origin_s: float = 0.0, path: Path = Path("film.mkv")) -> list[str]:
    return window_audio_command("ffmpeg", WindowTrack(path, 2, rate, origin_s), calibration, start_ms, duration_ms,
                                crossfade_ms=80, output_args=["out.wav"])


def _graph(command: list[str]) -> str:
    return command[command.index("-filter_complex") + 1]


def _option(command: list[str], name: str) -> list[float]:
    return [float(command[index + 1]) for index, item in enumerate(command) if item == name]


def test_plan_places_each_played_segment_in_samples():
    assert sample_plan(_CUTS, 80, RATE) == [
        SamplePiece(14_400, 0, 480_000, 1_920, False, 478_080),
        SamplePiece(590_400, 480_000, 480_000, 1_920, True, 478_080),
        SamplePiece(1_070_400, 1_104_000, None, 1_920, True, None),  # 3 s de la piste retirées
    ]


def test_plan_skips_a_segment_wholly_cut():
    calibration = SyncCalibration((SyncSegment(0, -3_000), SyncSegment(1_000, -3_000), SyncSegment(5_000, 0)))
    assert [piece.index for piece in played_pieces(calibration)] == [1, 2]
    assert [(piece.output, piece.source) for piece in sample_plan(calibration, 80, RATE)] == [(0, 144_000), (240_000, 240_000)]


def test_segment_shorter_than_a_millisecond_leaves_its_place_silent():
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(1_000, 500), SyncSegment(1_000.9, 600)))
    assert [piece.index for piece in played_pieces(calibration)] == [0, 2]
    assert [(piece.output, piece.source) for piece in sample_plan(calibration, 80, RATE)] == [(0, 0), (76_843, 48_043)]
    calibration = SyncCalibration((SyncSegment(0, -999), SyncSegment(1_000, 0)))  # 1 ms juste : joué, fondus compris
    assert [(piece.length, piece.fade) for piece in sample_plan(calibration, 80, RATE)] == [(48, 24), (None, 1_920)]


def test_dropped_segment_still_cuts_what_it_covers():
    """Segment d'une demi-milliseconde repoussé de 5 s : non joué, mais la suite reprend après lui."""
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, 5_000), SyncSegment(10_000.5, 0)))
    assert [(piece.output, piece.source) for piece in sample_plan(calibration, 80, RATE)] == [(0, 0), (720_024, 720_024)]


def test_segment_of_exactly_a_millisecond_is_played():
    """2,3 − 1,3 vaut un peu moins de 1 en virgule flottante."""
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(1.3, 0), SyncSegment(2.3, 0)))
    assert [piece.length for piece in sample_plan(calibration, 80, RATE)] == [62, 48, None]


def test_window_opened_before_the_output_starts_with_silence():
    graph = _graph(_command(SyncCalibration.linear(0), -1_000, 2_000))
    assert "atrim=start_sample=0:end_sample=48000" in graph and "adelay=48000S" in graph
    assert "-i" not in _command(SyncCalibration.linear(0), -5_000, 2_000)


def test_played_segments_stand_where_the_calibration_places_them():
    """Positions de sortie = ``SyncCalibration.output_ranges``, segments de moins d'une milliseconde exceptés."""
    rng = random.Random(7)
    for _ in range(3_000):
        start, segments = 0.0, []
        for _ in range(rng.randint(1, 6)):
            segments.append(SyncSegment(start, rng.choice([0, 400, -400, rng.uniform(-6_000, 6_000)])))
            start += rng.choice([0.2, 0.9, 1, 50, rng.uniform(0.1, 5_000)])
        calibration = SyncCalibration(tuple(segments), cadence_mismatch=rng.choice([None, _PAL]))
        expected = [item for item in calibration.output_ranges() if item[1] - item[0] >= 1 - 1e-9]
        end, placed = 0.0, {}
        for piece in played_pieces(calibration):
            begin = end + piece.gap_ms
            end = begin + (math.inf if piece.stop_ms is None else piece.stop_ms - piece.start_ms)
            placed[piece.index] = (begin, end)
        for begin, stop, index in expected:
            assert placed[index] == (pytest.approx(begin, abs=1e-6), pytest.approx(stop, abs=1e-6))
        assert all(stop - begin >= 1 - 1e-5 for begin, stop in placed.values())


def test_silence_is_counted_in_single_precision_like_adelay():
    """Silence de 123 456,789 ms : 5 925 925,87 échantillons, que la simple précision d'adelay porte à 5 925 926."""
    plan = sample_plan(SyncCalibration((SyncSegment(0, 123_456.789),)), 80, RATE)
    assert plan[0].output == 5_925_926


def test_start_of_the_output_reads_from_the_start_of_the_file():
    command = _command(_CUTS, 0, origin_s=1.5)
    assert "-ss" not in command and _option(command, "-itsoffset") == [-1.5]
    assert "atrim=start_pts=0" not in _graph(command) and "-copyts" in command


def test_late_window_seeks_before_its_whole_second_on_the_file_axis():
    """Instant cherché = origine du conteneur + axe source, une seconde avant l'origine de l'extrait."""
    command = _command(SyncCalibration((SyncSegment(0, 300),)), 600_300, origin_s=0.5)
    base = 600 - PREROLL_S
    assert _option(command, "-ss") == [base - 1 + 0.5] and _option(command, "-itsoffset") == [-(base + 0.5)]
    assert "-noaccurate_seek" in command and _option(command, "-seek_timestamp") == [1]
    assert _graph(command).startswith("[0:2]atrim=start_pts=0,aresample=async=1:first_pts=0[")
    assert f"atrim=start_sample={PREROLL_S * RATE}:end_sample={(PREROLL_S + 15) * RATE}" in _graph(command)


def test_neighbouring_segments_share_one_input_and_distant_ones_do_not():
    near = _command(_CUTS, 5_000, 30_000)
    assert near.count("-i") == 1 and "asplit=3" in _graph(near)
    # 300 s de la piste retirées : deux recherches, jamais 5 min décodées pour rien.
    far = _command(SyncCalibration((SyncSegment(0, 0), SyncSegment(400_000, -300_000))), 395_000)
    assert far.count("-i") == 2 and _option(far, "-ss") == [391.0, 696.0]


def test_window_inside_an_added_silence_reads_nothing():
    command = _command(SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, 60_000))), 20_000, 5_000)
    assert "-i" not in command and "atrim=end_sample=240000" in _graph(command)


def test_window_in_the_middle_of_a_fade_keeps_its_phase():
    """Jonction à 10,3 s : le fondu de sortie (40 ms) est lu depuis son début, puis rogné."""
    graph = _graph(_command(_CUTS, 10_280, 10))
    assert "afade=t=out:ss=0:ns=1920,atrim=start_sample=960,asetpts=PTS-STARTPTS" in graph


@pytest.mark.parametrize("rate", [44_100, 48_000])
def test_resampled_cadence_starts_on_a_phase_of_the_full_render(rate):
    calibration = SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=_PAL, cadence_audio_method="asetrate")
    chain = cadence_chain(calibration, rate)
    command = _command(calibration, 5_000_000, rate=rate)
    graph, base = _graph(command), int(_option(command, "-ss")[0]) + 1
    head = re.search(r"first_pts=0,(?:atrim=start_sample=(\d+),asetpts=PTS-STARTPTS,)?" + re.escape(str(chain)), graph)
    assert head is not None
    start = base * rate + int(head.group(1) or 0)
    converted = start * filter_time_stretch_exact(str(chain), rate)
    assert converted.denominator == 1  # échantillon commun aux deux débits : phase nulle du rééchantillonneur
    assert 5_000 * rate - converted == int(re.findall(r"atrim=start_sample=(\d+):end_sample", graph)[0])


@pytest.mark.parametrize("rate, grid", [(44_100, 1_024), (48_000, 1_024), (96_000, 2_048)])
def test_sliding_windows_start_on_the_fragment_grid(rate, grid):
    calibration = SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=_PAL, cadence_audio_method="atempo")
    command = _command(calibration, 600_000, rate=rate)
    graph, base = _graph(command), int(_option(command, "-ss")[0]) + 1
    skipped = re.search(r"first_pts=0,atrim=start_sample=(\d+),asetpts=PTS-STARTPTS,atempo=24000/25025", graph)
    assert skipped is not None
    converted = 600 * rate - int(re.findall(r"atrim=start_sample=(\d+):end_sample", graph)[0])
    assert converted % grid == 0
    assert base * rate + int(skipped.group(1)) == round(converted * Fraction(24_000, 25_025))


def test_composed_pitch_resamples_then_trims_to_the_fragment_grid():
    calibration = SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=_PAL, cadence_audio_method="atempo",
                                  cadence_pitch_factor=0.96)
    graph = _graph(_command(calibration, 600_000))
    assert re.search(r"asetrate=46080,aresample=48000,atrim=start_sample=\d+,asetpts=PTS-STARTPTS,atempo=", graph)


def test_playlist_input_and_unknown_rate(tmp_path):
    from tests.test_bluray import _make_bluray_tree

    _root, playlist = _make_bluray_tree(tmp_path, playlist_id=12)
    command = _command(SyncCalibration((SyncSegment(0, 300),)), 600_000, path=playlist)
    assert command.index("-ss") < command.index("-playlist") < command.index("-i")
    with pytest.raises(ValueError):
        _command(_CUTS, 0, rate=0)


def test_exact_stretch_of_a_chain():
    chain = "asetrate=50050,aresample=48000,atempo=1001/1000"
    assert filter_time_stretch_exact(chain, 48_000) == Fraction(48_000, 50_050) * Fraction(1000, 1001)
    assert math.isclose(filter_time_stretch(chain, 48_000), float(filter_time_stretch_exact(chain, 48_000)))
