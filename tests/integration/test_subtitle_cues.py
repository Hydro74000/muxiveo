"""Lecteur de répliques (lot A1) face à FFmpeg : même axe source et mêmes répliques que l'ancien lecteur ``-f srt``.

MKV muxés par FFmpeg (SRT, ASS, WebVTT avec réglages), départ à +0,5 s ; MP4 (``mov_text``) lu par le repli.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from core.subtitles.cues import read_subtitle_cues
from core.workflows.subtitle_sync_scan import SubtitleSyncScanner

from ._synth import delay_mp4

pytestmark = pytest.mark.skipif(not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
                                reason="FFmpeg et ffprobe requis")

SRT = """1
00:00:01,000 --> 00:00:02,500
<i>Bonjour</i> à tous

2
00:00:03,000 --> 00:00:04,000
{\\an8}Panneau en haut

3
00:00:04,500 --> 00:00:06,250
Deux lignes
ici
"""
VTT = """WEBVTT

cue1
00:00:01.000 --> 00:00:02.500 line:10% align:start
<i>Bonjour</i> toi

00:00:03.000 --> 00:00:04.000
Ligne simple
deuxième ligne
"""
ASS = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,60,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,1,2,10,10,10,1
Style: Ital,Arial,60,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,-1,0,0,100,100,0,0,1,2,1,8,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\an8}Haut\\NSecond
Dialogue: 0,0:00:03.00,0:00:04.00,Ital,,0,0,0,,En italique
Dialogue: 0,0:00:05.00,0:00:06.00,Default,,0,0,0,,Fin, avec virgule
"""


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, timeout=120)


@pytest.fixture(scope="module")
def films(tmp_path_factory) -> dict[str, Path]:
    folder = tmp_path_factory.mktemp("cues")
    for name, text in (("t.srt", SRT), ("t.vtt", VTT), ("t.ass", ASS)):
        (folder / name).write_text(text, encoding="utf-8")
    mkv = folder / "film.mkv"
    _ffmpeg("-f", "lavfi", "-t", "8", "-i", "anullsrc=r=48000:cl=stereo", "-i", str(folder / "t.srt"),
            "-i", str(folder / "t.ass"), "-i", str(folder / "t.vtt"), "-map", "0:a", "-map", "1", "-map", "2",
            "-map", "3", "-c:a", "aac", "-c:s", "copy", "-output_ts_offset", "0.5", str(mkv))
    mp4 = folder / "film.mp4"
    _ffmpeg("-f", "lavfi", "-t", "8", "-i", "anullsrc=r=48000:cl=stereo", "-i", str(folder / "t.srt"),
            "-map", "0:a", "-map", "1", "-c:a", "aac", "-c:s", "mov_text", str(mp4))
    return {"mkv": mkv, "mp4": mp4}


def _strip(text: str) -> str:
    return " ".join(re.sub(r"\{[^}]*\}|<[^>]*>", "", text).split())


@pytest.mark.parametrize("stream", [1, 2, 3])
def test_native_matroska_cues_match_the_ffmpeg_reading_on_the_source_axis(films, stream) -> None:
    fallbacks: list[str] = []
    native = read_subtitle_cues(films["mkv"], stream, on_fallback=fallbacks.append)
    historic = SubtitleSyncScanner().historic_cues(films["mkv"], stream)
    assert not fallbacks and native.reader.startswith("matroska")
    assert [(round(c.start_ms), round(c.end_ms)) for c in native.cues] == \
        [(round(c.start_ms), round(c.end_ms)) for c in historic]
    assert [c.plain for c in native.cues] == [_strip(c.text) for c in historic]
    assert native.cues[0].start_ms == pytest.approx(1000.0)  # départ +0,5 s retiré, comme FFmpeg


def test_native_reader_keeps_styles_that_the_srt_reading_loses(films) -> None:
    srt, ass, vtt = (read_subtitle_cues(films["mkv"], index).cues for index in (1, 2, 3))
    assert (srt[0].italic, srt[1].position) == (False, "top")  # « Bonjour » seul en italique
    assert [(c.italic, c.position) for c in ass] == [(False, "top"), (True, "top"), (False, "bottom")]
    assert vtt[0].position == "top" and vtt[1].lines == ("Ligne simple", "deuxième ligne")


def test_non_matroska_inputs_use_the_ffmpeg_reading(films) -> None:
    track = read_subtitle_cues(films["mp4"], "0:s:0")
    historic = SubtitleSyncScanner().historic_cues(films["mp4"], "0:s:0")
    assert track.reader == "ffmpeg"
    assert [(c.start_ms, c.end_ms) for c in track.cues] == [(c.start_ms, c.end_ms) for c in historic]


@pytest.fixture(scope="module")
def early(tmp_path_factory) -> dict[str, Path]:
    """MKV : son à 2 s, répliques brutes à 0,1 s et 4 s (antérieure au départ de plus d'1 s : hors ``start_time``) ;
    MP4 ``mov_text`` décalé à 600 s."""
    folder = tmp_path_factory.mktemp("early")
    srt = folder / "e.srt"
    srt.write_text("1\n00:00:00,100 --> 00:00:00,900\nAvant\n\n2\n00:00:04,000 --> 00:00:05,000\nAprès\n",
                   encoding="utf-8")
    mkv = folder / "early.mkv"
    _ffmpeg("-f", "lavfi", "-t", "8", "-i", "anullsrc=r=48000:cl=stereo", "-i", str(srt), "-map", "0:a",
            "-map", "1", "-c:a", "aac", "-c:s", "copy", "-output_ts_offset", "0", "-copyts", str(mkv))
    shifted = folder / "shifted.mkv"
    _ffmpeg("-itsoffset", "2", "-i", str(mkv), "-i", str(mkv), "-map", "0:a", "-map", "1:s", "-c", "copy",
            str(shifted))
    mp4 = folder / "late.mp4"
    _ffmpeg("-f", "lavfi", "-t", "8", "-i", "anullsrc=r=48000:cl=stereo", "-i", str(srt), "-map", "0:a",
            "-map", "1", "-c:a", "aac", "-c:s", "mov_text", str(mp4))
    delay_mp4(mp4, 600)
    return {"mkv": shifted, "mp4": mp4}


def test_early_cue_keeps_its_negative_time_natively_and_in_the_ffmpeg_fallback(early, monkeypatch) -> None:
    from core.subtitles import cues as cues_mod

    native = read_subtitle_cues(early["mkv"], 1)
    assert native.reader.startswith("matroska")
    times = [(round(c.start_ms), round(c.end_ms)) for c in native.cues]
    assert times == [(-1900, -1100), (2000, 3000)]  # origine 2 s retirée, réplique antérieure gardée

    def unavailable(*_args, **_kwargs):
        raise cues_mod._NativeUnavailable("repli forcé")

    monkeypatch.setattr(cues_mod, "_matroska_cues", unavailable)
    fallback = read_subtitle_cues(early["mkv"], 1)
    assert fallback.reader == "ffmpeg" and [(round(c.start_ms), round(c.end_ms)) for c in fallback.cues] == times
    # L'ancien lecteur décale toute la piste (réplique ramenée à zéro) : résultat historique, inchangé.
    historic = SubtitleSyncScanner().historic_cues(early["mkv"], 1)
    assert [round(c.start_ms) for c in historic] != [start for start, _end in times]


def test_ffmpeg_fallback_matches_the_historic_reading_without_early_cue(early) -> None:
    track = read_subtitle_cues(early["mp4"], 1)
    historic = SubtitleSyncScanner().historic_cues(early["mp4"], 1)
    assert track.reader == "ffmpeg"
    times = [(round(c.start_ms), round(c.end_ms)) for c in track.cues]
    assert times == [(round(c.start_ms), round(c.end_ms)) for c in historic]
    assert times[1][0] - times[0][0] == 3900 and times[0][0] < 1000  # décalage de 600 s retiré avec l'origine


def test_compressed_tracks_read_natively_match_ffmpeg_and_lzo_goes_to_ffmpeg(tmp_path) -> None:
    """zlib et suppression d'en-tête décodées comme FFmpeg ; LZO1X (littéraux seuls) lu par le repli FFmpeg."""
    import zlib

    from tests.test_subtitle_cues import _block, _compression, _lzo1x_literals, _mkv, _track

    texts = (b"Bonjour tout le monde", b"Une seconde ligne", b"Fin du test")
    film = tmp_path / "compressed.mkv"
    prefix = b"Une "
    _mkv(film, [_track(1, "S_TEXT/UTF8", encoding=_compression(0)),
                _track(2, "S_TEXT/UTF8", encoding=_compression(3, prefix)),
                _track(3, "S_TEXT/UTF8", encoding=_compression(2))],
         [(1000 * (rank + 1), [(_block(1, 0, 0, zlib.compress(text)), 800),
                               (_block(2, 100, 0, text), 800),
                               (_block(3, 200, 0, _lzo1x_literals(text)), 800)])
          for rank, text in enumerate(texts)], cues=False)
    starts: dict[int, list[int]] = {}
    for stream, native_expected in ((0, True), (1, True), (2, False)):
        fallbacks: list[str] = []
        track = read_subtitle_cues(film, stream, on_fallback=fallbacks.append)
        historic = SubtitleSyncScanner().historic_cues(film, stream)
        assert track.reader.startswith("matroska") is native_expected and bool(fallbacks) is not native_expected
        assert [c.plain for c in track.cues] == [_strip(c.text) for c in historic]
        assert [(round(c.start_ms), round(c.end_ms)) for c in track.cues] == \
            [(round(c.start_ms), round(c.end_ms)) for c in historic]
        # Oracle indépendant de FFmpeg : textes d'origine, instants écrits (à une origine commune près).
        expected = [((prefix + text) if stream == 1 else text).decode() for text in texts]
        assert [c.plain for c in track.cues] == expected
        starts[stream] = [round(c.start_ms) for c in track.cues]
        assert [round(c.end_ms - c.start_ms) for c in track.cues] == [800] * len(texts)
    origin = starts[0][0] - 1000
    assert starts == {stream: [origin + 1000 * (rank + 1) + 100 * stream for rank in range(len(texts))]
                      for stream in range(3)}
