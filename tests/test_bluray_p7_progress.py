"""Progression de la lecture unique Blu-ray P7 : format des lignes, limitation, raccord de la préparation."""
from __future__ import annotations

import pytest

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


def _reference_nals(data: bytes) -> list[bytes]:
    """Découpage d'origine (``bytes.find`` séquentiel), oracle du découpage vectoriel."""
    starts, index = [], data.find(b"\0\0\1")
    while index >= 0:
        starts.append(index + 3)
        index = data.find(b"\0\0\1", index + 3)
    nals = []
    for rank, start in enumerate(starts):
        end = starts[rank + 1] - 3 if rank + 1 < len(starts) else len(data)
        nal = data[start:end].rstrip(b"\0")
        if nal:
            nals.append(nal)
    return nals


def test_vectorised_nal_split_matches_the_sequential_start_code_search():
    import random

    from core.bluray_p7.survey import annexb_nal_spans, annexb_nals

    rng = random.Random(3)
    cases = [b"", b"\0", b"\0\0\1", b"\0\0\0\1", b"\0\0\1\0\0\1", b"\0\0\1\x40\0\0\0", b"xx\0\0\1\x26\x01\0\0\1",
             b"\0\0\0\1\x40\x01\0\0\1\0\0\0\1\x42"]
    alphabet = b"\0\0\0\0\1\1\x40\x26\xff"
    cases += [bytes(rng.choice(alphabet) for _ in range(rng.randrange(1, 400))) for _ in range(2000)]
    for data in cases:
        assert list(annexb_nals(data)) == _reference_nals(data), data
        assert [data[a:b] for a, b in annexb_nal_spans(bytearray(data))] == _reference_nals(data), data


def test_payload_bytes_match_the_column_mask_for_every_adaptation_layout():
    import numpy as np

    from core.bluray_p7.survey import M2TS_PACKET, _payload_bytes

    rng = np.random.default_rng(5)
    columns = np.arange(M2TS_PACKET)
    for rows in (1, 2, 7, 64):
        for special in (0.0, 0.1, 1.0):
            packets = rng.integers(0, 256, size=(rows, M2TS_PACKET), dtype=np.uint8)
            offset = np.where(rng.random(rows) < special, rng.integers(9, M2TS_PACKET, rows), 8).astype(np.int16)
            for header in (packets, np.asfortranarray(packets)):  # contigu ou non
                expected = header[columns[None, :] >= offset[:, None]].tobytes()
                assert _payload_bytes(header, offset) == expected


def test_relay_delivers_every_byte_of_a_slow_irregular_reader_across_windows(tmp_path):
    """Support lent (disque dur, SATA) : le lecteur livre des morceaux irréguliers ; chaque fenêtre est complétée
    avant d'être transmise, la queue hors paquet entier passe à la passe et reste hors du relevé."""
    import sys

    from core.bluray_p7.relay import relay
    from core.bluray_p7.survey import WINDOW, StreamSurvey

    source, received = tmp_path / "clip.bin", tmp_path / "received.bin"
    data = bytes(range(256)) * ((2 * WINDOW + WINDOW // 2) // 256) + b"tail!"
    source.write_bytes(data)
    reader = [sys.executable, "-c",
              "import random, sys, time\n"
              f"data = open({str(source)!r}, 'rb').read(); out = sys.stdout.buffer; rng = random.Random(1); at = 0\n"
              "while at < len(data):\n"
              "    size = rng.choice((1, 191, 4096, 65536, 1048576)); out.write(data[at:at + size]); out.flush()\n"
              "    at += size\n"
              "    if rng.random() < 0.02: time.sleep(0.005)\n"]
    passe = [sys.executable, "-c", f"import sys; open({str(received)!r}, 'wb').write(sys.stdin.buffer.read())"]
    survey = StreamSurvey(tmp_path, {})
    result = relay(reader, passe, survey)
    assert (result.delivered_bytes, result.reader_code, result.pass_code) == (len(data), 0, 0)
    assert received.read_bytes() == data
    assert survey.delivered_bytes == len(data) - len(data) % 192


def test_survey_digests_wait_for_the_digest_thread_and_its_failures_surface(tmp_path, monkeypatch):
    """Empreintes calculées par un fil dédié : lues avant la fermeture, elles attendent le hachage ; une erreur de
    hachage est rendue au relevé (morceau suivant ou fermeture), jamais perdue."""
    import contextlib
    import hashlib

    from core.bluray_p7 import survey as sv
    from tests import _bluray_ts as ts

    payloads = [bytes([k]) * 3000 for k in range(40)]
    data = ts.join(ts.stream(0x1100, [ts.pes(p, pts=9000 * k) for k, p in enumerate(payloads)]))
    survey = sv.StreamSurvey(tmp_path, {0x1100: "audio"})
    survey.feed(data)
    assert survey.pids[0x1100].digest() == hashlib.sha1(b"".join(payloads[:-1])).hexdigest()  # dernier PES ouvert
    survey.close()
    assert survey.pids[0x1100].digest() == hashlib.sha1(b"".join(payloads)).hexdigest()

    class Broken:
        def update(self, _data):
            raise OSError("hachage impossible")

    monkeypatch.setattr(sv, "stream_digest", Broken)
    other = tmp_path / "broken"
    other.mkdir()
    failing = sv.StreamSurvey(other, {0x1100: "audio"})
    with pytest.raises(OSError, match="hachage impossible"):
        failing.feed(data)
        failing.close()
    with contextlib.suppress(OSError):
        failing.close()  # fermeture après l'erreur : le fil des empreintes est arrêté
    assert failing._hasher._thread is None
