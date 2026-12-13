"""Mesure de sous-titres simulée pour les tests (``SubtitleSyncScanner.measure`` remplacé)."""

from __future__ import annotations

from typing import Any, Callable

from core.subtitles.match import SubtitleSyncMeasurement
from core.workflows.sync_calibration import SyncCalibration


def measured(result: SyncCalibration | Callable[..., SyncCalibration], *, method: str = "text") -> Callable[..., Any]:
    """Remplaçant de ``SubtitleSyncScanner.measure`` : mesure sans couple portant ``result`` (calibration, ou
    fonction des arguments de l'appel qui la rend)."""

    def measure(_self: Any, *args: Any, **kwargs: Any) -> SubtitleSyncMeasurement:
        calibration = result(*args, **kwargs) if callable(result) else result
        return SubtitleSyncMeasurement.unpaired(calibration, method=method, confidence=calibration.confidence)

    return measure
