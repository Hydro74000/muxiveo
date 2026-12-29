"""Pistes image hors Matroska par FFmpeg réel : M2TS vers 600 s, MP4, ``.idx``/``.sub`` multipiste, annulation."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from core.subtitles.cues import SubtitleSyncError
from core.subtitles.sources import load_bitmap_pair, read_bitmap_track, source_key
from core.subtitles.store import SubtitleTrackStore
from core.subtitles.vobsub import screen_states as vobsub_screen_states
from core.subtitles.vobsub import track_from_blocks as vobsub_from_blocks
from core.workflows.common.audio_timestamps import ffmpeg_input_origin
from core.workflows.common.ffmpeg_runtime import ffmpeg_origin_follows_retained_streams
from tests.test_subtitles_pgs import GLYPH, _el, _uint, clear, show, sup
from tests.test_subtitle_sources import _with_track_scale
from tests.test_subtitles_pgs import _mkv as pgs_mkv
from tests.test_subtitles_vobsub import PALETTE, PRIVATE, shown
from tests.test_subtitles_vobsub import _mkv as vobsub_mkv

pytestmark = pytest.mark.skipif(not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
                                reason="FFmpeg et FFprobe requis")

SETS = ((1.0, show()), (3.0, clear()), (5.0, show(GLYPH[::-1], x=300)), (7.0, clear()))


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True, timeout=120)


def _probe(path: Path, *entries: str) -> dict:
    result = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", *entries, "-of", "json",
                             str(path)], check=True, timeout=60, capture_output=True, text=True)
    return json.loads(result.stdout)


def _raw_starts(bitmap, path: Path) -> list[float]:
    """Débuts des répliques rendus à l'axe brut du fichier (origine de FFmpeg rajoutée)."""
    origin_ms = ffmpeg_input_origin(_probe(path), [bitmap.stream_index]) * 1000
    return [round(cue.start_ms + origin_ms, 3) for cue in bitmap.cues()]


@pytest.mark.parametrize("audio_offset", ["0", "3"])  # son avant, puis après le premier sous-titre
def test_m2ts_near_600_s_is_read_on_the_source_axis_of_its_subtitle_stream(tmp_path, audio_offset) -> None:
    sup_path = tmp_path / "film.sup"
    sup_path.write_bytes(sup(*SETS))
    m2ts = tmp_path / "film.m2ts"
    _ffmpeg("-itsoffset", audio_offset, "-f", "lavfi", "-i", "sine=d=10", "-i", str(sup_path), "-map", "0", "-map",
            "1", "-c:a", "mp2", "-c:s", "copy", "-output_ts_offset", "600", str(m2ts))
    bitmap = read_bitmap_track(m2ts, "0:s:0")
    direct = read_bitmap_track(sup_path)
    assert (bitmap.reader, bitmap.origin_ns, direct.reader) == ("ffmpeg", 0, "sup")
    # Oracle : PTS brut du premier jeu − origine que ce FFmpeg retire (son plus tardif de 3 s : sous-titre en négatif
    # pour un FFmpeg corrigé, à zéro pour 6.0 → 6.1.6 / 7.1.5).
    payload = _probe(m2ts, "-show_packets")
    first = min(float(packet["pts_time"]) for packet in payload["packets"]
                if packet["stream_index"] == bitmap.stream_index)
    origin = ffmpeg_input_origin(payload, [bitmap.stream_index], ffmpeg="ffmpeg")
    assert first > 600 and bitmap.cues()[0].start_ms == pytest.approx((first - origin) * 1000, abs=1)
    early = audio_offset == "3" and not ffmpeg_origin_follows_retained_streams("ffmpeg")
    assert (bitmap.cues()[0].start_ms < 0) == early
    shift = bitmap.cues()[0].start_ms - direct.cues()[0].start_ms
    assert [(c.start_ms - shift, c.end_ms - shift) for c in bitmap.cues()] == [(c.start_ms, c.end_ms)
                                                                               for c in direct.cues()]
    assert [s.key for s in bitmap.track.states] == [s.key for s in direct.track.states]


def test_mp4_vobsub_is_read_like_its_matroska_source(tmp_path) -> None:
    mkv, mp4 = tmp_path / "vob.mkv", tmp_path / "vob.mp4"
    vobsub_mkv(mkv, [(1000, 2500, shown()), (4000, 2500, shown(x=300))])  # durées : le muxeur MP4 les exige
    # Vidéo dès zéro : seul, le sous-titre commencerait le fichier (départ commun, plus écrit par FFmpeg master).
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-copyts", "-i", str(mkv), "-map", "0:v", "-map", "1",
            "-c:v", "mpeg4", "-c:s", "copy", str(mp4))
    native, streamed = read_bitmap_track(mkv), read_bitmap_track(mp4)
    assert (native.reader, streamed.reader) == ("matroska", "ffmpeg")
    exact, relayed = native.track.params.palette, streamed.track.params.palette
    # Palette d'un MP4 stockée en YCbCr : FFmpeg master la rend à ±2 par composante (aller-retour RGB ↔ YCbCr).
    assert len(relayed) == len(exact) and all(abs((x >> shift & 255) - (y >> shift & 255)) <= 2
                                              for x, y in zip(exact, relayed) for shift in (0, 8, 16))
    # Mêmes paquets : états recalculés avec la palette et le plan du MKV identiques à ceux du MKV.
    common = vobsub_screen_states(streamed.track.packets, native.track.params)
    assert [s.key for s in common] == [s.key for s in native.track.states]
    assert len(streamed.track.states) == len(native.track.states)
    assert _raw_starts(streamed, mp4) == _raw_starts(native, mkv) == [1000.0, 4000.0]


def _pts(pts: int) -> bytes:
    return bytes([0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, 0x01 | ((pts >> 14) & 0xFE), (pts >> 7) & 0xFF,
                  0x01 | ((pts << 1) & 0xFE)])


def _idx_sub(base: Path, tracks) -> Path:
    """``.idx`` + ``.sub`` (paquets MPEG-PS, sous-flux 0x20 + rang) : pistes ``(langue, [(ms, paquet SPU)])``."""
    sub, lines = b"", ["# VobSub index file, v7 (do not modify this line!)", "size: 720x576",
                      "palette: " + ", ".join(f"{color:06x}" for color in PALETTE)]
    for rank, (language, events) in enumerate(tracks):
        lines.append(f"id: {language}, index: {rank}")
        for ms, spu in events:
            stamp = f"{ms // 3_600_000:02d}:{ms // 60_000 % 60:02d}:{ms // 1000 % 60:02d}:{ms % 1000:03d}"
            lines.append(f"timestamp: {stamp}, filepos: {len(sub):09x}")
            body = bytes([0x81, 0x80, 5]) + _pts(ms * 90) + bytes([0x20 + rank]) + spu
            sub += (b"\x00\x00\x01\xba" + bytes([0x44, 0, 0x04, 0, 0x04, 0x01, 0x01, 0x89, 0xC3, 0xF8])
                    + b"\x00\x00\x01\xbd" + len(body).to_bytes(2, "big") + body)
    base.with_suffix(".idx").write_text("\n".join(lines) + "\n")
    base.with_suffix(".sub").write_bytes(sub)
    return base.with_suffix(".idx")


def test_idx_sub_tracks_are_read_by_index_and_language(tmp_path) -> None:
    french, english = [(1000, shown()), (4000, shown(x=300))], [(2000, shown(x=200)), (8000, shown(x=400))]
    idx = _idx_sub(tmp_path / "film", [("fr", french), ("en", english)])
    for selector, language, events in ((None, "fr", french), (1, "en", english), ("0:s:m:language:en", "en", english)):
        bitmap = read_bitmap_track(idx, selector)
        expected = vobsub_from_blocks([(ms * 1_000_000, None, spu) for ms, spu in events], PRIVATE)
        assert (bitmap.reader, bitmap.language, bitmap.origin_ns) == ("ffmpeg", language, 0)
        assert [c.start_ms for c in bitmap.cues()] == [float(ms) for ms, _spu in events]
        assert [s.key for s in bitmap.track.states] == [s.key for s in expected.states]


def test_pair_from_two_containers_is_loaded_and_pinned_by_the_store(tmp_path) -> None:
    sup_path = tmp_path / "film.sup"
    sup_path.write_bytes(sup(*SETS))
    m2ts = tmp_path / "film.m2ts"
    _ffmpeg("-i", str(sup_path), "-map", "0", "-c", "copy", str(m2ts))
    idx = _idx_sub(tmp_path / "film", [("fr", [(1000, shown())]), ("en", [(2000, shown(x=200))])])
    store = SubtitleTrackStore()
    reference, target = load_bitmap_pair((m2ts, None), (idx, 1), store=store, pin=True)
    assert (reference.codec, target.codec, target.language) == ("hdmv_pgs_subtitle", "dvd_subtitle", "en")
    cached = store.cached()
    assert reference.key == source_key(m2ts, 0, "ffmpeg") and target.key == source_key(idx, 1, "ffmpeg")
    assert {key: pins for key, (_size, pins) in cached.items()} == {reference.key: 1, target.key: 1}
    assert store.used == sum(size for size, _pins in cached.values()) > 0


def test_cancelling_a_producer_blocked_on_its_pipe_returns_at_once(tmp_path) -> None:
    source = tmp_path / "film.m2ts"
    sup_path = tmp_path / "film.sup"
    sup_path.write_bytes(sup(*SETS))
    _ffmpeg("-i", str(sup_path), "-map", "0", "-c", "copy", str(source))
    stream = tmp_path / "stream.mkv"
    pgs_mkv(stream, [(round(t * 1000), None, b"".join(segments)) for t, segments in SETS])
    data = stream.read_bytes()
    second = data.index(b"\x1f\x43\xb6\x75", data.index(b"\x1f\x43\xb6\x75") + 4)
    (tmp_path / "prefix.mkv").write_bytes(data[:second])  # en-tête et premier Cluster, puis plus rien
    fake = tmp_path / "ffmpeg-bloque"
    fake.write_text(f"#!{sys.executable}\nimport os, sys, time\n"
                    "if '-h' in sys.argv:\n    sys.exit(0)\n"  # sonde des options du muxeur : sans -timestamp_scale
                    f"open({str(tmp_path / 'pid')!r}, 'w').write(str(os.getpid()))\n"
                    f"sys.stdout.buffer.write(open({str(tmp_path / 'prefix.mkv')!r}, 'rb').read())\n"
                    "sys.stdout.flush()\ntime.sleep(60)\n")
    fake.chmod(0o755)
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(SubtitleSyncError, match="annul"):
        read_bitmap_track(source, ffmpeg=str(fake), cancel_event=cancel)
    assert time.monotonic() - started < 3
    pid = int((tmp_path / "pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_track_timestamp_scale_is_applied_by_the_ffmpeg_producer(tmp_path) -> None:
    """``TrackTimestampScale`` de 2 : blocs relatifs de 1 000 et 3 000 unités lus à 2 s et 6 s par FFmpeg."""
    path = tmp_path / "scaled.mkv"
    pgs_mkv(path, [(0, None, b"".join(SETS[0][1]))])
    data = path.read_bytes()  # un seul Cluster à 0 : blocs relatifs de 1 000 puis 3 000 unités
    cluster = data.index(b"\x1f\x43\xb6\x75")
    groups = b"".join(_el(0xA0, _el(0xA1, bytes([0x81]) + relative.to_bytes(2, "big") + b"\x00"
                                    + b"".join(segments)))
                      for relative, segments in ((1000, SETS[0][1]), (3000, SETS[1][1])))
    body = _el(0x1F43B675, _uint(0xE7, 0) + groups)
    segment = data.index(b"\x18\x53\x80\x67")
    size = cluster - segment - 12 + len(body)
    path.write_bytes(data[:segment + 4] + (size | (1 << 56)).to_bytes(8, "big") + data[segment + 12:cluster] + body)
    _with_track_scale(path, 2.0)
    bitmap = read_bitmap_track(path)
    assert bitmap.reader == "ffmpeg"
    starts = [cue.start_ms for cue in bitmap.cues()]
    assert len(starts) == 1 and bitmap.track.states[0].end_ns - bitmap.track.states[0].start_ns == 4_000_000_000
