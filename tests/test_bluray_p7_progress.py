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


def test_log_prefilter_keeps_every_line_a_diagnostic_pattern_retains():
    """Tri préalable du journal de la passe : chaque motif retenu passe le tri, le bruit ``debug`` non."""
    from core.bluray_p7 import relay

    retained = [
        "[mpegts @ 0x1] [debug] DTS discontinuity in stream 3: packet 4 with DTS 1, packet 5 with DTS 9",
        "[in#0/mpegts @ 0x1] [debug] timestamp discontinuity for stream #0:1 (id=4353, type=audio): -12, new offset",
        "[mpegts @ 0x1] [debug] Continuity check failed for pid 4113 expected 3 got 5",
        "[mpegts @ 0x1] [warning] PES packet size mismatch",
        "[mpegts @ 0x1] [error] Packet corrupt (stream = 2, dts = 9).",
        "[mpegts @ 0x1] [warning] TEI flag set",
        "[hevc @ 0x1] [error] Invalid data found when processing input",
        "[matroska @ 0x1] [warning] Non-monotonic DTS; previous: 9, current: 8",
        "[matroska @ 0x1] [error] Application provided invalid, non monotonically increasing dts to muxer",
        "[vost#0:1/copy @ 0x1] [warning] Dropping packet", "[matroska @ 0x1] [warning] Discarding packet",
        "[matroska @ 0x1] [error] Too many packets buffered for output stream 0:1.",
        "[matroska @ 0x1] [warning] Timestamps are unset in a packet for stream 3.",
        "[matroska @ 0x1] [warning] Codec for stream 1 does not use global headers but container format requires "
        "global headers; did not produce proper pts",
        "[pgs_frame_merge @ 0x1] [error] Failed to parse PGS segment",
        "  Stream #0:2[0x1100]: Audio: dts (DTS-HD MA)", "[fatal] anything",
    ]
    for line in retained:
        assert relay._relevant(line), line
    for line in ("[hevc @ 0x1] [debug] Decoding SEI", "[matroska @ 0x1] [debug] Writing block of size 9 with pts 1",
                 "[hevc @ 0x1] [debug] nal_unit_type: 39(SEI_PREFIX), nuh_layer_id: 0, temporal_id: 0"):
        assert not relay._relevant(line), line
    # Tout motif du classement : ses exemples retenus ci-dessus sont bien classés (le tri ne masque rien).
    diagnostics = relay.Diagnostics()
    for line in retained:
        diagnostics.consume(line)
    diagnostics.finish()
    kinds = {kind for kind, _key in diagnostics.counts}
    assert {"correction", "continuity", "transport", "muxer", "error"} <= kinds
