"""Encodage : deux lignes du même flux gardent chacune leur délai (alias de ligne au lancement)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from core.workflows.common.track_types import TrackOffset
from core.workflows.encode import AudioTrackSettings, EncodeConfig, EncodeWorkflow, VideoEncodeSettings

from ._synth import wait_task

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg requis"),
    pytest.mark.usefixtures("qt_app"),
]


@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_two_lines_of_one_audio_stream_keep_their_own_delay(tmp_path: Path, backend: str) -> None:
    source = tmp_path / "film.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "color=s=64x64:r=25:d=3",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=3", "-map", "0:v", "-map", "1:a",
                    "-c:v", "ffv1", "-c:a", "ac3", str(source)], check=True, timeout=120)
    output = tmp_path / f"out_{backend}.mkv"
    config = EncodeConfig(
        source, output, work_dir=tmp_path / "work", video=VideoEncodeSettings(codec="copy", stream_index=0),
        audio_tracks=[AudioTrackSettings(1, source_path=source, track_entry_id="a1"),
                      AudioTrackSettings(1, source_path=source, track_entry_id="a2")],
        copy_subtitles=False, keep_chapters=False, mux_backend=backend,
        track_time_offsets=[TrackOffset("audio", source, 1, 100, track_entry_id="a1"),
                            TrackOffset("audio", source, 1, 450, track_entry_id="a2")],
    )
    state = wait_task(EncodeWorkflow(ffmpeg_bin="ffmpeg", generate_nfo=False).run(config), timeout=300.0)
    assert state["failed"] is None, state["failed"]
    streams = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,start_time", "-of", "json", str(output)],
        check=True, capture_output=True, text=True).stdout)["streams"]
    audio = [round(float(stream["start_time"]), 2) for stream in streams if stream["codec_type"] == "audio"]
    assert audio == [0.1, 0.45]


@pytest.mark.parametrize("sets,refused", [
    ([(600, "show"), (1200, "erase")], True),                    # image affichée à zéro après −800 ms
    ([(400, "show"), (600, "erase"), (1000, "show")], False),     # rien à zéro : seule l'image de +200 ms compte
    ([(300, "show"), (800, "erase"), (1300, "reuse")], True),     # jeu après zéro qui réutilise l'objet écarté
    ([(600, "show"), (800, "erase")], False),                     # effacement exactement à zéro : rien de perdu
    ([(500, "show"), (800, "show")], False),                      # jeu autonome exactement à zéro
    ([(400, "show"), (600, "erase"), (1000, "full")], False),     # jeu complet (état normal) après la coupe
])
def test_ffmpeg_muxing_refuses_only_a_pgs_image_shown_at_zero(tmp_path: Path, sets, refused) -> None:
    """D2 encodage : sous-titre d'un artefact P7 avancé de 800 ms — refus en muxage FFmpeg seulement si une image est
    encore affichée à zéro (décodeur PGS indépendant) ; jamais en natif."""
    from tests._bluray_ts import end, erase, pcs, subtitle, wds
    from tests.integration.test_remux_sync_rewrite_native import _sup

    kinds = {"show": subtitle(1), "erase": erase(),
             "reuse": [pcs([(0, 0, False, 100, 900)], state=0), wds([(0, 100, 900, 4, 2)]), end()],
             "full": subtitle(1, state=0)}
    sup = tmp_path / "in.sup"
    sup.write_bytes(_sup([(time, kinds[kind]) for time, kind in sets]))
    artifact = tmp_path / "p7.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-copyts", "-f", "lavfi", "-i",
                    "color=s=64x64:r=25:d=2", "-i", str(sup), "-map", "0:v", "-map", "1:s", "-c:v", "ffv1",
                    "-c:s", "copy", str(artifact)], check=True, timeout=120)
    config = EncodeConfig(artifact, tmp_path / "out.mkv", video=VideoEncodeSettings(codec="copy", stream_index=0),
                          subtitle_tracks=[(artifact, 1)], copy_subtitles=False,
                          track_time_offsets=[TrackOffset("subtitle", artifact, 1, -800)])
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", generate_nfo=False)
    assert bool(workflow._p7_subtitle_shift_errors(config, [artifact], "ffmpeg")) is refused
    assert not workflow._p7_subtitle_shift_errors(config, [artifact], "native")


def test_native_track_tags_follow_an_aliased_line(tmp_path: Path) -> None:
    """Tags de piste du fichier d'origine copiés : la ligne aliasée les reçoit aussi (muxage natif)."""
    source = tmp_path / "film.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "color=s=64x64:r=25:d=2",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2", "-map", "0:v", "-map", "1:a",
                    "-c:v", "ffv1", "-c:a", "ac3", "-metadata:s:a:0", "MARQUE=piste", str(source)],
                   check=True, timeout=120)
    output = tmp_path / "out.mkv"
    config = EncodeConfig(
        source, output, work_dir=tmp_path / "work", video=VideoEncodeSettings(codec="copy", stream_index=0),
        audio_tracks=[AudioTrackSettings(1, source_path=source, track_entry_id="a1"),
                      AudioTrackSettings(1, source_path=source, track_entry_id="a2")],
        copy_subtitles=False, keep_chapters=False, mux_backend="native", tag_sources=[source],
    )
    state = wait_task(EncodeWorkflow(ffmpeg_bin="ffmpeg", generate_nfo=False).run(config), timeout=300.0)
    assert state["failed"] is None, state["failed"]
    streams = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:stream_tags", "-of", "json", str(output)],
        check=True, capture_output=True, text=True).stdout)["streams"]
    marks = [{key.upper(): value for key, value in (stream.get("tags") or {}).items()}.get("MARQUE")
             for stream in streams if stream["codec_type"] == "audio"]
    assert marks == ["piste", "piste"]
