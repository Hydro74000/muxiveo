"""Retouches des répliques (``core/subtitles/cue_edits.py``) : identité, modèle fermé, opérations composées."""
from __future__ import annotations

import json
import random

import pytest

from core.subtitles.cue_edits import (
    REASON_AMBIGUOUS, REASON_NOT_FOUND, REASON_TIMES, CueEditError, CueEdits, CueEvent, CueGroup, CueKey, CueOrigin,
    CueResult, EditedTrack, resolve_keys, text_sign,
)
from core.subtitles.cues import SubtitleCue, parse_subtitle_events


def _cue(start, end, text, rank=0, **options) -> SubtitleCue:
    return SubtitleCue(start, end, text, cue_id=("t#0", rank), plain=" ".join(text.split()),
                       lines=tuple(text.splitlines()), **options)


def _track(*items, **options) -> EditedTrack:
    return EditedTrack(tuple(_cue(a, b, text, rank) for rank, (a, b, text) in enumerate(items)), **options)


def _with(track: EditedTrack, edits: CueEdits) -> EditedTrack:
    """Piste sous d'autres retouches, passées par leur document JSON."""
    return EditedTrack(track.source, CueEdits.from_dict(json.loads(json.dumps(edits.to_dict()))), track.instants,
                       track.composed)


def _shown(track: EditedTrack) -> list[tuple[float, float, str]]:
    return [(row.cue.start_ms, row.cue.end_ms, row.cue.text) for row in track.rows]


def _abc(**options) -> EditedTrack:
    return _track((1000, 2000, "Un deux"), (3000, 4000, "Trois quatre"), (5000, 6000, "Cinq"), **options)


# ── Identité ────────────────────────────────────────────────────────────────────────────────────────────────────

def test_sign_is_the_same_for_every_reader():
    assert text_sign("Bon jour\nà tous !") == text_sign("Bon\\hjour\\Nà tous…") == "bonjouràtous"
    assert text_sign("{commentaire} OK") == text_sign("ok") and text_sign("♪ {note}") == text_sign("♪") == "♪"
    assert text_sign("{A}") == "{a}" and text_sign(" \n") == ""
    assert text_sign("Où ?") != text_sign("Ou ?") and text_sign("…") == "..."


def _resolve(key_starts, event_starts, sign="a"):
    events = [CueEvent(start, start + 500, sign) for start in event_starts]
    return resolve_keys([CueKey(sign, tuple(starts)) for starts in key_starts], events)


@pytest.mark.parametrize(("keys", "events", "expected"), [
    ([(1000,)], (1010,), [(0,)]),                                   # arrondi au centième
    ([(1000,)], (1021,), [None]),
    ([(1000, 1015, 1030)], (1030, 1000, 1010), [(1, 2, 0)]),        # trois débuts à 15 ms
    ([(1000, 1020, 1040, 1060)], (1000, 1010, 1050, 1060), [(0, 1, 2, 3)]),  # regroupées autrement ailleurs
    ([(1000,), (1021,)], (1000, 1020), [None, None]),               # 21 ms devenus 20 : jamais l'une pour l'autre
    ([(1000, 1000)], (1000,), [None]),                              # nombre changé
    ([(1000,)], (1000, 1000), [None]),
])
def test_keys_find_their_own_events_or_nothing(keys, events, expected):
    assert _resolve(keys, events) == expected


def test_twins_are_one_editable_cue_whatever_their_ends():
    """Couches d'un titrage et événement de durée nulle : une seule réplique, tous les débuts dans la clé."""
    cues = (_cue(1000, 2000, "Titre", 0), _cue(1015, 2500, "Titre", 1), _cue(1400, 1600, "Titre", 2))
    track = EditedTrack(cues, instants=((1020, "Titre"), (9000, "Jamais vu")))
    assert track.cues is cues and _shown(track) == [(1000, 2500, "Titre"), (1400, 1600, "Titre")]
    edits = track.retimed(track.rows[0], end_ms=1800)
    assert edits.groups[0].origins == (CueOrigin(CueKey("titre", (1000, 1015, 1020)), None, 1800),)
    after = _with(track, edits)
    assert _shown(after) == [(1000, 1800, "Titre"), (1400, 1600, "Titre")] and len(after.cues) == 2
    without_instant = EditedTrack(cues, edits)  # lecture qui ne verrait que deux jumelles : rien n'est appliqué
    assert without_instant.cues is cues and [item.reason for item in without_instant.ignored] == [REASON_AMBIGUOUS]


# ── Opérations ──────────────────────────────────────────────────────────────────────────────────────────────────

def test_bounds_change_nothing_else_and_come_back():
    track = _abc()
    after = _with(track, track.retimed(track.rows[1], start_ms=2500, end_ms=4400))
    assert _shown(after) == [(1000, 2000, "Un deux"), (2500, 4400, "Trois quatre"), (5000, 6000, "Cinq")]
    assert after.cues[0] is track.source[0] and after.cues[2] is track.source[2]
    assert after.cues[1].cue_id == ("t#0#retouche:1", 0) and after.rows[1].edited
    after = _with(after, after.retimed(after.rows[1], start_ms=3000))
    assert after.edits.groups[0].origins[0].start_ms is None  # revenue à la valeur du fichier
    assert not after.retimed(after.rows[1], end_ms=4000)
    for bounds in ({"end_ms": 2000}, {"start_ms": 7000}, {"end_ms": float("nan")}):
        with pytest.raises(CueEditError):
            track.retimed(track.rows[1], **bounds)


def test_text_and_position():
    track = _abc()
    after = _with(track, track.with_text(track.rows[0], " Un \n\n deux "))
    assert after.rows[0].cue.lines == ("Un", "deux") and after.rows[0].cue.plain == "Un deux"
    assert not after.with_text(after.rows[0], "Un deux")
    top = _with(after, after.with_top(after.rows[0], True))
    assert top.rows[0].cue.position == "top" and top.rows[0].cue.text == "Un\ndeux"
    assert top.with_top(top.rows[0], False) == after.edits
    assert _shown(_with(track, track.with_text(track.rows[0], " \n"))) == _shown(track)[1:]


def test_split_then_merge_gives_the_cue_back():
    track = _abc()
    halves = _with(track, track.split(track.rows[0], 1400, "Un", "deux"))
    assert _shown(halves)[:2] == [(1000, 1400, "Un"), (1400, 2000, "deux")]
    assert len({row.cue.cue_id for row in halves.rows}) == 4
    thirds = _with(halves, halves.split(halves.rows[1], 1700, "de", "ux"))
    assert _shown(thirds)[:3] == [(1000, 1400, "Un"), (1400, 1700, "de"), (1700, 2000, "ux")]
    partly = _with(thirds, thirds.merged(thirds.rows[1:3]))
    assert _shown(partly)[1] == (1400, 2000, "de\nux")
    assert not partly.merged(partly.rows[:2])  # texte d'origine : styles et balises rendus
    changed = _with(halves, halves.with_text(halves.rows[1], "trois"))
    assert _shown(_with(changed, changed.merged(changed.rows[:2])))[0] == (1000, 2000, "Un\ntrois")


def test_half_of_a_cue_joins_half_of_the_next():
    """(A, B) → A1, A2+B1, B2 : un seul groupe, bornes intérieures seules écrites, tout reste modifiable."""
    track = _abc()
    track = _with(track, track.split(track.rows[0], 1500, "Un", "deux"))
    track = _with(track, track.split(track.rows[2], 3500, "Trois", "quatre"))
    track = _with(track, track.merged(track.rows[1:3]))
    assert _shown(track) == [(1000, 1500, "Un"), (1500, 3500, "deux\nTrois"), (3500, 4000, "quatre"),
                             (5000, 6000, "Cinq")]
    (group,) = track.edits.groups
    assert [(r.first, r.last, r.start_ms, r.end_ms) for r in group.results] == [
        (0, 0, None, 1500), (0, 1, 1500, 3500), (1, 1, 3500, None)]
    fewer = _with(track, track.without_rows([track.rows[1]]))  # suppression partielle : les deux moitiés restent
    assert _shown(fewer) == [(1000, 1500, "Un"), (3500, 4000, "quatre"), (5000, 6000, "Cinq")]
    assert len(fewer.edits.groups) == 2
    assert not track.restored([track.rows[1]])
    whole = _with(track, track.merged(track.rows[:3]))
    assert _shown(whole)[0] == (1000, 4000, "Un deux\nTrois quatre") and whole.edits.groups[0].results == (
        CueResult(0, 1),)


def test_a_merged_cue_split_again_keeps_each_style():
    track = _abc()
    joined = _with(track, track.merged(track.rows[:2]))
    apart = joined.split(joined.rows[0], 2500, "Un deux", "Trois quatre")  # entre les deux
    assert [group.results for group in apart.groups] == [
        (CueResult(0, 0, None, 2500, "Un deux"),), (CueResult(0, 0, 2500, None, "Trois quatre"),)]
    inside = joined.split(joined.rows[0], 3500, "Un deux trois", "quatre")
    assert [(item.first, item.last) for item in inside.groups[0].results] == [(0, 1), (1, 1)]
    assert _shown(_with(track, inside))[:2] == [(1000, 3500, "Un deux trois"), (3500, 4000, "quatre")]


def test_a_split_merge_gives_each_position_back_unless_chosen():
    track = EditedTrack((_cue(1000, 2000, "A", 0), _cue(2000, 3000, "B", 1, position="top")))
    joined = _with(track, track.merged(track.rows))
    assert joined.rows[0].cue.position == "bottom"
    apart = _with(track, joined.split(joined.rows[0], 2000, "A", "B"))
    assert [row.cue.position for row in apart.rows] == ["bottom", "top"]
    raised = _with(track, joined.with_top(joined.rows[0], True))
    apart = _with(track, raised.split(raised.rows[0], 2000, "A", "B"))
    assert [row.cue.position for row in apart.rows] == ["top", "top"]


def test_merge_of_overlapping_cues_covers_both():
    track = _track((1000, 5000, "Long"), (2000, 3000, "Court"))
    after = _with(track, track.merged(track.rows))
    assert _shown(after) == [(1000, 5000, "Long\nCourt")]
    with pytest.raises(CueEditError):
        _abc().merged([_abc().rows[0], _abc().rows[2]])


def test_deleted_cues_can_be_restored():
    track = _abc()
    after = _with(track, track.without_rows(track.rows[1:]))
    assert _shown(after) == [(1000, 2000, "Un deux")] and [row.cue.text for row in after.deleted] == [
        "Trois quatre", "Cinq"]
    back = _with(after, after.restored(after.deleted[:1]))
    assert _shown(back) == _shown(track)[:2]
    assert _with(track, track.without_rows(track.rows)).cues == ()


# ── Lecture qui ne correspond plus ──────────────────────────────────────────────────────────────────────────────

def test_an_incomplete_group_is_ignored_whole_and_kept():
    track = _abc()
    edits = track.merged(track.rows[:2])
    edits = _with(track, edits).retimed(_with(track, edits).rows[1], end_ms=6500)
    other = EditedTrack(track.source[:1] + track.source[2:], edits)
    assert _shown(other) == [(1000, 2000, "Un deux"), (5000, 6500, "Cinq")] and other.edits is edits
    assert [(item.reason, item.start_ms) for item in other.ignored] == [(REASON_NOT_FOUND, 1000)]
    again = other.retimed(other.rows[0], end_ms=2200)  # nouvelle retouche de la même réplique : elle remplace l'ancienne
    assert len(again.groups) == 2 and not EditedTrack(other.source, again).ignored


def test_replaced_image_track_keeps_its_own_cues():
    old = EditedTrack((_cue(1000, 2000, "", image="k1"),))
    edits = old.retimed(old.rows[0], end_ms=1500)
    new = EditedTrack((_cue(1000, 2000, "", image="k2"),), edits)
    assert new.cues is new.source and new.ignored[0].reason == REASON_NOT_FOUND


def test_impossible_times_are_ignored():
    """Fin écrite, début du fichier : une lecture dont le début est plus tard ne donne jamais une durée négative."""
    key = CueKey("a", (1000.0,))
    edits = CueEdits((CueGroup((CueOrigin(key, None, 1005.0),), (CueResult(0, 0),)),))
    track = _track((1010, 2000, "a"), edits=edits)
    assert _shown(track) == [(1010, 2000, "a")] and track.ignored[0].reason == REASON_TIMES


# ── Piste gardée en image ───────────────────────────────────────────────────────────────────────────────────────

def _image(edits: CueEdits = CueEdits(), *, composed: bool = False) -> EditedTrack:
    return EditedTrack(tuple(_cue(a, a + 1000, text, rank, image=f"k{rank}")
                             for rank, (a, text) in enumerate(((1000, "Un deux"), (3000, "Trois"), (5000, "")))),
                       edits, composed=composed)


def test_image_track_reads_durations_and_deletions_only():
    text = _image(composed=True)
    text = _image(text.retimed(text.rows[0], end_ms=1800), composed=True)  # raccourcie, puis scindée
    text = _image(text.split(text.rows[0], 1400, "Un", "deux"), composed=True)
    text = _image(text.merged(text.rows[1:3]), composed=True)
    text = _image(text.without_rows(text.rows[-1:]), composed=True)
    image = _image(text.edits)
    assert _shown(image) == [(1000, 1800, "Un deux"), (3000, 4000, "Trois")] and len(image.inactive) == 1
    assert [row.cue.image for row in image.rows] == ["k0", "k1"]
    later = _image(image.retimed(image.rows[1], start_ms=3200), composed=True)  # la composition reste enregistrée
    assert _shown(later) == _shown(text)
    with pytest.raises(CueEditError):  # scission à 1 400 : elle deviendrait impossible
        image.retimed(image.rows[0], start_ms=1500)
    for refused in (lambda: image.with_text(image.rows[0], "x"), lambda: image.merged(image.rows[:2]),
                    lambda: image.split(image.rows[0], 1200, "a", "b"), lambda: image.with_top(image.rows[0], True)):
        with pytest.raises(CueEditError):
            refused()
    gone = image.without_rows(image.rows[:1])
    assert _shown(_image(gone)) == [(3000, 4000, "Trois")] == _shown(_image(gone, composed=True))


# ── Document ────────────────────────────────────────────────────────────────────────────────────────────────────

def _document(**changes) -> dict:
    a, b = {"sign": "a", "starts_ms": [0]}, {"sign": "b", "starts_ms": [1000, 1020]}
    group = {"origins": [a, b], "results": [{"first": 0, "last": 1}]} | changes
    return {"version": 1, "groups": [group]}


@pytest.mark.parametrize("document", [
    None, [], {}, {"version": 2, "groups": []}, {"version": True, "groups": []}, {"version": 1, "groups": [], "x": 1},
    {"version": 1, "groups": {}}, {"version": 1, "groups": _document()["groups"] * 2},
    _document(origins=[]), _document(origins=_document()["groups"][0]["origins"][::-1]),
    _document(origins=[{"sign": "", "starts_ms": [0]}], results=[]),
    _document(origins=[{"sign": "a", "starts_ms": []}], results=[]),
    _document(origins=[{"sign": "a", "starts_ms": [0, 21]}], results=[]),
    _document(origins=[{"sign": "a", "starts_ms": ["0"]}], results=[]),
    _document(origins=[{"sign": "a", "starts_ms": [0]}, {"sign": "a", "starts_ms": [15]}], results=[]),
    _document(origins=[{"sign": "a", "starts_ms": [0], "end_ms": None}], results=[]),
    _document(origins=[{"sign": "a", "starts_ms": [0], "start_ms": 5, "end_ms": 5}], results=[]),
    _document(results=[{"first": 0}]), _document(results=[{"first": 0, "last": 2}]),
    _document(results=[{"first": 1, "last": 0}]), _document(results=[{"first": False, "last": 0}]),
    _document(results=[{"first": 0, "last": 0, "text": " "}]), _document(results=[{"first": 0, "last": 0, "top": 1}]),
    _document(results=[{"first": 1, "last": 1}, {"first": 0, "last": 0}]),
    _document(results=[{"first": 0, "last": 0}, {"first": 0, "last": 0}]),
    _document(results=[{"first": 0, "last": 0, "end_ms": 5}, {"first": 0, "last": 1, "start_ms": 5}]),
])
def test_contradictory_documents_are_refused(document):
    with pytest.raises(CueEditError):
        CueEdits.from_dict(document)


def test_edits_follow_a_file_read_later():
    cues = [SubtitleCue(1000, 2000, "Un"), SubtitleCue(3000, 4000, "Deux")]
    track = EditedTrack(tuple(cues))
    edits = EditedTrack(track.source, track.split(track.rows[0], 1500, "U", "n")).retimed(track.rows[1], end_ms=4500)
    moved = EditedTrack(tuple(SubtitleCue(cue.start_ms + 40, cue.end_ms + 40, cue.text) for cue in cues),
                        edits.translated(40))
    assert [(row.cue.start_ms, row.cue.end_ms, row.cue.text) for row in moved.rows] == [
        (1040, 1540, "U"), (1540, 2040, "n"), (3040, 4540, "Deux")]
    assert edits.translated(0) == edits


def test_random_operations_stay_replayable():
    """Toute suite d'opérations acceptées se relit à l'identique, sans jumeaux d'identité ni durée négative."""
    rng = random.Random(7)
    for _ in range(150):
        track = _track(*((rank * 1000, rank * 1000 + rng.choice((600, 1000, 1400)), f"mot{rank} suite{rank}")
                         for rank in range(6)))
        source = _shown(track)
        for _step in range(12):
            if not track.rows:
                break
            row = rng.choice(track.rows)
            middle = (row.cue.start_ms + row.cue.end_ms) / 2
            rank = track.rows.index(row)
            operation = rng.choice((
                lambda: track.retimed(row, start_ms=row.cue.start_ms + rng.randint(-300, 300)),
                lambda: track.retimed(row, end_ms=row.cue.end_ms + rng.randint(-300, 300)),
                lambda: track.split(row, middle, "avant", "après"), lambda: track.with_text(row, "autre"),
                lambda: track.merged(track.rows[rank:rank + 2]), lambda: track.without_rows([row]),
                lambda: track.with_top(row, True)))
            try:
                edits = operation()
            except CueEditError:
                continue
            track = _with(track, edits)
            assert track.edits == edits and not track.ignored
            ids = [cue.cue_id for cue in track.cues]
            assert len(set(ids)) == len(ids) and all(cue.duration_ms > 0 for cue in track.cues)
        while track.rows and any(item.edited for item in track.rows):
            track = _with(track, track.restored([item for item in track.rows if item.edited][:1]))
        track = _with(track, track.restored(track.deleted))
        assert not track.edits and _shown(track) == source


# ── Lecteurs ────────────────────────────────────────────────────────────────────────────────────────────────────

def test_zero_length_events_are_read_beside_the_cues():
    srt = ("1\n00:00:01,000 --> 00:00:02,000\nVu\n\n2\n00:00:03,000 --> 00:00:03,000\n<i>Durée nulle</i>\n\n"
           "3\n00:00:04,000 --> 00:00:04,000\n<b></b>\n")
    cues, instants, _canvas = parse_subtitle_events(srt, ".srt", "k")
    assert [cue.text for cue in cues] == ["Vu"] and instants == [(3000.0, "Durée nulle")]
