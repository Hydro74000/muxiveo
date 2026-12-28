"""Rendu d'une fenêtre de la sortie : même son que le rendu complet de la préparation physique.

Oracle : commande de ``preparation_commands`` (graphe, arguments d'entrée) décodée depuis le début, tranchée par un
``atrim`` en échantillons en fin de graphe. Sources longues : silence numérique (FLAC minuscule) sauf autour des
instants écoutés."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from core.workflows.cadence import detect_cadence_from_metadata
from core.workflows.common.audio_timestamps import common_timestamp_origin
from core.workflows.physical_sync import preparation_commands
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
from core.workflows.sync_audio_window import WindowTrack, window_audio_command
from core.workflows.sync_calibration import SyncCalibration, SyncSegment

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="FFmpeg requis")

_RAW = ["-f", "f32le", "-"]
_LATE_S = 5_400  # 1 h 30
_CROSSFADE_MS = 80


def _run(command: list[str]) -> np.ndarray:
    done = subprocess.run(command, capture_output=True, timeout=300)
    assert done.returncode == 0, done.stderr.decode(errors="replace")[-2000:]
    return np.frombuffer(done.stdout, dtype="<f4").astype(float)


def _signal(rate: int, start: int, count: int, seed: int) -> np.ndarray:
    """Bruit filtré modulé et glissando : ni période ni silence, un décalage d'un échantillon se voit."""
    rng = np.random.default_rng(seed)
    noise = np.convolve(rng.standard_normal(count + 7), np.ones(8) / 8, mode="valid")[:count]
    time = (start + np.arange(count)) / rate
    return 0.15 * noise * (0.3 + 0.7 * np.abs(np.sin(2 * np.pi * time / 1.7))) + 0.2 * np.sin(
        2 * np.pi * (180 * time + 40 * np.sin(time)))


def _write(path: Path, rate: int, duration_s: int, active: list[tuple[int, int]], *output: str,
           before: tuple[str, ...] = ()) -> Path:
    """Source mono écrite par morceaux de 10 s (mémoire bornée) : signal dans ``active`` (s), silence ailleurs."""
    process = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y", *before, "-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", "-",
         *(output or ("-c:a", "flac", "-compression_level", "0")), str(path)], stdin=subprocess.PIPE)
    assert process.stdin is not None
    silence = bytes(2 * 10 * rate)
    for start in range(0, duration_s, 10):
        heard = any(a < start + 10 and start < b for a, b in active)
        process.stdin.write((np.clip(_signal(rate, start * rate, 10 * rate, start + 1), -1, 1) * 30_000)
                            .astype("<i2").tobytes() if heard else silence)
    process.stdin.close()
    assert process.wait(timeout=120) == 0
    return path


def _track(path: Path, index: int = 0) -> WindowTrack:
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=start_time:stream=index,initial_padding,sample_rate", "-of",
         "json", str(path)], check=True, capture_output=True, timeout=60).stdout)
    rate = next(int(item["sample_rate"]) for item in probe["streams"] if item["index"] == index)
    return WindowTrack(path, index, rate, common_timestamp_origin(probe))


def _full(track: WindowTrack, calibration: SyncCalibration, start_s: float, duration_s: float,
          channels: int = 1) -> np.ndarray:
    """Tranche du rendu complet de la préparation physique, complétée de silence après la fin de la piste."""
    rate, count = track.sample_rate, round(duration_s * track.sample_rate)
    entry = TrackEntry(track.stream_index, "audio", "flac", "", "", "",
                       sync_calibration=calibration.to_dict())
    config = RemuxConfig(sources=[SourceInput(track.path, 0, [entry])], track_order=[(0, track.stream_index)],
                         output=Path("sortie.mkv"), sync_mode="physical", crossfade_ms=_CROSSFADE_MS)
    ((_mapped, _output, command, _calibration),) = preparation_commands(
        config, Path("prep"), "ffmpeg", audio_origins={(track.path, track.stream_index): track.origin_s},
        sample_rates={(track.path, track.stream_index): rate})
    position = command.index("-filter_complex") + 1
    first = round(start_s * rate)
    graph = command[position].removesuffix("[out]") + f",atrim=start_sample={first}:end_sample={first + count}[out]"
    part = _run([*command[:position], graph, "-map", "[out]", *_RAW])
    return np.concatenate([part, np.zeros(count * channels - len(part))])


def _window(track: WindowTrack, calibration: SyncCalibration, start_s: float, duration_s: float) -> np.ndarray:
    return _run(window_audio_command("ffmpeg", track, calibration, start_s * 1000, duration_s * 1000,
                                     crossfade_ms=_CROSSFADE_MS, output_args=_RAW))


def _level(values: np.ndarray) -> float:
    return 20 * np.log10(max(1e-12, float(np.sqrt(np.mean(values ** 2)))))


def _lag(a: np.ndarray, b: np.ndarray, reach: int) -> int:
    size = 1 << (len(a) + len(b)).bit_length()
    corr = np.fft.irfft(np.fft.rfft(a, size) * np.conj(np.fft.rfft(b, size)), size)
    lags = np.r_[0:reach + 1, -reach:0]
    return int(lags[int(np.argmax(corr[lags]))])


def _cal(*segments: tuple[float, float], cadence=None, method: str = "asetrate", pitch: float = 1.0) -> SyncCalibration:
    return SyncCalibration(tuple(SyncSegment(*item) for item in segments), cadence_mismatch=cadence,
                           cadence_audio_method=method, cadence_pitch_factor=pitch)


def _assert_same_sound(track: WindowTrack, calibration: SyncCalibration, start_s: float, duration_s: float = 8) -> None:
    """Même son à l'échantillon (fondus et conversion de cadence : un pas de quantification)."""
    full = _full(track, calibration, start_s, duration_s)
    window = _window(track, calibration, start_s, duration_s)
    assert len(window) == round(duration_s * track.sample_rate)
    assert np.abs(full - window).max() <= 2 ** -13


_SPEED_UP = detect_cadence_from_metadata(24000 / 1001, 25.0)
_SLOW_DOWN = detect_cadence_from_metadata(25.0, 24000 / 1001)
_PAL_24 = detect_cadence_from_metadata(24.0, 25.0)
_CUTS = _cal((0, 300), (30_000, -1_200), (60_000, 4_800.7), (90_000, 128_257.489))  # coupe, silence, long silence


@pytest.fixture(scope="module")
def short(tmp_path_factory) -> WindowTrack:
    """2 min de signal, 48 kHz, FLAC (horodatages à l'échantillon)."""
    return _track(_write(tmp_path_factory.mktemp("court") / "source.flac", 48_000, 120, [(0, 120)]))


@pytest.fixture(scope="module", params=[48_000, 44_100])
def long(request, tmp_path_factory) -> WindowTrack:
    """Plus d'une heure et demie, signal autour de 1 h 27 seulement."""
    return _track(_write(tmp_path_factory.mktemp("long") / "source.flac", request.param, 5_440, [(5_160, 5_420)]))


@pytest.mark.parametrize("start_s, duration_s", [
    (0, 8), (20, 15),  # silence de tête ; coupe négative
    (30.27, 0.01),  # fenêtre entière dans un fondu
    (30.28, 5), (30.31, 5), (25.31, 5), (22.28, 8),  # début et fin dans les deux fondus de la jonction
    (60, 12), (62, 8),  # silence ajouté entier, départ dedans
    (5, 100),  # toutes les jonctions proches, lues par une seule entrée
    (214.2, 8),  # bout du long silence (adelay en échantillons, quelle que soit la version de FFmpeg)
    (245, 8), (400, 8),  # fin de la piste dans la fenêtre ; bien après
])
def test_window_sounds_like_the_full_render(short: WindowTrack, start_s: float, duration_s: float) -> None:
    _assert_same_sound(short, _CUTS, start_s, duration_s)


def test_window_opened_before_the_output(short: WindowTrack) -> None:
    window, start = _window(short, _CUTS, -1, 4), _full(short, _CUTS, 0, 3)
    assert len(window) == 4 * 48_000 and not window[:48_000].any()
    assert np.abs(window[48_000:] - start).max() <= 2 ** -13


def test_window_inside_an_added_silence_is_silent(short: WindowTrack) -> None:
    """Aucune entrée lue : silence stéréo, de la durée demandée."""
    window = _window(short, _CUTS, 100, 4)
    assert len(window) == 4 * 48_000 * 2 and not window.any()


def test_many_junctions_accumulate_no_rounding(short: WindowTrack) -> None:
    segments = [(0.0, 0.0), *((index * 1000, (-1) ** index * 7.3 * index) for index in range(1, 110))]
    _assert_same_sound(short, _cal(*segments), 70, 20)


@pytest.mark.parametrize("segments", [
    ((0, -999.988), (1_000, 0)),  # un échantillon : fondu arrondi à zéro, refusé par afade
    ((0, 0), (10_000, 5), (10_000.001, 400), (10_000.5, 900)),  # aucun échantillon : morceau vide refusé par concat
    ((0, -999), (1_000, 0), (10_000, 400), (10_001, 900)),  # 1 ms juste : joué
], ids=["echantillon", "vide", "milliseconde"])
def test_segments_of_a_few_samples(short: WindowTrack, segments) -> None:
    """Coupes presque jointes : le rendu complet et la fenêtre aboutissent, avec le même son."""
    for start_s in (0, 9):
        _assert_same_sound(short, _cal(*segments), start_s, 4)


def test_timestamp_gap_before_the_window(tmp_path: Path) -> None:
    """Trame manquante longue avant la fenêtre : comblée de silence dans le rendu complet, même place ici."""
    path = _write(tmp_path / "trou.mka", 48_000, 60, [(0, 60)], "-c:a", "flac", "-frame_size", "2400", "-strict", "-2",
                  "-bsf:a", "noise=drop='between(pts*tb,5,5.449)'")
    _assert_same_sound(_track(path), _cal((0, 300), (30_000, 1_700)), 28)


def test_late_window_without_cadence(long: WindowTrack) -> None:
    _assert_same_sound(long, _cal((0, 300), (5_205_000, 1_700)), 5_200)


@pytest.mark.parametrize("cadence", [_SPEED_UP, _SLOW_DOWN, _PAL_24], ids=["23,976-25", "25-23,976", "24-25"])
def test_late_window_with_a_resampled_cadence(long: WindowTrack, cadence) -> None:
    """``asetrate`` : phase du rééchantillonneur retrouvée, jonction tardive comprise."""
    _assert_same_sound(long, _cal((0, 300), (5_205_000, 1_700), cadence=cadence), 5_200 * cadence.time_stretch_ratio)


def _sources(folder: Path):
    """Conteneurs : origine non nulle, départ tardif, TS absolu, pré-roll. Trames de durée entière en millisecondes
    (Matroska), sinon horodatages arrondis à 0,5 ms près."""
    video = ("-f", "lavfi", "-i", "color=c=black:s=16x16:r=25:d=70")
    flac = ("-c:a", "flac", "-frame_size", "2400", "-strict", "-2")
    both = ("-map", "0:v", "-map", "1:a", "-c:v", "libx264")
    yield "origine", _write(folder / "origine.mkv", 48_000, 60, [(0, 60)], *flac, "-output_ts_offset", "0.5")
    yield "tardif", _write(folder / "tardif.mkv", 48_000, 60, [(0, 60)], *both, *flac, "-max_interleave_delta", "0",
                           "-output_ts_offset", "3", before=(*video, "-itsoffset", "12.7"))
    yield "ts", _write(folder / "ts.ts", 48_000, 60, [(0, 60)], *both, "-c:a", "mp2", "-output_ts_offset", "600",
                       before=video)
    yield "preroll", _write(folder / "preroll.m4a", 48_000, 60, [(0, 60)], "-c:a", "aac", "-b:a", "192k")


@pytest.fixture(scope="module")
def containers(tmp_path_factory) -> dict[str, WindowTrack]:
    found = dict(_sources(tmp_path_factory.mktemp("conteneurs")))
    return {name: _track(path, 1 if name in ("tardif", "ts") else 0) for name, path in found.items()}


@pytest.mark.parametrize("name, origin_s", [("origine", 0.5), ("tardif", 3.0), ("ts", 600.0), ("preroll", 0.0)])
@pytest.mark.parametrize("cadence", [None, _SPEED_UP], ids=["vitesse d'origine", "cadence"])
def test_container_origin_late_start_and_preroll(containers, name: str, origin_s: float, cadence) -> None:
    track = containers[name]
    assert track.origin_s == pytest.approx(origin_s, abs=2)  # le muxer TS ajoute son propre délai
    calibration = _cal((0, 300), (40_000, -900), cadence=cadence)
    for start_s in (0, 10, 35):
        _assert_same_sound(track, calibration, start_s)


def test_matroska_timestamps_rounded_to_the_millisecond(tmp_path: Path) -> None:
    """Trames de 1 024 échantillons (21,33 ms) et pré-roll : l'extrait part d'un horodatage arrondi, ± 1 ms."""
    track = _track(_write(tmp_path / "source.mka", 48_000, 60, [(0, 60)], "-c:a", "aac", "-b:a", "192k"))
    for start_s in (20, 33, 41.7):
        full, window = _full(track, _cal((0, 300)), start_s, 8), _window(track, _cal((0, 300)), start_s, 8)
        lag = _lag(full, window, 480)
        assert abs(lag) <= 48
        size = len(full) - abs(lag)
        assert _level(full[max(lag, 0):][:size] - window[max(-lag, 0):][:size]) < _level(full) - 40


def test_every_channel_is_kept(tmp_path: Path) -> None:
    track = _track(_write(tmp_path / "source.mkv", 48_000, 60, [(0, 60)], "-af",
                          "pan=5.1|FL=c0|FR=0.8*c0|FC=0.5*c0|LFE=0.3*c0|BL=0.2*c0|BR=0.1*c0", "-c:a", "flac",
                          "-frame_size", "2400", "-strict", "-2"))
    calibration = _cal((0, 300), (30_000, -1_200), (40_000, 900))
    full, window = _full(track, calibration, 27, 15, channels=6), _window(track, calibration, 27, 15)
    assert len(window) == 15 * 48_000 * 6 and np.abs(full - window).max() <= 2 ** -13


@pytest.mark.parametrize("calibration", [
    _cal((0, 300), cadence=_SPEED_UP, method="atempo"),
    _cal((0, 300), (30_000, 1_700), cadence=_SLOW_DOWN, method="atempo"),
    _cal((0, 300), cadence=_SPEED_UP, method="atempo", pitch=float(_SPEED_UP.speed_factor)),
    _cal((0, 300), pitch=0.96),
], ids=["accéléré", "ralenti, jonction", "hauteur composée", "hauteur seule"])
def test_sliding_windows_stay_within_the_perception_threshold(short: WindowTrack, calibration) -> None:
    """``atempo`` place chaque fragment d'après le précédent : même durée, même instant à quelques millisecondes près
    (borne 20 ms, sous les 45 ms de la recommandation ITU-R BT.1359), toutes les demi-secondes."""
    rate = short.sample_rate
    for start_s in (25, 61.3):
        full, window = _full(short, calibration, start_s, 10), _window(short, calibration, start_s, 10)
        assert len(window) == 10 * rate
        lags = [_lag(full[at:at + rate // 2], window[at:at + rate // 2], 2_400)
                for at in range(0, len(full), rate // 2) if _level(full[at:at + rate // 2]) > -40]
        assert len(lags) >= 15 and max(map(abs, lags)) <= 0.020 * rate
        assert np.median(np.abs(lags)) <= 0.006 * rate


def test_window_decodes_only_its_neighbourhood(long: WindowTrack) -> None:
    """Fenêtre tardive rendue sans décoder l'heure et demie qui précède : départ tardif de chaque entrée."""
    command = window_audio_command("ffmpeg", long, _cal((0, 300)), 5_200_000, 15_000, crossfade_ms=_CROSSFADE_MS,
                                   output_args=_RAW)
    assert float(command[command.index("-ss") + 1]) > 5_190
