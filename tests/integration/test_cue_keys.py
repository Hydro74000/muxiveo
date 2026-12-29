"""Identité d'une réplique retouchée : même clé par la lecture directe, le repli FFmpeg et le fichier extrait."""
from __future__ import annotations

import shutil
import subprocess

import pytest

from core.subtitles import cues as cues_mod
from core.subtitles.cue_edits import CueEdits, EditedTrack
from core.subtitles.cues import SubtitleCueTrack, parse_subtitle_events, read_subtitle_cues

pytestmark = pytest.mark.skipif(not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
                                reason="FFmpeg et ffprobe requis")

_ASS = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,60,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\an8\\bord3}Bon\\hjour\\Nà tous
Dialogue: 1,0:00:01.00,0:00:02.50,Default,,0,0,0,,{\\an8}Bon\\hjour\\Nà tous
Dialogue: 0,0:00:03.00,0:00:03.00,Default,,0,0,0,,Durée nulle
Dialogue: 0,0:00:06.00,0:00:07.00,Default,,0,0,0,,{\\an5}
Dialogue: 0,0:00:08.00,0:00:09.00,Default,,0,0,0,,♪
Dialogue: 0,0:00:10.00,0:00:11.00,Default,,0,0,0,,{\\k20}Ka{\\k30}ra {commentaire} <b>gras</b> & co
Dialogue: 0,0:00:12.00,0:00:13.00,Default,,0,0,0,,Titre
Dialogue: 0,0:00:12.02,0:00:13.00,Default,,0,0,0,,Titre
Dialogue: 0,0:00:12.02,0:00:12.02,Default,,0,0,0,,Titre
Dialogue: 0,0:00:14.00,0:00:15.00,Default,,0,0,0,,Fin
"""
_SRT = """1
00:00:01,000 --> 00:00:02,000
<i>Bonjour</i>
à tous

2
00:00:01,015 --> 00:00:02,500
Bonjour
à tous

3
00:00:03,000 --> 00:00:03,000
Durée nulle

4
00:00:04,004 --> 00:00:05,000
{\\an8}En haut {pas une balise} & co <3

5
00:00:06,000 --> 00:00:07,000
♪

6
00:00:08,000 --> 00:00:09,000
Fin
"""
_VTT = """WEBVTT

id1
00:01.000 --> 00:02.000 line:0
<c.yellow>Bonjour</c> &amp; à tous

00:03.000 --> 00:03.000
Durée nulle

00:04.000 --> 00:06.000
<v Paul>Oui <00:05.000>non &lt;Paul&gt;

00:07.000 --> 00:07.900
X {oui} c:\\new {\\an8}ok

00:08.000 --> 00:09.000
Fin
"""


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, timeout=120)


@pytest.mark.parametrize(("suffix", "text", "rows"), [(".ass", _ASS, 5), (".srt", _SRT, 4), (".vtt", _VTT, 4)])
def test_the_same_edits_apply_to_the_three_readings(tmp_path, monkeypatch, suffix, text, rows):
    source, film, extracted = tmp_path / f"t{suffix}", tmp_path / "film.mkv", tmp_path / f"x{suffix}"
    source.write_text(text, encoding="utf-8")
    _ffmpeg("-i", str(source), "-c:s", "copy", str(film))
    _ffmpeg("-copyts", "-i", str(film), "-c:s", "copy", str(extracted))
    native = read_subtitle_cues(film, 0)
    assert native.reader.startswith("matroska")

    def unavailable(*_args, **_kwargs):
        raise cues_mod._NativeUnavailable("essai")

    with monkeypatch.context() as patch:
        patch.setattr(cues_mod, "_matroska_cues", unavailable)
        fallback = read_subtitle_cues(film, 0)
    assert fallback.reader == "ffmpeg"
    cues, instants, canvas = parse_subtitle_events(extracted.read_text(encoding="utf-8"), suffix, "x")
    readings = [native, fallback, read_subtitle_cues(source), SubtitleCueTrack(
        "text", native.codec, "und", canvas, tuple(cues), "file", instants=tuple(instants))]

    def visible(track: EditedTrack) -> list:
        return [row for row in track.rows if row.cue.plain != "Durée nulle"]

    assert len({tuple(row.cue.plain for row in visible(EditedTrack.of(reading))) for reading in readings}) == 1 \
        or suffix == ".ass"  # le repli garde les commentaires ASS
    # Une retouche de chaque réplique par chaque lecteur, appliquée par tous les autres : même résultat partout.
    for reading in readings:
        track = EditedTrack.of(reading)
        assert len(visible(track)) == rows
        for rank in range(rows):
            edits = track.retimed(visible(track)[rank], end_ms=visible(track)[rank].cue.start_ms + 700)
            track = EditedTrack.of(reading, edits)
        edits = CueEdits.from_dict(track.with_text(visible(track)[-1], "Terminé").to_dict())
        for other in readings:
            applied = EditedTrack.of(other, edits)
            if suffix == ".ass" and not fallback.instants and (reading is fallback) != (other is fallback):
                # FFmpeg ≥ 05/2026 : événements de durée nulle dans l'en-tête, absents du SRT du repli.
                assert {group.group.origins[0].key.sign for group in applied.ignored} == {"titre"}
                continue
            assert not applied.ignored
            shown = visible(applied)
            assert len(shown) == rows and all(row.edited for row in shown) and shown[-1].cue.text == "Terminé"
            assert all(abs(row.cue.end_ms - row.cue.start_ms - 700) <= 20 for row in shown)
