"""Analyses de synchro sur une playlist Blu-ray : le clip couvert entier est lu directement (seek, durée)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from core.bluray import UNSUPPORTED_ANALYSIS_PLAYLIST, analysis_source, whole_clip_of_playlist
from core.service.ops.sync import detect_stream_kind
from core.workflows.audio_sync import AudioSyncError, AudioSyncTrack
from core.workflows.audio_sync_scan import AudioSyncScanner
from core.workflows.sync_waveform import track_peaks

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
    reason="FFmpeg et ffprobe requis",
)


def _mpls(clip: str, in45: int, out45: int, *, items: int = 1) -> bytes:
    header = bytearray(58)
    header[:8] = b"MPLS0200"
    header[8:12] = (58).to_bytes(4, "big")
    section = bytearray(b"\0\0\0\0\0\0" + items.to_bytes(2, "big") + b"\0\0")
    for _ in range(items):
        item = bytearray(22)
        item[2:7], item[7:11] = clip.encode(), b"M2TS"
        item[14:18], item[18:22] = in45.to_bytes(4, "big"), out45.to_bytes(4, "big")
        item[0:2] = (len(item) - 2).to_bytes(2, "big")
        section += item
    return bytes(header + section)


def _clpi(packets: int, in45: int, out45: int) -> bytes:
    data = bytearray(200)
    data[:8] = b"HDMV0200"
    for slot, address in ((8, 100), (12, 140), (16, 160), (20, 180), (24, 0)):
        data[slot:slot + 4] = address.to_bytes(4, "big")
    data[56:60] = packets.to_bytes(4, "big")
    sequence = bytearray(b"\0\0\0\0\0\1")  # longueur, réservé, une séquence ATC
    sequence += (0).to_bytes(4, "big") + b"\1\0"  # SPN_ATC_start, une STC, offset_STC_id 0
    sequence += (0x1001).to_bytes(2, "big") + (0).to_bytes(4, "big") + in45.to_bytes(4, "big") + out45.to_bytes(4, "big")
    sequence[0:4] = (len(sequence) - 4).to_bytes(4, "big")
    data[100:100 + len(sequence)] = sequence
    return bytes(data)


def _disc(tmp_path: Path) -> tuple[Path, Path, int]:
    """Vidéo 12 s + deux audios : la seconde retardée de 300 ms sur la première (M2TS FFmpeg, CLPI / MPLS)."""
    root = tmp_path / "disc"
    for sub in ("PLAYLIST", "CLIPINF", "STREAM"):
        (root / "BDMV" / sub).mkdir(parents=True)
    (root / "BDMV" / "index.bdmv").write_bytes(b"INDX0200")
    clip = root / "BDMV" / "STREAM" / "00001.m2ts"
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "color=c=black:s=64x64:r=24000/1001:d=12",
        "-f", "lavfi", "-i", "anoisesrc=d=12:c=pink:r=48000:a=0.3:seed=7",
        "-filter_complex", "[1:a]volume='if(lt(mod(t,1.3),0.4),1,0.05)':eval=frame,asplit[a][b];[b]adelay=300[c]",
        "-map", "0:v", "-map", "[a]", "-map", "[c]",
        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "ac3", "-b:a", "192k",
        "-f", "mpegts", "-mpegts_m2ts_mode", "1", str(clip),
    ], check=True, capture_output=True, timeout=120)
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts", "-of", "json", str(clip)],
        check=True, capture_output=True, text=True, timeout=60).stdout)
    pts = [int(packet["pts"]) for packet in probe["packets"]]
    in45, out45 = min(pts) // 2, round((max(pts) + 90000 * 1001 / 24000) / 2)
    packets = clip.stat().st_size // 192
    (root / "BDMV" / "CLIPINF" / "00001.clpi").write_bytes(_clpi(packets, in45, out45))
    playlist = root / "BDMV" / "PLAYLIST" / "00001.mpls"
    playlist.write_bytes(_mpls("00001", in45, out45))
    return playlist, clip, out45


def test_playlist_covering_its_clip_is_analysed_from_the_clip(tmp_path: Path) -> None:
    playlist, clip, _out45 = _disc(tmp_path)
    assert whole_clip_of_playlist(playlist) == clip
    assert analysis_source(playlist) == clip

    scanner = AudioSyncScanner()
    reference, donor = AudioSyncTrack(playlist, 1), AudioSyncTrack(playlist, 2)
    assert scanner.duration(reference) == pytest.approx(12.0, abs=0.5)
    # Fenêtre tardive (seek au-delà du préroulage de 5 s) : retard connu de 300 ms.
    offset, confidence = scanner.measure(reference, donor, 7.0, 4.0)
    assert offset == pytest.approx(-300, abs=5) and confidence > 0.5
    assert len(track_peaks("ffmpeg", playlist, 2, start_s=7.0, duration_s=2.0)) == 200
    assert detect_stream_kind("ffprobe", playlist, "0:2", default="subtitle") == "audio"
    assert detect_stream_kind("ffprobe", playlist, 0, default="audio") == "video"


def test_playlist_that_does_not_cover_its_clip_is_refused_explicitly(tmp_path: Path) -> None:
    playlist, _clip, out45 = _disc(tmp_path)
    data = bytearray(playlist.read_bytes())
    data[58 + 10 + 18:58 + 10 + 22] = (out45 - 45_000).to_bytes(4, "big")  # OUT une seconde plus tôt
    playlist.write_bytes(bytes(data))
    assert whole_clip_of_playlist(playlist) is None
    with pytest.raises(ValueError, match="plusieurs segments"):
        analysis_source(playlist)
    with pytest.raises(AudioSyncError, match=UNSUPPORTED_ANALYSIS_PLAYLIST[:40]):
        AudioSyncScanner().duration(AudioSyncTrack(playlist, 1))


@pytest.mark.parametrize("subtitle_target", [False, True])
def test_sync_studio_listen_reads_the_clip_of_a_playlist(qt_app, tmp_path: Path, monkeypatch, subtitle_target) -> None:
    """Écoute du Synchro Studio : extrait recalé (piste audio) ou audio de référence (piste de sous-titres)."""
    import time

    from core.workflows.remux_models import TrackEntry
    from core.workflows.sync_calibration import SyncCalibration, SyncSegment
    from ui.panels.remux_panel.widgets.sync_studio_dialog import SyncStudioDialog

    playlist, _clip, _out45 = _disc(tmp_path)
    previews: list[str] = []
    errors: list[str] = []
    monkeypatch.setattr(SyncStudioDialog, "_load_segment_audio_async", lambda *_a: None)
    monkeypatch.setattr(SyncStudioDialog, "_on_preview_ready", lambda _self, _token, path: previews.append(path))
    monkeypatch.setattr(SyncStudioDialog, "_on_preview_error", lambda _self, _token, message: errors.append(message))
    if subtitle_target:
        target = TrackEntry(3, "subtitle", "SRT", "", "fra", "")
        editor = SyncStudioDialog(target, playlist, 3, TrackEntry(1, "audio", "AC3", "", "fra", ""), playlist, 1,
                                  SyncCalibration((SyncSegment(0, 0),)), embedded=True, crossfade_ms=0)
    else:
        editor = SyncStudioDialog(TrackEntry(2, "audio", "AC3", "", "fra", ""), playlist, 2, None, None, None,
                                  SyncCalibration((SyncSegment(0, 300),)), embedded=True, crossfade_ms=0)
    try:
        editor._current_start_s = 6.0
        editor._toggle_listen()
        deadline = time.monotonic() + 30
        while not previews and not errors and time.monotonic() < deadline:
            qt_app.processEvents()
            time.sleep(0.01)
        assert previews and not errors, (errors, editor.listen_status.text())
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json",
                                previews[0]], check=True, capture_output=True, text=True, timeout=10)
        assert float(json.loads(probe.stdout)["format"]["duration"]) > 4.0
    finally:
        editor.close()
        deadline = time.monotonic() + 5
        while not editor._shutdown.done.is_set() and time.monotonic() < deadline:
            qt_app.processEvents()
            time.sleep(0.01)
        qt_app.processEvents()
