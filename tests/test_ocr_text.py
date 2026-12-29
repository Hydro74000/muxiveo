"""Conversion d'une piste image en texte par OCR (lot B14, cœur) : répliques par état d'écran, position haute,
images sans texte, répliques douteuses, projection par une calibration, sorties SRT et Matroska ``S_TEXT/UTF8``."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from core.matroska.reader import MatroskaReader
from core.ocr.engine import OcrLine, OcrSession, OcrUnavailable, SimulatedOcrEngine
from core.subtitles.ocr_text import ITALICS_WARNING, TEXT_CODEC_ID, ocr_track_text, projected, srt_content, write_ocr_text
from core.subtitles.sources import load_bitmap_track
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests.test_subtitles_pgs import clear, show, sup

WORDS = {20: ("Bonjour.", 0.99), 40: ("Où étiez-vous ?", 0.98), 60: ("Pardon ?", 0.3)}


def _reader(line: np.ndarray) -> OcrLine:
    """« Lit » une ligne d'après la largeur de son encre (20, 40 ou 60 px de la source × 48 / 16)."""
    width = int((line.max(axis=0) > 128).sum()) * 16 // 48
    text, weakest = WORDS.get(width, ("", 0.0))
    return OcrLine(text, 0.95, tuple([0.99] * (len(text) - 1) + [weakest]) if text else ())


def _session(**options) -> OcrSession:
    return OcrSession(lambda: SimulatedOcrEngine(read=_reader, **options))


def _sup(tmp_path: Path) -> Path:
    path = tmp_path / "piste.sup"
    # Effacement à 0 s : l'axe d'un .sup autonome part de son premier PTS (B4), ici celui du fichier.
    path.write_bytes(sup((0.0, clear()), (1.0, show([[1] * 20] * 12)), (2.0, clear()),
                         (3.0, show([[1] * 40] * 12, y=10)), (4.5, clear()),
                         (6.0, show([[1] * 33] * 12)), (7.0, clear()),
                         (8.0, show([[1] * 60] * 12)), (9.0, clear())))
    return path


def test_each_screen_state_becomes_a_cue_with_its_position(tmp_path: Path) -> None:
    bitmap = load_bitmap_track(_sup(tmp_path))
    text = ocr_track_text(bitmap, _session(), "fre")
    assert [(cue.start_ms, cue.end_ms, cue.lines, cue.top) for cue in text.cues] == [
        (1000.0, 2000.0, ("Bonjour.",), False), (3000.0, 4500.0, ("Où étiez-vous ?",), True),
        (8000.0, 9000.0, ("Pardon ?",), False)]
    assert text.empty_ms == (6000.0,)  # image sans texte : omise, signalée avec son horodatage
    assert ITALICS_WARNING in text.warnings and any("00:00:06" in warning for warning in text.warnings)
    assert [cue.lines for cue in text.doubtful] == [("Pardon ?",)]  # caractère sous 0,5


def test_cues_are_projected_like_rewritten_text(tmp_path: Path) -> None:
    text = ocr_track_text(load_bitmap_track(_sup(tmp_path)), _session(), "fre")
    # +500 ms jusqu'à 3,5 s puis −500 ms : la réplique 3–4,5 s, coupée à la jonction, perd 1 s (plage non jouée).
    calibration = SyncCalibration((SyncSegment(0.0, 500.0), SyncSegment(3500.0, -500.0)))
    placed = projected(text, calibration)
    expected = []
    for cue in text.cues:
        expected += [(round(a), round(b), cue.lines[0]) for a, b, _source in
                     calibration.source_intervals(cue.start_ms, cue.end_ms) if round(b) > round(a)]
    assert [(a, b, cue.lines[0]) for a, b, cue in placed] == sorted(expected)
    assert [(a, b) for a, b, cue in placed if cue.top] == [(3500, 4000)]
    content = srt_content(placed)
    assert content.startswith("1\n00:00:01,500 --> 00:00:02,500\nBonjour.\n")
    assert "\n{\\an8}Où étiez-vous ?\n" in content


def test_srt_and_matroska_outputs(tmp_path: Path) -> None:
    source = _sup(tmp_path)
    srt = write_ocr_text(source, None, None, tmp_path / "sortie.srt", session=_session(), language="fre")
    assert srt.path is not None and srt.path.read_text(encoding="utf-8") == srt_content(projected(srt.text, None))
    mks = write_ocr_text(source, None, SyncCalibration.linear(250.0), tmp_path / "sortie.mks", session=_session(),
                         language="fre")
    reader = MatroskaReader(mks.path)
    (track,) = reader.tracks()
    assert track.codec_id == TEXT_CODEC_ID and not track.codec_private and track.language in {"fre", "und"}
    blocks = list(reader.blocks())
    assert [(block.timestamp_ns // 1_000_000, block.duration_ns // 1_000_000) for block in blocks] == [
        (1250, 1000), (3250, 1500), (8250, 1000)]
    assert blocks[1].payload.decode("utf-8") == "{\\an8}Où étiez-vous ?"


def test_standalone_file_keeps_its_own_times_when_asked(tmp_path: Path) -> None:
    late = tmp_path / "tardif.sup"
    late.write_bytes(sup((10.0, show([[1] * 20] * 12)), (11.0, clear())))
    plain = write_ocr_text(late, None, None, tmp_path / "axe.srt", session=_session(), language="fre")
    kept = write_ocr_text(late, None, None, tmp_path / "fichier.srt", session=_session(), language="fre",
                          keep_origin=True)
    assert "00:00:00,000 --> 00:00:01,000" in plain.path.read_text(encoding="utf-8")  # axe source de la piste
    assert "00:00:10,000 --> 00:00:11,000" in kept.path.read_text(encoding="utf-8")  # instants du fichier


def test_conversion_refused_without_ocr(tmp_path: Path) -> None:
    def missing():
        raise OcrUnavailable("OCR non installé")

    with pytest.raises(OcrUnavailable, match="non installé"):
        write_ocr_text(_sup(tmp_path), None, None, tmp_path / "sortie.srt", session=OcrSession(missing),
                       language="fre")
    with pytest.raises(OcrUnavailable, match="sans modèle"):
        write_ocr_text(_sup(tmp_path), None, None, tmp_path / "sortie.srt", session=_session(), language="srp")
    assert not (tmp_path / "sortie.srt").exists()


# ── Relecture n° 1 (Gemini) : cas complémentaires ──────────────────────────────────────────────────────────────────
def test_lines_are_joined_top_to_bottom_and_an_open_final_state_gets_a_finite_end(tmp_path: Path) -> None:
    path = tmp_path / "ouvert.sup"
    rows = [[1] * 40] * 12 + [[0] * 40] * 10 + [[1] * 20 + [0] * 20] * 12  # 40 px en haut, 20 px en bas
    path.write_bytes(sup((0.0, clear()), (2.0, show(rows))))  # aucun effacement final
    bitmap = load_bitmap_track(path)
    (cue,) = ocr_track_text(bitmap, _session(), "fre").cues
    assert cue.lines == ("Où étiez-vous ?", "Bonjour.") and cue.end_ms == 2000 + 5000  # début + 5 s
    (bounded,) = ocr_track_text(bitmap, _session(), "fre", observation_end_ms=4000).cues
    assert bounded.end_ms == 4000


def test_vobsub_states_are_converted_too() -> None:
    from core.subtitles.sources import BitmapTrack
    from core.subtitles.vobsub import track_from_blocks
    from tests.test_subtitles_vobsub import PRIVATE, shown

    track = track_from_blocks([(1_000_000_000, None, shown(90, rows=[[1] * 20] * 12)),
                               (4_000_000_000, None, shown(90, rows=[[1] * 40] * 12, x=200))], PRIVATE)
    text = ocr_track_text(BitmapTrack(track, 0, "ffmpeg", "dvd_subtitle", 0, "fre"), _session(), "fre")
    assert [cue.lines for cue in text.cues] == [("Bonjour.",), ("Où étiez-vous ?",)]


def test_negative_start_is_clipped_without_calibration() -> None:
    from core.subtitles.ocr_text import OcrCue, OcrTrackText

    text = OcrTrackText((OcrCue(-500.0, 700.0, ("Avant.",), False, 0.9, "k"),), (), ())
    assert [(a, b) for a, b, _cue in projected(text, None)] == [(0, 700)]


def test_cancellation_writes_nothing(tmp_path: Path) -> None:
    import threading

    from core.subtitles.cues import SubtitleSyncError

    cancel = threading.Event()
    cancel.set()
    with pytest.raises(SubtitleSyncError):
        write_ocr_text(_sup(tmp_path), None, None, tmp_path / "annule.srt", session=_session(), language="fre",
                       cancel_event=cancel)
    assert not (tmp_path / "annule.srt").exists()


def test_second_reading_comes_from_the_ocr_cache(tmp_path: Path) -> None:
    engine = SimulatedOcrEngine(read=_reader)
    bitmap = load_bitmap_track(_sup(tmp_path))
    first = ocr_track_text(bitmap, OcrSession(lambda: engine), "fre")
    calls = list(engine.batches)
    second = ocr_track_text(bitmap, OcrSession(lambda: engine), "fre")
    assert engine.batches == calls and second.cues == first.cues


def test_text_track_entry_keeps_name_and_flags_without_image_elements(tmp_path: Path) -> None:
    from core.matroska.content_encoding import track_encodings
    from core.matroska.ebml import binary_element, element, string_element, uint_element
    from core.matroska.ids import (
        CODEC_ID_ID, CODEC_PRIVATE_ID, CONTENT_COMPRESSION_ID, CONTENT_ENCODING_ID, CONTENT_ENCODINGS_ID,
        DEFAULT_DURATION_ID, FLAG_DEFAULT_ID, FLAG_FORCED_ID, LANGUAGE_ID, NAME_ID, TRACK_NUMBER_ID, TRACK_TYPE_ID,
        TRACK_UID_ID,
    )
    from core.matroska.reader import MatroskaTrack
    from core.subtitles.ocr_text import OcrCue, _write_matroska

    raw = (uint_element(TRACK_NUMBER_ID, 1) + uint_element(TRACK_UID_ID, 7) + uint_element(TRACK_TYPE_ID, 0x11)
           + string_element(CODEC_ID_ID, "S_HDMV/PGS") + binary_element(CODEC_PRIVATE_ID, b"\x01\x02")
           + string_element(LANGUAGE_ID, "fre") + string_element(NAME_ID, "Forcés") + uint_element(FLAG_FORCED_ID, 1)
           + uint_element(FLAG_DEFAULT_ID, 0) + uint_element(DEFAULT_DURATION_ID, 41_708_333)
           + element(CONTENT_ENCODINGS_ID, element(CONTENT_ENCODING_ID, element(CONTENT_COMPRESSION_ID, b""))))
    source = MatroskaTrack(1, 7, 0x11, "S_HDMV/PGS", b"\x01\x02", "", "fre", "Forcés", raw,
                           default_duration_ns=41_708_333, flag_forced=True, flag_default=False)
    out = tmp_path / "texte.mks"
    _write_matroska(tmp_path / "source.mkv", None, [(1000, 2000, OcrCue(1000, 2000, ("Oui.",), False, 1.0, "k"))],
                    out, None, lambda _source, _bitmap: source, "")
    (track,) = MatroskaReader(out).tracks()
    assert (track.codec_id, track.codec_private, track.default_duration_ns) == (TEXT_CODEC_ID, b"", 0)
    assert (track.language, track.name, track.flag_forced, track.flag_default) == ("fre", "Forcés", True, False)
    assert not track_encodings(track)


def test_language_is_set_on_a_source_without_one(tmp_path: Path) -> None:
    artifact = write_ocr_text(_sup(tmp_path), None, None, tmp_path / "langue.mks", session=_session(),
                              language="fre")
    assert MatroskaReader(artifact.path).tracks()[0].language == "fre"


def test_reviewed_texts_replace_the_ocr_and_are_never_doubtful(tmp_path: Path) -> None:
    """Relecture (étape 4) : texte relu à la place de l'OCR (jamais douteux), texte vide = réplique supprimée,
    image vide de l'OCR corrigée = réplique écrite, correction orpheline signalée ; tout passe jusqu'au SRT écrit."""
    bitmap = load_bitmap_track(_sup(tmp_path))
    keys = {cue.start_ms: cue.image for cue in bitmap.cues()}
    corrections = {keys[8000.0]: "Pardon ?\n(Bas)", keys[1000.0]: "", keys[6000.0]: "Chut.", "absente": "x"}
    text = ocr_track_text(bitmap, _session(), "fre", corrections=corrections)
    assert [(cue.start_ms, cue.lines, cue.doubtful) for cue in text.cues] == [
        (3000.0, ("Où étiez-vous ?",), False), (6000.0, ("Chut.",), False), (8000.0, ("Pardon ?", "(Bas)"), False)]
    assert not text.doubtful and text.empty_ms == ()
    assert any("1 correction(s) sans image" in warning for warning in text.warnings)
    out = tmp_path / "relu.srt"
    write_ocr_text(_sup(tmp_path), None, None, out, session=_session(), language="fre", corrections=corrections)
    assert "Chut." in out.read_text(encoding="utf-8") and "Bonjour." not in out.read_text(encoding="utf-8")


def test_doubt_warning_lists_every_doubtful_cue(tmp_path: Path) -> None:
    from core.subtitles.ocr_text import OcrCue, OcrTrackText, doubt_warning

    cues = tuple(OcrCue(index * 1000.0, index * 1000.0 + 500, ("?",), False, 0.1, f"k{index}") for index in range(12))
    warning = doubt_warning(OcrTrackText(cues, (), ()))
    assert warning is not None and "12 réplique(s)" in warning and "00:00:11" in warning and "…" not in warning


def test_edits_of_one_appearance_prevail_over_the_correction_of_its_image(tmp_path: Path) -> None:
    from core.subtitles.cue_edits import CueEdits, CueGroup, CueKey, CueOrigin, EditedTrack

    def shown(text) -> list:
        return [(cue.start_ms, cue.end_ms, "/".join(cue.lines), cue.top, cue.doubtful) for cue in text.cues]

    path = tmp_path / "repete.sup"
    same = show([[1] * 60] * 12)
    path.write_bytes(sup((0.0, clear()), (1.0, same), (2.0, clear()), (3.0, same), (4.0, clear()),
                         (5.0, show([[1] * 33] * 12)), (6.0, clear()), (7.0, show([[1] * 20] * 12)), (8.0, clear())))
    bitmap = load_bitmap_track(path)
    states = bitmap.cues()
    repeated, unreadable = states[0].image, states[2].image
    assert states[1].image == repeated
    track = EditedTrack(tuple(states))

    def then(operation) -> None:
        nonlocal track
        track = EditedTrack(track.source, operation)

    # Bornes de la première apparition, texte de la seconde, texte de l'image non reconnue, dernière supprimée.
    then(track.retimed(track.rows[0], end_ms=2_500))
    then(track.with_text(track.rows[1], "Autre"))
    then(track.with_text(track.rows[2], "Lu à la main"))
    then(track.without_rows([track.rows[3]]))
    text = ocr_track_text(bitmap, _session(), "fre", edits=track.edits)
    assert shown(text) == [(1000.0, 2500.0, "Pardon ?", False, True), (3000.0, 4000.0, "Autre", False, False),
                           (5000.0, 6000.0, "Lu à la main", False, False)]
    assert text.empty_ms == () and text.warnings == (ITALICS_WARNING,)
    # Correction de l'image : partout, sauf là où l'apparition a son propre texte ; vide, elle ne supprime pas celle-ci.
    corrected = ocr_track_text(bitmap, _session(), "fre", edits=track.edits, corrections={repeated: "Pardon."})
    assert shown(corrected)[:2] == [(1000.0, 2500.0, "Pardon.", False, False), (3000.0, 4000.0, "Autre", False, False)]
    removed = ocr_track_text(bitmap, _session(), "fre", edits=track.edits, corrections={repeated: "", unreadable: ""})
    assert shown(removed) == [(3000.0, 4000.0, "Autre", False, False), (5000.0, 6000.0, "Lu à la main", False, False)]
    assert removed.empty_ms == ()
    # Retouche seulement de temps : l'image reste sans texte, signalée ; retouche sans réplique : signalée aussi.
    lost = CueGroup((CueOrigin(CueKey("image:absente", (9_000,))),), ())
    plain = EditedTrack(tuple(states))
    edits = CueEdits((*plain.retimed(plain.rows[2], start_ms=4_500).groups, lost))
    timed = ocr_track_text(bitmap, _session(), "fre", edits=edits)
    assert timed.empty_ms == (4500.0,) and timed.warnings[-1].startswith("Retouche non appliquée à 00:00:09,000 : ")


def test_split_and_merged_images_are_written(tmp_path: Path) -> None:
    from core.subtitles.cue_edits import EditedTrack

    source = _sup(tmp_path)
    bitmap = load_bitmap_track(source)
    # Édition sur les états seuls (texte non lu) : la réunion prend les textes reconnus, douteux compris.
    track = EditedTrack(tuple(bitmap.cues()))
    track = EditedTrack(track.source, track.split(track.rows[1], 3_700, "Où", "étiez-vous ?"))
    track = EditedTrack(track.source, track.merged(track.rows[-2:]))
    text = ocr_track_text(bitmap, _session(), "fre", edits=track.edits)
    assert [(cue.start_ms, cue.end_ms, cue.lines, cue.top, cue.doubtful) for cue in text.cues] == [
        (1000.0, 2000.0, ("Bonjour.",), False, False), (3000.0, 3700.0, ("Où",), True, False),
        (3700.0, 4500.0, ("étiez-vous ?",), True, False), (6000.0, 9000.0, ("Pardon ?",), False, True)]
    out = tmp_path / "sortie.srt"
    write_ocr_text(source, None, None, out, session=_session(), language="fre", edits=track.edits)
    assert "00:00:03,700 --> 00:00:04,500\n{\\an8}étiez-vous ?" in out.read_text(encoding="utf-8")


def test_a_merged_cue_keeps_the_warnings_of_the_images_it_covers(tmp_path: Path) -> None:
    from core.subtitles.cue_edits import EditedTrack

    bitmap = load_bitmap_track(_sup(tmp_path))
    track = EditedTrack(tuple(bitmap.cues()))  # Bonjour., Où étiez-vous ?, illisible, Pardon ? (douteuse)
    unreadable = ocr_track_text(bitmap, _session(), "fre", edits=track.merged(track.rows[1:3]))
    assert unreadable.cues[1].lines == ("Où étiez-vous ?",) and unreadable.empty_ms == (6000.0,)
    # Une partie saisie, l'autre reconnue et douteuse : la réunion reste à relire.
    track = EditedTrack(track.source, track.with_text(track.rows[2], "OK"))
    track = EditedTrack(track.source, track.with_text(track.rows[2], "OK\nPardon ?"))
    merged = EditedTrack(track.source, track.without_rows([track.rows[3]]))
    assert not ocr_track_text(bitmap, _session(), "fre", edits=merged.edits).doubtful
    states = [cue.image for cue in track.source]
    fixes = {states[2]: "OK"}
    plain = EditedTrack(track.source)
    both = ocr_track_text(bitmap, _session(), "fre", edits=plain.merged(plain.rows[2:4]), corrections=fixes)
    assert both.cues[-1].lines == ("OK", "Pardon ?") and both.cues[-1].doubtful


def test_unreadable_images_merged_together_are_all_reported(tmp_path: Path) -> None:
    from core.subtitles.cue_edits import EditedTrack

    path, unread = tmp_path / "illisibles.sup", show([[1] * 33] * 12)
    path.write_bytes(sup((0.0, clear()), (1.0, unread), (2.0, clear()), (3.0, unread), (4.0, clear())))
    bitmap = load_bitmap_track(path)
    track = EditedTrack(tuple(bitmap.cues()))
    text = ocr_track_text(bitmap, _session(), "fre", edits=track.merged(track.rows))
    assert not text.cues and text.empty_ms == (1000.0, 3000.0)


def test_the_last_open_image_can_be_split_once_converted(tmp_path: Path) -> None:
    from core.subtitles.cue_edits import EditedTrack

    path = tmp_path / "ouvert.sup"
    path.write_bytes(sup((0.0, clear()), (1.0, show([[1] * 20] * 12))))
    bitmap = load_bitmap_track(path)
    track = EditedTrack(tuple(bitmap.cues()))
    edits = track.split(track.rows[0], 2_000, "Bon", "jour.")
    text = ocr_track_text(bitmap, _session(), "fre", observation_end_ms=4000, edits=edits)
    assert [(cue.start_ms, cue.end_ms, cue.lines) for cue in text.cues] == [
        (1000.0, 2000.0, ("Bon",)), (2000.0, 4000.0, ("jour.",))]
