"""Analyses de synchro sur une vraie playlist Blu-ray (un PlayItem) lue par ``bluray:``.

Disque réel requis (``MUXIVEO_TEST_BLURAY_PLAYLIST`` : chemin d'une `.mpls` d'un seul PlayItem) : libbluray
n'ouvre aucun disque dont toutes les playlists durent moins de 180 s, et un BDMV synthétique complet (STN,
ProgramInfo, CPI) serait une reconstruction, pas une preuve.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from core.bluray import analysis_title
from core.service.ops.sync import detect_stream_kind
from core.workflows.audio_sync import AudioSyncTrack
from core.workflows.audio_sync_scan import AudioSyncScanner
from core.workflows.sync_waveform import track_peaks

PLAYLIST = os.environ.get("MUXIVEO_TEST_BLURAY_PLAYLIST")
pytestmark = [
    pytest.mark.skipif(not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")), reason="FFmpeg et ffprobe requis"),
    pytest.mark.skipif(not PLAYLIST, reason="MUXIVEO_TEST_BLURAY_PLAYLIST absent"),
]


def _first_audio(clip: Path) -> int:
    payload = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "json", str(clip)],
        check=True, capture_output=True, text=True, timeout=120).stdout)
    return int(payload["streams"][0]["index"])


def test_real_playlist_analysis_reads_what_the_playlist_presents() -> None:
    playlist = Path(str(PLAYLIST))
    title = analysis_title(playlist)
    assert title is not None
    clip = title.segments[0].path
    audio = _first_audio(clip)
    scanner = AudioSyncScanner()
    track = AudioSyncTrack(playlist, audio)
    assert scanner.duration(track) == pytest.approx(title.duration_s)
    # Fenêtre tardive (recherche dans bluray:) : mêmes échantillons que le clip lu directement au même instant
    # (le PlayItem couvre le clip sur ce disque : même origine).
    start = min(3000.0, title.duration_s / 2)
    played = scanner.samples(track, start, 2.0)
    direct = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(start - 5), "-i", str(clip), "-map", f"0:{audio}",
                             "-ss", "5", "-t", "2.0", "-af", "highpass=f=300,lowpass=f=3000", "-ac", "1", "-ar", "16000",
                             "-f", "f32le", "-"], check=True, capture_output=True, timeout=300).stdout
    direct_samples = np.frombuffer(direct, dtype="<f4").astype(float)
    size = min(len(played), len(direct_samples))
    assert size > 16000
    corr = np.correlate(played[:size] - played[:size].mean(), direct_samples[:size] - direct_samples[:size].mean(), "full")
    assert abs(int(np.argmax(corr)) - (size - 1)) <= 16  # même instant à 1 ms près
    assert len(track_peaks("ffmpeg", playlist, audio, start_s=start, duration_s=2.0)) == 200
    assert detect_stream_kind("ffprobe", playlist, audio, default="subtitle") == "audio"


@pytest.mark.parametrize(("subtitle_target", "start_s"),
                         [(False, 1.0), (True, 1.0), (False, 600.0), (True, 600.0), (False, -60.0)])
def test_real_playlist_sync_studio_listen_is_not_silent(qt_app, monkeypatch, subtitle_target, start_s) -> None:
    """Écoute du Synchro Studio sur la playlist : extrait recalé (audio) ou référence (sous-titres), signal présent
    à l'instant demandé (origine du M2TS non nulle : jamais un extrait muet) ; ``start_s`` négatif : compté depuis
    la fin du titre, extrait = clip décalé de 300 ms.

    1 s : lu depuis le départ, sans recherche. Au-delà, recherche en entrée : libbluray la ramène au point d'entrée
    précédent, FFmpeg garde la position demandée ; sa recherche de la fin du titre relit alors une image par octet ou
    presque, sans fin quand le titre s'achève sur des images lourdes (titre coupé en plein film)."""
    import time

    from core.workflows.listen_placement import ListenPlan
    from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
    from core.workflows.remux_sync_rewrite import SyncRewriteSettings
    from core.workflows.sync_calibration import SyncCalibration, SyncSegment
    from ui.panels.remux_panel.widgets import sync_listen
    from ui.panels.remux_panel.widgets.sync_studio_dialog import SyncStudioDialog

    playlist = Path(str(PLAYLIST))
    title = analysis_title(playlist)
    assert title is not None
    audio = _first_audio(title.segments[0].path)
    previews: list[str] = []
    errors: list[str] = []
    monkeypatch.setattr(SyncStudioDialog, "_load_segment_audio_async", lambda *_a: None)
    monkeypatch.setattr(sync_listen.ExcerptPlayer, "play", lambda _self, path: previews.append(str(path)))
    heard = TrackEntry(audio, "audio", "DTS", "", "eng", "", orig_codec="dts", sync_own="user")
    text = TrackEntry(99, "subtitle", "PGS", "", "fra", "", orig_codec="hdmv_pgs_subtitle")

    def plan(dialog):
        config = RemuxConfig([SourceInput(playlist, 0, [heard, text])], Path("sortie.mkv"), [(0, audio, heard.entry_id)])
        if subtitle_target:
            return ListenPlan(config, reference=(0, heard.entry_id))
        heard.time_shift_ms = round(dialog.current_calibration.segments[0].shift_ms)
        return ListenPlan(config, SyncRewriteSettings(), target=(0, heard.entry_id))

    if subtitle_target:
        editor = SyncStudioDialog(text, playlist, 99, heard, playlist, audio, SyncCalibration((SyncSegment(0, 0),)),
                                  embedded=True, crossfade_ms=0, listen_plan=plan)
    else:
        editor = SyncStudioDialog(heard, playlist, audio, None, None, None, SyncCalibration((SyncSegment(0, 300),)),
                                  embedded=True, crossfade_ms=0, listen_plan=plan)
    editor.listen.failed.connect(errors.append)
    start = min(start_s, title.duration_s / 2) if start_s >= 0 else title.duration_s + start_s
    try:
        editor._current_start_s = start
        editor.listen.start()
        deadline = time.monotonic() + 120
        while not previews and not errors and time.monotonic() < deadline:
            qt_app.processEvents()
            time.sleep(0.01)
        assert previews and not errors, (errors, editor.listen_status.text())
        samples = subprocess.run(["ffmpeg", "-v", "error", "-i", previews[0], "-t", "5", "-ac", "1", "-f", "s16le", "-"],
                                 check=True, capture_output=True, timeout=30).stdout
        assert np.abs(np.frombuffer(samples, dtype="<i2")).mean() > 50
        if not subtitle_target:
            # Décalage de +300 ms : l'extrait à `start` est la source à `start − 0,3 s`.
            clip = title.segments[0].path
            preview = subprocess.run(["ffmpeg", "-v", "error", "-i", previews[0], "-t", "4", "-ac", "1", "-ar", "8000",
                                      "-f", "s16le", "-"], check=True, capture_output=True, timeout=30).stdout
            direct = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{start - 0.3:.3f}", "-i", str(clip), "-map",
                                     f"0:{audio}", "-t", "4", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                                    check=True, capture_output=True, timeout=120).stdout
            a = np.frombuffer(preview, dtype="<i2").astype(float)
            b = np.frombuffer(direct, dtype="<i2").astype(float)
            size = min(len(a), len(b))
            corr = np.correlate(a[:size] - a[:size].mean(), b[:size] - b[:size].mean(), "full")
            assert abs(int(np.argmax(corr)) - (size - 1)) <= 16  # 2 ms à 8 kHz
    finally:
        editor.close()
        deadline = time.monotonic() + 5
        while not editor._shutdown.done.is_set() and time.monotonic() < deadline:
            qt_app.processEvents()
            time.sleep(0.01)
        qt_app.processEvents()
