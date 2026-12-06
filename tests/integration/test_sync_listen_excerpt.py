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
_CASES = {
    "décalage": (SyncCalibration((SyncSegment(0, 300),)), 500.0),
    "coupe à saut négatif, écoute à la jonction": (
        SyncCalibration((SyncSegment(0, 300), SyncSegment(480_000, -200))), 480.3),
    "silence tardif": (SyncCalibration((SyncSegment(0, 0), SyncSegment(500_000, 10_000))), 500.5),
    "cadence asetrate": (SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=_CADENCE,
                                         cadence_audio_method="asetrate"), 520.0),
    "cadence atempo": (SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=_CADENCE,
                                       cadence_audio_method="atempo"), 520.0),
}


@pytest.fixture(scope="module")
def source(tmp_path_factory) -> Path:
    """10 min de bruit modulé (corrélation sans ambiguïté), 48 kHz stéréo, FLAC."""
    path = tmp_path_factory.mktemp("listen") / "source.mka"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anoisesrc=d=600:c=pink:r=48000:a=0.4:seed=3",
                    "-af", "volume='0.2+0.8*abs(sin(2*PI*t/1.7))':eval=frame", "-ac", "2", "-c:a", "flac", str(path)],
                   check=True, capture_output=True, timeout=180)
    return path


def _render(source: Path, calibration: SyncCalibration, start_s: float, out: Path, *, excerpt: bool) -> np.ndarray:
    command = _aligned_listen_command("ffmpeg", ["-i", str(source)], 0, calibration, start_s, 80, out, excerpt=excerpt)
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
    corr = np.correlate(tail_a - tail_a.mean(), tail_b - tail_b.mean(), "full")
    lag = abs(int(np.argmax(corr)) - (len(tail_a) - 1))
    if calibration.active_cadence is not None:
        # Conversion de cadence : le rééchantillonneur (asetrate) et les fenêtres glissantes (atempo) dépendent du
        # point de départ ; extrait aligné (asetrate : à l'échantillon ; atempo : à 1 ms) et même enveloppe sonore.
        assert lag <= (48 if calibration.cadence_audio_method == "atempo" else 1)
        usable = size // 2400 * 2400
        envelope_a = np.abs(a[:usable]).reshape(-1, 2400).mean(axis=1)
        envelope_b = np.abs(b[:usable]).reshape(-1, 2400).mean(axis=1)
        assert np.corrcoef(envelope_a, envelope_b)[0, 1] > 0.98
        return
    assert lag <= 1  # même instant, à l'échantillon près
    # Même son, fondus et silences compris (rééchantillonneur : quelques unités d'écart au plus).
    assert np.abs(a - b).max() <= 0.01 * max(1.0, np.abs(a).max())
    # Les 50 premières millisecondes : fondu d'entrée de la jonction ou silence, identiques.
    assert np.abs(a[:2400] - b[:2400]).max() <= 0.01 * max(1.0, np.abs(a).max())
