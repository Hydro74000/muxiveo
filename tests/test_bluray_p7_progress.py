"""Progression de la lecture unique Blu-ray P7 : format des lignes, limitation, raccord de la préparation."""
from __future__ import annotations

from core.bluray_p7 import progress as bp


def test_lines_round_trip_and_other_lines_are_ignored():
    assert bp.progress_label(bp.progress_line(bp.READING, 0.423)) == (bp.READING, 42)
    assert bp.progress_label(bp.progress_line(bp.CHECKS, None)) == (bp.CHECKS, None)
    assert bp.progress_label(bp.progress_line(bp.ASSEMBLY, 1.7)) == (bp.ASSEMBLY, 100)
    for line in ("Assemblage Matroska : 12% (3 paquets, 1.0 Mio)", "frame=  12 fps=3", "Blu-ray P7 : lecture"):
        assert bp.progress_label(line) is None


def test_throttle_keeps_phase_changes_and_drops_repeats(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(bp.time, "monotonic", lambda: clock[0])
    lines: list[str] = []
    phases: list[str] = []
    report = bp.throttled(lines.append, started=phases.append)
    report(bp.READING, 0.0)
    report(bp.READING, 0.5)          # trop tôt : ignoré
    clock[0] = 1.0
    report(bp.READING, 0.5)
    report(bp.READING, 0.5)          # même pourcentage : ignoré
    report(bp.CHECKS, None)          # changement de phase : toujours transmis
    report(bp.ASSEMBLY, 0.1)
    assert lines == [bp.progress_line(bp.READING, 0.0), bp.progress_line(bp.READING, 0.5),
                     bp.progress_line(bp.CHECKS, None), bp.progress_line(bp.ASSEMBLY, 0.1)]
    assert phases == [bp.READING, bp.CHECKS, bp.ASSEMBLY]
