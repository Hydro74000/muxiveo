"""Tests unitaires pour la détection et la conversion de cadence (PAL 25 FPS ↔ Cinéma 23.976/24 FPS)."""
import math
from fractions import Fraction
from pathlib import Path
import pytest

from core.workflows.cadence import (
    CadenceAudioMethod,
    CadenceMismatch,
    CadenceType,
    build_cadence_audio_filter,
    detect_cadence_from_acoustic_samples,
    detect_cadence_from_metadata,
    parse_framerate,
)
from core.workflows.physical_sync import audio_filter, preparation_commands
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
from core.workflows.subtitle_sync import shift_text
from core.workflows.sync_calibration import SyncCalibration, SyncSegment


# ── 1. parse_framerate ────────────────────────────────────────────────────────

def test_parse_framerate_numbers():
    assert parse_framerate(25) == 25.0
    assert parse_framerate(23.976) == 23.976
    assert parse_framerate(0) is None
    assert parse_framerate(-1) is None
    assert parse_framerate(None) is None


def test_parse_framerate_fractions():
    val = parse_framerate("24000/1001")
    assert val is not None
    assert math.isclose(val, 23.976023976, rel_tol=1e-5)

    assert parse_framerate("25/1") == 25.0
    assert parse_framerate("24/1") == 24.0
    assert parse_framerate("0/1") is None
    assert parse_framerate("1/0") is None


def test_parse_framerate_strings_with_fps():
    assert parse_framerate("23.976 fps") == 23.976
    assert parse_framerate("25.000 FPS") == 25.0
    assert parse_framerate(" 24 fps ") == 24.0
    assert parse_framerate("invalid") is None
    assert parse_framerate("") is None


# ── 2. detect_cadence_from_metadata (Méthode A) ───────────────────────────────

def test_detect_cadence_pal_to_film_23976():
    mismatch = detect_cadence_from_metadata(master_fps_val="24000/1001", donor_fps_val="25/1")
    assert mismatch is not None
    assert mismatch.cadence_type == CadenceType.PAL_TO_FILM_23976
    assert mismatch.source_fps == 25.0
    assert mismatch.target_fps == 23.976
    assert math.isclose(mismatch.speed_factor, 24000.0 / 25025.0)
    assert mismatch.detection_method == "metadata"
    assert "25" in mismatch.description and "23.976" in mismatch.description


def test_detect_cadence_pal_to_film_24():
    mismatch = detect_cadence_from_metadata(master_fps_val=24.0, donor_fps_val=25.0)
    assert mismatch is not None
    assert mismatch.cadence_type == CadenceType.PAL_TO_FILM_24
    assert mismatch.source_fps == 25.0
    assert mismatch.target_fps == 24.0
    assert math.isclose(mismatch.speed_factor, 24.0 / 25.0)


def test_detect_cadence_film_to_pal():
    mismatch = detect_cadence_from_metadata(master_fps_val="25.0", donor_fps_val="23.976")
    assert mismatch is not None
    assert mismatch.cadence_type == CadenceType.FILM_23976_TO_PAL
    assert math.isclose(mismatch.speed_factor, 25025.0 / 24000.0)

    mismatch_24 = detect_cadence_from_metadata(master_fps_val=25.0, donor_fps_val=24.0)
    assert mismatch_24 is not None
    assert mismatch_24.cadence_type == CadenceType.FILM_24_TO_PAL
    assert math.isclose(mismatch_24.speed_factor, 25.0 / 24.0)


def test_detect_cadence_matching_or_missing_fps():
    # Même framerate : aucun décalage
    assert detect_cadence_from_metadata("23.976", "23.976") is None
    assert detect_cadence_from_metadata(25.0, 25.0) is None
    # Métadonnées manquantes
    assert detect_cadence_from_metadata(None, "25.0") is None
    assert detect_cadence_from_metadata("23.976", None) is None


# ── 3. detect_cadence_from_acoustic_samples (Méthode B) ───────────────────────

def test_detect_cadence_acoustic_pal_to_film():
    # Mesures sur l'axe de la référence, pente = 1 − vitesse : PAL 25 -> 24 = +0.040,
    # PAL 25 -> 23.976 = +0.04096. Dérive sur 30 minutes (1800 s = 1 800 000 ms).
    samples = []
    times_s = [0, 300, 600, 900, 1200, 1500, 1800]
    for ts in times_s:
        t_ms = ts * 1000.0
        shift = 150.0 + (1 - 24 / 25) * t_ms
        samples.append({"start_ms": t_ms, "shift_ms": shift, "confidence": 0.85})

    mismatch = detect_cadence_from_acoustic_samples(samples)
    assert mismatch is not None
    assert mismatch.cadence_type == CadenceType.PAL_TO_FILM_24
    assert mismatch.speed_ratio == "24/25"
    assert mismatch.detection_method == "acoustic_slope"
    assert mismatch.confidence >= 0.95

    samples_23976 = [{**item, "shift_ms": 150.0 + (1 - 24000 / 25025) * item["start_ms"]} for item in samples]
    mismatch = detect_cadence_from_acoustic_samples(samples_23976)
    assert mismatch is not None and mismatch.cadence_type == CadenceType.PAL_TO_FILM_23976
    assert mismatch.speed_ratio == "24000/25025"


def test_detect_cadence_acoustic_film_to_pal():
    # Pente inverse 24 -> PAL 25 : 1 − 25/24 = −0.04167 (23.976 -> PAL 25 : −0.04271)
    samples = []
    times_s = [0, 200, 400, 600, 800, 1000]
    for ts in times_s:
        t_ms = ts * 1000.0
        shift = 50.0 + (1 - 25 / 24) * t_ms
        samples.append({"start_ms": t_ms, "shift_ms": shift, "confidence": 0.90})

    mismatch = detect_cadence_from_acoustic_samples(samples)
    assert mismatch is not None
    assert mismatch.cadence_type == CadenceType.FILM_24_TO_PAL
    assert mismatch.detection_method == "acoustic_slope"

    samples_23976 = [{**item, "shift_ms": 50.0 + (1 - 25025 / 24000) * item["start_ms"]} for item in samples]
    mismatch = detect_cadence_from_acoustic_samples(samples_23976)
    assert mismatch is not None and mismatch.cadence_type == CadenceType.FILM_23976_TO_PAL


def test_detect_cadence_acoustic_film_1000_1001():
    # Wildwood (2026) : anglais WEB 1080p (master 24 i/s) face au WEB iT 23,976, vidéos toutes deux
    # annoncées 23,976 : +1 ms/s, mesures réelles de l'analyse ponctuelle.
    measured = [(0.0, -2772.0), (1546.1, -1249.0), (3092.1, 297.0), (4638.2, 1835.0),
                (6180.2, 3366.0), (7730.3, 4923.0)]
    samples = [{"start_ms": ts * 1000.0, "shift_ms": shift, "confidence": 0.6} for ts, shift in measured]
    mismatch = detect_cadence_from_acoustic_samples(samples)
    assert mismatch is not None
    assert mismatch.speed_ratio == "1000/1001"
    assert mismatch.detection_method == "acoustic_slope"

    inverse = [{**item, "shift_ms": -item["shift_ms"]} for item in samples]
    mismatch = detect_cadence_from_acoustic_samples(inverse)
    assert mismatch is not None and mismatch.speed_ratio == "1001/1000"


def test_detect_cadence_acoustic_residual_composed_with_applied():
    # Métadonnées 24/25 appliquées, vitesse réelle 24000/25025 : résidu 1000/1001 sur l'axe converti.
    applied = detect_cadence_from_metadata("24/1", "25/1")
    residual = 1 - Fraction(24000, 25025) / Fraction(24, 25)
    samples = [{"start_ms": ts * 1000.0, "shift_ms": 80.0 + float(residual) * ts * 1000.0, "confidence": 0.8}
               for ts in (0, 1200, 2400, 3600, 4800, 6000)]
    mismatch = detect_cadence_from_acoustic_samples(samples, applied=applied)
    assert mismatch is not None and mismatch.speed_ratio == "24000/25025"
    # Sans rapport appliqué, le même résidu est un 1000/1001.
    assert detect_cadence_from_acoustic_samples(samples).speed_ratio == "1000/1001"


def test_detect_cadence_acoustic_1000_1001_rejects_cut_and_clock_drift():
    # Coupe de 120 ms vue par trois mesures sur 120 s : jamais une conversion.
    cut = [{"start_ms": 0.0, "shift_ms": 0.0, "confidence": 0.9},
           {"start_ms": 24_000.0, "shift_ms": 0.0, "confidence": 0.9},
           {"start_ms": 120_000.0, "shift_ms": 120.0, "confidence": 0.9}]
    assert detect_cadence_from_acoustic_samples(cut) is None
    # Dérive d'horloge de 0,8 ms/s : hors de la plage étroite du rapport exact 1000/1001.
    clock = [{"start_ms": ts * 1000.0, "shift_ms": 0.0008 * ts * 1000.0, "confidence": 0.9}
             for ts in (0, 1500, 3000, 4500, 6000, 7500)]
    assert detect_cadence_from_acoustic_samples(clock) is None


def test_detect_cadence_acoustic_no_drift_or_cut_jump():
    # Dérive constante (synchronisation normale)
    samples_flat = [
        {"start_ms": ts * 1000.0, "shift_ms": 120.0, "confidence": 0.9}
        for ts in [0, 200, 400, 600, 800, 1000]
    ]
    assert detect_cadence_from_acoustic_samples(samples_flat) is None

    # Coupure publicitaire (saut abrupt à 500s de +3000 ms) : pas une dérive linéaire
    samples_cut = [
        {"start_ms": 0.0, "shift_ms": 100.0, "confidence": 0.9},
        {"start_ms": 200000.0, "shift_ms": 100.0, "confidence": 0.9},
        {"start_ms": 400000.0, "shift_ms": 100.0, "confidence": 0.9},
        {"start_ms": 600000.0, "shift_ms": 3100.0, "confidence": 0.9},
        {"start_ms": 800000.0, "shift_ms": 3100.0, "confidence": 0.9},
        {"start_ms": 1000000.0, "shift_ms": 3100.0, "confidence": 0.9},
    ]
    assert detect_cadence_from_acoustic_samples(samples_cut) is None


# ── 4. build_cadence_audio_filter ─────────────────────────────────────────────

def test_build_cadence_audio_filter_atempo():
    mismatch = CadenceMismatch(
        cadence_type=CadenceType.PAL_TO_FILM_23976,
        source_fps=25.0,
        target_fps=23.976,
        speed_factor=24000.0 / 25025.0,
    )
    f_atempo = build_cadence_audio_filter(mismatch, CadenceAudioMethod.ATEMPO)
    assert f_atempo == "atempo=24000/25025"

    mismatch_24 = CadenceMismatch(
        cadence_type=CadenceType.PAL_TO_FILM_24,
        source_fps=25.0,
        target_fps=24.0,
        speed_factor=24.0 / 25.0,
    )
    assert build_cadence_audio_filter(mismatch_24, "atempo") == "atempo=24/25"


def test_build_cadence_audio_filter_asetrate():
    mismatch = CadenceMismatch(
        cadence_type=CadenceType.PAL_TO_FILM_23976,
        source_fps=25.0,
        target_fps=23.976,
        speed_factor=24000.0 / 25025.0,
    )
    f_asetrate = build_cadence_audio_filter(mismatch, CadenceAudioMethod.ASETRATE, sample_rate=48000)
    target_rate = round(48000 * (24000.0 / 25025.0))
    assert f_asetrate == f"asetrate={target_rate},aresample=48000"
    # Débit réel conservé ; inconnu : piste ramenée à 48 kHz avant asetrate (vitesse exacte).
    assert build_cadence_audio_filter(mismatch, CadenceAudioMethod.ASETRATE, sample_rate=44100) == (
        f"asetrate={round(44100 * 24000 / 25025)},aresample=44100")
    assert build_cadence_audio_filter(mismatch, CadenceAudioMethod.ASETRATE) == (
        f"aresample=48000,asetrate={target_rate},aresample=48000")


@pytest.mark.parametrize("rate, known", [(44100, True), (96000, True), (44100, False), (96000, False)])
def test_asetrate_cadence_duration_is_exact_for_any_sample_rate(tmp_path, rate, known):
    """10 s PAL → 23,976 : 10 × 25025/24000 s, quel que soit le débit de la piste."""
    import json
    import shutil
    import subprocess
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg absent")
    mismatch = CadenceMismatch(CadenceType.PAL_TO_FILM_23976, 25.0, 23.976, 24000.0 / 25025.0)
    graph = build_cadence_audio_filter(mismatch, CadenceAudioMethod.ASETRATE, sample_rate=rate if known else None)
    out = tmp_path / "out.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={rate}:duration=10",
                    "-af", graph, str(out)], check=True)
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=sample_rate",
                                       "-of", "json", str(out)], capture_output=True, text=True, check=True).stdout)
    assert float(probe["format"]["duration"]) == pytest.approx(10 * 25025 / 24000, abs=0.01)
    assert int(probe["streams"][0]["sample_rate"]) == (rate if known else 48000)


# ── 5. SyncCalibration serialization & time stretch ───────────────────────────

def test_sync_calibration_roundtrip_with_cadence():
    mismatch = CadenceMismatch(
        cadence_type=CadenceType.PAL_TO_FILM_23976,
        source_fps=25.0,
        target_fps=23.976,
        speed_factor=24000.0 / 25000.0,
        description="PAL 25 → 23.976 FPS (+4,1 %)",
    )
    calib = SyncCalibration(
        segments=(SyncSegment(0.0, 150.0),),
        confidence=0.98,
        cadence_mismatch=mismatch,
        cadence_audio_method="atempo",
    )

    data = calib.to_dict()
    assert "cadence_mismatch" in data
    assert data["cadence_mismatch"]["cadence_type"] == "pal_to_film_23976"
    assert data["cadence_audio_method"] == "atempo"

    restored = SyncCalibration.from_dict(data)
    assert restored.cadence_mismatch is not None
    assert restored.cadence_mismatch.cadence_type == CadenceType.PAL_TO_FILM_23976
    assert restored.cadence_audio_method == "atempo"
    assert any("PAL 25 → 23.976" in line for line in restored.summary_lines())


def test_sync_calibration_intervals_time_stretch():
    mismatch = CadenceMismatch(
        cadence_type=CadenceType.PAL_TO_FILM_23976,
        source_fps=25.0,
        target_fps=23.976,
        speed_factor=24000.0 / 25000.0,  # stretch ratio = 25000 / 24000 = 1.0416667
    )
    calib = SyncCalibration(
        segments=(SyncSegment(0.0, 100.0),),
        cadence_mismatch=mismatch,
    )

    # Intervalle de 60s à 65s dans le donneur PAL (60 000 ms -> 65 000 ms)
    # Après étirement : 60 000 * 25/24 = 62 500 ms + shift 100 = 62 600 ms
    # 65 000 * 25/24 = 67 708.33 ms + shift 100 = 67 808.33 ms
    intervals = list(calib.intervals(60_000.0, 65_000.0))
    assert len(intervals) == 1
    start, end = intervals[0]
    assert math.isclose(start, 62_600.0, abs_tol=1.0)
    assert math.isclose(end, 67_808.33, abs_tol=1.0)


# ── 6. Subtitle synchronization with cadence stretch ──────────────────────────

def test_subtitle_shift_with_cadence_mismatch():
    srt_text = """1
00:01:00,000 --> 00:01:05,000
Bonjour tout le monde !
"""
    mismatch = CadenceMismatch(
        cadence_type=CadenceType.PAL_TO_FILM_23976,
        source_fps=25.0,
        target_fps=23.976,
        speed_factor=24000.0 / 25000.0,
    )
    calib = SyncCalibration(
        segments=(SyncSegment(0.0, 200.0),),
        cadence_mismatch=mismatch,
    )

    result = shift_text(srt_text, calib, suffix=".srt")
    assert "Bonjour tout le monde !" in result
    # 60s * (25/24) = 62.5s + 0.2s = 62.7s -> 00:01:02,700
    assert "00:01:02,700" in result


# ── 7. physical_sync filter generation with cadence ───────────────────────────

def test_physical_sync_audio_filter_generation():
    mismatch = CadenceMismatch(
        cadence_type=CadenceType.PAL_TO_FILM_23976,
        source_fps=25.0,
        target_fps=23.976,
        speed_factor=24000.0 / 25025.0,
    )
    calib = SyncCalibration(
        segments=(SyncSegment(0.0, 0.0),),
        cadence_mismatch=mismatch,
        cadence_audio_method="atempo",
    )
    graph = audio_filter(calib, crossfade_ms=80)
    assert "atempo=24000/25025" in graph
    assert "[cadence_in]" in graph


def test_physical_sync_commands_forces_reencode_on_cadence():
    mismatch = CadenceMismatch(
        cadence_type=CadenceType.PAL_TO_FILM_23976,
        source_fps=25.0,
        target_fps=23.976,
        speed_factor=24000.0 / 25025.0,
    )
    calib = SyncCalibration(
        segments=(SyncSegment(0.0, 0.0),),  # Décalage 0 ms : sans cadence ce serait copié
        cadence_mismatch=mismatch,
    )
    track = TrackEntry(
        mkv_tid=1,
        track_type="audio",
        codec="EAC3",
        display_info="6 canaux 640 kbps",
        language="fre",
        title="VF PAL",
    )
    config = RemuxConfig(
        sources=[
            SourceInput(Path("dummy_master.mkv"), 0, []),
            SourceInput(Path("dummy_donor.mkv"), 1, [track]),
        ],
        output=Path("out.mkv"),
        track_order=[(1, 1, track.entry_id)],
        sync_mode="physical",
        sync_calibrations={"1": calib.to_dict()},
    )
    cmds = preparation_commands(config, Path("/tmp"), "ffmpeg")
    assert len(cmds) == 1
    _, _, cmd, _ = cmds[0]
    # Doit utiliser -filter_complex avec réencodage (pas -c:a copy)
    assert "-filter_complex" in cmd
    assert "-c:a" in cmd
    assert "copy" not in cmd

    # Débit de la piste (sonde du lancement) : asetrate le conserve au lieu de supposer 48 kHz.
    asetrate = SyncCalibration(segments=(SyncSegment(0.0, 0.0),), cadence_mismatch=mismatch, cadence_audio_method="asetrate")
    config.sync_calibrations = {"1": asetrate.to_dict()}
    _, _, cmd, _ = preparation_commands(
        config, Path("/tmp"), "ffmpeg", sample_rates={(Path("dummy_donor.mkv"), 1): 44100},
    )[0]
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert f"asetrate={round(44100 * 24000 / 25025)},aresample=44100" in graph


# ── 8. audio_sync_scan with acoustic slope detection fallback ─────────────────

def test_audio_sync_scanner_detects_acoustic_cadence(monkeypatch):
    from core.workflows.audio_sync import AudioSyncTrack
    from core.workflows.audio_sync_scan import AudioSyncScanner

    scanner = AudioSyncScanner("ffmpeg", "ffprobe")
    # Simuler duration = 1800s (30 min)
    monkeypatch.setattr(scanner, "duration", lambda track: 1800.0)
    monkeypatch.setattr(scanner, "_dialogue_free_downmixes", lambda *_a: None)
    monkeypatch.setattr(scanner, "_decoder_args", lambda _track: [])

    # Cible PAL 25 -> 24 (vitesse 24/25) : lue à `p × speed_factor` et convertie, le décalage
    # garde le résidu `1 − vitesse / speed_factor` (constant avec la bonne conversion).
    def fake_measure(ref, don, p, win, cadence_filter=None, speed_factor=1.0, **kwargs):
        shift = 200.0 + (1 - (24 / 25) / speed_factor) * (p * 1000.0)
        return shift, 0.92

    monkeypatch.setattr(scanner, "measure", fake_measure)

    logs = []
    calib = scanner.scan(
        AudioSyncTrack(Path("dummy_ref.mkv"), 1),
        AudioSyncTrack(Path("dummy_don.mkv"), 1),
        detect_cuts=False,
        drift_threshold_ms=25,
        log=lambda msg: logs.append(msg),
    )

    assert calib.cadence_mismatch is not None
    assert calib.cadence_mismatch.cadence_type == CadenceType.PAL_TO_FILM_24
    assert calib.cadence_mismatch.detection_method == "acoustic_slope"
    assert any("Différence de cadence détectée acoustiquement" in line for line in logs)
    # Décalage tiré des mesures refaites avec la conversion, pas de la chronologie brute.
    assert calib.segments[0].shift_ms == pytest.approx(200.0, abs=1.0)


def _drifting_scanner(monkeypatch, speed, cut_at_s=None, cut_ms=0.0):
    """Scanner dont la cible avance à `speed` (+ coupe éventuelle), mesures fidèles à la conversion."""
    from core.workflows.audio_sync_scan import AudioSyncScanner

    scanner = AudioSyncScanner("ffmpeg", "ffprobe")
    monkeypatch.setattr(scanner, "duration", lambda track: 7800.0)
    monkeypatch.setattr(scanner, "_dialogue_free_downmixes", lambda *_a: None)
    monkeypatch.setattr(scanner, "_decoder_args", lambda _track: [])

    def fake_measure(ref, don, p, win, cadence_filter=None, speed_factor=1.0, **kwargs):
        shift = -2830.0 + (1 - speed / speed_factor) * (p * 1000.0)
        if cut_at_s is not None and p >= cut_at_s:
            shift += cut_ms
        return shift, 0.9

    monkeypatch.setattr(scanner, "measure", fake_measure)
    return scanner


def test_audio_sync_scanner_acoustic_1000_1001_constant_after_conversion(monkeypatch):
    from core.workflows.audio_sync import AudioSyncTrack

    scanner = _drifting_scanner(monkeypatch, 1000 / 1001)
    logs = []
    calib = scanner.scan(AudioSyncTrack(Path("r.mkv"), 1), AudioSyncTrack(Path("d.mkv"), 1),
                         detect_cuts=False, drift_threshold_ms=25, cadence_audio_method="asetrate",
                         log=logs.append)
    assert calib.cadence_mismatch.speed_ratio == "1000/1001"
    assert calib.segments[0].shift_ms == pytest.approx(-2830.0, abs=1.0)
    assert all(abs(item["shift_ms"] + 2830.0) < 1.0 for item in calib.samples)


def test_audio_sync_scanner_acoustic_cadence_refused_when_not_constant(monkeypatch):
    from core.workflows.audio_sync import AudioSyncError, AudioSyncTrack

    # 1000/1001 plus une coupe de 400 ms : après conversion les décalages restent dispersés.
    scanner = _drifting_scanner(monkeypatch, 1000 / 1001, cut_at_s=4000.0, cut_ms=400.0)
    with pytest.raises(AudioSyncError, match="Dérive détectée"):
        scanner.scan(AudioSyncTrack(Path("r.mkv"), 1), AudioSyncTrack(Path("d.mkv"), 1),
                     detect_cuts=False, drift_threshold_ms=25, cadence_audio_method="asetrate",
                     log=lambda _m: None)


def test_audio_sync_scanner_residual_composed_with_metadata_cadence(monkeypatch):
    from core.workflows.audio_sync import AudioSyncTrack

    # Métadonnées 24/25, vitesse réelle 24000/25025 : la conversion totale remplace celle des métadonnées.
    scanner = _drifting_scanner(monkeypatch, 24000 / 25025)
    calib = scanner.scan(AudioSyncTrack(Path("r.mkv"), 1), AudioSyncTrack(Path("d.mkv"), 1),
                         detect_cuts=False, drift_threshold_ms=25, cadence_audio_method="asetrate",
                         cadence_mismatch=detect_cadence_from_metadata("24/1", "25/1"),
                         log=lambda _m: None)
    assert calib.cadence_mismatch.speed_ratio == "24000/25025"
    assert calib.segments[0].shift_ms == pytest.approx(-2830.0, abs=1.0)


# ── 9. prepare_matrix_episode with metadata cadence detection ─────────────────

def test_prepare_matrix_episode_with_cadence_auto_apply(monkeypatch, tmp_path):
    from core.workflows.hybrid_matrix import (
        HybridRecipe,
        MatrixEpisode,
        MatrixSource,
        SourceRole,
        prepare_matrix_episode,
    )
    from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry

    master_path = tmp_path / "Ep01_master.mkv"
    donor_path = tmp_path / "Ep01_donor.mkv"
    master_path.touch()
    donor_path.touch()

    # Master: 23.976 fps
    master_v = TrackEntry(0, "video", "HEVC", "1920×1080  23.976 fps", "eng", "")
    master_a = TrackEntry(1, "audio", "EAC3", "6 canaux 640 kbps", "eng", "")
    # Donneur: 25.0 fps
    donor_v = TrackEntry(0, "video", "AVC", "1920×1080  25.000 fps", "fre", "")
    donor_a = TrackEntry(1, "audio", "AC3", "6 canaux 448 kbps", "fre", "")

    mock_remux_config = RemuxConfig(
        sources=[
            SourceInput(master_path, 0, [master_v, master_a]),
            SourceInput(donor_path, 1, [donor_v, donor_a]),
        ],
        output=tmp_path / "out.mkv",
        track_order=[],
        sync_mode="container",  # Même si la recette était container, la cadence doit forcer physical
    )

    import core.jobs.remux_config
    monkeypatch.setattr(core.jobs.remux_config, "build_remux_config", lambda *args, **kwargs: mock_remux_config)

    # Mock audio scanner
    from core.workflows.audio_sync_scan import AudioSyncScanner
    dummy_calib = SyncCalibration(
        (SyncSegment(0.0, 50.0),),
        confidence=0.99,
        cadence_mismatch=CadenceMismatch(
            CadenceType.PAL_TO_FILM_23976, 25.0, 23.976, 24000.0 / 25025.0
        ),
    )
    monkeypatch.setattr(AudioSyncScanner, "scan", lambda self, *args, **kwargs: dummy_calib)

    class DummyLogger:
        def emit(self, level, msg):
            pass

    recipe = HybridRecipe(cadence_auto_apply=True, sync_mode="container")
    donor_src = MatrixSource("donor", donor_path, SourceRole.DONOR)
    ep = MatrixEpisode(season=1, episode=1, master_file=master_path, donor_files=[(donor_src, donor_path)])

    class DummyConfig:
        tool_ffmpeg = "ffmpeg"
        tool_ffprobe = "ffprobe"

    cfg, cal = prepare_matrix_episode(
        ep,
        recipe,
        tmp_path / "out",
        DummyConfig(),
        None,
        DummyLogger(),
    )

    assert cal is not None
    assert cal.cadence_mismatch is not None
    assert cal.cadence_mismatch.cadence_type == CadenceType.PAL_TO_FILM_23976
    # La présence de cadence doit avoir basculé sync_mode en "physical"
    assert cfg.sync_mode == "physical"
    assert ep.cadence_mismatch is not None


def test_audio_sync_scanner_with_cadence_and_detect_cuts(monkeypatch):
    from core.workflows.audio_sync import AudioSyncTrack
    from core.workflows.audio_sync_scan import AudioSyncScanner

    scanner = AudioSyncScanner("ffmpeg", "ffprobe")
    monkeypatch.setattr(scanner, "duration", lambda track: 1200.0)
    monkeypatch.setattr(scanner, "_dialogue_free_downmixes", lambda *_a: None)
    monkeypatch.setattr(scanner, "_decoder_args", lambda _track: [])

    # Simuler 2 segments avec un cut à 600s
    # Segment 1 (< 600s) : shift = 100ms
    # Segment 2 (>= 600s) : shift = 500ms
    measure_calls = []

    def fake_measure(ref, don, p, win, cadence_filter=None, speed_factor=1.0, **kwargs):
        measure_calls.append((p, cadence_filter, speed_factor))
        shift = 100.0 if p < 600.0 else 500.0
        return shift, 0.95

    monkeypatch.setattr(scanner, "measure", fake_measure)
    # Enveloppes avec une véritable jonction, déjà converties dans la cadence
    # référence : vérifier la transmission du filtre et les coordonnées donneur.
    import numpy as np
    rng = np.random.default_rng(18)
    donor_values = np.repeat(rng.uniform(.01, 1, 120000), 10)
    ref_values = np.zeros(1200500)
    ref_values[100:600100] = donor_values[:600000]
    ref_values[600500:1200500] = donor_values[600000:]
    envelope_calls = []

    def envelope(track, cadence_filter=None, downmix=None, abort=None):
        envelope_calls.append(cadence_filter)
        return ref_values if "ref" in track.source_path.name else donor_values

    monkeypatch.setattr(scanner, "envelope", envelope)

    mismatch = CadenceMismatch(
        CadenceType.PAL_TO_FILM_23976, 25.0, 23.976, 24000.0 / 25025.0
    )

    calib = scanner.scan(
        AudioSyncTrack(Path("dummy_ref.mkv"), 1),
        AudioSyncTrack(Path("dummy_don.mkv"), 1),
        detect_cuts=True,
        drift_threshold_ms=25,
        cadence_mismatch=mismatch,
    )

    assert len(calib.segments) == 2
    assert calib.segments[1].start_ms == pytest.approx(600000 * mismatch.speed_factor, abs=50)
    # Mesure exacte (asetrate) ; décodages parallèles : ordre d'appel libre.
    exact = "aresample=48000,asetrate=46034,aresample=48000"
    assert sorted(envelope_calls, key=str) == [None, exact]
    assert calib.cadence_mismatch == mismatch
    assert len(measure_calls) > 0
    # Mesures ponctuelles en asetrate ; sortie atempo : son écart mesuré ensuite (nul ici), face
    # aux mesures ponctuelles reprises telles quelles (aucune mesure exacte refaite).
    assert all(c[1] == exact for c in measure_calls[:6])
    assert {c[1] for c in measure_calls[6:]} == {"atempo=24000/25025"}
    assert len(measure_calls) == 6 + 4
    assert all(math.isclose(c[2], 24000.0 / 25025.0) for c in measure_calls)
    assert calib.cadence_audio_method == "atempo" and calib.segments[0].shift_ms == pytest.approx(100.0)


def test_parse_framerate_fraction_canonical_and_custom():
    from fractions import Fraction
    from core.workflows.cadence import parse_framerate_fraction

    assert parse_framerate_fraction("24000/1001") == Fraction(24000, 1001)
    assert parse_framerate_fraction("25/1") == Fraction(25, 1)
    assert parse_framerate_fraction(23.976) == Fraction(24000, 1001)
    assert parse_framerate_fraction(29.97) == Fraction(30000, 1001)
    assert parse_framerate_fraction(59.94) == Fraction(60000, 1001)
    assert parse_framerate_fraction(25.0) == Fraction(25, 1)
    assert parse_framerate_fraction(24.0) == Fraction(24, 1)
    assert parse_framerate_fraction("50/1 fps") == Fraction(50, 1)
    assert parse_framerate_fraction("500/21") == Fraction(24000, 1001)
    assert parse_framerate_fraction(None) is None


def test_detect_cadence_from_metadata_on_the_fly_custom_rates():
    from core.workflows.cadence import detect_cadence_from_metadata, build_cadence_audio_filter

    # NTSC 29,970 ↔ PAL 25 : télécinéma (4,1 % réels) ou vidéo native (aucun écart) ; les cadences
    # seules ne le disent pas, aucune conversion n'est supposée (et jamais 1001/1200 = 16,6 %).
    assert detect_cadence_from_metadata("25/1", "30000/1001") is None

    # Ratio calculé à la volée entre 23.976 (24000/1001) et 24.0 (24/1)
    mismatch_film = detect_cadence_from_metadata("24/1", "24000/1001")
    assert mismatch_film is not None
    # 24 / (24000/1001) = 24024 / 24000 = 1001 / 1000
    assert mismatch_film.speed_ratio == "1001/1000"
    assert build_cadence_audio_filter(mismatch_film) == "atempo=1001/1000"



def test_audio_sync_scanner_auto_falls_back_to_asetrate_when_atempo_never_correlates(monkeypatch):
    """Mode auto : donneur PAL non compensé → repli asetrate au lieu d'un échec."""
    from core.workflows.audio_sync import AudioSyncError, AudioSyncTrack
    from core.workflows.audio_sync_scan import AudioSyncScanner
    from core.workflows.cadence import detect_cadence_from_metadata

    scanner = AudioSyncScanner("ffmpeg", "ffprobe")
    monkeypatch.setattr(scanner, "duration", lambda track: 600.0)

    def fake_measure(ref, don, p, win, cadence_filter=None, speed_factor=1.0, **kwargs):
        if cadence_filter and "asetrate" in cadence_filter:
            return 0.0, 0.99
        raise AudioSyncError("pas de corrélation")

    monkeypatch.setattr(scanner, "measure", fake_measure)
    # L'heuristique spectrale suggère atempo : la mesure réelle doit primer.
    monkeypatch.setattr(
        scanner, "_analyze_cadence_pitch",
        lambda *a, **k: type("A", (), {"selected_method": "atempo", "details": "heuristique"})(),
    )
    logs: list[str] = []
    calib = scanner.scan(
        AudioSyncTrack(Path("ref.mkv"), 1),
        AudioSyncTrack(Path("don.mkv"), 1),
        cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"),
        cadence_audio_method="auto",
        log=logs.append,
    )

    assert calib.cadence_audio_method == "asetrate"
    assert any("repli automatique" in line for line in logs)


@pytest.mark.parametrize("method", ["asetrate", "atempo", "auto"])
@pytest.mark.parametrize("available", ["asetrate", "atempo"])
def test_measurement_fallback_respects_requested_output_method(monkeypatch, method, available):
    from core.workflows.audio_sync import AudioSyncError, AudioSyncTrack
    from core.workflows.audio_sync_scan import AudioSyncScanner

    scanner = AudioSyncScanner()
    monkeypatch.setattr(scanner, "duration", lambda _track: 600)
    monkeypatch.setattr(scanner, "_dialogue_free_downmixes", lambda *_args: None)
    monkeypatch.setattr(scanner, "_analyze_cadence_pitch", lambda *_args: None)

    def measure(*_args, cadence_filter=None, **_kwargs):
        if cadence_filter and available not in cadence_filter:
            raise AudioSyncError("Cette méthode ne corrèle pas")
        return 2000, 0.99

    monkeypatch.setattr(scanner, "measure", measure)
    reference, donor = AudioSyncTrack(Path("ref.mkv"), 0), AudioSyncTrack(Path("donor.mkv"), 0)
    kwargs = dict(cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"), cadence_audio_method=method)
    if method == "asetrate" and available == "atempo":
        with pytest.raises(AudioSyncError, match="Corrélation"):
            scanner.scan(reference, donor, **kwargs)
    else:
        calibration = scanner.scan(reference, donor, **kwargs)
        assert calibration.cadence_audio_method == (available if method == "auto" else method)
        assert calibration.cadence_method_auto is (method == "auto")
        assert calibration.segments[0].shift_ms == pytest.approx(2000)


@pytest.mark.parametrize("method", ["asetrate", "atempo", "auto"])
def test_cadence_measurement_compensates_requested_output_bias(monkeypatch, method):
    from core.workflows.audio_sync import AudioSyncTrack
    from core.workflows.audio_sync_scan import AudioSyncScanner

    scanner = AudioSyncScanner()
    monkeypatch.setattr(scanner, "duration", lambda _track: 600)
    monkeypatch.setattr(scanner, "_analyze_cadence_pitch", lambda *_args: None)
    monkeypatch.setattr(scanner, "measure", lambda *_a, cadence_filter=None, **_kw:
                        (120 if "asetrate" in cadence_filter else 137, 0.99))
    calibration = scanner.scan(AudioSyncTrack(Path("ref.mkv"), 0), AudioSyncTrack(Path("donor.mkv"), 0),
                               cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"),
                               cadence_audio_method=method)
    assert calibration.cadence_audio_method == ("atempo" if method == "auto" else method)
    assert calibration.segments[0].shift_ms == pytest.approx(120 if method == "asetrate" else 137)


def test_physical_audio_filter_uses_track_sample_rate_for_asetrate():
    from core.workflows.physical_sync import audio_filter
    from core.workflows.sync_calibration import SyncCalibration, SyncSegment
    mismatch = CadenceMismatch(CadenceType.PAL_TO_FILM_23976, 25.0, 23.976, 24000.0 / 25025.0)
    calibration = SyncCalibration((SyncSegment(0, 120),), cadence_mismatch=mismatch, cadence_audio_method="asetrate")
    assert f"asetrate={round(96000 * 24000 / 25025)},aresample=96000" in audio_filter(calibration, sample_rate=96000)
    assert "aresample=48000,asetrate=" in audio_filter(calibration)


@pytest.mark.parametrize("master, donor", [
    ("24000/1001", "30000/1001"),  # télécinéma NTSC : même vitesse audio
    ("25", "50"),                  # entrelacé / images doublées
    ("30000/1001", "60000/1001"),
])
def test_structural_frame_rate_differences_are_not_speed_changes(master, donor):
    from core.workflows.cadence import detect_cadence_from_metadata
    assert detect_cadence_from_metadata(master, donor) is None


def test_real_speed_changes_are_still_detected():
    from core.workflows.cadence import detect_cadence_from_metadata
    assert detect_cadence_from_metadata("24000/1001", "25").cadence_type == CadenceType.PAL_TO_FILM_23976
    assert detect_cadence_from_metadata("24", "24000/1001").speed_factor == pytest.approx(1.001)


# ── 8 bis. Confirmation d'une conversion déduite de la pente (_verify_acoustic_cadence) ───────

def _verify(monkeypatch, measure, samples, candidates, *, detect_cuts=True, mixes=None, durations=(7800.0, 7800.0),
            cancel=None):
    from core.workflows.audio_sync import AudioSyncTrack
    from core.workflows.audio_sync_scan import AudioSyncScanner

    scanner = AudioSyncScanner("ffmpeg", "ffprobe", cancel_event=cancel)
    ref, donor = AudioSyncTrack(Path("r.mkv"), 1), AudioSyncTrack(Path("d.mkv"), 1)
    monkeypatch.setattr(scanner, "duration", lambda track: durations[0] if track is ref else durations[1])
    monkeypatch.setattr(scanner, "measure", measure)
    return scanner._verify_acoustic_cadence(
        ref, donor, tuple(candidates), samples, mixes or [None] * len(samples), 60.0, 25.0, detect_cuts, {},
        lambda _m: None)


def _points(times_s, shift):
    return [{"start_ms": t * 1000.0, "shift_ms": shift(t), "confidence": 0.9} for t in times_s]


def test_verify_acoustic_cadence_cut_is_not_a_conversion(monkeypatch):
    # Une coupe de 850 ms vue par 4 mesures (pente proche de 1000/1001) : le rapport incline les
    # paliers, aucune paire voisine ne reste égale → écarté malgré une dispersion réduite.
    def cut(t):
        return 850.0 if t >= 500 else 0.0

    def measure(_r, _d, p, _w, cadence_filter=None, speed_factor=1.0, **_k):
        return (1 - 1 / speed_factor) * p * 1000.0 + cut(p), 0.9

    samples = _points((0, 200, 800, 1000), cut)
    assert _verify(monkeypatch, measure, samples, [detect_cadence_from_metadata("24000/1001", "24/1")]) is None


def test_verify_acoustic_cadence_pal_with_cut_keeps_the_right_ratio(monkeypatch):
    # Vrai 24/25 + coupe de 600 ms : le bon rapport laisse deux paliers, le faux (24000/25025) les incline.
    speed = 24 / 25

    def measure(_r, _d, p, _w, cadence_filter=None, speed_factor=1.0, **_k):
        return (1 - speed / speed_factor) * p * 1000.0 + (600.0 if p >= 3000 else 0.0), 0.9

    samples = _points((0, 1500, 3000, 4500, 6000, 7500), lambda t: (1 - speed) * t * 1000.0)
    wrong, right = detect_cadence_from_metadata("24000/1001", "25/1"), detect_cadence_from_metadata("24/1", "25/1")
    candidate, method, remeasured = _verify(monkeypatch, measure, samples, [wrong, right], durations=(7800.0, 7600.0))
    assert candidate.speed_ratio == "24/25" and method == "asetrate"
    assert [round(item["shift_ms"]) for item in remeasured] == [0, 0, 600, 600, 600, 600]
    # Sans analyse continue, une coupe n'est jamais confirmée.
    assert _verify(monkeypatch, measure, samples, [wrong, right], detect_cuts=False, durations=(7800.0, 7600.0)) is None


def test_verify_acoustic_cadence_lost_windows_reject(monkeypatch):
    # Remesures perdues après une coupe : la conversion n'est pas confirmée sur les seules premières.
    from core.workflows.audio_sync import AudioSyncError

    def measure(_r, _d, p, _w, cadence_filter=None, speed_factor=1.0, **_k):
        if p >= 4000:
            raise AudioSyncError("corrélation insuffisante")
        return -2830.0, 0.9

    samples = _points((0, 1500, 3000, 4500, 6000, 7500), lambda t: 0.001 * t * 1000.0)
    assert _verify(monkeypatch, measure, samples, [detect_cadence_from_metadata("24000/1001", "24/1")]) is None


def test_verify_acoustic_cadence_keeps_window_mix_and_falls_back_to_atempo(monkeypatch):
    from core.workflows.audio_sync import AudioSyncError

    calls = []
    mixes = [None, ("fl+fr", "fl+fr"), None, None]

    def measure(_r, _d, p, _w, cadence_filter=None, speed_factor=1.0, downmixes=None, **_k):
        calls.append((p, downmixes, cadence_filter))
        if "atempo" not in (cadence_filter or ""):
            raise AudioSyncError("seul atempo corrèle")
        if p == 2000 and downmixes is None:
            raise AudioSyncError("dialogues différents")
        return 10.0, 0.9

    samples = _points((0, 2000, 4000, 6000), lambda t: 0.001 * t * 1000.0)
    candidate, method, _ = _verify(monkeypatch, measure, samples, [detect_cadence_from_metadata("24000/1001", "24/1")],
                                   mixes=mixes)
    assert candidate.speed_ratio == "1000/1001" and method == "atempo"
    assert (2000.0, ("fl+fr", "fl+fr")) in [(p, mix) for p, mix, _f in calls]


def test_verify_acoustic_cadence_bounded_by_candidate_duration_and_cancellable(monkeypatch):
    import threading

    from core.workflows.audio_sync import AudioSyncError

    def measure(_r, _d, p, _w, cadence_filter=None, speed_factor=1.0, **_k):
        return 0.0, 0.9

    # 25/24 sur deux pistes de 1000 s : la cible convertie ne dure que 960 s, la fenêtre à 910 s déborde.
    samples = _points((0, 300, 600, 910), lambda t: 0.0)
    pal = detect_cadence_from_metadata("25/1", "24/1")
    assert _verify(monkeypatch, measure, samples, [pal], durations=(1000.0, 1000.0)) is None

    cancel = threading.Event()
    cancel.set()
    with pytest.raises(AudioSyncError, match="annulée"):
        _verify(monkeypatch, measure, samples, [pal], cancel=cancel)


def test_inaudible_pitch_choice_only_below_threshold():
    from core.workflows.cadence_pitch import analyze_cadence_pitch, inaudible_pitch_choice
    import numpy as np

    film = detect_cadence_from_metadata("24000/1001", "24/1")
    choice = inaudible_pitch_choice(film)
    assert choice is not None and choice.selected_method == "asetrate" and "choix de méthode" in choice.details
    # Sans échantillon exploitable : même choix, aucune mesure présentée.
    silent = np.zeros(10)
    assert analyze_cadence_pitch(silent, silent, silent, mismatch=film).selected_method == "asetrate"
    assert inaudible_pitch_choice(detect_cadence_from_metadata("24/1", "25/1")) is None


def test_verify_acoustic_cadence_tie_broken_by_residual_drift(monkeypatch):
    # Clip court, vrai 24/25 + coupe de 120 ms : les deux rapports PAL laissent 4/5 voisines égales ;
    # le faux (essayé en premier) y garde ≈ 20 ms de dérive par intervalle, le bon aucune.
    speed = 24 / 25

    def measure(_r, _d, p, _w, cadence_filter=None, speed_factor=1.0, **_k):
        return (1 - speed / speed_factor) * p * 1000.0 + (120.0 if p >= 50 else 0.0), 0.9

    samples = _points((0, 20, 40, 60, 80, 100), lambda t: (1 - speed) * t * 1000.0 + (120.0 if t >= 50 else 0.0))
    wrong, right = detect_cadence_from_metadata("24000/1001", "25/1"), detect_cadence_from_metadata("24/1", "25/1")
    candidate, _method, _ = _verify(monkeypatch, measure, samples, [wrong, right], durations=(190.0, 190.0))
    assert candidate.speed_ratio == "24/25"


def test_detect_cadence_acoustic_robust_to_one_cut():
    # Épisode de 40 min, vrai 1000/1001 + coupe médiane de 600 ms : la régression sort de la plage
    # (≈ 1,3 ms/s), la pente entre voisines reste celle du rapport.
    times = (0, 460, 920, 1380, 1840, 2300)
    samples = _points(times, lambda t: (1 - 1000 / 1001) * t * 1000.0 + (600.0 if t >= 1150 else 0.0))
    assert detect_cadence_from_acoustic_samples(samples).speed_ratio == "1000/1001"


def test_verify_acoustic_cadence_retries_every_window_in_atempo(monkeypatch):
    from core.workflows.audio_sync import AudioSyncError

    def measure(_r, _d, p, _w, cadence_filter=None, speed_factor=1.0, **_k):
        if p >= 4000 and "atempo" not in (cadence_filter or ""):
            raise AudioSyncError("asetrate ne corrèle plus")
        return 5.0, 0.9

    samples = _points((0, 2000, 4000, 6000), lambda t: 0.001 * t * 1000.0)
    candidate, method, remeasured = _verify(
        monkeypatch, measure, samples, [detect_cadence_from_metadata("24000/1001", "24/1")])
    assert method == "atempo" and len(remeasured) == 4


def test_audio_sync_scanner_acoustic_cadence_with_unmeasured_windows_needs_review(monkeypatch):
    from core.workflows.audio_sync import AudioSyncError, AudioSyncReviewRequired, AudioSyncTrack

    scanner = _drifting_scanner(monkeypatch, 1000 / 1001)
    base = scanner.measure

    def measure(ref, don, p, win, cadence_filter=None, speed_factor=1.0, **kwargs):
        if p >= 5000:
            raise AudioSyncError("corrélation insuffisante")
        return base(ref, don, p, win, cadence_filter=cadence_filter, speed_factor=speed_factor, **kwargs)

    monkeypatch.setattr(scanner, "measure", measure)
    with pytest.raises(AudioSyncReviewRequired):
        scanner.scan(AudioSyncTrack(Path("r.mkv"), 1), AudioSyncTrack(Path("d.mkv"), 1),
                     detect_cuts=False, drift_threshold_ms=25, cadence_audio_method="asetrate",
                     log=lambda _m: None)
    assert issubclass(AudioSyncReviewRequired, AudioSyncError)


def test_output_method_bias_keeps_each_window_mix(monkeypatch):
    from core.workflows.audio_sync import AudioSyncTrack
    from core.workflows.audio_sync_scan import AudioSyncScanner

    scanner = AudioSyncScanner("ffmpeg", "ffprobe")
    calls = []

    def measure(_r, _d, p, _w, cadence_filter=None, speed_factor=1.0, downmixes=None, **_k):
        calls.append((p, downmixes))
        return (82.0 if "atempo" in (cadence_filter or "") else 100.0), 0.9

    monkeypatch.setattr(scanner, "measure", measure)
    film = detect_cadence_from_metadata("24000/1001", "24/1")
    samples = _points((0, 1000, 2000), lambda t: 100.0)
    mixes = [None, ("fl+fr", "fl+fr"), None]
    calibration = scanner._with_output_method_bias(
        SyncCalibration((SyncSegment(0, 100.0),), 0.9, tuple(samples), cadence_mismatch=film,
                        cadence_audio_method="atempo"),
        AudioSyncTrack(Path("r.mkv"), 1), AudioSyncTrack(Path("d.mkv"), 1), samples, 60.0, "asetrate", {},
        lambda _m: None, None, mixes)
    assert calibration.segments[0].shift_ms == pytest.approx(82.0)
    assert all(mix == ("fl+fr", "fl+fr") for p, mix in calls if p == 1000.0)


def test_audio_sync_scanner_acoustic_cadence_disabled_by_setting(monkeypatch):
    from core.workflows.audio_sync import AudioSyncError, AudioSyncTrack

    # Conversion de cadence automatique désactivée : la dérive 1000/1001 n'est pas convertie.
    scanner = _drifting_scanner(monkeypatch, 1000 / 1001)
    with pytest.raises(AudioSyncError, match="Dérive détectée"):
        scanner.scan(AudioSyncTrack(Path("r.mkv"), 1), AudioSyncTrack(Path("d.mkv"), 1),
                     detect_cuts=False, drift_threshold_ms=25, cadence_audio_method="asetrate",
                     acoustic_cadence=False, log=lambda _m: None)


def test_cadence_pitch_on_silent_window_is_unusable(monkeypatch):
    import numpy as np

    from core.workflows.audio_sync import AudioSyncTrack
    from core.workflows.audio_sync_scan import AudioSyncScanner

    scanner = AudioSyncScanner("ffmpeg", "ffprobe")
    monkeypatch.setattr(scanner, "pitch_samples", lambda *_a, **_k: np.zeros(64000))
    pal = detect_cadence_from_metadata("24/1", "25/1")
    assert scanner._analyze_cadence_pitch(AudioSyncTrack(Path("r.mkv"), 1), AudioSyncTrack(Path("d.mkv"), 1),
                                          28.0, 0.0, pal) is None


def test_output_method_bias_honours_cancellation_after_last_measure(monkeypatch):
    import threading

    from core.workflows.audio_sync import AudioSyncError, AudioSyncTrack
    from core.workflows.audio_sync_scan import AudioSyncScanner

    cancel = threading.Event()
    scanner = AudioSyncScanner("ffmpeg", "ffprobe", cancel_event=cancel)

    def measure(_r, _d, p, _w, cadence_filter=None, speed_factor=1.0, **_k):
        if "atempo" in (cadence_filter or "") and p == 2000.0:
            cancel.set()
        return (82.0 if "atempo" in (cadence_filter or "") else 100.0), 0.9

    monkeypatch.setattr(scanner, "measure", measure)
    film = detect_cadence_from_metadata("24000/1001", "24/1")
    samples = _points((0, 1000, 2000), lambda t: 100.0)
    samples[2]["confidence"] = 0.1  # mesurée en dernier
    with pytest.raises(AudioSyncError, match="annulée"):
        scanner._with_output_method_bias(
            SyncCalibration((SyncSegment(0, 100.0),), 0.9, tuple(samples), cadence_mismatch=film,
                            cadence_audio_method="atempo"),
            AudioSyncTrack(Path("r.mkv"), 1), AudioSyncTrack(Path("d.mkv"), 1), samples, 60.0, "asetrate", {},
            lambda _m: None)
