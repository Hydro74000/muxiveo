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
def test_lines_are_cut_on_black_at_the_engine_height_with_margins_on_four_sides() -> None:
    rgba = np.zeros((60, 200, 4), dtype=np.uint8)
    rgba[5:15, 10:150] = (255, 255, 255, 255)  # première ligne
    rgba[35:47, 40:90] = (255, 255, 0, 255)  # seconde ligne, jaune
    rgba[20:25, 0:200, 3] = 60  # voile peu opaque : jamais une ligne
    engine = SimulatedOcrEngine()
    first, second = state_lines(rgba, engine)
    assert first.shape[0] == second.shape[0] == 48 and first.dtype == np.uint8
    assert first.shape[1] >= 320 and second.shape[1] >= 320  # largeur minimale
    ink = np.flatnonzero(first.max(axis=0) > 128)
    # Marge de 15 % de la hauteur (2 px sur 10, ≈ 7 px à 48 lignes) avant l'encre ; marge droite du moteur après.
    assert 5 <= ink[0] <= 8 and first.shape[1] - 1 - ink[-1] >= 32
    assert first[0].max() < 30 and first[-1].max() < 30  # marge verticale noire
    assert second.max() > 180  # jaune sur noir : clair


def test_margin_never_takes_ink_from_the_neighbouring_line() -> None:
    rgba = np.zeros((90, 80, 4), dtype=np.uint8)
    rgba[2:42, 10:70] = (255, 255, 255, 255)  # deux lignes de 40 px séparées de 3 px (marge de 6 px)
    rgba[45:85, 10:70] = (255, 255, 255, 255)
    first, second = state_lines(rgba, SimulatedOcrEngine(min_width=1, right_margin=0))
    assert 47 - np.flatnonzero(first.max(axis=1) > 128)[-1] >= 3  # bas de la première ligne : noir, pas la suivante
    assert np.flatnonzero(second.max(axis=1) > 128)[0] >= 3


def test_line_touching_the_image_edge_gets_its_margin_in_black() -> None:
    rgba = np.zeros((12, 80, 4), dtype=np.uint8)
    rgba[0:12, 0:60] = (255, 255, 255, 255)  # encre jusqu'aux bords haut, bas et gauche de l'image
    engine = SimulatedOcrEngine(min_width=1, right_margin=0)
    (line,) = state_lines(rgba, engine)
    ink_rows = np.flatnonzero(line.max(axis=1) > 128)
    ink_columns = np.flatnonzero(line.max(axis=0) > 128)
    assert ink_rows[0] >= 4 and 47 - ink_rows[-1] >= 4  # marge noire hors de l'image, en haut et en bas
    assert ink_columns[0] >= 4 and line.shape[1] - 1 - ink_columns[-1] >= 4  # et sur les côtés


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
    # Largeur × 48 / 16 : 12 lignes d'encre et 2 lignes de marge de chaque côté.
    assert [texts[key].lines for key in keys] == [(f"l{w}",) for w in (60, 90, 120)]
    assert all(texts[key].confidence == 0.9 for key in keys) and engine.batches == [3]
    again = SimulatedOcrEngine(read=_reader)
    assert recognize_states(track, again, "fre") == texts and again.batches == []  # cache


def test_read_lines_are_corrected_for_their_language_and_stay_doubtful() -> None:
    def read(_line: np.ndarray) -> OcrLine:
        return OcrLine(" I'ami！", 0.8, (0.1, 0.4, *[0.99] * 5))

    track, engine = _track(1), SimulatedOcrEngine(read=read)
    (key,) = [state.key for state in track.track.states if state.key]
    french = recognize_states(track, engine, "fre")[key]
    assert (french.lines, french.confidence, french.weakest) == (("l'ami!",), 0.8, 0.1)
    # Même image, même modèle, autre langue : ses propres règles, jamais le texte gardé pour le français.
    assert recognize_states(track, engine, "eng")[key].lines == ("I'ami!",)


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


# ── Session fermée, arrêt, repli, VobSub, affichage, branchements ──────────────────────────────────────────────
def test_a_closed_session_never_reloads_an_engine() -> None:
    loads = []
    session = OcrSession(lambda: loads.append(1) or SimulatedOcrEngine())
    session.close()
    with pytest.raises(OcrUnavailable, match="fermé"):
        session.engine()
    assert loads == []


def test_shutdown_releases_after_the_workers_stopped(qt_app) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from ui.shutdown import Shutdown

    executor = ThreadPoolExecutor(max_workers=1)
    gate, order = threading.Event(), []
    executor.submit(lambda: (gate.wait(5), order.append("travail")))
    shutdown = Shutdown(executors=(executor,), after=(lambda: order.append("libération"),))
    gate.set()
    assert shutdown.done.wait(5) and order == ["travail", "libération"]


def _cue_track(bitmap):
    from core.subtitles.cues import SubtitleCueTrack

    cues = tuple(SubtitleCue(index * 1000.0, index * 1000.0 + 500, "", cue_id=("t", index), image=state.key)
                 for index, state in enumerate(state for state in bitmap.track.states if state.key))
    return SubtitleCueTrack("bitmap", bitmap.codec, bitmap.language, (1920, 1080), cues)


def test_scanner_falls_back_on_images_with_a_warning_when_the_engine_fails() -> None:
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner

    bitmap = _track(2)
    track = _cue_track(bitmap)
    with OcrSession(lambda: SimulatedOcrEngine(read=_reader, fail="GPU perdu")) as session:
        failed = SubtitleSyncScanner(ocr=session).with_ocr(track, bitmap, "fre")
    assert all(not cue.text for cue in failed.cues)
    assert failed.warnings == ("OCR en échec (GPU perdu) : appariement par image.",)
    with OcrSession(lambda: SimulatedOcrEngine(read=_reader)) as session:
        read = SubtitleSyncScanner(ocr=session).with_ocr(track, bitmap, "fre")
    assert [cue.text for cue in read.cues] == ["l60", "l90"] and not read.warnings
    with OcrSession(lambda: SimulatedOcrEngine(read=_reader)) as session:
        foreign = SubtitleSyncScanner(ocr=session).with_ocr(track, bitmap, "jpn")
    assert foreign.warnings == ("OCR inactif (langue « jpn » sans modèle OCR) : appariement par image.",)


def test_vobsub_states_are_read_too() -> None:
    from core.subtitles.sources import BitmapTrack
    from core.subtitles.vobsub import track_from_blocks
    from tests.test_subtitles_vobsub import PRIVATE, shown

    track = track_from_blocks([(1_000_000_000, None, shown(90, rows=[[1] * 40] * 8)),
                               (4_000_000_000, None, shown(90, rows=[[1] * 60] * 8, x=200))], PRIVATE)
    bitmap = BitmapTrack(track, 0, "ffmpeg", "dvd_subtitle", 0, "fre")
    texts = recognize_states(bitmap, SimulatedOcrEngine(read=_reader), "fre")
    assert sorted(text.lines for text in texts.values()) == [("l192",), ("l288",)]  # 40 et 60 px × 48 / (8 + 2)


def test_tooltip_marks_the_ocr_text(qt_app) -> None:
    from PySide6.QtCore import QPoint

    from core.i18n import translate_text
    from ui.widgets.subtitle_compare_view import SubtitleCompareView

    view = SubtitleCompareView()
    view.resize(900, view.minimumHeight())
    view.set_cues([], [SubtitleCue(1000, 6000, "Bonjour", cue_id=("t", 0), plain="Bonjour", lines=("Bonjour",),
                                   image="k")])
    view.set_window(0, 8000)
    row = view.lane_rects()["target"].center().y()
    tip = view.tooltip_text(QPoint(int(view.axis.x_at_time(3000)), row))
    assert f"Bonjour {translate_text('(OCR)')}" in tip


def test_cli_sync_scan_sends_ocr_off(monkeypatch) -> None:
    from types import SimpleNamespace

    import cli.hybrid as hybrid_cli
    from cli.logging import Logger
    from cli.parser import build_parser

    sent = []
    monkeypatch.setattr(hybrid_cli, "run_operation", lambda name, payload, **_k: (
        sent.append(payload), (SimpleNamespace(calibration={}), SimpleNamespace(events=SimpleNamespace(job=""))))[1])
    for argv, wanted in ((["--no-ocr"], "off"), ([], None)):
        args = build_parser().parse_args(["sync-scan", "--ref", "a.mkv", "--target", "b.sup", *argv])
        hybrid_cli.cmd_sync_scan(args, SimpleNamespace(), Logger(fmt="text"))
        assert sent[-1].get("ocr") == wanted


def test_job_measure_opens_and_closes_its_ocr_session(monkeypatch, tmp_path) -> None:
    from types import SimpleNamespace

    from core.jobs import source_sync
    from core.workflows.remux_models import SourceInput, TrackEntry
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner
    from core.workflows.sync_calibration import SyncCalibration
    from tests._subtitle_measure import measured

    seen = []
    fake = measured(SyncCalibration.linear(100))

    def measure(self, *args, **kwargs):
        seen.append(self.ocr)
        return fake(self, *args, **kwargs)

    monkeypatch.setattr(SubtitleSyncScanner, "measure", measure)
    ref = TrackEntry(0, "subtitle", "SRT", "", "fra", "", file_id="a", orig_codec="subrip")
    pgs = TrackEntry(0, "subtitle", "PGS", "", "fra", "", file_id="b", orig_codec="hdmv_pgs_subtitle")
    config = SimpleNamespace(tool_ffmpeg="ffmpeg", tool_ffprobe="ffprobe", ocr_enabled=True,
                             sync_cadence_auto_apply=True)
    source_sync.measure_pair(SourceInput(tmp_path / "a.mkv", 0, [ref]), ref, SourceInput(tmp_path / "b.mkv", 1, [pgs]),
                             pgs, kind="subtitle", mode="auto", config=config, options=SimpleNamespace(),
                             logger=SimpleNamespace(emit=lambda *a, **k: None))
    assert seen and seen[0] is not None and seen[0].enabled
    with pytest.raises(OcrUnavailable, match="fermé"):
        seen[0].engine()  # libérée en fin de mesure
