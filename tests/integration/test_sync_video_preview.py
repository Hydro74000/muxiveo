"""Aperçu vidéo des sous-titres image (lot B10) : l'extrait montre, à chaque instant, l'image que la sortie placera là."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from core.inspector import FileInspector
from core.workflows.listen_placement import ListenPlan, ListenResolver
from core.workflows.listen_video import excerpt_start, video_excerpt_command, video_still_command
from core.workflows.remux_models import RemuxConfig, SourceInput, tracks_from_file_info

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                       reason="ffmpeg/ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

_RATE = 5  # images/s : image n affichée de n/5 à (n + 1)/5 s, luminance 60 + 4 × (n mod 40)


def _qt_multimedia() -> bool:
    """Qt Multimedia chargeable (absent des machines de CI sans bibliothèques audio / vidéo système)."""
    try:
        from PySide6.QtMultimedia import QVideoSink  # noqa: F401
    except ImportError:
        return False
    return True


def _source(path: Path, *, start_s: float = 0.0) -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-nostdin", "-f", "lavfi", "-i",
                    f"color=c=black:s=64x36:r={_RATE}:d=20,geq=lum='60+4*mod(N,40)':cb=128:cr=128",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=20", "-output_ts_offset", str(start_s),
                    *(["-an", "-c:v", "libx264", "-qp", "0", "-g", "50"] if path.suffix == ".ts"
                      else ["-c:v", "ffv1", "-c:a", "flac"]), str(path)], check=True, timeout=120)
    return path


def _plan(path: Path, shift_ms: int = 0) -> ListenPlan:
    tracks = tracks_from_file_info(FileInspector().inspect(path), file_id="src")
    for track in tracks:
        if track.track_type == "video":
            track.time_shift_ms = shift_ms
    config = RemuxConfig([SourceInput(path, 0, tracks)], path.with_name("out.mkv"),
                         [(0, track.mkv_tid, track.entry_id) for track in tracks], mux_backend="native")
    return ListenPlan(config)


def _luma(path: Path, at_s: float, *, absolute: bool = False) -> float:
    """Luminance moyenne de l'image affichée à ``at_s`` (depuis le départ du fichier, ou horodatage absolu)."""
    frame = subprocess.run(["ffmpeg", "-v", "error", *(["-copyts"] if absolute else []), "-i", str(path), "-ss",
                            f"{at_s:.3f}", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"], check=True,
                           capture_output=True, timeout=60).stdout
    return float(np.frombuffer(frame, np.uint8).mean())


def _frame_luma(path: Path, number: int) -> float:
    """Luminance moyenne de l'image de rang ``number`` (sans recherche)."""
    frame = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf", f"select='eq(n,{number})'",
                            "-fps_mode", "passthrough", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                           check=True, capture_output=True, timeout=60).stdout
    return float(np.frombuffer(frame, np.uint8).mean())


@pytest.mark.parametrize(("name", "gop", "sound", "rate"), [
    ("film.ts", 50, False, 25), ("film.ts", 50, True, 25), ("film.ts", 300, True, 25), ("film.ts", 20, True, 5),
    ("film.avi", 50, False, 25), ("film.mkv", 50, False, 25)])
def test_picture_of_formats_without_index_or_presentation_times(tmp_path, name, gop, sound, rate) -> None:
    """TS (recherche tombant à l'image clé suivante, son commençant avant la vidéo, images clés à plus de 10 s,
    faible cadence) et AVI à images B (paquets sans instant de présentation) : image affichée à l'instant demandé, dès
    le début de l'extrait."""
    source = tmp_path / name
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-nostdin", "-f", "lavfi", "-i", f"testsrc2=s=128x72:r={rate}:d=14",
                    *(["-f", "lavfi", "-i", "sine=duration=14", "-c:a", "aac"] if sound else []), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-bf", "3", "-g", str(gop), "-sc_threshold", "0", str(source)],
                   check=True, timeout=120)

    def pictures(path: Path) -> np.ndarray:
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-fps_mode", "passthrough", "-f", "rawvideo",
                              "-pix_fmt", "rgb24", "-"], check=True, capture_output=True, timeout=60).stdout
        return np.frombuffer(raw, np.uint8).reshape(-1, 72, 128, 3).astype(int)

    def nearest(picture: np.ndarray) -> int:
        return int(np.abs(frames - picture).mean(axis=(1, 2, 3)).argmin())

    frames = pictures(source)
    late = 2 if name.endswith("avi") else 0  # images B d'un AVI : FFmpeg présente la première à 0,08 s
    resolver = ListenResolver("ffmpeg", "ffprobe")
    video = resolver.video(_plan(source))
    output = tmp_path / "vue.png"
    for at_ms in (3, 40 * 25 + 33, 40 * 212 + 10, 40 * 275 + 10):  # premières images, puis entre deux images clés
        placed = excerpt_start(video, at_ms, 1)
        if placed is None:  # son seul : la vidéo n'a pas commencé
            continue
        raw_s = placed[0]
        rank = int((raw_s - video.axis_s) * rate + 1e-6) - late
        if rank < 0:
            continue
        frame = resolver.video_frame(video, raw_s)
        subprocess.run(video_still_command("ffmpeg", video, frame, output), check=True, timeout=60)
        assert nearest(pictures(output)[0]) == rank, at_ms
        excerpt = tmp_path / "extrait.mkv"
        subprocess.run(video_excerpt_command("ffmpeg", video, at_ms, 1_000, excerpt, frame=frame), check=True,
                       timeout=60)
        shown = pictures(excerpt)
        assert [nearest(shown[0]), nearest(shown[rate // 2])] == [rank, rank + rate // 2], at_ms


@pytest.mark.parametrize(("name", "shift_ms", "start_s"), [
    ("film.mkv", 0, 0.0), ("film.mkv", 2000, 0.0), ("film.mkv", 0, 1.5), ("film.ts", 2000, 0.0)])
def test_excerpt_shows_the_picture_the_output_places_at_each_moment(tmp_path, name, shift_ms, start_s) -> None:
    source = _source(tmp_path / name, start_s=start_s)
    video = ListenResolver("ffmpeg", "ffprobe").video(_plan(source, shift_ms))
    assert video is not None and (video.width, video.height, video.hdr) == (64, 36, "")
    output = tmp_path / "excerpt.mkv"
    command = video_excerpt_command("ffmpeg", video, 3000, 4000, output)
    assert command is not None
    subprocess.run(command, check=True, timeout=120)
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=width,height",
                                       "-of", "json", str(output)], check=True, capture_output=True, text=True,
                                      timeout=60).stdout)
    assert abs(float(probe["format"]["duration"]) - 4.0) < 0.25
    assert (probe["streams"][0]["width"], probe["streams"][0]["height"]) == (64, 36)
    for elapsed in (0.1, 1.5, 3.3):  # centres d'images
        # Sortie à 3 s + écart : image de l'instant (sortie − décalage) de la vidéo, sur sa chronologie propre.
        moment = 3.0 + elapsed - shift_ms / 1000
        assert abs(_luma(output, elapsed) - _luma(source, moment)) <= 1.5, (elapsed, moment)


@pytest.mark.parametrize("name", ["film.mkv", "film.ts"])
def test_excerpt_before_a_delayed_video_starts_black_then_shows_its_first_picture(tmp_path, name) -> None:
    source = _source(tmp_path / name)
    video = ListenResolver("ffmpeg", "ffprobe").video(_plan(source, 1500))
    output = tmp_path / "excerpt.mkv"
    command = video_excerpt_command("ffmpeg", video, 0, 3000, output)
    assert command is not None
    subprocess.run(command, check=True, timeout=120)
    first = json.loads(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
                                       "-show_entries", "packet=pts_time", "-of", "json", str(output)],
                                      check=True, capture_output=True, text=True, timeout=60).stdout)["packets"]
    assert abs(float(first[0]["pts_time"]) - 1.5) < 1e-3  # rien avant le départ de la vidéo dans la sortie
    assert abs(_luma(output, 1.8, absolute=True) - _luma(source, 0.3)) <= 1.5 and _luma(source, 0.3) > 40


def test_listen_band_renders_a_video_excerpt_with_its_audio_for_image_subtitles(tmp_path, qt_app, monkeypatch) -> None:
    """Bandeau d'écoute, sous-titres image : extraits audio puis vidéo réellement rendus (lecteur simulé), extrait
    vidéo = image réduite + audio de l'écoute, durée demandée."""
    import time

    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QWidget

    from core.subtitles.cues import SubtitleCue
    from ui.panels.remux_panel.widgets import sync_listen as listen_module

    class Player(QObject):
        position_changed = Signal(float)
        finished = Signal()
        failed = Signal(str)
        approximate = False

        def __init__(self, parent, _ffmpeg) -> None:
            super().__init__(parent)
            self.played: list[tuple[Path, object]] = []

        def play(self, path: Path, video_sink=None) -> None:
            self.played.append((path, video_sink))

        def stop(self) -> None:
            pass

        def release(self) -> None:
            pass

    monkeypatch.setattr(listen_module, "ExcerptPlayer", Player)
    source = _source(tmp_path / "film.mkv")
    plan = _plan(source)
    audio = next(track for track in plan.config.sources[0].tracks if track.track_type == "audio")
    host = QWidget()
    band = listen_module.SyncListen(host, ffmpeg="ffmpeg", ffprobe="ffprobe", work_dir=tmp_path, plan=lambda: plan,
                                    start_ms=lambda: 2000.0)
    try:
        band.refresh()
        band.set_cues([], [SubtitleCue(2500, 3500, "", cue_id=("t", 0), image="k")])
        band.duration_combo.setCurrentIndex(0)  # 15 s
        band.start()
        end = time.monotonic() + 120
        while not band.player.played and time.monotonic() < end:
            qt_app.processEvents()
            time.sleep(0.01)
        path, sink = band.player.played[-1]
        assert path.suffix == ".mkv" and band.track_combo.currentData()[1] == audio.entry_id
        assert (sink is not None) == _qt_multimedia()  # sans Qt Multimedia : son seul, image noire
        probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                           "format=duration:stream=codec_type,codec_name", "-of", "json", str(path)],
                                          check=True, capture_output=True, text=True, timeout=60).stdout)
        assert [item["codec_type"] for item in probe["streams"]] == ["video", "audio"]
        assert probe["streams"][0]["codec_name"] == "h264" and abs(float(probe["format"]["duration"]) - 15) < 0.3
        assert abs(_luma(path, 0.5) - _luma(source, 2.5)) <= 1.5  # sortie à 2,5 s : image de 2,5 s de la vidéo
    finally:
        band.close_session()
        band.executor.shutdown(wait=True)
        host.deleteLater()


@pytest.mark.parametrize("held", [9, 0], ids=["image 9", "première image"])
def test_vfr_excerpt_starting_inside_a_long_picture_shows_it_from_zero(tmp_path, held) -> None:
    """VFR : images toutes les 0,2 s, sauf l'image ``held`` tenue jusqu'à 4 s (l'image 9 à 1,8 s, ou la première à
    l'origine : recherche ramenée à zéro). Extrait depuis 3 s : elle est montrée dès zéro (jamais du noir), la suivante
    à 1 s, aux instants de la vidéo."""
    source = tmp_path / "vfr.mkv"
    gap = "2.0" if held == 9 else "3.8"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-nostdin", "-f", "lavfi", "-i",
                    "color=c=black:s=64x36:r=5:d=8,geq=lum='60+4*mod(N,40)':cb=128:cr=128,"
                    f"setpts='(N*0.2+if(gte(N,{held + 1}),{gap},0))/TB'", "-fps_mode", "passthrough", "-c:v", "ffv1",
                    str(source)], check=True, timeout=120)
    video = ListenResolver("ffmpeg", "ffprobe").video(_plan(source))
    resolver = ListenResolver("ffmpeg", "ffprobe")
    frame = resolver.video_frame(video, 3.0)
    assert frame.time_s == pytest.approx(0.2 * held, abs=1e-3)
    output = tmp_path / "excerpt.mkv"
    command = video_excerpt_command("ffmpeg", video, 3000, 3000, output, frame=frame)
    assert command is not None
    subprocess.run(command, check=True, timeout=120)
    times = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "frame=pts_time",
                            "-of", "csv=p=0", str(output)], check=True, capture_output=True, text=True,
                           timeout=60).stdout.replace(",", " ").split()
    assert [round(float(value), 3) for value in times[:3]] == [0.0, 1.0, 1.2]  # image 9 tenue dès zéro, puis 10, 11
    # Images désignées par leur rang : une recherche perdrait elle aussi l'image tenue.
    assert abs(_frame_luma(output, 0) - _frame_luma(source, held)) <= 1.5
    assert abs(_frame_luma(output, 1) - _frame_luma(source, held + 1)) <= 1.5
    assert abs(_frame_luma(source, held) - _frame_luma(source, held + 1)) > 3  # images distinctes


def test_displayed_frame_is_found_among_reordered_b_frames(tmp_path) -> None:
    """Images B (ordre de décodage ≠ ordre de présentation) : l'image affichée à 0,7 s est celle de 0,6 s, jamais une
    image antérieure retenue parce que la lecture s'arrêterait au premier paquet présenté après la borne."""
    source = tmp_path / "bframes.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-nostdin", "-f", "lavfi", "-i",
                    "color=c=black:s=64x36:r=5:d=8,geq=lum='60+4*mod(N,40)':cb=128:cr=128", "-c:v", "libx264",
                    "-bf", "3", "-g", "40", str(source)], check=True, timeout=120)
    order = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "0", "-show_entries", "packet=pts_time",
                            "-read_intervals", "%+#6", "-of", "csv=p=0", str(source)], check=True,
                           capture_output=True, text=True, timeout=60).stdout.replace(",", " ").split()
    assert [float(value) for value in order] != sorted(float(value) for value in order)  # images B réordonnées
    video = ListenResolver("ffmpeg", "ffprobe").video(_plan(source))
    assert ListenResolver("ffmpeg", "ffprobe").video_frame(video, 0.7).time_s == pytest.approx(0.6, abs=1e-3)


def test_listen_band_overlays_the_pgs_state_of_the_playing_position(tmp_path, qt_app, monkeypatch) -> None:
    """Bandeau d'écoute, cible PGS réelle : images chargées, état incrusté choisi par la position de lecture et dessiné
    à sa place sur l'image."""
    import time

    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QWidget

    from core.subtitles.sources import read_bitmap_track
    from core.workflows.listen_video import overlay_rect
    from core.workflows.subtitle_sync_scan import bitmap_cue_track
    from tests.test_subtitles_pgs import clear, show, sup
    from ui.panels.remux_panel.widgets import sync_listen as listen_module
    from ui.widgets.subtitle_images import SubtitleImages

    class Player(QObject):
        position_changed = Signal(float)
        finished = Signal()
        failed = Signal(str)
        approximate = False

        def __init__(self, parent, _ffmpeg) -> None:
            super().__init__(parent)
            self.played: list[Path] = []

        def play(self, path: Path, video_sink=None) -> None:
            self.played.append(path)

        def stop(self) -> None:
            pass

        def release(self) -> None:
            pass

    monkeypatch.setattr(listen_module, "ExcerptPlayer", Player)
    base = _source(tmp_path / "base.mkv")
    sup_path = tmp_path / "vf.sup"
    sup_path.write_bytes(sup((2.5, show([[1] * 30] * 6, x=10, y=24, plane=(64, 36))), (3.5, clear(plane=(64, 36))),
                             (5.0, show([[1] * 20] * 4, x=30, y=2, plane=(64, 36))), (6.0, clear(plane=(64, 36)))))
    source = tmp_path / "film.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(base), "-copyts", "-i", str(sup_path), "-map", "0",
                    "-map", "1:s", "-c", "copy", str(source)], check=True, timeout=120)
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="src")
    pgs = next(track for track in tracks if track.track_type == "subtitle")
    config = RemuxConfig([SourceInput(source, 0, tracks)], tmp_path / "out.mkv",
                         [(0, track.mkv_tid, track.entry_id) for track in tracks], mux_backend="native")
    plan = ListenPlan(config, target=(0, pgs.entry_id))
    bitmap = read_bitmap_track(source, int(pgs.mkv_tid))
    images = SubtitleImages()
    images.add_track(bitmap)
    host = QWidget()
    band = listen_module.SyncListen(host, ffmpeg="ffmpeg", ffprobe="ffprobe", work_dir=tmp_path, plan=lambda: plan,
                                    start_ms=lambda: 2000.0)
    try:
        band.set_images(images)
        band.set_image_tracks(True, reference=False)
        band.refresh()
        band.set_cues([], bitmap_cue_track(source, bitmap).cues)
        band.duration_combo.setCurrentIndex(0)
        band.start()
        end = time.monotonic() + 120
        while not band.player.played and time.monotonic() < end:
            qt_app.processEvents()
            time.sleep(0.01)
        assert band.player.played[-1].suffix == ".mkv"
        screen = band.cue_screen
        screen.resize(320, screen.height())
        first, second = (state.key for state in bitmap.track.states if state.key)
        for elapsed, wanted in ((200.0, []), (900.0, [first]), (2000.0, []), (3500.0, [second])):
            band.player.position_changed.emit(elapsed)
            assert [cue.image for cue in screen._cues[1]] == wanted, elapsed
        band.player.position_changed.emit(900.0)
        shown = screen.picture_rect()
        rect = overlay_rect((10, 24, 30, 6), (64, 36), (shown.x(), shown.y(), shown.width(), shown.height()))
        picture = screen.grab().toImage()
        x, y = round(rect[0] + rect[2] / 2), round(rect[1] + rect[3] / 2)
        assert picture.pixelColor(x, y).lightness() > 200  # état incrusté à sa place
    finally:
        band.close_session()
        band.executor.shutdown(wait=True)
        host.deleteLater()
