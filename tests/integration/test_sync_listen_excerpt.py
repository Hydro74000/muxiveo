"""Écoute recalée du Synchro Studio : l'extrait lu par recherche en entrée rend le même son que le rendu complet."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from core.workflows.cadence import detect_cadence_from_metadata
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from ui.panels.remux_panel.widgets.sync_studio_dialog import _aligned_listen_command, _listen_excerpt

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg requis")

_CADENCE = detect_cadence_from_metadata(25.0, 24000 / 1001)
_INVERSE = detect_cadence_from_metadata(24000 / 1001, 25.0)
_CASES = {
    "décalage": (SyncCalibration((SyncSegment(0, 300),)), 500.0),
    "coupe à saut négatif, écoute à la jonction": (
        SyncCalibration((SyncSegment(0, 300), SyncSegment(480_000, -200))), 480.3),
    "silence tardif": (SyncCalibration((SyncSegment(0, 0), SyncSegment(500_000, 10_000))), 500.5),
    "cadence asetrate": (SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=_CADENCE,
                                         cadence_audio_method="asetrate"), 520.0),
    "cadence atempo": (SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=_CADENCE,
                                       cadence_audio_method="atempo"), 520.0),
    "cadence atempo inverse": (SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=_INVERSE,
                                               cadence_audio_method="atempo"), 480.0),
}


def _lag(a: np.ndarray, b: np.ndarray, max_lag: int = 24000) -> int:
    """Décalage (échantillons) de ``b`` sur ``a`` par corrélation FFT, borné à ``max_lag``."""
    a, b = a - a.mean(), b - b.mean()
    size = 1 << (len(a) + len(b)).bit_length()
    corr = np.fft.irfft(np.fft.rfft(a, size) * np.conj(np.fft.rfft(b, size)), size)
    lags = np.r_[0:max_lag + 1, -max_lag:0]
    return int(lags[int(np.argmax(corr[lags]))])


_SIGNALS = {
    "bruit modulé": "volume='0.2+0.8*abs(sin(2*PI*t/1.7))':eval=frame",
    "salves brèves": "volume='if(lt(mod(t,0.37),0.04),1,0.02)':eval=frame",  # transitoires (cas le plus dur d'atempo)
}


@pytest.fixture(scope="module", params=list(_SIGNALS))
def source(request, tmp_path_factory) -> Path:
    """10 min de bruit pink, 48 kHz stéréo, FLAC : modulé lentement, ou en salves brèves."""
    path = tmp_path_factory.mktemp("listen") / "source.mka"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anoisesrc=d=600:c=pink:r=48000:a=0.4:seed=3",
                    "-af", _SIGNALS[request.param], "-ac", "2", "-c:a", "flac", str(path)],
                   check=True, capture_output=True, timeout=180)
    return path


def _render(source: Path, calibration: SyncCalibration, start_s: float, out: Path, *, excerpt: bool,
            sample_rate: int | None = None) -> np.ndarray:
    command = _aligned_listen_command("ffmpeg", ["-i", str(source)], 0, calibration, start_s, 80, out, excerpt=excerpt,
                                      sample_rate=sample_rate)
    subprocess.run(command, check=True, capture_output=True, timeout=300)
    data = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-ac", "1", "-f", "s16le", "-"],
                          check=True, capture_output=True, timeout=60).stdout
    return np.frombuffer(data, dtype="<i2").astype(float)


@pytest.mark.parametrize("case", list(_CASES))
def test_excerpt_renders_like_the_full_listen(source: Path, tmp_path: Path, case: str) -> None:
    calibration, start_s = _CASES[case]
    assert _listen_excerpt(calibration, start_s) is not None  # chemin de l'extrait réellement exercé
    full = _render(source, calibration, start_s, tmp_path / "full.wav", excerpt=False)
    part = _render(source, calibration, start_s, tmp_path / "part.wav", excerpt=True)
    size = min(len(full), len(part))
    assert size >= 48000 * 14
    a, b = full[:size], part[:size]
    tail_a, tail_b = a[-48000 * 4:], b[-48000 * 4:]  # partie sonore (la fenêtre peut s'ouvrir dans un silence)
    lag = abs(_lag(tail_a, tail_b))
    if calibration.active_cadence is not None:
        # Conversion de cadence : le rééchantillonneur (asetrate) et les fenêtres glissantes (atempo) dépendent du
        # point de départ ; extrait aligné (asetrate : à l'échantillon ; atempo : à 1 ms) et même enveloppe sonore.
        assert lag <= (960 if calibration.cadence_audio_method == "atempo" else 1)
        if calibration.cadence_audio_method == "atempo":
            # Fenêtres glissantes d'atempo : écart local mesuré sur ces signaux (≈ 4 ms sur bruit modulé, ≈ 13 ms
            # sur salves brèves, sans convergence avec un préroulage plus long) ; borne du test 20 ms, sous les
            # seuils de perception d'un décalage (ITU-R BT.1359 : 45 / 125 ms). Toutes les secondes, dernière comprise.
            local = [abs(_lag(a[i:i + 48000], b[i:i + 48000], 1920)) for i in range(0, size - 48000 + 1, 48000)]
            assert max(local) <= 960
        # Enveloppe par tranches de 50 ms (100 ms pour atempo : son écart local déplace une salve de 40 ms d'une
        # tranche de 50 ms à la suivante).
        span = 4800 if calibration.cadence_audio_method == "atempo" else 2400
        usable = size // span * span
        envelope_a = np.abs(a[:usable]).reshape(-1, span).mean(axis=1)
        envelope_b = np.abs(b[:usable]).reshape(-1, span).mean(axis=1)
        assert np.corrcoef(envelope_a, envelope_b)[0, 1] > 0.98
        return
    assert lag <= 1  # même instant, à l'échantillon près
    # Même son, fondus et silences compris (rééchantillonneur : quelques unités d'écart au plus).
    assert np.abs(a - b).max() <= 0.01 * max(1.0, np.abs(a).max())
    # Les 50 premières millisecondes : fondu d'entrée de la jonction ou silence, identiques.
    assert np.abs(a[:2400] - b[:2400]).max() <= 0.01 * max(1.0, np.abs(a).max())


def test_excerpt_at_44100_hz_matches_the_physical_rewrite_rate(tmp_path_factory, tmp_path: Path) -> None:
    """Piste à 44,1 kHz accélérée (23,976 → 25 i/s, asetrate) : rendu complet au débit réel (graphe de la réécriture
    physique) et extrait alignés à l'échantillon après une demi-heure de source ; la chaîne à 48 kHz d'avant
    dérivait. Source WAV : recherche exacte à l'échantillon (un MKA date ses trames à la milliseconde, ±0,5 ms)."""
    source = tmp_path_factory.mktemp("listen441") / "source.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anoisesrc=d=1800:c=pink:r=44100:a=0.4:seed=5",
                    "-af", "volume='0.2+0.8*abs(sin(2*PI*t/1.3))':eval=frame", "-c:a", "pcm_s16le", str(source)],
                   check=True, capture_output=True, timeout=600)
    calibration = SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=detect_cadence_from_metadata(24000 / 1001, 25.0),
                                  cadence_audio_method="asetrate")
    start = 1700.0
    full = _render(source, calibration, start, tmp_path / "full.wav", excerpt=False, sample_rate=44100)

    def lag(part: np.ndarray) -> int:
        size = min(len(full), len(part))
        return abs(_lag(full[size - 44100 * 4:size], part[size - 44100 * 4:size]))

    assert lag(_render(source, calibration, start, tmp_path / "part.wav", excerpt=True, sample_rate=44100)) <= 1
    # Chaîne ramenée à 48 kHz (débit non transmis) : autre arrondi d'asetrate, l'extrait s'écarte nettement.
    assert lag(_render(source, calibration, start, tmp_path / "old.wav", excerpt=True)) > 40
