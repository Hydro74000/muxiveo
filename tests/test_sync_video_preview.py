"""Aperçu vidéo des sous-titres image (lot B10) : vidéo de la sortie prévue, extrait, tone mapping, géométrie."""
from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.workflows import hdr_preview
from core.workflows.listen_placement import ListenPlacement, ListenPlan
from core.workflows.listen_video import (
    DisplayedFrame,
    ListenVideo,
    fitted,
    overlay_rect,
    probe_video_geometry,
    video_excerpt_command,
)
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
from core.workflows.sync_calibration import SyncCalibration


def _video(shift_ms: float = 0.0, **kwargs) -> ListenVideo:
    options = dict(width=3840, height=2160, sar=Fraction(1), hdr="")
    options.update(kwargs)
    return ListenVideo(Path("/m/film.mkv"), 0, ListenPlacement(SyncCalibration.linear(shift_ms)), axis_s=1.5,
                       seek_origin_s=1.0, **options)


def _frame(time_s: float) -> DisplayedFrame:
    return DisplayedFrame(time_s, time_s)


def _option(command: list[str], name: str) -> str:
    return command[command.index(name) + 1]


# ── Taille, géométrie ───────────────────────────────────────────────────────────────────────────────────────────
def test_excerpt_size_uses_square_pixels_and_even_dimensions() -> None:
    assert _video().excerpt_size() == (960, 540)
    anamorphic = _video(width=720, height=576, sar=Fraction(64, 45))  # PAL 16:9 → 1024 × 576 affichés
    assert anamorphic.display_size == (1024, 576) and anamorphic.excerpt_size() == (960, 540)
    assert _video(width=640, height=360).excerpt_size() == (640, 360)  # jamais agrandi


def test_overlay_follows_the_plane_onto_the_fitted_picture() -> None:
    shown = fitted((960, 540), (400, 300))  # bandes en haut et en bas
    assert shown == pytest.approx((0.0, 37.5, 400.0, 225.0))
    # PGS 1080p sur une vidéo UHD : le plan couvre toute l'image (×2 côté vidéo, réduit à l'affichage).
    assert overlay_rect((480, 900, 960, 120), (1920, 1080), shown) == pytest.approx((100.0, 225.0, 200.0, 25.0))
    # VobSub en pixels de stockage d'une vidéo anamorphosée : même règle, largeur affichée étirée.
    pal = fitted((1024, 576), (512, 288))
    assert overlay_rect((360, 288, 72, 36), (720, 576), pal) == pytest.approx((256.0, 144.0, 51.2, 18.0))


# ── Extrait ─────────────────────────────────────────────────────────────────────────────────────────────────────
def test_excerpt_seeks_the_source_time_of_the_output_start() -> None:
    """Vidéo placée à +2 s dans la sortie : l'instant 5 s de la sortie est 3 s de l'axe de lecture (brut 4,5 s, soit
    3,5 s après le départ du format)."""
    command = video_excerpt_command("ffmpeg", _video(2000), 5000, 15000, Path("/w/x.mkv"), audio=Path("/w/a.wav"))
    assert command is not None
    assert float(_option(command, "-ss")) == pytest.approx(3.5) and command.index("-ss") < command.index("-i")
    assert _option(command, "-map") == "0:0" and command[command.index("1:a:0") - 1] == "-map"
    assert _option(command, "-c:a") == "copy" and _option(command, "-fps_mode") == "passthrough"
    assert _option(command, "-vf") == "scale=960:540,setsar=1,format=yuv420p" and "-itsoffset" not in command
    assert float(_option(command, "-t")) == pytest.approx(15.0) and command[-1] == "/w/x.mkv"


def test_excerpt_before_the_video_starts_has_no_picture_until_it_starts() -> None:
    """Sortie à 0, vidéo qui y commence à 1,2 s : première image décalée à son instant exact (rien avant)."""
    command = video_excerpt_command("ffmpeg", _video(1200), 0, 10000, "/w/x.mkv")
    assert command is not None and float(_option(command, "-ss")) == pytest.approx(0.5)
    video = _video(1200)
    early = video_excerpt_command("ffmpeg", ListenVideo(video.path, 0, video.placement, 1.0, 1.0, 1920, 1080), 0,
                                  10000, "/w/x.mkv")
    assert early is not None and float(_option(early, "-ss")) == 0.0
    assert float(_option(early, "-itsoffset")) == pytest.approx(1.2) and early.index("-itsoffset") < early.index("-i")
    assert float(_option(command, "-itsoffset")) == pytest.approx(1.2) and "1:a:0" not in early  # sans audio


def test_excerpt_of_a_format_without_index_is_read_earlier_then_trimmed() -> None:
    command = video_excerpt_command("ffmpeg", _video(late_seek=True), 60_000, 10_000, "/w/x.mkv")
    assert command is not None and float(_option(command, "-ss")) == pytest.approx(50.0)  # brut 61,5 s, départ 1 s
    assert _option(command, "-vf").startswith("trim=start=61.500000,setpts=PTS-61.500000/TB,scale=")
    assert "-copyts" in command  # horodatages bruts, quelle que soit la version de FFmpeg
    far = video_excerpt_command("ffmpeg", _video(late_seek=True), 60_000, 10_000, "/w/x.mkv",
                                frame=DisplayedFrame(61.5, 41.5))  # image clé 20 s plus tôt
    assert far is not None and float(_option(far, "-ss")) == pytest.approx(40.0)
    assert _option(far, "-vf").startswith("trim=start=61.500000,")
    # Vidéo retardée dans l'extrait, lue depuis le départ du fichier : aucune recherche (elle sauterait la 1re image clé).
    late = video_excerpt_command("ffmpeg", _video(1_200, late_seek=True), 0, 10_000, "/w/x.mkv")
    assert late is not None and "-ss" not in late and "-itsoffset" not in late
    assert _option(late, "-vf").startswith("trim=start=1.500000,setpts=PTS-0.300000/TB,scale=")


def test_excerpt_tone_maps_and_reports_a_window_without_picture() -> None:
    command = video_excerpt_command("ffmpeg", _video(), 0, 5000, "/w/x.mkv", tonemap="libplacebo=x")
    assert command is not None and _option(command, "-vf").startswith("libplacebo=x,scale=960:540")
    gone = ListenVideo(Path("/m/f.mkv"), 0, ListenPlacement(SyncCalibration.linear(-60_000)), 0.0, 0.0, 64, 64)
    assert video_excerpt_command("ffmpeg", gone, -70_000, 5000, "/w/x.mkv") is None


def test_hdr_preview_prefers_a_working_libplacebo(monkeypatch) -> None:
    assert hdr_preview.hdr_kind("smpte2084,") == "pq" and hdr_preview.hdr_kind("arib-std-b67") == "hlg"
    assert hdr_preview.hdr_kind("bt709") == "" and hdr_preview.tonemap_filter("ffmpeg", "") == ""
    monkeypatch.setattr(hdr_preview, "libplacebo_ready", lambda _ffmpeg, **_kwargs: True)
    assert hdr_preview.tonemap_filter("ffmpeg", "pq").startswith("libplacebo=tonemapping=auto")
    monkeypatch.setattr(hdr_preview, "libplacebo_ready", lambda _ffmpeg, **_kwargs: False)
    assert hdr_preview.tonemap_filter("ffmpeg", "hlg").startswith("zscale=tin=arib-std-b67")


def test_probe_video_geometry_reads_size_sar_and_transfer(monkeypatch) -> None:
    import json

    from core.workflows import listen_video

    payload = {"streams": [{"index": 0, "codec_type": "audio"},
                           {"index": 1, "codec_type": "video", "width": 720, "height": 576,
                            "sample_aspect_ratio": "64:45", "color_transfer": "smpte2084"}]}
    monkeypatch.setattr(listen_video, "run_cancellable_capture",
                        lambda *_a, **_k: SimpleNamespace(stdout=json.dumps(payload)))
    assert probe_video_geometry(Path("f.mkv"), 1, "ffprobe") == (720, 576, Fraction(64, 45), "pq")
    from core.workflows.remux_models import RemuxError

    with pytest.raises(RemuxError):
        probe_video_geometry(Path("f.mkv"), 0, "ffprobe")


def test_first_video_follows_the_output_order() -> None:
    master = [TrackEntry(0, "video", "HEVC", "", "", "", file_id="m"), TrackEntry(1, "audio", "AC3", "", "", "",
                                                                                  file_id="m")]
    donor = [TrackEntry(0, "video", "H264", "", "", "", file_id="d")]
    sources = [SourceInput(Path("m.mkv"), 0, master), SourceInput(Path("d.mkv"), 1, donor)]
    assert ListenPlan(RemuxConfig(sources, Path("o.mkv"), [(1, 0), (0, 0), (0, 1)])).first_video() == (
        1, donor[0].entry_id)
    assert ListenPlan(RemuxConfig(sources, Path("o.mkv"), [(0, 1)])).first_video() is None


# ── Écran vidéo ─────────────────────────────────────────────────────────────────────────────────────────────────
def _images():
    """Images d'une piste PGS 1080p en mémoire : une ligne blanche en bas, une en haut."""
    from core.subtitles.pgs import track_from_segments
    from core.subtitles.sources import BitmapTrack
    from tests.test_subtitles_pgs import clear, show, stamped
    from ui.widgets.subtitle_images import SubtitleImages

    glyph = [[1] * 200] * 40
    track = track_from_segments(stamped((1.0, show(glyph, x=400, y=900)), (2.0, clear()),
                                        (3.0, show(glyph, x=1200, y=100)), (4.0, clear())))
    images = SubtitleImages()
    images.add_track(BitmapTrack(track, 0, "sup", "hdmv_pgs_subtitle", 0))
    return images, [state.key for state in track.states if state.key]


def _bright(picture, rect) -> bool:
    x0, y0, width, height = (round(value) for value in rect)
    return any(picture.pixelColor(x, y).lightness() > 200 for x in range(x0 + 2, x0 + width - 2, 3)
               for y in range(y0 + 1, y0 + height - 1, 2))


def test_video_screen_draws_each_image_where_the_output_shows_it(qt_app) -> None:
    from ui.widgets.cue_screen import CueScreen

    images, (bottom, top) = _images()
    screen = CueScreen()
    screen.images = images
    screen.set_video_mode(True)
    screen.resize(400, screen.height())
    screen.set_video((3840, 2160))  # vidéo UHD : plan PGS 1080p ×2
    reference = [_image_cue(top)]
    target = [_image_cue(bottom)]
    screen.show_cues(reference, target)
    shown = screen.picture_rect()
    assert (shown.width(), shown.height()) == pytest.approx((355.56, 200.0), abs=0.01)
    box = (shown.x(), shown.y(), shown.width(), shown.height())
    low, high = overlay_rect((400, 900, 200, 40), (1920, 1080), box), overlay_rect((1200, 100, 200, 40),
                                                                                   (1920, 1080), box)
    picture = screen.grab().toImage()
    assert _bright(picture, low) and _bright(picture, high)
    assert not _bright(picture, (0, 0, shown.x(), 200))  # bandes : rien
    screen.set_side("target")
    picture = screen.grab().toImage()
    assert _bright(picture, low) and not _bright(picture, high)


def test_video_screen_captions_a_text_track_and_stays_black_without_video(qt_app) -> None:
    from core.subtitles.cues import SubtitleCue
    from ui.widgets.cue_screen import CueScreen

    images, (bottom, _top) = _images()
    screen = CueScreen()
    screen.images = images
    screen.set_video_mode(True)
    screen.resize(400, screen.height())
    screen.set_video(None, "Vidéo indisponible : test")  # aucune vidéo : plan des sous-titres, noir
    screen.show_cues([SubtitleCue(0, 1000, "Bonjour", cue_id=("r", 0), plain="Bonjour", lines=("Bonjour",))],
                     [_image_cue(bottom)])
    shown = screen.picture_rect()
    assert shown.width() / shown.height() == pytest.approx(16 / 9, abs=0.01)
    picture = screen.grab().toImage()
    box = (shown.x(), shown.y(), shown.width(), shown.height())
    assert _bright(picture, overlay_rect((400, 900, 200, 40), (1920, 1080), box))
    assert picture.pixelColor(round(shown.x()) + 3, round(shown.y() + shown.height() / 2)).lightness() < 20
    assert screen.texts == ("Bonjour", "Image") and screen.video_mode
    screen.set_video_mode(False)
    assert screen.height() < 100  # lignes de texte


def _image_cue(key: str):
    from core.subtitles.cues import SubtitleCue

    return SubtitleCue(0, 1000, "", cue_id=("s", 0), image=key)


def test_excerpt_keeps_the_picture_displayed_at_its_start() -> None:
    """Image longue (VFR) affichée à l'instant du départ : entrée juste avant elle, ramenée à zéro, la suite à ses
    instants ; ignorée quand la vidéo commence plus tard dans l'extrait."""
    video = _video(2000)  # départ : brut 4,5 s
    command = video_excerpt_command("ffmpeg", video, 5000, 10_000, "/w/x.mkv", frame=_frame(3.7))
    assert command is not None
    assert float(_option(command, "-ss")) == pytest.approx(3.7 - 0.001 - 1.0)
    assert _option(command, "-vf").startswith("setpts='max(0,PTS-0.801000/TB)',scale=")
    late = video_excerpt_command("ffmpeg", _video(1200), 0, 10_000, "/w/x.mkv", frame=_frame(1.0))
    assert late is not None and "setpts" not in _option(late, "-vf")
    far = video_excerpt_command("ffmpeg", video, 5000, 10_000, "/w/x.mkv", frame=_frame(4.5 - 11))
    assert far is not None and "setpts" not in _option(far, "-vf")  # au-delà de la recherche : ignorée


def test_cancelled_libplacebo_probe_is_never_remembered() -> None:
    from core.runner import TaskCancelledError

    binary = "ffmpeg-absent-pour-le-test"
    hdr_preview._READY.pop(binary, None)
    with pytest.raises(TaskCancelledError):
        hdr_preview.libplacebo_ready(binary, cancel_cb=lambda: True)
    assert binary not in hdr_preview._READY
    assert hdr_preview.libplacebo_ready(binary) is False and hdr_preview._READY.pop(binary) is False


def test_held_first_picture_at_the_origin_keeps_the_following_times() -> None:
    """Première image à l'origine, tenue jusqu'à 4 s, extrait depuis 3 s : entrée à l'origine (recherche ramenée à
    zéro), tenue recalculée depuis elle (3 s), aucun départ retardé."""
    video = ListenVideo(Path("/m/f.mkv"), 0, ListenPlacement(SyncCalibration.linear(0)), 0.0, 0.0, 64, 36)
    command = video_excerpt_command("ffmpeg", video, 3000, 3000, "/w/x.mkv", frame=_frame(0.0))
    assert command is not None and float(_option(command, "-ss")) == 0.0 and "-itsoffset" not in command
    assert _option(command, "-vf").startswith("setpts='max(0,PTS-3.000000/TB)'")
