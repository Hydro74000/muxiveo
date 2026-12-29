"""Cœur de l'éditeur des répliques (``core/subtitles/editor.py``) : lignes « Sortie prévue », éditions, recherche et
remplacement, répliques douteuses, annulation ; ce qu'il montre est ce que la conversion et la réécriture écrivent."""
from __future__ import annotations

import time
from dataclasses import replace

import pytest

from core.subtitles.cue_edits import CueEditError, CueEdits, CuePlan
from core.subtitles.cues import SubtitleCue, SubtitleCueTrack
from core.subtitles.editor import CueEditor
from core.workflows.sync_calibration import SyncCalibration, SyncSegment


def _cue(rank: int, start: float, end: float, text: str = "", image: str | None = None) -> SubtitleCue:
    lines = tuple(text.splitlines())
    return SubtitleCue(start, end, text, cue_id=("t", rank), plain=" ".join(lines), lines=lines, image=image)


def _track(*cues: SubtitleCue, kind: str = "text") -> SubtitleCueTrack:
    return SubtitleCueTrack(kind, "subrip" if kind == "text" else "hdmv_pgs_subtitle", "fre", None, cues)


def _text_editor(**options) -> CueEditor:
    return CueEditor(_track(_cue(0, 1_000, 3_000, "Bonjour Paul."), _cue(1, 4_000, 6_000, "Où étais-tu,\npaul ?"),
                            _cue(2, 7_000, 9_000, "Ici.")), CuePlan(), **options)


def _ocr_editor(corrections=(), edits=CueEdits()) -> CueEditor:
    """« Oui. » deux fois (douteux), une image sans texte, une réplique sûre."""
    track = _track(_cue(0, 1_000, 2_000, "0ui.", "a"), _cue(1, 3_000, 4_000, "", "b"), _cue(2, 5_000, 6_000, "0ui.", "a"),
                   _cue(3, 7_000, 8_000, "Non.", "c"), kind="bitmap")
    return CueEditor(track, CuePlan(edits, True, tuple(corrections)), confidences={"a": 0.3, "b": 0.0, "c": 0.99})


def _shown(editor: CueEditor) -> list[tuple[float, float, str]]:
    return [(round(line.placed[0][0]), round(line.placed[-1][1]), line.text) for line in editor.lines if line.placed]


# ── Texte, horaires, composition ────────────────────────────────────────────────────────────────────────────────
def test_each_edit_is_one_step():
    editor = _text_editor()
    plain = _shown(editor)
    editor.set_text(editor.lines[0], "  Bonsoir.  \n\n")
    editor.set_top(editor.lines[0], True)
    editor.delete([editor.lines[2]])
    assert [line.deleted for line in editor.lines] == [False, False, True] and editor.lines[2].placed == ()
    assert editor.lines[0].text == "Bonsoir." and editor.lines[0].row.cue.position == "top" and editor.lines[0].changed
    for _step in range(3):
        editor.undo()
    assert _shown(editor) == plain and not editor.can_undo and not editor.plan
    for _step in range(3):
        editor.redo()
    assert not editor.can_redo and len(editor.plan.edits.groups) == 2
    editor.restore([editor.lines[2]])
    assert _shown(editor)[2] == plain[2]
    editor.restore_all()
    assert _shown(editor) == plain and not editor.plan
    editor.undo()
    editor.set_text(editor.lines[1], "Autre")
    assert not editor.can_redo


def test_typing_is_one_step_even_through_an_empty_text():
    editor = _text_editor()
    line = editor.lines[1]
    for text in (line.text + " ", "Où", "", "N", "Nu"):
        editor.set_text(line, text, typing=True)
    assert editor.lines[1].text == "Nu"
    editor.end_typing()
    editor.set_text(editor.lines[1], "Nul", typing=True)
    editor.undo()
    assert editor.lines[1].text == "Nu"
    editor.undo()
    assert not editor.plan and not editor.can_undo
    editor.set_text(line, "x", typing=True)
    editor.set_text(line, line.text, typing=True)  # revenu au texte de départ : aucun pas
    assert not editor.can_undo and not editor.plan


@pytest.mark.parametrize("rank", [0, 1, 2])
def test_emptied_part_of_a_split_is_typed_again_in_place(rank):
    editor = _text_editor()
    editor.split(editor.lines[0], "Bonjour", "cher Paul.")
    editor.split(editor.lines[1], "cher", "Paul.")
    texts = [line.text for line in editor.lines]
    line = editor.lines[rank]
    editor.set_text(line, "", typing=True)
    place = editor.find(line)
    assert editor.emptied and editor.lines[place].deleted and editor.typing(editor.lines[place])
    assert [item.text for item in editor.lines if not item.deleted] == texts[:rank] + texts[rank + 1:]
    editor.set_text(editor.lines[place], "Neuf", typing=True)
    assert [item.text for item in editor.lines] == texts[:rank] + ["Neuf"] + texts[rank + 1:] and not editor.emptied
    editor.set_text(editor.lines[rank], "", typing=True)
    editor.end_typing()
    assert not editor.emptied and [item.text for item in editor.lines] == texts[:rank] + texts[rank + 1:]


def test_emptied_merge_is_typed_again():
    editor = _text_editor()
    editor.merge(editor.lines[:2])
    line = editor.lines[0]
    editor.set_text(line, "", typing=True)
    assert editor.emptied
    editor.set_text(editor.lines[editor.find(line)], "Réunies", typing=True)
    assert [item.text for item in editor.lines] == ["Réunies", "Ici."]


def test_cue_shorter_than_the_written_precision_is_not_played():
    from core.workflows.subtitle_sync import shift_text

    calibration = SyncCalibration.linear(-2_996)
    track = replace(_track(_cue(0, 1_000, 3_000, "Court.")), codec="ass")
    assert CueEditor(track, CuePlan(), calibration=calibration).lines[0].placed == ()
    head = "[Events]\nFormat: Start, End, Text\n"
    assert "Court" not in shift_text(f"{head}Dialogue: 0:00:01.00,0:00:03.00,Court.\n", calibration, suffix=".ass")
    assert CueEditor(replace(track, codec="subrip"), CuePlan(), calibration=calibration).lines[0].placed == ((0.0, 4.0),)


def test_typing_on_another_cue_is_another_step():
    editor = _text_editor()
    editor.set_text(editor.lines[0], "A", typing=True)
    editor.set_text(editor.lines[1], "B", typing=True)
    editor.undo()
    assert [line.text for line in editor.lines] == ["A", "Où étais-tu,\npaul ?", "Ici."]


def test_split_shares_the_duration_and_merge_gives_it_back():
    editor = _text_editor()
    line = editor.lines[1]
    editor.split(line, "Où étais-tu,", "paul ?")
    assert _shown(editor)[1:3] == [(4_000, 5_375, "Où étais-tu,"), (5_375, 6_000, "paul ?")]
    assert editor.find(line) == 1
    editor.set_text(editor.lines[2], "Paul ?")
    editor.merge(editor.lines[1:3])
    assert _shown(editor)[1] == (4_000, 6_000, "Où étais-tu,\nPaul ?")
    editor.undo()
    editor.undo()
    editor.merge(editor.lines[1:3])
    assert not editor.plan  # rien de changé : réplique d'origine
    with pytest.raises(CueEditError):
        editor.split(editor.lines[0], "", "Bonjour Paul.")
    with pytest.raises(CueEditError):
        editor.merge([editor.lines[0], editor.lines[2]])


@pytest.mark.parametrize("before, after, at", [("a", "b" * 400, 40), ("a" * 400, "b", 1_960)])
def test_split_parts_keep_a_minimum_duration(before, after, at):
    editor = CueEditor(_track(_cue(0, 0, 2_000, before + " " + after)), CuePlan())
    editor.split(editor.lines[0], before, after)
    assert _shown(editor)[0][1] == at


def test_a_very_short_cue_is_split_in_its_middle():
    editor = CueEditor(_track(_cue(0, 0, 50, "a bbbb")), CuePlan())
    editor.split(editor.lines[0], "a", "bbbb")
    assert _shown(editor) == [(0, 25, "a"), (25, 50, "bbbb")]


def test_typing_back_to_the_first_text_keeps_the_steps_to_redo():
    editor = _text_editor()
    editor.set_top(editor.lines[0], True)
    editor.undo()
    line = editor.lines[0]
    editor.set_text(line, "A", typing=True)
    assert not editor.can_redo
    editor.set_text(line, line.text, typing=True)
    editor.redo()
    assert editor.lines[0].row.cue.position == "top" and not editor.can_redo


def test_replace_in_cues_merged_around_another_one():
    track = _track(*(_cue(rank, 1_000 + 3_000 * rank, 2_000 + 3_000 * rank, f"Paul {rank}.") for rank in range(3)))
    editor = CueEditor(track, CuePlan())
    editor.delete([editor.lines[1]])
    editor.merge([line for line in editor.lines if not line.deleted])
    editor.restore([line for line in editor.lines if line.deleted])
    assert editor.replace_all("Paul", "Pierre") == 2
    assert [line.text for line in editor.lines] == ["Pierre 0.\nPierre 2.", "Pierre 1."]
    editor.delete(editor.lines)
    assert all(line.deleted for line in editor.lines) and len(editor.lines) == 3


# ── Horaires de sortie ──────────────────────────────────────────────────────────────────────────────────────────
def test_times_are_those_of_the_output():
    """Décalage de 500 ms : horaires montrés, saisis et rendus sur la sortie, retouche écrite sur le fichier."""
    calibration = SyncCalibration((SyncSegment(0, 500),))
    editor = _text_editor(calibration=calibration)
    assert _shown(editor)[1][:2] == (4_500, 6_500)
    assert editor.set_times(editor.lines[1], start_ms=4_000, end_ms=7_000)
    assert _shown(editor)[1][:2] == (4_000, 7_000)
    assert editor.lines[1].row.cue.start_ms == 3_500 and editor.lines[1].row.cue.end_ms == 6_500
    assert not editor.set_times(editor.lines[1], end_ms=8_000)  # butée : réplique suivante à 7,5 s
    assert _shown(editor)[1][:2] == (4_000, 7_500)


def test_a_cue_moves_beyond_its_own_times():
    track = _track(_cue(0, 1_000, 2_000, "a"), _cue(1, 60_000, 61_000, "b"))
    editor = CueEditor(track, CuePlan())
    assert editor.set_times(editor.lines[0], start_ms=10_000, end_ms=11_000)
    assert _shown(editor)[0][:2] == (10_000, 11_000)
    assert editor.set_times(editor.lines[0], start_ms=1_000, end_ms=2_000) and not editor.plan


@pytest.mark.parametrize("start, end", [(2_990, 3_500), (3_000, 3_500), (500, 900), (500, 1_010)])
def test_both_times_are_reached_whatever_their_order(start, end):
    editor = _text_editor()
    assert editor.set_times(editor.lines[0], start_ms=start, end_ms=end)
    assert _shown(editor)[0][:2] == (start, end)


@pytest.mark.parametrize("calibration, played", [
    (SyncCalibration.linear(-2_200), [(0, 440, "Bonjour"), (440, 800, "Paul.")]),
    (SyncCalibration((SyncSegment(0, 0), SyncSegment(2_000, 5_000))),  # blanc de 5 s au milieu de la réplique
     [(1_000, 7_167, "Bonjour"), (7_167, 8_000, "Paul.")]),
])
def test_split_shares_what_is_played(calibration, played):
    editor = _text_editor(calibration=calibration)
    editor.split(editor.lines[0], "Bonjour", "Paul.")
    found = _shown(editor)[:2]
    assert [item[2] for item in found] == [item[2] for item in played]
    assert [item[:2] for item in found] == [pytest.approx(item[:2], abs=30) for item in played]


def test_edges_made_by_the_sync_cannot_be_typed():
    editor = _text_editor(calibration=SyncCalibration((SyncSegment(0, 0), SyncSegment(5_000, -3_000))))
    cut = editor.lines[1]  # 4–6 s, coupe de 5 à 8 s : sa fin n'est pas jouée
    assert _shown(editor)[1][:2] == (4_000, 5_000)
    with pytest.raises(CueEditError, match="coupée par la synchro"):
        editor.set_times(cut, end_ms=5_500)
    away = _text_editor(calibration=SyncCalibration.linear(-3_500))
    assert away.lines[0].placed == () and not away.lines[0].deleted
    with pytest.raises(CueEditError, match="absente de la sortie"):
        away.set_times(away.lines[0], start_ms=0)


# ── Recherche et remplacement ───────────────────────────────────────────────────────────────────────────────────
def test_search_and_replace():
    editor = _text_editor()
    assert editor.search("paul") == [0, 1] and editor.search("paul", match_case=True) == [1]
    assert editor.search("étais-tu, paul") == [1] and editor.search("  ") == [] and editor.search("P.ul") == []
    assert editor.replace_all("paul", r"\1 Pierre", match_case=True) == 1
    assert editor.lines[1].text == "Où étais-tu,\n\\1 Pierre ?"
    editor.undo()
    assert editor.replace_all("paul", "Pierre") == 2 and editor.replace_all("paul", "Pierre") == 0
    editor.undo()
    assert not editor.plan
    assert editor.replace_all("paul", "Pierre", within=[0]) == 1 and editor.search("paul") == [1]
    assert editor.replace_all("Ici.", "") == 1 and editor.lines[2].deleted  # plus de texte : supprimée


def test_replacing_everywhere_in_a_long_film_stays_quick():
    track = _track(*(_cue(rank, rank * 3_000, rank * 3_000 + 2_000, f"Réplique {rank} de Paul") for rank in range(2_000)))
    editor = CueEditor(track, CuePlan())
    started = time.monotonic()
    assert editor.replace_all("paul", "Pierre") == 2_000
    assert editor.lines[1_999].text == "Réplique 1999 de Pierre" and time.monotonic() - started < 5.0


# ── Conversion par OCR ──────────────────────────────────────────────────────────────────────────────────────────
def test_doubtful_lines_and_corrections_everywhere():
    editor = _ocr_editor()
    assert [line.doubtful for line in editor.lines] == [True, True, True, False]
    assert [line.repeats for line in editor.lines] == [2, 1, 2, 1]
    editor.set_text(editor.lines[0], "Oui.", everywhere=True)
    assert [line.text for line in editor.lines] == ["Oui.", "", "Oui.", "Non."]
    assert editor.plan == CuePlan(CueEdits(), True, (("a", "Oui."),))
    assert [(line.doubtful, line.suspect) for line in editor.lines] == [(False, True), (True, True), (False, True),
                                                                      (False, False)]
    editor.set_text(editor.lines[2], "Ouais.")  # celle-ci seule
    assert [line.text for line in editor.lines][::2] == ["Oui.", "Ouais."] and len(editor.plan.edits.groups) == 1
    editor.set_text(editor.lines[2], "Si.", everywhere=True)
    assert [line.text for line in editor.lines][::2] == ["Si.", "Si."] and not editor.plan.edits
    editor.set_text(editor.lines[0], "0ui.", everywhere=True)  # texte reconnu : plus de correction
    assert not editor.plan.corrections


def test_text_given_to_an_image_without_any_and_removals():
    editor = _ocr_editor()
    editor.set_text(editor.lines[1], "Ah !")
    assert not editor.lines[1].doubtful and len(editor.plan.edits.groups) == 1
    editor.set_text(editor.lines[0], "", everywhere=True)
    assert [line.deleted for line in editor.lines] == [True, False, True, False]
    editor.set_text(editor.lines[0], "Oui.", everywhere=True)
    assert not editor.lines[0].deleted
    editor.undo()
    editor.restore([editor.lines[0]])
    assert editor.plan.corrections == () and editor.lines[2].text == "0ui."
    editor.delete([editor.lines[0]])
    assert [line.deleted for line in editor.lines] == [True, False, False, False]


def test_replace_corrects_images_and_leaves_own_texts_apart():
    editor = _ocr_editor()
    editor.set_text(editor.lines[2], "0ui, 0ui.")
    assert editor.replace_all("0ui", "Oui") == 2
    assert [line.text for line in editor.lines] == ["Oui.", "", "Oui, Oui.", "Non."]
    assert editor.plan.corrections == (("a", "Oui."),) and len(editor.plan.edits.groups) == 1


def test_a_split_part_never_corrects_the_whole_image():
    editor = _ocr_editor()
    editor.set_text(editor.lines[3], "Non merci.", everywhere=True)
    editor.split(editor.lines[3], "Non", "merci.")
    assert [line.repeats for line in editor.lines[3:]] == [1, 1]
    editor.set_text(editor.lines[4], "Merci.", everywhere=True)
    assert editor.plan.corrections == (("c", "Non merci."),) and editor.lines[4].text == "Merci."


def test_the_part_left_of_a_split_never_corrects_the_whole_image():
    editor = _ocr_editor(corrections=[("a", "Oui, Paul.")])
    editor.split(editor.lines[0], "Oui,", "Paul.")
    editor.delete([editor.lines[0]])
    left = next(line for line in editor.lines if line.text == "Paul.")
    assert left.repeats == 1 and not left.whole
    for text in ("", "Pierre."):  # frappe passant par le vide
        editor.set_text(left, text, everywhere=True, typing=True)
    assert editor.plan.corrections == (("a", "Oui, Paul."),)
    assert [line.text for line in editor.lines if line.row.cue.start_ms == 5_000] == ["Oui, Paul."]


def test_a_cue_split_then_merged_is_whole_again():
    editor = _ocr_editor()
    editor.split(editor.lines[3], "No", "n.")
    editor.set_times(editor.lines[4], end_ms=8_500)
    editor.merge(editor.lines[3:5])
    assert editor.lines[3].whole and _shown(editor)[3][:2] == (7_000, 8_500)


def test_parts_merged_without_the_deleted_one_are_not_the_whole_cue():
    track = _track(_cue(0, 1_000, 2_000, "ABCD", "a"), _cue(1, 5_000, 6_000, "ABCD", "a"), kind="bitmap")
    editor = CueEditor(track, CuePlan(converted=True))
    editor.split(editor.lines[0], "AB", "CD")
    editor.split(editor.lines[1], "C", "D")
    editor.delete([editor.lines[0]])
    editor.merge([line for line in editor.lines if line.text in ("C", "D")])
    left = next(line for line in editor.lines if line.text == "C\nD")
    assert not left.whole and left.repeats == 1 and left.row.cue.start_ms == 1_500
    editor.set_text(left, "CD", everywhere=True)
    assert not editor.plan.corrections
    kept = CueEditor(track, CuePlan(editor.plan.edits))  # conversion décochée : image entière
    assert _shown(kept)[0][:2] == (1_000, 2_000)


def test_an_empty_correction_everywhere_keeps_the_times_changed_here():
    editor = _ocr_editor()
    editor.set_times(editor.lines[0], end_ms=2_100)
    editor.set_text(editor.lines[0], "", everywhere=True)
    assert [line.deleted for line in editor.lines] == [True, False, True, False]
    editor.set_text(editor.lines[2], "Oui.", everywhere=True)
    assert _shown(editor)[0] == (1_000, 2_100, "Oui.")


def test_a_correction_everywhere_replaces_the_same_text_typed_here():
    editor = _ocr_editor()
    editor.set_text(editor.lines[0], "Oui.")
    editor.set_text(editor.lines[0], "Oui.", everywhere=True)
    assert not editor.plan.edits and editor.plan.corrections == (("a", "Oui."),)
    editor.set_text(editor.lines[2], "Si.", everywhere=True)
    assert [line.text for line in editor.lines][::2] == ["Si.", "Si."]


def test_corrections_wait_when_the_track_is_kept_as_images():
    corrections = (("a", "Oui."), ("b", ""))
    track = _track(_cue(0, 1_000, 2_000, image="a"), _cue(1, 3_000, 4_000, image="b"), kind="bitmap")
    editor = CueEditor(track, CuePlan(CueEdits(), False, corrections))
    assert not any(line.changed or line.deleted for line in editor.lines)
    editor.delete([editor.lines[0]])
    editor.restore([editor.lines[0]])
    editor.restore_all()
    assert editor.plan.corrections == corrections and not editor.plan.edits


def test_unknown_corrections_are_kept():
    editor = _ocr_editor(corrections=[("z", "Ailleurs")])
    editor.set_text(editor.lines[0], "Oui.", everywhere=True)
    editor.restore_all()
    assert editor.plan.corrections == (("z", "Ailleurs"),)


@pytest.mark.parametrize("merged", [False, True])
def test_doubts_and_texts_are_those_of_the_conversion(tmp_path, merged):
    """Mêmes textes, mêmes répliques douteuses que la conversion écrite avec le plan rendu."""
    from core.subtitles.ocr import recognize_states, with_ocr_text
    from core.subtitles.ocr_text import ocr_track_text
    from core.subtitles.sources import load_bitmap_track
    from tests.test_ocr_text import _session, _sup

    bitmap, session = load_bitmap_track(_sup(tmp_path)), _session()
    with session.use:
        texts = recognize_states(bitmap, session.engine(), "fre")
    track = _track(*with_ocr_text(bitmap.cues(), texts), kind="bitmap")
    editor = CueEditor(track, CuePlan(converted=True), confidences={key: text.weakest for key, text in texts.items()})
    assert [line.doubtful for line in editor.lines] == [False, False, True, True]  # image sans texte, caractère peu sûr
    if merged:
        editor.merge(editor.lines[1:3])
    else:
        editor.set_text(editor.lines[0], "Corrigée", everywhere=True)
    written = ocr_track_text(bitmap, session, "fre", corrections=editor.plan.corrections, edits=editor.plan.edits)
    shown = [line for line in editor.lines if line.row.cue.lines]
    assert [(cue.start_ms, cue.end_ms, cue.lines, cue.doubtful) for cue in written.cues] == [
        (line.row.cue.start_ms, line.row.cue.end_ms, line.row.cue.lines, line.doubtful) for line in shown]


# ── Piste gardée en image ───────────────────────────────────────────────────────────────────────────────────────
def test_an_image_track_admits_times_and_removals_only():
    cues = [_cue(rank, 1_000 + rank * 3_000, 3_000 + rank * 3_000, image=f"i{rank}") for rank in range(3)]
    cues[2] = replace(cues[2], complete=False)
    editor = CueEditor(_track(*cues, kind="bitmap"), CuePlan())
    assert not editor.composed and not any(line.doubtful or line.suspect for line in editor.lines)
    assert editor.set_times(editor.lines[0], end_ms=3_500)
    editor.delete([editor.lines[1]])
    assert _shown(editor) == [(1_000, 3_500, ""), (7_000, 9_000, "")]
    for refused in (lambda: editor.set_text(editor.lines[0], "x"), lambda: editor.split(editor.lines[0], "a", "b"),
                    lambda: editor.set_top(editor.lines[0], True), lambda: editor.set_times(editor.lines[2], end_ms=9_500)):
        with pytest.raises(CueEditError):
            refused()
    assert len(editor.plan.edits.groups) == 2
