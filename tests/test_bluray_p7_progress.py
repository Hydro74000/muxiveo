"""Progression de la lecture unique Blu-ray P7 : format des lignes, limitation, raccord de la préparation."""
from __future__ import annotations

from pathlib import Path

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


@pytest.mark.parametrize("block", [None, 1, 2, 3, 7])
def test_vectorised_nal_split_matches_the_sequential_start_code_search(monkeypatch, block):
    """Équivalence avec ``bytes.find`` ; blocs de recherche minuscules : codes de début à cheval sur deux blocs."""
    import random

    from core.bluray_p7 import survey as sv
    from core.bluray_p7.survey import annexb_nal_spans, annexb_nals

    if block is not None:
        monkeypatch.setattr(sv, "_SCAN_BYTES", block)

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


def test_digest_queue_stays_within_its_byte_budget(monkeypatch):
    import threading
    import time

    from core.bluray_p7 import survey as sv

    monkeypatch.setattr(sv, "_HASH_QUEUE_BYTES", 10_000)
    peak, lock = [0], threading.Lock()

    class Slow:
        def update(self, _data):
            time.sleep(0.001)

    hasher = sv._Hasher(threading.Event())
    original_run = hasher._run

    def watched_submit(digest, parts, size, submit=hasher.submit):
        submit(digest, parts, size)
        with lock:
            peak[0] = max(peak[0], hasher._queued)

    digest = Slow()
    for _ in range(50):
        watched_submit(digest, (b"x" * 3000,), 3000)
    hasher.stop()
    assert 0 < peak[0] <= 10_000 and original_run is not None
    single = sv._Hasher(threading.Event())
    single.submit(digest, (b"x" * 50_000,), 50_000)  # plus grand que la file : admis seul, jamais bloqué
    single.stop()


def test_relay_stops_at_once_when_a_digest_fails_even_if_the_reader_goes_silent(tmp_path, monkeypatch):
    import sys
    import time

    from core.bluray_p7 import survey as sv
    from core.bluray_p7.relay import relay
    from tests import _bluray_ts as ts

    class Broken:
        def update(self, _data):
            raise OSError("hachage impossible")

    monkeypatch.setattr(sv, "stream_digest", Broken)
    data = ts.join(ts.stream(0x1100, [ts.pes(bytes(3000), pts=9000 * k) for k in range(4000)]))
    source = tmp_path / "clip.bin"
    source.write_bytes(data[:sv.WINDOW + 192 * 64])
    reader = [sys.executable, "-c", f"import sys, time; sys.stdout.buffer.write(open({str(source)!r}, 'rb').read()); "
              "sys.stdout.flush(); time.sleep(60)"]
    passe = [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"]
    start = time.monotonic()
    with pytest.raises(OSError, match="hachage impossible"):
        relay(reader, passe, sv.StreamSurvey(tmp_path, {0x1100: "audio"}))
    assert time.monotonic() - start < 20


def test_cancellation_drops_pending_hashing_at_once(tmp_path, monkeypatch):
    """File d'empreintes pleine et hachage lent : à l'annulation, seul le morceau en cours finit, rien d'autre."""
    import sys
    import threading
    import time

    from core.bluray_p7 import survey as sv
    from core.bluray_p7.relay import RelayCancelled, relay
    from tests import _bluray_ts as ts

    hashed, lock = [0], threading.Lock()

    class Slow:
        def update(self, _data):
            time.sleep(0.05)
            with lock:
                hashed[0] += 1

        def hexdigest(self):
            return ""

    monkeypatch.setattr(sv, "stream_digest", Slow)
    monkeypatch.setattr(sv, "_HASH_QUEUE_BYTES", 20_000)
    data = ts.join(ts.stream(0x1100, [ts.pes(bytes(3000), pts=9000 * k) for k in range(4000)]))
    source = tmp_path / "clip.bin"
    source.write_bytes(data)
    reader = [sys.executable, "-c", f"import sys, time; sys.stdout.buffer.write(open({str(source)!r}, 'rb').read()); "
              "sys.stdout.flush(); time.sleep(60)"]
    passe = [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"]
    at_cancel: list[int] = []

    def cancelled() -> bool:
        with lock:
            if hashed[0] >= 5 and not at_cancel:
                at_cancel.append(hashed[0])
        return bool(at_cancel)

    with pytest.raises(RelayCancelled):
        relay(reader, passe, sv.StreamSurvey(tmp_path, {0x1100: "audio"}), cancelled=cancelled)
    assert hashed[0] - at_cancel[0] <= 1


def test_relay_reports_the_survey_failure_before_a_failure_of_its_closing(tmp_path):
    import sys

    from core.bluray_p7.relay import relay
    from core.bluray_p7.survey import WINDOW, StreamSurvey

    class Failing(StreamSurvey):
        def feed(self, raw):
            raise ValueError("défaut d'origine")

        def close(self):
            super().close()
            raise ValueError("défaut à la fermeture")

    reader = [sys.executable, "-c", f"import sys; sys.stdout.buffer.write(bytes({2 * WINDOW}))"]
    passe = [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"]
    with pytest.raises(ValueError, match="défaut d'origine"):
        relay(reader, passe, Failing(tmp_path, {}))
    other = tmp_path / "close"
    other.mkdir()

    class ClosingOnly(StreamSurvey):
        def close(self):
            super().close()
            raise ValueError("défaut à la fermeture")

    with pytest.raises(ValueError, match="défaut à la fermeture"):
        relay(reader, passe, ClosingOnly(other, {}))


def test_survey_of_a_video_pes_made_of_countless_tiny_nals_stays_within_bounded_memory(tmp_path):
    """PES vidéo de 10 Mio fait de deux millions de NAL minuscules, relevé sous une limite d'espace d'adressage
    (base + 384 Mio) : aucun objet n'est retenu NAL par NAL ; empreinte et taille égales à l'oracle séquentiel."""
    import subprocess
    import sys

    if not sys.platform.startswith("linux"):
        pytest.skip("RLIMIT_AS et /proc : Linux")
    code = f"""
import hashlib, resource, sys
sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})
from pathlib import Path
from core.bluray_p7.survey import StreamSurvey
from tests import _bluray_ts as ts
payload = b"\\0\\0\\1\\x26\\x01" * 2_000_000
data = ts.join(ts.stream(0x1011, [ts.pes(payload, pts=0, stream_id=0xE0), ts.pes(b"\\0\\0\\1\\x26", pts=9000, stream_id=0xE0)]))
expected = hashlib.sha1(b"\\0\\0\\0\\x02\\x26\\x01" * 2_000_000)
size = int(next(line.split()[1] for line in open("/proc/self/status") if line.startswith("VmSize:"))) * 1024
resource.setrlimit(resource.RLIMIT_AS, (size + (384 << 20), resource.RLIM_INFINITY))
survey = StreamSurvey(Path({str(tmp_path)!r}), {{0x1011: "video"}})
for at in range(0, len(data), 192 * 1365):
    survey.feed(data[at:at + 192 * 1365])
survey.close()
records = survey.pids[0x1011].records()
assert records["csize"].tolist()[0] == 6 * 2_000_000, records["csize"].tolist()
expected.update(b"\\0\\0\\0\\x01\\x26")
assert survey.pids[0x1011].digest() == expected.hexdigest()
print("ok")
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stderr[-2000:]


def test_digest_queue_counts_the_whole_pes_a_kept_view_retains(monkeypatch):
    """Une vue sur une petite NAL garde tout le PES en vie : soit le lot est copié à sa taille, soit le PES entier
    est compté dans le budget de la file."""
    from core.bluray_p7 import survey as sv

    submitted: list[tuple[tuple, int]] = []

    class Recorder:
        def submit(self, _digest, parts, size):
            submitted.append((parts, size))

    survey = sv.StreamSurvey.__new__(sv.StreamSurvey)
    survey._hasher = Recorder()
    payload = bytes(4 << 20) + b"\0\0\1\x26\x01"
    view = memoryview(payload)
    survey._submit_parts(None, [b"\0\0\0\2", view[-2:]], 6, len(payload))  # NAL minoritaire : copiée
    survey._submit_parts(None, [b"\0\0\0\2", view], len(payload) + 4, len(payload))  # PES couvert : vue gardée
    (small, small_size), (whole, whole_size) = submitted
    assert small == (b"\0\0\0\2\x26\x01",) and small_size == 6
    assert isinstance(whole[1], memoryview) and whole_size >= len(payload)


def test_digest_queue_counts_each_item_even_for_tiny_payloads(monkeypatch):
    """Cent mille PES minuscules en attente : chaque élément de file compte, la file reste bornée."""
    import threading

    from core.bluray_p7 import survey as sv

    monkeypatch.setattr(sv, "_HASH_QUEUE_BYTES", 1 << 20)
    hasher = sv._Hasher(threading.Event())
    gate = threading.Event()

    class Waiting:
        def update(self, _data):
            gate.wait()

    blocked = threading.Thread(target=lambda: [hasher.submit(Waiting(), (b"x",), 1) for _ in range(100_000)],
                               daemon=True)
    blocked.start()
    blocked.join(2)
    assert blocked.is_alive()  # file pleine : la soumission attend
    assert len(hasher._items) * sv._HASH_PART_OVERHEAD <= sv._HASH_QUEUE_BYTES
    gate.set()
    blocked.join(30)
    hasher.stop()


def test_digest_thread_releases_a_hashed_pes_before_returning_its_budget():
    import gc
    import threading
    import weakref

    from core.bluray_p7 import survey as sv

    class Payload(bytearray):
        pass

    hasher = sv._Hasher(threading.Event())
    payload = Payload(48 << 10)
    watched = weakref.ref(payload)

    class Digest:
        def update(self, _data):
            pass

    hasher.submit(Digest(), (memoryview(payload)[:16],), len(payload))
    del payload
    hasher.drain()
    gc.collect()
    assert watched() is None  # plus rien ne retient le PES une fois son budget rendu
    hasher.stop()


def test_digest_failure_does_not_keep_the_failed_pes_alive():
    import gc
    import threading
    import weakref

    from core.bluray_p7 import survey as sv

    class Payload(bytearray):
        pass

    class Broken:
        def update(self, _data):
            raise OSError("hachage impossible")

    hasher = sv._Hasher(threading.Event())
    payload = Payload(48 << 10)
    watched = weakref.ref(payload)
    hasher.submit(Broken(), (memoryview(payload)[:16],), len(payload))
    del payload
    with pytest.raises(OSError):
        hasher.drain()
    gc.collect()
    assert watched() is None and hasher.failed.is_set()
    with pytest.raises(OSError):
        hasher.stop()


def test_propagated_digest_failure_never_attaches_the_caller_frames_to_the_stored_error():
    import gc
    import threading
    import weakref

    from core.bluray_p7 import survey as sv

    class Payload(bytearray):
        pass

    class Broken:
        def update(self, _data):
            raise OSError("hachage impossible")

    hasher = sv._Hasher(threading.Event())
    hasher.submit(Broken(), (b"x",), 1)
    assert hasher.failed.wait(5)
    watched: list[weakref.ref] = []

    def finish_pes() -> None:  # cadre du relevé qui garde le PES
        payload = Payload(48 << 10)
        watched.append(weakref.ref(payload))
        hasher.submit(Broken(), (memoryview(payload)[:16],), len(payload))

    with pytest.raises(OSError, match="hachage impossible"):
        finish_pes()
    gc.collect()
    assert watched[0]() is None and hasher._failure.__traceback__ is None
    with pytest.raises(OSError, match="hachage impossible"):
        hasher.stop()


def test_digest_thread_refused_by_the_system_leaves_nothing_to_join(monkeypatch):
    import threading

    from core.bluray_p7 import survey as sv

    class Refused(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(sv.threading, "Thread", Refused)
    hasher = sv._Hasher(threading.Event())
    with pytest.raises(RuntimeError, match="can't start new thread"):
        hasher.submit(object(), (b"x",), 1)
    hasher.stop()  # rien à joindre, aucune erreur de fermeture


def test_head_probe_reports_its_read_failure_before_a_failure_of_closing_the_survey(tmp_path, monkeypatch):
    import sys

    from core.bluray_p7 import head as head_module
    from core.bluray_p7.survey import WINDOW, StreamSurvey

    class Failing(StreamSurvey):
        def feed(self, raw):
            raise ValueError("défaut de lecture")

        def close(self):
            super().close()
            raise ValueError("défaut à la fermeture")

    monkeypatch.setattr(head_module, "StreamSurvey", Failing)
    monkeypatch.setattr(head_module, "reader_command",
                        lambda *_a, **_k: [sys.executable, "-c", f"import sys; sys.stdout.buffer.write(bytes({2 * WINDOW}))"])
    with pytest.raises(ValueError, match="défaut de lecture"):
        head_module.probe_head(None, tmp_path, ffmpeg="ffmpeg", ffprobe="ffprobe",
                               needed={0: {"codec_type": "video", "codec_name": "hevc", "id": "0x1011"}},
                               cancelled=None)
