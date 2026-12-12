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
