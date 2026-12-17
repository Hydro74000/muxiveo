"""OCR commun des sous-titres image (lot B11) : protocole du moteur, session, prétraitement, lots, cache, appariement."""
from __future__ import annotations

import numpy as np
import pytest

from core.ocr.engine import (
    MAX_BATCH,
    OcrError,
    OcrInputError,
    OcrLine,
    OcrSession,
    OcrUnavailable,
    SimulatedOcrEngine,
)
from core.subtitles import ocr as ocr_mod
from core.subtitles.cues import SubtitleCue, SubtitleSyncError
from core.subtitles.ocr import recognize_states, state_lines, with_ocr_text


@pytest.fixture(autouse=True)
def fresh_cache():
    ocr_mod.clear_cache()
    yield
    ocr_mod.clear_cache()


def _line(width: int = 400) -> np.ndarray:
    return np.zeros((48, width), dtype=np.uint8)


# ── Moteur et session ───────────────────────────────────────────────────────────────────────────────────────────
def test_batches_are_checked_against_the_contract() -> None:
    engine = SimulatedOcrEngine()
    assert engine.recognize([_line()] * MAX_BATCH, "fre") == [OcrLine("", 0.0)] * MAX_BATCH
    for lines in ([], [_line()] * (MAX_BATCH + 1), [np.zeros((40, 400), np.uint8)], [_line(5000)],
                  [np.zeros((48, 400), np.float32)], [np.zeros((48, 400, 3), np.uint8)]):
        with pytest.raises(OcrInputError):
            engine.recognize(lines, "fre")


def test_session_loads_once_remembers_unavailability_and_releases_the_engine() -> None:
    loads = []

    def factory():
        loads.append(1)
        return SimulatedOcrEngine()

    with OcrSession(factory) as session:
        engine = session.engine()
        assert session.engine() is engine and loads == [1]
    assert engine.closed
    missing = OcrSession()
    for _ in range(2):
        with pytest.raises(OcrUnavailable, match="OCR non installé"):
            missing.engine()
    with pytest.raises(OcrUnavailable, match="désactivé"):
        OcrSession(factory, enabled=False).engine()

    def broken():
        loads.append(2)
        raise OcrError("bibliothèque introuvable")

    failing = OcrSession(broken)
    for _ in range(2):
        with pytest.raises(OcrUnavailable, match="bibliothèque introuvable"):
            failing.engine()
    assert loads.count(2) == 1  # échec du chargement mémorisé


# ── Prétraitement ───────────────────────────────────────────────────────────────────────────────────────────────
def test_lines_are_cut_on_black_at_the_engine_height_with_a_right_margin() -> None:
    rgba = np.zeros((60, 200, 4), dtype=np.uint8)
    rgba[5:15, 10:150] = (255, 255, 255, 255)  # première ligne
    rgba[35:47, 40:90] = (255, 255, 0, 255)  # seconde ligne, jaune
    rgba[20:25, 0:200, 3] = 60  # voile peu opaque : jamais une ligne
    engine = SimulatedOcrEngine()
    first, second = state_lines(rgba, engine)
    assert first.shape[0] == second.shape[0] == 48 and first.dtype == np.uint8
    assert first.shape[1] >= 320 and second.shape[1] >= 320  # largeur minimale
    ink = np.flatnonzero(first.max(axis=0) > 128)
    assert ink[0] == 0 and first.shape[1] - 1 - ink[-1] >= 32  # recadrée sur l'encre, marge droite noire
    assert first[0].max() < 30 and first[-1].max() < 30  # marge verticale noire
    assert second.max() > 180  # jaune sur noir : clair


# ── Reconnaissance d'une piste ──────────────────────────────────────────────────────────────────────────────────
def _track(count: int = 3):
    """Piste PGS en mémoire : ``count`` images d'une ligne de largeur croissante (texte « l<largeur> »)."""
    from core.subtitles.pgs import track_from_segments
    from core.subtitles.sources import BitmapTrack
    from tests.test_subtitles_pgs import clear, show, stamped

    sets = []
    for index in range(count):
        sets += [(1.0 + 2 * index, show([[1] * (20 + 10 * index)] * 12, x=100, y=900)), (2.0 + 2 * index, clear())]
    return BitmapTrack(track_from_segments(stamped(*sets)), 0, "sup", "hdmv_pgs_subtitle", 0, "fre")


def _reader(line: np.ndarray) -> OcrLine:
    """« Lit » une ligne : largeur de son encre (colonnes claires)."""
    return OcrLine(f"l{int((line.max(axis=0) > 128).sum())}", 0.9)


def test_states_are_read_in_batches_and_remembered() -> None:
    track = _track(3)
    engine = SimulatedOcrEngine(read=_reader)
    texts = recognize_states(track, engine, "fre")
    keys = [state.key for state in track.track.states if state.key]
    assert [texts[key].lines for key in keys] == [(f"l{w}",) for w in (80, 120, 160)]  # largeur × 48 / 12
    assert all(texts[key].confidence == 0.9 for key in keys) and engine.batches == [3]
    again = SimulatedOcrEngine(read=_reader)
    assert recognize_states(track, again, "fre") == texts and again.batches == []  # cache


def test_many_lines_are_split_into_batches_of_at_most_64() -> None:
    track = _track(70)
    engine = SimulatedOcrEngine(read=_reader)
    recognize_states(track, engine, "fre")
    assert engine.batches == [64, 6]


def test_language_without_model_or_undetermined_is_unavailable_and_cancellation_stops() -> None:
    track = _track(2)
    engine = SimulatedOcrEngine(read=_reader)
    for language in ("und", "", "jpn"):
        with pytest.raises(OcrUnavailable):
            recognize_states(track, engine, language)
    with pytest.raises(SubtitleSyncError, match="annul"):
        recognize_states(track, engine, "fre", cancel=lambda: True)
    assert engine.batches == []


def test_ocr_text_completes_image_cues_only_when_read() -> None:
    texts = {"a": ocr_mod.OcrText(("Bonjour", "à tous"), 0.8), "b": ocr_mod.OcrText((), 0.0)}
    cues = [SubtitleCue(0, 1, "", cue_id=("t", 0), image="a"), SubtitleCue(2, 3, "", cue_id=("t", 1), image="b")]
    read, unread = with_ocr_text(cues, texts)
    assert (read.text, read.plain, read.lines, read.image) == ("Bonjour\nà tous", "Bonjour à tous",
                                                               ("Bonjour", "à tous"), "a")
    assert unread is cues[1]


def test_ocr_text_is_matched_as_text_with_the_ocr_method() -> None:
    from core.subtitles.match import measure_subtitle_sync
    from tests.test_subtitle_match import _track as _text_track

    reference = _text_track(300)
    target = [SubtitleCue(cue.start_ms + 900, cue.end_ms + 900, cue.text, cue_id=("t", index), plain=cue.plain,
                          lines=cue.lines, image=f"k{index}") for index, cue in enumerate(reference)]
    measurement = measure_subtitle_sync(reference, target, reference_language="fre", target_language="fre")
    assert measurement.method == "ocr" and [s.shift_ms for s in measurement.calibration.segments] == [-900.0]
    assert len(measurement.pairs) == len(reference) and {pair.kind for pair in measurement.pairs} == {"text"}
    images = [SubtitleCue(cue.start_ms, cue.end_ms, "", cue_id=cue.cue_id, image=cue.image) for cue in target]
    assert measure_subtitle_sync(reference, images).method in ("layout", "correlation")  # sans OCR : image


def test_failing_engine_is_an_ocr_error() -> None:
    engine = SimulatedOcrEngine(read=_reader, fail="GPU perdu")
    with pytest.raises(OcrError, match="GPU perdu"):
        recognize_states(_track(1), engine, "fre")
