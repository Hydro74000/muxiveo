"""Aperçu d'une réplique (``core/workflows/cue_preview.py``) : image et extrait réellement rendus, à l'instant où la
sortie affichera la réplique ; fichiers sans vidéo ou sans son compris."""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
import wave
from pathlib import Path

import numpy as np
import pytest

from core.inspector import FileInspector
from core.runner import TaskCancelledError
from core.subtitles.cue_edits import CuePlan
from core.subtitles.cues import SubtitleCue
from core.workflows import cue_preview
from core.workflows.cue_preview import CuePreviewRenderer, Moment, file_listen_plan, shown_cues
from core.workflows.listen_placement import ListenPlan

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                       reason="ffmpeg/ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

_RATE = 5  # image n affichée de n/5 à (n + 1)/5 s, luminance 60 + 4 × (n mod 40)
_NONE = threading.Event()


def _film(folder: Path, *, video: bool = True, audio: bool = True, video_start_s: float = 0.0) -> Path:
    """10 s : luminance qui monte à chaque image, son dès 4 s, SRT."""
    srt, film = folder / "t.srt", folder / "film.mkv"
    srt.write_text("1\n00:00:00,500 --> 00:00:01,500\nAvant.\n\n2\n00:00:05,000 --> 00:00:06,000\nBonjour.\n\n",
                   encoding="utf-8")
    inputs, maps, codecs = [], [], []
    if video:
        inputs += ["-itsoffset", str(video_start_s), "-f", "lavfi", "-i",
                   f"color=c=black:s=64x36:r={_RATE}:d=10,geq=lum='60+4*mod(N,40)':cb=128:cr=128"]
        codecs += ["-c:v", "ffv1"]
    if audio:
        inputs += ["-f", "lavfi", "-i", "sine=frequency=440:duration=10,volume=0:enable='lt(t,4)'"]
        codecs += ["-c:a", "flac"]
    inputs += ["-i", str(srt)]
    for number in range(int(video) + int(audio) + 1):
        maps += ["-map", str(number)]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-nostdin", *inputs, *maps, *codecs, "-c:s", "srt",
                    "-metadata:s:s:0", "language=fre", str(film)], check=True, timeout=120)
    return film


def _plan(path: Path, shift_ms: int = 0) -> ListenPlan:
    info = FileInspector().inspect(path)
    plan = file_listen_plan(info, info.subtitle_tracks[0].index)
    assert plan is not None and plan.target is not None
    plan.track(plan.target)[1].time_shift_ms = shift_ms
    return plan.with_cues(CuePlan())


@pytest.fixture
def renderer():
    made = CuePreviewRenderer("ffmpeg", "ffprobe")
    yield made
    made.close()
    assert not Path(made._folder.name).exists()


def _luma(path: Path, at_s: float = 0.0) -> float:
    frame = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), *(["-ss", f"{at_s:.3f}"] if at_s else []),
                            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"], check=True,
                           capture_output=True, timeout=60).stdout
    return float(np.frombuffer(frame, np.uint8).mean())


def _rgb(path: Path, at_s: float = 0.0) -> np.ndarray:
    frame = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), *(["-ss", f"{at_s:.3f}"] if at_s else []),
                            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], check=True,
                           capture_output=True, timeout=60).stdout
    return np.frombuffer(frame, np.uint8).astype(int)


def _streams(path: Path) -> list[str]:
    found = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json",
                                       str(path)], check=True, capture_output=True, text=True, timeout=60).stdout)
    return sorted(item["codec_type"] for item in found["streams"])


def _samples(path: Path) -> np.ndarray:
    with wave.open(str(path)) as sound:
        return np.frombuffer(sound.readframes(sound.getnframes()), np.int16).reshape(-1, 2)


@pytest.mark.parametrize("shift_ms", [0, 1000])
def test_still_and_excerpt_follow_the_output(tmp_path, renderer, shift_ms) -> None:
    source = _film(tmp_path)
    plan, moment = _plan(source, shift_ms), Moment(5_000, 6_000)
    still = renderer.still(plan, moment, _NONE)
    assert still.start_ms == 5_000 + shift_ms and still.path is not None and still.display == (64, 36)
    assert abs(_rgb(still.path) - _rgb(source, 4.95 + shift_ms / 1000)).max() <= 1
    excerpt = renderer.excerpt(plan, moment, _NONE)
    assert (excerpt.start_ms, excerpt.duration_ms) == (3_000 + shift_ms, 5_000) and excerpt.video and not excerpt.notes
    assert _streams(excerpt.path) == ["audio", "video"]
    assert abs(_luma(excerpt.path, 2.1) - _luma(source, 5.1 + shift_ms / 1000)) <= 1.5
    sound = np.abs(_samples(excerpt.sound)).max(axis=1)
    if not shift_ms:  # son de la sortie : silence jusqu'à 4 s, soit 1 s d'extrait
        rate = len(sound) / 5
        assert sound[:int(0.95 * rate)].max() < 50 < sound[int(1.1 * rate):int(1.5 * rate)].max()
    cues = [SubtitleCue(5_000, 6_000, "Bonjour."), SubtitleCue(5_500, 9_000, "En même temps."),
            SubtitleCue(9_500, 9_900, "Plus tard.")]
    shown = shown_cues(excerpt.placement, cues, excerpt.start_ms, excerpt.start_ms + excerpt.duration_ms)
    assert [(low, high, cue.text) for low, high, cue in shown] == [
        (2_000, 3_000, "Bonjour."), (2_500, 6_000, "En même temps.")]


def test_still_is_the_displayed_picture_not_the_next_one(tmp_path, renderer) -> None:
    """Départ entre deux images : celle déjà à l'écran, première de l'extrait comprise."""
    source = _film(tmp_path)
    still = renderer.still(_plan(source), Moment(5_150, 6_000), _NONE)  # image 25, affichée de 5,0 à 5,2 s
    assert abs(_rgb(still.path) - _rgb(source, 4.95)).max() <= 1


def test_excerpt_near_the_start_begins_with_the_output(tmp_path, renderer) -> None:
    excerpt = renderer.excerpt(_plan(_film(tmp_path)), Moment(500, 1_500), _NONE)
    assert (excerpt.start_ms, excerpt.duration_ms) == (0, 3_500) and abs(_luma(excerpt.path) - 60 * 1.0) < 12


def test_files_without_video_or_sound(tmp_path, renderer) -> None:
    moment = Moment(5_000, 6_000)
    alone = _plan(_film(tmp_path, video=False, audio=False))
    still = renderer.still(alone, moment, _NONE)
    assert still.path is None and still.display is None and not still.notes and still.start_ms == 5_000
    excerpt = renderer.excerpt(alone, moment, _NONE)
    assert not excerpt.video and _samples(excerpt.path).shape[0] == 5 * 48_000 and not _samples(excerpt.path).any()
    mute = renderer.excerpt(_plan(_film(tmp_path, audio=False)), moment, _NONE)
    assert mute.video and _streams(mute.path) == ["audio", "video"] and not _samples(mute.sound).any()
    heard = renderer.excerpt(_plan(_film(tmp_path, video=False)), moment, _NONE)
    assert not heard.video and heard.display is None and _samples(heard.path).any()


def test_cue_outside_the_video(tmp_path, renderer) -> None:
    late = _plan(_film(tmp_path, video_start_s=3.0))
    before = renderer.still(late, Moment(500, 1_500), _NONE)
    assert before.path is None and before.display == (64, 36)  # vidéo pas encore commencée : noire
    source = tmp_path / "film.mkv"
    for at_ms in (12_990, 60_000):  # après le départ de la dernière image, puis vidéo finie : elle reste affichée
        after = renderer.still(late, Moment(at_ms, at_ms + 500), _NONE)
        assert after.path is not None and abs(_rgb(after.path) - _rgb(source, 12.75)).max() <= 1


def test_direct_subtitle_file_needs_no_video(tmp_path, renderer) -> None:
    _film(tmp_path, audio=False)
    still = renderer.still(_plan(tmp_path / "t.srt"), Moment(5_000, 6_000), _NONE)
    assert still.path is None and still.start_ms == 5_000


def test_files_are_rendered_once_and_never_with_the_subtitles_filter(tmp_path, renderer, monkeypatch) -> None:
    commands: list[list[str]] = []
    real = cue_preview.render_excerpt
    monkeypatch.setattr(cue_preview, "render_excerpt",
                        lambda command, **options: (commands.append(command), real(command, **options))[1])
    plan, moment = _plan(_film(tmp_path)), Moment(5_000, 6_000)
    assert renderer.still(plan, moment, _NONE).path == renderer.still(plan, moment, _NONE).path
    renderer.excerpt(plan, moment, _NONE)
    renderer.excerpt(plan, moment, _NONE)
    assert len(commands) == 3 and not any("subtitles=" in part for command in commands for part in command)


def test_hdr_video_is_tone_mapped(tmp_path, renderer, monkeypatch) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(cue_preview, "render_excerpt", lambda command, **_options: commands.append(command))
    monkeypatch.setattr(cue_preview, "tonemap_filter", lambda _ffmpeg, kind, **_options: f"tonemap_{kind}")
    source = _film(tmp_path)
    hdr = tmp_path / "hdr.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(source), "-map", "0", "-c", "copy", "-color_trc",
                    "smpte2084", str(hdr)], check=True, timeout=60)
    renderer.still(_plan(hdr), Moment(5_000, 6_000), _NONE)
    assert "tonemap_pq" in commands[0][commands[0].index("-vf") + 1]


def test_cancelled_rendering_leaves_no_file(tmp_path, renderer) -> None:
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(TaskCancelledError):
        renderer.excerpt(_plan(_film(tmp_path)), Moment(5_000, 6_000), cancelled)
    assert not list(Path(renderer._folder.name).iterdir())
