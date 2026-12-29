"""Retouches appliquées aux fichiers SRT, WebVTT et ASS (``core/subtitles/text_retouch.py``), puis recalage."""
from __future__ import annotations

import random

import pytest

from core.subtitles.cue_edits import CueEditError, CueEdits, CueGroup, CueKey, CueOrigin, CueResult, EditedTrack
from core.subtitles.cues import SubtitleCueTrack, parse_subtitle_events
from core.subtitles.text_retouch import typed_text
from core.workflows.cadence import detect_cadence_from_metadata
from core.workflows.subtitle_sync import format_time, shift_text
from core.workflows.sync_calibration import SyncCalibration, SyncSegment

_NONE = SyncCalibration.linear(0)
_ASS_HEAD = ("[Script Info]\nPlayResY: 1080\n\n[Events]\n"
             "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")


def _track(text: str, suffix: str) -> EditedTrack:
    cues, instants, canvas = parse_subtitle_events(text, suffix, "k")
    return EditedTrack.of(SubtitleCueTrack("text", "", "und", canvas, tuple(cues), instants=tuple(instants)))


def _then(track: EditedTrack, edits: CueEdits) -> EditedTrack:
    return EditedTrack(track.source, edits, track.instants)


def _events(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("Dialogue:")]


def _ass(*lines: str) -> str:
    return _ASS_HEAD + "".join(f"Dialogue: {line}\n" for line in lines)


_SRT = ("1\n00:00:01,000 --> 00:00:02,000\n<i>Bonjour</i>\n<i>à tous</i>\n\n"
        "2\n00:00:03,000 --> 00:00:04,000\n{\\an8}En haut\n\n"
        "3\n00:00:05,000 --> 00:00:06,000\n<i>Un</i> mot\n")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_srt_times_text_position_and_removal(newline):
    source = _SRT.replace("\n", newline)
    track = _track(source, ".srt")
    first, second, third = track.rows
    track = _then(track, track.retimed(first, start_ms=500, end_ms=2_700))
    track = _then(track, track.with_text(track.rows[0], "Salut\n\nles amis"))
    track = _then(track, track.with_top(track.rows[0], True))
    track = _then(track, track.with_top(track.rows[1], False))
    track = _then(track, track.with_text(track.rows[2], "Deux mots"))
    assert shift_text(source, _NONE, edits=track.edits) == (
        "1\n00:00:00,500 --> 00:00:02,700\n{\\an8}<i>Salut\nles amis</i>\n\n"
        "2\n00:00:03,000 --> 00:00:04,000\nEn haut\n\n"
        "3\n00:00:05,000 --> 00:00:06,000\nDeux mots\n").replace("\n", newline)
    removed = _then(track, track.without_rows([track.rows[1]]))
    assert "2" + newline + "00:00:05,000" in shift_text(source, _NONE, edits=removed.edits)


def test_srt_split_and_merge_keep_the_formatting():
    track = _track(_SRT, ".srt")
    split = track.split(track.rows[0], 1_400, "Bonjour", "à tous")
    assert shift_text(_SRT, _NONE, edits=split).startswith(
        "1\n00:00:01,000 --> 00:00:01,400\n<i>Bonjour</i>\n\n2\n00:00:01,400 --> 00:00:02,000\n<i>à tous</i>\n\n3\n")
    merged = track.merged(track.rows[:2])  # la position de la seconde ne déplace pas la réplique réunie
    assert shift_text(_SRT, _NONE, edits=merged).startswith(
        "1\n00:00:01,000 --> 00:00:04,000\n<i>Bonjour</i>\n<i>à tous</i>\nEn haut\n\n2\n00:00:05,000")


def test_webvtt_keeps_identifiers_settings_and_escapes_the_text():
    source = ("WEBVTT\n\nNOTE un commentaire\n\nid1\n00:01.000 --> 00:02.000 align:start line:0\n<v Paul>Oui &amp; non</v>\n\n"
              "id2\n00:03.000 --> 00:04.000\nFin\n")
    track = _track(source, ".vtt")
    track = _then(track, track.with_text(track.rows[0], "A & B <3 --> C"))
    track = _then(track, track.with_top(track.rows[0], False))
    track = _then(track, track.with_top(track.rows[1], True))
    assert shift_text(source, _NONE, suffix=".vtt", edits=track.edits) == (
        "WEBVTT\n\nNOTE un commentaire\n\nid1\n00:00:01.000 --> 00:00:02.000 align:start\n"
        "<v Paul>A &amp; B &lt;3 --&gt; C</v>\n\nid2\n00:00:03.000 --> 00:00:04.000 line:0\nFin\n")
    split = _track(source, ".vtt")
    text = shift_text(source, _NONE, suffix=".vtt", edits=split.split(split.rows[0], 1_500, "Oui", "non"))
    assert "id1\n00:00:01.000 --> 00:00:01.500 align:start line:0\n<v Paul>Oui</v>\n\n" \
           "00:00:01.500 --> 00:00:02.000 align:start line:0\n<v Paul>non</v>\n\nid2\n" in text


def test_ass_time_only_edits_copy_the_line():
    line = "0,0:00:01.00,0:00:03.00,Haut,Paul,1,2,3,Banner,{\\fad(200,200)\\t(0,500,\\fscx200)}{\\k50}Ka{\\k50}ra, oui"
    source = _ass(line)
    track = _track(source, ".ass")
    edited = shift_text(source, _NONE, suffix=".ass", edits=track.retimed(track.rows[0], start_ms=500, end_ms=2_500))
    assert _events(edited) == ["Dialogue: " + line.replace("0:00:01.00,0:00:03.00", "0:00:00.50,0:00:02.50")]


def test_ass_text_position_and_split():
    source = _ass("0,0:00:01.00,0:00:03.00,S,,0,0,0,,{\\an1\\i1\\fad(200,200)}Bon\\N{\\b1}jour",
                  "0,0:00:05.00,0:00:06.00,S,,0,0,0,,{\\pos(10,20)}Titre")
    track = _track(source, ".ass")
    text = track.with_text(track.rows[0], "Un {deux}\ntrois")
    assert _events(shift_text(source, _NONE, suffix=".ass", edits=text))[0].endswith(
        ",,{\\an1\\i1\\fad(200,200)}Un \\{deux\\}\\Ntrois")
    placed = _then(track, track.with_top(track.rows[0], True))
    placed = _then(placed, placed.with_top(placed.rows[1], False))
    first, second = _events(shift_text(source, _NONE, suffix=".ass", edits=placed.edits))
    assert first.endswith(",,{\\an7}{\\i1\\fad(200,200)}Bon\\N{\\b1}jour") and second.endswith(",,{\\an2}Titre")
    # Scission : le fondu d'entrée reste à la première partie, celui de sortie à la dernière.
    parts = _events(shift_text(source, _NONE, suffix=".ass", edits=track.split(track.rows[0], 2_000, "Bon", "jour")))
    assert parts[:2] == [
        "Dialogue: 0,0:00:01.00,0:00:02.00,S,,0,0,0,,{\\an1\\i1\\fade(255,0,255,0,200,1800,2000)}Bon",
        "Dialogue: 0,0:00:02.00,0:00:03.00,S,,0,0,0,,{\\an1\\i1\\fade(255,0,255,-1000,-800,800,1000)}jour"]


def test_ass_merge_keeps_the_first_style_and_the_inline_formatting():
    source = _ass("0,0:00:01.00,0:00:02.00,A,,0,0,0,,Un", "0,0:00:02.00,0:00:03.00,B,,0,0,0,,{\\an8\\i1\\fad(9,9)}Deux{note}")
    track = _track(source, ".ass")
    assert _events(shift_text(source, _NONE, suffix=".ass", edits=track.merged(track.rows))) == [
        "Dialogue: 0,0:00:01.00,0:00:03.00,A,,0,0,0,,Un\\N{\\i1}Deux"]


def test_layered_twins_are_all_written_with_their_own_bounds():
    source = _ass("0,0:00:01.00,0:00:02.00,S,,0,0,0,,{\\bord3}Mot", "1,0:00:01.00,0:00:04.00,S,,0,0,0,,Mot",
                  "2,0:00:01.00,0:00:01.00,S,,0,0,0,,Mot", "0,0:00:05.00,0:00:05.00,S,,0,0,0,,Durée nulle")
    track = _track(source, ".ass")
    row = track.rows[0]
    renamed = _events(shift_text(source, _NONE, suffix=".ass", edits=track.with_text(row, "Autre")))
    assert [line[10:33] + line.rsplit(",", 1)[1] for line in renamed] == [
        "0,0:00:01.00,0:00:02.00{\\bord3}Autre", "1,0:00:01.00,0:00:04.00Autre"]
    # Début après la fin de l'une : elle n'est pas écrite, l'autre reste.
    late = _events(shift_text(source, _NONE, suffix=".ass", edits=track.retimed(row, start_ms=3_000)))
    assert [line[10:33] for line in late] == ["1,0:00:03.00,0:00:04.00"]
    assert _events(shift_text(source, _NONE, suffix=".ass", edits=track.without_rows([row]))) == []


def test_edits_are_read_and_written_on_the_source_axis():
    """Fichier extrait 700 ms après l'axe source : clés retrouvées, bornes au bon endroit, début négatif compris."""
    source = "1\n00:00:00,300 --> 00:00:01,000\nAvant\n\n2\n00:00:02,000 --> 00:00:03,000\nAprès\n"
    edits = CueEdits(tuple(
        CueGroup((CueOrigin(CueKey(text, (start,)), start_ms=begin),), (CueResult(0, 0),))
        for text, start, begin in (("avant", -400, -900), ("après", 1_300, 1_000))))
    calibration = SyncCalibration.linear(1_000).translated(700)
    assert shift_text(source, calibration, edits=edits, origin_ms=700) == (
        "1\n00:00:00,100 --> 00:00:01,300\nAvant\n\n2\n00:00:02,000 --> 00:00:03,300\nAprès\n")
    ass = _ass("0,0:00:-1.00,0:00:00.50,S,,0,0,0,,Avant")
    track = _track(ass, ".ass")
    assert track.rows[0].cue.start_ms == -1_000
    assert _events(shift_text(ass, SyncCalibration.linear(2_000), suffix=".ass",
                              edits=track.retimed(track.rows[0], start_ms=-1_500))) == [
        "Dialogue: 0,0:00:00.50,0:00:02.50,S,,0,0,0,,Avant"]


def test_an_edited_cue_follows_the_junctions():
    source = "1\n00:00:01,000 --> 00:00:02,000\nUn\n"
    track = _track(source, ".srt")
    blank = SyncCalibration((SyncSegment(0, 0), SyncSegment(2_500, 1_000)))
    assert shift_text(source, blank, edits=track.retimed(track.rows[0], end_ms=3_000)) == (
        "1\n00:00:01,000 --> 00:00:02,500\nUn\n\n2\n00:00:03,500 --> 00:00:04,000\nUn\n")


def test_an_unresolved_edit_is_reported_and_the_others_applied():
    lost = CueGroup((CueOrigin(CueKey("absent", (62_500,))),), ())
    track = _track(_SRT, ".srt")
    edits = CueEdits((*track.without_rows([track.rows[0]]).groups, lost))
    said: list[str] = []
    text = shift_text(_SRT, _NONE, edits=edits, warn=said.append)
    assert "Bonjour" not in text and "En haut" in text
    assert said == ["Retouche non appliquée à 00:01:02,500 : réplique d'origine introuvable."]


def test_typed_text_is_shown_as_typed_and_known_tags_keep_their_effect():
    assert typed_text("A <Paul> <i>b</i> <3 <font color=red>c</font>", ".srt") == (
        "A <\u2060Paul> <i>b</i> <\u20603 <font color=red>c</font>")
    assert typed_text("a <i>b</i> <v>\n\nc & d", ".vtt") == "a <i>b</i> &lt;v&gt;\nc &amp; d"
    assert typed_text("a {\\i1}b{\\i0} {c} \\", ".ass") == "a {\\i1}b{\\i0} \\{c\\} \\\u2060"
    assert typed_text(r"C:\nina\Users", ".srt") == "C:\\\u2060nina\\Users"
    source = "1\n00:00:01,000 --> 00:00:02,000\nUn\n"
    track = _track(source, ".srt")
    written = shift_text(source, _NONE, edits=track.with_text(track.rows[0], "<Paul>"))
    assert [row.cue.text for row in _track(written, ".srt").rows] == ["<Paul>"]


def test_webvtt_written_in_order_with_inner_times_and_one_identifier():
    source = ("WEBVTT\n\nid1\n00:01.000 --> 00:04.000\nBon<00:02.000>jour <00:03.000>à\n\n"
              "NOTE x\n\nid2\n00:02.000 --> 00:05.000\nFin\n")
    track = _track(source, ".vtt")
    late = shift_text(source, SyncCalibration.linear(1_000), suffix=".vtt",
                      edits=track.retimed(track.rows[0], start_ms=2_500))
    assert late == ("WEBVTT\n\nid2\n00:00:03.000 --> 00:00:06.000\nFin\n\nNOTE x\n\n"
                    "id1\n00:00:03.500 --> 00:00:05.000\nBonjour <00:00:04.000>à\n")
    split = shift_text(source, _NONE, suffix=".vtt", edits=track.split(track.rows[0], 3_000, "Bon", "jour"))
    assert [line[:12] for line in split.splitlines() if "-->" in line] == [
        "00:00:01.000", "00:00:02.000", "00:00:03.000"]
    # Blanc au milieu, sans retouche : identifiant au premier morceau, instants intérieurs à leur place.
    blank = SyncCalibration((SyncSegment(0, 0), SyncSegment(2_500, 1_000)))
    assert shift_text(source, blank, suffix=".vtt").startswith(
        "WEBVTT\n\nid1\n00:00:01.000 --> 00:00:02.500\nBon<00:00:02.000>jour à\n\n"
        "00:00:03.500 --> 00:00:05.000\nBonjour <00:00:04.000>à\n\nNOTE x")


def test_inner_times_of_a_webvtt_stay_strictly_increasing():
    cadence = SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"))
    source = "WEBVTT\n\n00:01.000 --> 00:02.000\nUn<00:01.110>deux<00:01.111>trois\n"
    ratio = cadence.stretch_ratio
    at = {round(value * ratio) for value in (1_110, 1_111)}
    text = shift_text(source, cadence, suffix=".vtt")
    assert text.count("<00:00:01.") == len(at) and text.endswith("trois\n")


def test_a_twin_shorter_than_the_precision_is_not_written():
    source = _ass("0,0:00:01.00,0:00:04.00,S,,0,0,0,,{\\b1}Mot", "1,0:00:01.00,0:00:02.00,S,,0,0,0,,Mot")
    track = _track(source, ".ass")
    lines = _events(shift_text(source, _NONE, suffix=".ass", edits=track.split(track.rows[0], 1_998, "Un", "deux")))
    assert [line[10:33] for line in lines] == [
        "0,0:00:01.00,0:00:02.00", "0,0:00:02.00,0:00:04.00", "1,0:00:01.00,0:00:02.00"]


def test_without_edits_the_file_is_written_as_before():
    cadence = SyncCalibration((SyncSegment(0, 0), SyncSegment(1_500, 400)),
                              cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"))
    for calibration in (_NONE, cadence):
        assert shift_text(_SRT, calibration, edits=CueEdits()) == shift_text(_SRT, calibration)


def _file(suffix: str, rng: random.Random) -> str:
    """Fichier au hasard : balises, réglages, chevauchements et répliques jumelles."""
    words = ["Oui", "Non", "Encore", "Demain", "Ici"]
    blocks, clock = [], 0
    for rank in range(12):
        clock += rng.choice([0, 200, 500, 1_500])
        a, b = (format_time(value, ass=suffix == ".ass", vtt=suffix == ".vtt")
                for value in (clock, clock + rng.choice([500, 1_000, 3_000])))
        text = f"{rng.choice(words)} {rng.randrange(6)}"
        if suffix == ".ass":
            tags = rng.choice(["", "{\\an8}", "{\\i1}", "{\\pos(5,5)\\fad(10,10)}", "{\\an5\\t(\\fscx50)}"])
            blocks.append(f"Dialogue: 0,{a},{b},S,,0,0,0,,{tags}{text}\\N{{\\i1}}suite{{\\i0}} {rank}")
        elif suffix == ".vtt":
            settings = rng.choice(["", " line:0", " align:start line:80%"])
            blocks.append(f"id{rank}\n{a} --> {b}{settings}\n<i>{text}</i>\n&lt;v&gt; {rank}\n")
        else:
            tags = rng.choice(["", "{\\an8}"])
            blocks.append(f"{rank}\n{a} --> {b}\n{tags}<i>{text}</i>\nsuite {rank}\n")
    head = {".ass": _ASS_HEAD, ".vtt": "WEBVTT\n\n", ".srt": ""}[suffix]
    return head + "\n".join(blocks) + "\n"


_TYPED = ["Un <3 & deux", "Trois\nquatre", "a {b} c", "D <Paul> et < 2 > 1", "C:\\Users\\nina\\home\\\nfin"]


def _shown(track: EditedTrack) -> list:
    return sorted((round(cue.start_ms), round(cue.end_ms), cue.text, cue.position == "top") for cue in track.cues)


@pytest.mark.parametrize("suffix", [".srt", ".vtt", ".ass"])
def test_the_written_file_reads_as_displayed(suffix):
    rng = random.Random(7)
    for _file_rank in range(60):
        source = _file(suffix, rng)
        original = track = _track(source, suffix)
        for _edit in range(6):
            row = rng.choice(track.rows)
            start, end = row.cue.start_ms, row.cue.end_ms
            rank = track.rows.index(row)
            try:
                edits = rng.choice([
                    lambda: track.retimed(row, start_ms=start + rng.choice([-200, 100])),
                    lambda: track.retimed(row, end_ms=end + rng.choice([-100, 700])),
                    lambda: track.with_text(row, rng.choice(_TYPED)),
                    lambda: track.with_top(row, rng.choice([True, False])),
                    lambda: track.split(row, round((start + end) / 20) * 10, "début", "fin"),
                    lambda: track.merged(track.rows[rank:rank + 2]),
                    lambda: track.without_rows([row]),
                ])()
            except CueEditError:
                continue
            track = _then(original, edits)
            if not track.rows:
                break
        written = shift_text(source, SyncCalibration.linear(1_000), suffix=suffix, edits=track.edits)
        expected = [(start + 1_000, end + 1_000, text, top) for start, end, text, top in _shown(track)]
        assert _shown(_track(written, suffix)) == expected
