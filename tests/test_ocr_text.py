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
