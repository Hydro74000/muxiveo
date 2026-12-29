"""Synchro Studio, mode sous-titres : répliques, appariement sous la synchro affichée, mesure, alignement et couples
ignorés (fenêtre seule, Conteneur, Hybrid ; parité avec ``sync.subtitle_compare``)."""
from __future__ import annotations

import time
from dataclasses import replace

import pytest

from core.subtitles.cues import SubtitleCue, read_subtitle_cues
from core.subtitles.match import CuePair, SubtitleComparison
from core.workflows.cadence import manual_cadence_choices
from core.workflows.remux_models import TrackEntry
from core.workflows.sync_calibration import SyncCalibration, SyncSegment, compose_calibrations
from core.workflows.sync_gestures import add_zone
from core.workflows.sync_ownership import SYNC_OWN_USER
from tests.test_service_subtitle_ops import _call, _film, _shifted, _srt
from ui.panels.remux_panel.widgets.sync_studio_dialog import SyncStudioDialog
from ui.panels.remux_panel.widgets.sync_studio_subtitles import (
    SCOPE_AUDIO, SCOPE_TRACK, alignment_shift, frame_duration_ms, placed_elsewhere, scope_text, subtitle_mode,
)
from ui.widgets.subtitle_pairs_view import (
    COL_DELTA_START, COL_REF_TEXT, FILTER_GAPS, FILTER_UNMATCHED, PairSummary, SubtitlePairsPanel, build_rows,
    diff_html, summarize,
)

_SILENCE = SyncCalibration((SyncSegment(0, 0), SyncSegment(60_000, 5_000)))


def _wait(app, predicate, timeout_s: float = 15.0) -> None:
    end = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)
    assert predicate()


def _entry(file_id: str, *, track_type: str = "subtitle", codec: str = "SRT", orig: str = "subrip") -> TrackEntry:
    return TrackEntry(0, track_type, codec, "", "fra", "", file_id=file_id, orig_codec=orig)


@pytest.fixture
def studio(qt_app, tmp_path):
    """Ouvre un studio sur deux SRT réels ; ``calibration_changed`` et ``studio_result`` comptés."""
    opened: list[SyncStudioDialog] = []

    def build(reference, target, calibration=None, *, wait: bool = True, **options) -> SyncStudioDialog:
        ref = _srt(tmp_path / "ref.srt", reference) if reference is not None else None
        dialog = SyncStudioDialog(
            _entry("tgt"), _srt(tmp_path / "tgt.srt", target), 0, _entry("ref") if ref is not None else None, ref,
            0 if ref is not None else None, calibration=calibration or SyncCalibration.linear(0), **options)
        dialog.changes = []
        dialog.calibration_changed.connect(dialog.changes.append)
        dialog.studio_result.connect(dialog.changes.append)
        opened.append(dialog)
        if wait:
            _wait(qt_app, lambda: bool(dialog.cues.view.cues("target")) and (
                ref is None or _settled(dialog)))
        return dialog

    yield build
    for dialog in opened:
        dialog.close()
        _wait(qt_app, lambda dialog=dialog: dialog._shutdown.done.is_set())
    qt_app.processEvents()


def _settled(dialog) -> bool:
    """Appariement demandé et terminé."""
    return dialog._paired and dialog.cues.pairs_panel.rematch_btn.isEnabled()


def _ids(pairs) -> set:
    return {(pair.reference_ids, pair.target_ids) for pair in pairs}


def _compare(reference, target, **calibrations: SyncCalibration) -> dict:
    """``sync.subtitle_compare`` (service) sur les mêmes fichiers."""
    request = {"ref": str(reference), "target": str(target)}
    request.update({name: {"value": calibration.to_dict()} for name, calibration in calibrations.items()})
    return _call("sync.subtitle_compare", request)[0].to_dict()


def _service_ids(result: dict) -> set:
    return {(tuple(pair["reference"]), tuple(pair["target"])) for pair in result["pairs"]}


def _ranks(pairs) -> set:
    """Couples par rangs, comme le contrat publié."""
    return {(tuple(rank for _key, rank in pair.reference_ids), tuple(rank for _key, rank in pair.target_ids))
            for pair in pairs}


@pytest.fixture(autouse=True)
def no_process(monkeypatch):
    """SRT lus nativement : aucun outil lancé."""
    import subprocess

    def refuse(*args, **_kwargs):
        raise AssertionError(f"Processus lancé : {args}")

    monkeypatch.setattr(subprocess, "Popen", refuse)


# ── Fonctions pures ─────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(("target", "reference", "expected"), [
    (_entry("b"), _entry("a"), True),
    (_entry("b"), None, True),
    (_entry("b"), _entry("a", track_type="audio", codec="AC3", orig="ac3"), False),
    (_entry("b"), _entry("a", codec="PGS", orig="hdmv_pgs_subtitle"), True),
    (_entry("b", codec="PGS", orig="hdmv_pgs_subtitle"), _entry("a"), True),
    (_entry("b", codec="VOBSUB", orig="dvd_subtitle"), _entry("a", codec="PGS", orig="hdmv_pgs_subtitle"), True),
    (_entry("b", codec="DVB", orig="dvb_subtitle"), _entry("a"), False),
    (_entry("b"), _entry("a", codec="DVB", orig="dvb_subtitle"), False),
    (_entry("b", track_type="audio", codec="AC3", orig="ac3"), None, False),
])
def test_cue_view_needs_eligible_subtitles_on_both_sides(target, reference, expected):
    assert subtitle_mode(target, reference) is expected


def _pgs_images():
    """Images d'une piste PGS en mémoire (deux états : en bas, puis en haut) et leurs clés."""
    from core.subtitles.pgs import track_from_segments
    from core.subtitles.sources import BitmapTrack
    from tests.test_subtitles_pgs import clear, show, stamped
    from ui.widgets.subtitle_images import SubtitleImages

    glyph = [[1] * 40 + [0] * 4 + [1] * 30] * 12
    track = track_from_segments(stamped((1.0, show(glyph, x=400, y=900)), (2.0, clear()),
                                        (3.0, show(glyph[:6], x=100, y=100)), (4.0, clear())))
    images = SubtitleImages()
    images.add_track(BitmapTrack(track, 0, "sup", "hdmv_pgs_subtitle", 0))
    keys = [state.key for state in track.states if state.key and state.bounds() is not None]
    return images, keys


def test_images_render_thumbnails_and_frames_once(qt_app):
    images, (bottom, top) = _pgs_images()
    thumb = images.thumbnail(bottom, 24)
    assert thumb is not None and thumb.height() == 24 and thumb.width() == round(74 * 24 / 12)
    assert images.thumbnail(bottom, 24) is thumb  # cache
    framed = images.framed(top, 192)
    assert framed is not None and (framed.width(), framed.height()) == (192, 108)
    from PySide6.QtGui import QColor

    from ui.design_system import colors

    assert framed.pixelColor(0, 107) == QColor(colors.SUBTITLE_IMAGE_BG)  # fond sombre neutre
    assert framed.pixelColor(12, 10).lightness() > 200  # image à sa place (x 100 → 10, y 100 → 10), à l'échelle
    assert images.thumbnail("inconnue", 24) is None and images.framed(None, 192) is None


def test_images_of_an_extreme_plane_stay_bounded_and_oversized_ones_are_not_cached(qt_app):
    """Plan admissible mais extrême (2 × 1024) : image cadrée bornée en largeur et en hauteur ; une image plus
    grande que le cache est rendue sans être gardée."""
    from core.subtitles.pgs import track_from_segments
    from core.subtitles.sources import BitmapTrack
    from tests.test_subtitles_pgs import clear, show, stamped
    from ui.widgets.subtitle_images import MAX_IMAGE_PX, SubtitleImages

    track = track_from_segments(stamped((1.0, show([[1, 1]] * 600, x=0, y=100, plane=(2, 1024))),
                                        (2.0, clear(plane=(2, 1024)))))
    images = SubtitleImages(cache_bytes=1024)
    images.add_track(BitmapTrack(track, 0, "sup", "hdmv_pgs_subtitle", 0))
    key = next(state.key for state in track.states if state.key)
    framed = images.framed(key, 360)
    assert framed is not None and framed.height() <= 360 and framed.width() >= 1
    thumb = images.thumbnail(key, 10_000)
    assert thumb is not None and thumb.height() <= MAX_IMAGE_PX and thumb.width() <= MAX_IMAGE_PX
    assert images.framed(key, 360) is not framed and images._cached == 0  # trop grandes pour ce cache


def test_images_beyond_the_render_budget_are_refused_without_allocation(qt_app):
    """Budget de 1 Mio : un petit plan carré agrandi à 2 048 px (cadre de 16 Mio) ou une vignette de 2 048 px de
    haut sont refusés (aucun tampon hors budget) ; à taille raisonnable, rendus."""
    from core.subtitles.pgs import track_from_segments
    from core.subtitles.sources import BitmapTrack
    from tests.test_subtitles_pgs import clear, show, stamped
    from ui.widgets.subtitle_images import SubtitleImages

    track = track_from_segments(stamped((1.0, show([[1, 1, 1, 1]] * 4, x=10, y=10, plane=(64, 64))),
                                        (2.0, clear(plane=(64, 64)))))
    images = SubtitleImages(budget_bytes=1024 * 1024)
    images.add_track(BitmapTrack(track, 0, "sup", "hdmv_pgs_subtitle", 0))
    key = next(state.key for state in track.states if state.key)
    assert images.framed(key, 2048) is None and images.thumbnail(key, 2048) is None
    assert images.framed(key, 256) is not None and images.thumbnail(key, 64) is not None
    assert images._budget.used == 0  # réservations toutes rendues


def test_compare_view_draws_image_thumbnails_and_says_text_is_unavailable(qt_app):
    from PySide6.QtCore import QPoint

    from ui.widgets.subtitle_compare_view import SubtitleCompareView

    images, (bottom, top) = _pgs_images()
    view = SubtitleCompareView()
    view.images = images
    view.resize(900, view.minimumHeight())
    target = [SubtitleCue(1000, 6000, "", cue_id=("t", 0), image=bottom)]
    view.set_cues([], target)
    view.set_window(0, 8000)
    picture = view.grab().toImage()
    lane = view.lane_rects()["target"]
    row = lane.center().y()
    x0, x1 = int(view.axis.x_at_time(1000)), int(view.axis.x_at_time(6000))
    assert max(picture.pixelColor(x, row).lightness() for x in range(x0, x1)) > 200  # vignette dessinée
    tip = view.tooltip_text(QPoint((x0 + x1) // 2, row))
    from core.i18n import translate_text

    assert translate_text("Texte indisponible (OCR non installé)") in tip


def test_text_panel_shows_the_framed_image_without_text(qt_app):
    from ui.widgets.subtitle_pairs_view import PairRow, SubtitleTextPanel

    images, (bottom, _top) = _pgs_images()
    panel = SubtitleTextPanel()
    panel.images = images
    image_cue = SubtitleCue(1000, 2000, "", cue_id=("t", 0), image=bottom)
    text_cue = _cue("r", 0, 1000, 2000, "Bonjour à tous")
    panel.show_row(PairRow(None, (text_cue,), (image_cue,), (1000, 2000), (1000, 2000), 1000.0))
    assert not panel.pictures["reference"].isVisibleTo(panel) and panel.pictures["target"].isVisibleTo(panel)
    from core.i18n import translate_text

    assert translate_text("Texte indisponible (OCR non installé)") in panel.labels["target"][1].text()
    assert "Bonjour" in panel.labels["reference"][1].text()


@pytest.mark.parametrize(("rate", "expected"), [
    ("24000/1001", 1001 / 24), (25, 40.0), ("25/1", 40.0), (None, None), ("0/0", None), ("", None)])
def test_frame_duration(rate, expected):
    assert frame_duration_ms(rate) == (pytest.approx(expected) if expected else None)


def test_alignment_uses_the_segment_and_ratio_of_the_source_start():
    """Début source jamais rogné : la réplique à cheval sur une jonction garde le segment où elle commence."""
    calibration = SyncCalibration((SyncSegment(0, 100), SyncSegment(10_000, -400)))
    assert alignment_shift(calibration, 9_800, 9_500) == (0, 300)
    assert alignment_shift(calibration, 12_000, 10_000) == (1, 2_000)
    assert alignment_shift(calibration, 0, -50) == (0, 50)  # réplique antérieure au départ : premier segment
    cadence = next(choice for choice in manual_cadence_choices() if choice.time_stretch_ratio > 1.04)
    index, shift = alignment_shift(SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=cadence),
                                   50_000, 40_000)
    assert index == 0 and shift == pytest.approx(50_000 - 40_000 * cadence.time_stretch_ratio)


def test_cues_placed_elsewhere_in_the_output():
    cues = [SubtitleCue(1_000, 2_000, "a", cue_id=("t", 0)), SubtitleCue(20_000, 21_000, "b", cue_id=("t", 1)),
            SubtitleCue(40_000, 41_000, "c", cue_id=("t", 2))]
    shown, reference = SyncCalibration.linear(300), SyncCalibration.linear(500)
    assert placed_elsewhere(cues, shown, SyncCalibration.linear(800), reference) == {}
    assert placed_elsewhere(cues, shown, SyncCalibration.linear(800.9), reference) == {}  # tolérance d'une ms
    assert placed_elsewhere(cues, shown, SyncCalibration.linear(300), None) == {}  # studio sur l'axe de sortie
    protected = SyncCalibration((SyncSegment(0, 800), SyncSegment(10_000, -11_000), SyncSegment(30_000, 800)))
    assert placed_elsewhere(cues, shown, protected, reference) == {("t", 1): None}  # retirée par la coupe
    assert placed_elsewhere(cues[:1], shown, SyncCalibration.linear(300), reference) == {("t", 0): 1_300}


def _cue(track: str, rank: int, start: float, end: float, text: str) -> SubtitleCue:
    return SubtitleCue(start, end, text, cue_id=(track, rank))


def test_rows_and_summary():
    """Groupe, réplique seule, couple dont la cible n'est plus jouée, placement différent en sortie."""
    reference = [_cue("r", 0, 1_000, 3_000, "A B"), _cue("r", 1, 5_000, 6_000, "C"), _cue("r", 2, 9_000, 10_000, "D")]
    target = [_cue("t", 0, 900, 1_900, "A"), _cue("t", 1, 2_000, 3_100, "B"), _cue("t", 2, 8_000, 8_500, "D"),
              _cue("t", 3, 20_000, 21_000, "E")]
    group = CuePair((("r", 0),), (("t", 0), ("t", 1)), 0, 0, 0.9, "group")
    cut = CuePair((("r", 2),), (("t", 2),), 0, 0, 1.0, "text")
    unknown = CuePair((("r", 8),), (("t", 3),), 0, 0, 1.0, "text")
    rows = build_rows(reference, target, [group, cut, unknown], {("r", 0): (1_000, 3_000), ("r", 1): (5_000, 6_000),
                                                                 ("r", 2): (9_000, 10_000)},
                      {("t", 0): (900, 1_900), ("t", 1): (2_000, 3_100), ("t", 3): (20_000, 21_000)},
                      elsewhere={("t", 1): 2_500.0, ("t", 3): None})
    assert [(row.pair, row.delta_start_ms, row.delta_end_ms) for row in rows] == [
        (group, -100, 100), (None, None, None), (cut, None, None), (None, None, None)]
    assert [row.elsewhere for row in rows] == [True, False, False, True] and rows[0].output_ms == 2_500
    assert rows[0].above_frame(42) and not rows[0].above_frame(100)
    summary = summarize(rows, 100.0, elsewhere=2)
    assert summary == PairSummary(pairs=1, median_ms=-100, within_frame=1.0, unmatched=2, elsewhere=2)
    assert summarize([], 42.0).median_ms is None


def test_text_differences_are_escaped_and_need_similar_texts():
    reference, target = diff_html("Prends la <voiture> & viens", "Prends la <moto> & viens")
    assert "&lt;" in reference and "&amp; viens" in target
    assert "line-through;'>voiture<" in reference and "underline;'>moto<" in target
    assert diff_html("Bonjour à tous\nAmis", "See you")[0] == "Bonjour à tous<br>Amis"


def test_table_filters_and_symbols(qt_app):
    panel = SubtitlePairsPanel()
    reference = [_cue("r", i, 1_000 * i, 1_000 * i + 500, f"R{i}") for i in range(5)]
    target = [_cue("t", i, 1_000 * i, 1_000 * i + 500, f"T{i}") for i in range(4)]
    deltas = [0, 80, 400, -20]
    pairs = [CuePair((("r", i),), (("t", i),), 0, 0, 0.5, "text") for i in range(4)]
    rows = build_rows(reference, target, pairs, {cue.cue_id: (cue.start_ms, cue.end_ms) for cue in reference},
                      {cue.cue_id: (cue.start_ms + deltas[i], cue.end_ms + deltas[i]) for i, cue in enumerate(target)})
    panel.set_rows(rows, 41.7)

    def shown(column: int) -> list[str]:
        return [panel.model.index(row, column).data() for row in range(panel.model.rowCount())]

    assert [text.split(" ")[0] for text in shown(COL_DELTA_START)[:4]] == ["✓", "▲", "!", "✓"]
    panel.table.selectRow(2)
    panel.filter_combo.setCurrentIndex(panel.filter_combo.findData(FILTER_GAPS))
    assert shown(COL_REF_TEXT) == ["R1", "R2"] and panel.current_row().reference[0].text == "R2"
    selected = []
    panel.row_selected.connect(selected.append)
    panel.filter_combo.setCurrentIndex(panel.filter_combo.findData(FILTER_UNMATCHED))
    assert shown(COL_REF_TEXT) == ["R4"] and selected == [None]  # ligne choisie filtrée : plus de sélection
    panel.next_btn.click()  # écart hors du filtre : toutes les lignes reviennent
    assert panel.model.rowCount() == 5 and panel.current_row().reference[0].text == "R1"
    panel.close()


# ── Fenêtre ─────────────────────────────────────────────────────────────────────────────────────────────────────
def test_opening_pairs_without_touching_the_sync(studio):
    film = _film()
    started = time.monotonic()
    dialog = studio(film, _shifted(film, -700), SyncCalibration.linear(690))
    assert time.monotonic() - started < 3.0
    assert dialog.waveform is None and len(dialog.cues.pairs) == len(film)
    assert dialog.changes == [] and dialog.result_action == "manual"
    assert dialog.result_calibration() == (SyncCalibration.linear(690), 690)
    assert "80" in dialog.cues.pairs_panel.summary.text() and "-10" in dialog.cues.pairs_panel.summary.text()
    assert dialog.cues.view.message == "" and not dialog._duration_requested


def test_gaps_follow_the_sync_and_rematching_matches_the_service(studio, qt_app, tmp_path):
    """Couples fixes pendant le réglage, écarts suivis ; « Réapparier » = ``sync.subtitle_compare`` sous la synchro
    éditée ; la synchro n'est pas modifiée."""
    film = _film()
    dialog = studio(film, film)
    first = dialog.cues.pairs
    dialog.spin_shift.setValue(1_500)
    assert dialog.cues.pairs == first
    assert {round(row.delta_start_ms) for row in dialog.cues.pairs_panel.model.rows} == {1_500}
    edited = dialog.current_calibration.with_edit(60_000, 64_000, silence=True)
    dialog.current_calibration = edited
    dialog._push_waveform_calibration()
    changes = list(dialog.changes)
    dialog.cues.pairs_panel.rematch_btn.click()
    assert not dialog.cues.pairs_panel.rematch_btn.isEnabled()
    _wait(qt_app, lambda: _settled(dialog))
    result = _compare(tmp_path / "ref.srt", tmp_path / "tgt.srt", calibration=edited)
    assert _ranks(dialog.cues.pairs) == _service_ids(result) != _ranks(first)
    assert dialog.current_calibration is edited and dialog.changes == changes


def test_subtitle_sync_equals_the_free_comparison_then_pairs_again(studio, qt_app, tmp_path):
    film = _film(count=120)
    cut = [(a, b, text) for a, b, text in film if a < 150_000] + [
        (a - 4_000, b - 4_000, text) for a, b, text in film if a >= 156_000]
    dialog = studio(film, cut)
    before = len(dialog.cues.pairs)
    dialog._run_auto_subtitle_sync()
    assert dialog.cues.view.message == ""  # la frise reste lisible pendant la mesure
    _wait(qt_app, lambda: not dialog._is_sub_sync_running)
    _wait(qt_app, lambda: _settled(dialog))
    result = _compare(tmp_path / "ref.srt", tmp_path / "tgt.srt")
    measured = SyncCalibration.from_dict(result["calibration"])
    assert dialog.current_calibration.segments == measured.segments and len(measured.segments) == 2
    assert dialog.result_action == "measurement" and len(dialog.changes) == 2  # un changement, deux signaux
    assert len(dialog.cues.pairs) == len(cut) > before
    assert dialog._cuts_card.isVisibleTo(dialog)


def test_proposal_to_review_is_kept(studio):
    film = _film()
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(100_000, 40)))
    dialog = studio(film, film, calibration, review_ranges_ms=((98_000.0, 102_000.0),), review_kind="junctions")
    assert dialog.current_calibration is calibration and dialog.changes == []
    assert dialog.cues.view.density_marks()["review"] == [(98_000.0, 102_000.0)]
    assert dialog.review_ranges_ms and dialog.result_action == "measurement"


def test_proposal_to_review_never_receives_the_conversion_of_the_videos(studio):
    """Vidéos de cadences différentes, conversion automatique active : la proposition reste telle que mesurée, la
    conversion est proposée décochée (studio ouvert à la main : cochée d'office, comme avec la forme d'onde)."""
    from core.workflows.cadence import detect_cadence_from_metadata

    film, hint = _film(), detect_cadence_from_metadata("24000/1001", "25/1")
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(100_000, 40)))
    options = {"cadence_hint": hint, "apply_cadence_hint": True}
    review = studio(film, film, calibration, review_ranges_ms=((98_000.0, 102_000.0),), **options)
    assert review.current_calibration is calibration and review.changes == []
    assert not review.cadence_check.isChecked() and not review.cadence_declined
    assert studio(film, film, calibration, **options).cadence_check.isChecked()


def test_stale_pairing_is_dropped(studio):
    film = _film()
    dialog = studio(film, film)
    pairs = dialog.cues.pairs
    dialog._on_pairing_ready(dialog._pairing_token - 1, SubtitleComparison((), (), (), (), (), "text"), "")
    assert dialog.cues.pairs == pairs
    dialog._on_pairing_ready(dialog._pairing_token, None, "motif")
    assert dialog.cues.pairs == pairs and "motif" in dialog.cues.pairs_panel.status.text()


def _pair_of(dialog, rank: int) -> CuePair:
    return next(pair for pair in dialog.cues.pairs if pair.reference_ids[0][1] == rank)


def test_double_click_aligns_the_segment_of_the_cue(studio):
    """Segment de la réplique seul (et la suite) : décalage exact, ce qui précède reste en place."""
    film = _film()
    target = [(a + (137.4 if index >= 40 else 12.0), b, text) for index, (a, b, text) in enumerate(film)]
    cut_at = target[40][0] - 500
    dialog = studio(film, target, SyncCalibration((SyncSegment(0, 0), SyncSegment(cut_at, 0.25))))
    pair = _pair_of(dialog, 50)
    dialog.cues.view.pair_activated.emit(pair)
    assert dialog.cues.view.pair_delta_ms(pair) == pytest.approx(0.0, abs=1e-6)
    assert dialog.current_calibration.segments[0].shift_ms == 0
    assert dialog._current_segment_index == 1
    assert dialog.spin_shift.value() == pytest.approx(dialog.current_calibration.segments[1].shift_ms, abs=0.05)
    dialog.cues.pairs_panel.pair_activated.emit(_pair_of(dialog, 3))  # premier segment : la suite suit
    assert dialog.current_calibration.segments[0].shift_ms == pytest.approx(-12.0)
    assert dialog._current_segment_index == 0 and dialog.result_action == "manual"


def test_drag_and_frame_steps_use_exact_shifts(studio):
    film = _film()
    dialog = studio(film, film, SyncCalibration((SyncSegment(0, 10), SyncSegment(100_000, 60))),
                    frame_duration_ms=1001 / 24)
    dialog.cues.view.shift_dragged.emit(-25.5, 1)
    assert [segment.shift_ms for segment in dialog.current_calibration.segments] == [10, 34.5]
    for _ in range(3):
        dialog._step_shift(dialog.cues.frame_ms)
    assert dialog.current_calibration.segments[1].shift_ms == pytest.approx(34.5 + 3 * 1001 / 24)
    dialog.spin_shift.setEnabled(False)  # synchro réglée ailleurs (Hybrid sans synchro) : ni glisser ni alignement
    before = dialog.current_calibration
    dialog.cues.view.shift_dragged.emit(500.0, 0)
    dialog.cues.view.pair_activated.emit(_pair_of(dialog, 3))
    assert dialog.current_calibration is before


def test_gestures_change_the_draft_and_can_be_undone(studio):
    """Un geste = une édition ; réglages rapprochés du champ = un seul pas ; la mesure annulée retrouve son action."""
    film = _film()
    dialog = studio(film, film, edit_scope=lambda _dialog: SCOPE_TRACK)
    start = dialog.current_calibration
    dialog.cues.refresh_positions()
    assert dialog.scope_lbl.text() == scope_text(SCOPE_TRACK)
    assert not dialog.btn_undo.isEnabled() and not dialog.btn_redo.isEnabled()
    blank = add_zone(start, 50_000, 52_000, blank=True)
    dialog.cues.view.calibration_edited.emit(blank)
    assert dialog.current_calibration == blank and [type(item).__name__ for item in dialog.changes] == [
        "SyncCalibration", "StudioResult"]
    assert dialog.cues.view.zones.zones and dialog.result_action == "manual"
    for value in (5.0, 10.0, 15.0):
        dialog.spin_shift.setValue(value)
    dialog._undo_edit()
    assert dialog.current_calibration == blank and dialog.spin_shift.value() == 0
    dialog._undo_edit()
    assert dialog.current_calibration == start and not dialog.btn_undo.isEnabled()
    dialog._redo_edit()
    dialog._redo_edit()
    assert dialog.current_calibration.segments[0].shift_ms == 15 and not dialog.btn_redo.isEnabled()
    dialog._undo_edit()
    dialog.cues.view.calibration_edited.emit(add_zone(blank, 10_000, 11_000, blank=False))  # nouvelle suite
    assert not dialog.btn_redo.isEnabled()

    measured = SyncCalibration((SyncSegment(0, 40), SyncSegment(100_000, 1_040)))
    dialog._on_auto_sub_sync_ready(measured)
    assert dialog.result_action == "measurement"
    dialog._undo_edit()
    assert dialog.result_action == "manual"
    dialog._redo_edit()
    assert dialog.current_calibration.segments == measured.segments and dialog.result_action == "measurement"


def test_review_zones_come_back_with_the_undone_sync(studio):
    film = _film()
    dialog = studio(film, film)
    dialog._on_auto_sync_review(SyncCalibration((SyncSegment(0, 40), SyncSegment(100_000, 1_040))),
                                ((98_000.0, 102_000.0),), "junctions")
    steps = len(dialog._undo)
    dialog._on_auto_sync_review(dialog.current_calibration, dialog.review_ranges_ms, "junctions")
    assert len(dialog._undo) == steps  # même mesure, mêmes zones : rien à annuler
    dialog._on_auto_sub_sync_ready(SyncCalibration.linear(10))
    assert dialog.review_ranges_ms == ()
    dialog._undo_edit()
    assert dialog.review_ranges_ms == ((98_000.0, 102_000.0),) and len(dialog.current_calibration.segments) == 2


def test_reset_of_a_proposal_to_review_can_be_undone(studio):
    film = _film()
    proposal = SyncCalibration((SyncSegment(0, 40), SyncSegment(100_000, 1_040)))
    dialog = studio(film, film, calibration=proposal, review_ranges_ms=((98_000.0, 102_000.0),))
    dialog.cues.view.calibration_edited.emit(add_zone(proposal, 50_000, 52_000, blank=True))
    edited = dialog.current_calibration
    dialog._reset_shifts()
    assert dialog.current_calibration == proposal and dialog.review_ranges_ms
    dialog._undo_edit()
    assert dialog.current_calibration == edited
    dialog._undo_edit()
    assert dialog.current_calibration == proposal and not dialog.btn_undo.isEnabled()


def test_reset_after_a_declined_conversion_can_be_undone(studio):
    """Même calibration avant et après Réinitialiser, mais conversion refusée entre-temps : un pas quand même."""
    from core.workflows.cadence import detect_cadence_from_metadata

    film = _film()
    dialog = studio(film, film, SyncCalibration((SyncSegment(0, 40),), cadence_audio_method="atempo"),
                    review_ranges_ms=((98_000.0, 102_000.0),), cadence_audio_method="atempo",
                    cadence_hint=detect_cadence_from_metadata("24000/1001", "25/1"), apply_cadence_hint=False)
    dialog.cadence_check.setChecked(True)
    dialog.cadence_check.setChecked(False)
    assert dialog.cadence_declined
    dialog._reset_shifts()
    assert not dialog.cadence_declined
    dialog._undo_edit()
    assert dialog.cadence_declined and not dialog.cadence_check.isChecked()
    dialog._undo_edit()
    assert dialog.cadence_check.isChecked()


def test_editing_is_disabled_when_the_sync_is_set_elsewhere(studio):
    film = _film()
    dialog = studio(film, film)
    dialog.cues.view.calibration_edited.emit(add_zone(dialog.current_calibration, 50_000, 52_000, blank=True))
    dialog.set_editing_enabled(False)
    before = dialog.current_calibration
    dialog._undo_edit()
    dialog.cues.view.calibration_edited.emit(SyncCalibration.linear(10))
    assert dialog.current_calibration is before and not dialog.cues.view.can_edit()
    assert not any(button.isEnabled() for button in (dialog.btn_undo, *dialog._create_buttons.values()))


def test_create_buttons_and_zone_menu(studio, monkeypatch):
    film = _film()
    dialog = studio(film, film)
    view, (cut, blank) = dialog.cues.view, (dialog._create_buttons[kind] for kind in ("cut", "blank"))
    cut.click()
    blank.click()
    assert blank.isChecked() and not cut.isChecked()
    view.set_create_kind("")
    assert not blank.isChecked()
    for kind, label in ((True, "Retirer ce blanc"), (False, "Retirer cette coupe")):
        view.calibration_edited.emit(add_zone(dialog.current_calibration, 50_000, 52_000, blank=kind))
        view.context_zone = view.zones.zones[0]
        _menu_choice(dialog, monkeypatch, None, label)
        assert view.zones.zones == [] and view.context_zone is None
        assert [segment.shift_ms for segment in dialog.current_calibration.segments] == [0]


def test_large_shift_is_not_clamped_by_the_field(studio):
    film = _film()
    dialog = studio(film, _shifted(film, 600_000), SyncCalibration.linear(-600_000))
    assert dialog.spin_shift.value() == -600_000
    dialog._step_shift(10.0)
    assert dialog.current_calibration.segments[0].shift_ms == -599_990


def _menu_choice(dialog, monkeypatch, pair, label: str | None) -> list[str]:
    """Menu de la frise ouvert sur ``pair`` ; action ``label`` choisie ; libellés proposés (actions actives)."""
    from core.i18n import translate_text

    shown: list[str] = []

    def choose(menu, _pos):
        shown.extend(action.text() for action in menu.actions() if action.isEnabled() and action.text())
        return next((action for action in menu.actions() if label and action.text() == translate_text(label)), None)

    monkeypatch.setattr(dialog, "_exec_menu", choose)
    dialog.cues.view.context_requested.emit(10_000.0, None, pair)
    return shown


def test_ignored_pair_leaves_the_summary_the_matching_and_the_measure(studio, qt_app, monkeypatch):
    from core.i18n import translate_text
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner

    film, ignored = _film(), set()
    dialog = studio(film, film, ignored_pairs=ignored)
    pair = _pair_of(dialog, 7)
    restore = translate_text("Rétablir les couples ignorés")
    labels = _menu_choice(dialog, monkeypatch, pair, "Ignorer ce couple")
    assert translate_text("Aligner le segment sur cette réplique") in labels and restore not in labels
    assert ignored == {(pair.reference_ids[0], pair.target_ids[0])}
    assert pair not in dialog.cues.pairs and dialog.cues.view.cue_state("target", pair.target_ids[0]) == "unmatched"
    assert len(dialog.cues.pairs) == len(film) - 1 and "79" in dialog.cues.pairs_panel.summary.text()

    compared = []
    real_compare = SubtitleSyncScanner.compare
    monkeypatch.setattr(SubtitleSyncScanner, "compare", lambda self, *args, **options: (
        compared.append(options["excluded"]), real_compare(self, *args, **options))[1])
    dialog._run_pairing()
    _wait(qt_app, lambda: _settled(dialog))
    assert compared == [frozenset(ignored)]
    assert _ids([pair]) & _ids(dialog.cues.pairs) == set() and len(dialog.cues.pairs) == len(film) - 1
    older = _pair_of(dialog, 9)
    # Ignoré pendant un appariement lancé avant : écarté à l'arrivée du résultat.
    dialog._on_pairing_ready(dialog._pairing_token, SubtitleComparison((pair,), (), (), (), (), "text"), "")
    assert dialog.cues.pairs == ()
    # Réappariement terminé pendant que le menu du couple est ouvert : nouveaux objets, même couple écarté.
    dialog._on_pairing_ready(dialog._pairing_token, SubtitleComparison((replace(older),), (), (), (), (), "text"), "")
    assert dialog.cues.pairs == (older,)
    dialog.cues.ignore(older)
    assert dialog.cues.pairs == ()
    ignored.difference_update(dialog.cues._members(older))

    received = []
    real = SubtitleSyncScanner.measure
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda self, *args, **options: (
        received.append(options["excluded"]), real(self, *args, **options))[1])
    dialog._run_auto_subtitle_sync()
    _wait(qt_app, lambda: not dialog._is_sub_sync_running and _settled(dialog))
    assert received == [frozenset(ignored)]

    # Gardé pour la session : un studio rouvert sur les mêmes pistes l'écarte encore, puis le rétablit.
    again = studio(film, film, ignored_pairs=ignored)
    assert len(again.cues.pairs) == len(film) - 1
    foreign = (("autre#0", 1), ("autre#1", 1))
    ignored.add(foreign)
    assert restore in _menu_choice(again, monkeypatch, None, "Rétablir les couples ignorés")
    _wait(qt_app, lambda: _settled(again))
    assert ignored == {foreign} and len(again.cues.pairs) == len(film)  # autres pistes : inchangées


def test_pair_chosen_in_the_table_or_the_view_shows_both_texts(studio):
    film = _film()
    target = [(a, b, text.replace(text.split()[1], "autrement")) for a, b, text in film]
    dialog = studio(film, target)
    card = dialog._text_card
    assert not card.isVisibleTo(dialog)
    dialog.cues.view.pair_selected.emit(_pair_of(dialog, 20))
    assert card.isVisibleTo(dialog) and dialog.cues.pairs_panel.current_row().pair is _pair_of(dialog, 20)
    reference, shown = (dialog.cues.text_panel.labels[side][1].text() for side in ("reference", "target"))
    assert "line-through" in reference and "underline" in shown and "autrement" in shown
    dialog.cues.pairs_panel.table.selectRow(60)
    row = dialog.cues.pairs_panel.current_row()
    start, end = dialog.axis.visible_range()
    assert dialog.cues.view.selected_pair is row.pair and start <= row.position_ms <= end
    dialog.cues.view.pair_selected.emit(None)
    assert not card.isVisibleTo(dialog) and dialog.cues.pairs_panel.current_row() is None


def test_target_without_reference(studio):
    film = _film()
    dialog = studio(None, film)
    view = dialog.cues.view
    assert not view.reference_visible and not hasattr(dialog, "btn_auto_sub_sync") and dialog._text_card is None
    assert not dialog.cues.pairs_panel.isVisibleTo(dialog) and not dialog.cues.text_panel.isVisibleTo(dialog)
    dialog.show()
    view.pair_selected.emit(None)
    assert dialog.isVisible()
    dialog.spin_shift.setValue(250)
    assert view.target_pieces()[0].out_start_ms == film[0][0] + 250


def test_section_unfolds_its_card(studio):
    film = _film()
    dialog = studio(film, film)
    card = dialog._edit_card
    assert not card.body.isVisibleTo(dialog)
    card.set_expanded(True)  # ouverte à la main : des champs vides ne la replient pas
    dialog._on_section_fields_edited()
    assert card.body.isVisibleTo(dialog)
    dialog._set_section(20_000, 22_000)
    assert card.body.isVisibleTo(dialog) and dialog.axis.section == (20_000.0, 22_000.0)
    dialog.rb_section_silence.setChecked(True)
    dialog._apply_section_edit()
    assert not card.body.isVisibleTo(dialog) and dialog.current_calibration.cuts_count == 1


def test_rewrite_notice_only_for_a_sync_that_needs_it(studio):
    film = _film()
    dialog = studio(film, film, rewrite_disabled=True)
    assert not dialog.rewrite_notice.isVisibleTo(dialog)
    dialog._set_section(20_000, 22_000)
    dialog._apply_section_edit()
    assert dialog.rewrite_notice.isVisibleTo(dialog)
    dialog._reset_shifts()
    assert not dialog.rewrite_notice.isVisibleTo(dialog)


@pytest.mark.parametrize(("scope", "refused"), [("track", False), ("audio", True)])
def test_rewrite_notice_ends_with_edits_of_the_track_alone(studio, scope, refused):
    """Piste retouchée : réécrite de toute façon, sa coupe est acceptée ; celle qui vaut aussi pour le son, non."""
    from core.subtitles.cue_edits import EditedTrack

    film = _film()
    dialog = studio(film, film, rewrite_disabled=True, edit_scope=lambda _dialog: scope)
    dialog._set_section(20_000, 22_000)
    dialog._apply_section_edit()
    dialog.cues.refresh_positions()
    assert dialog.rewrite_notice.isVisibleTo(dialog)
    track = EditedTrack.of(read_subtitle_cues(dialog.target_source_path, 0, codec="subrip"))
    dialog.apply_edits(track.retimed(track.rows[0], end_ms=track.rows[0].cue.end_ms + 100))
    assert dialog.rewrite_notice.isVisibleTo(dialog) == refused
    dialog.btn_undo.click()
    assert dialog.rewrite_notice.isVisibleTo(dialog)


def test_cues_placed_elsewhere_are_reported(studio, qt_app):
    """Sortie gardée à 0 ms pendant que le studio décale la cible : toutes les répliques signalées, puis plus aucune."""
    film, output = _film(), [SyncCalibration.linear(0)]
    dialog = studio(film, film, output_positions=lambda _dialog: (output[0], SyncCalibration.linear(0)))
    dialog.cues.refresh_positions()
    assert dialog.cues.elsewhere == {}
    dialog.spin_shift.setValue(400)
    _wait(qt_app, lambda: len(dialog.cues.elsewhere) == len(film))  # différé : un réglage continu ne recalcule pas tout
    row = dialog.cues.pairs_panel.model.rows[0]
    assert row.elsewhere and row.output_ms == film[0][0]
    assert len(dialog.cues.view.density_marks()["elsewhere"]) == len(film)
    output[0] = SyncCalibration.linear(400)
    dialog.cues.refresh_positions()
    assert dialog.cues.elsewhere == {} and not dialog.cues.pairs_panel.model.rows[0].elsewhere


def test_next_gap_walks_through_the_large_gaps(studio):
    film = _film()
    target = [(a + (300 if index in (10, 50) else 0), b + 300, text) for index, (a, b, text) in enumerate(film)]
    dialog = studio(film, target)
    seen = []
    for _ in range(3):
        dialog.cues.pairs_panel.next_btn.click()
        seen.append(dialog.cues.pairs_panel.current_row().reference[0].cue_id[1])
    assert seen == [10, 50, 10]


def test_next_gap_visits_every_pair_starting_at_the_same_moment(studio):
    film = _film()
    film.insert(11, (film[10][0], film[10][1], "Une autre voix parle exactement au même instant, loin derrière."))
    target = [(a + (300 if index in (10, 11) else 0), b + 300, text) for index, (a, b, text) in enumerate(film)]
    dialog = studio(film, target)
    seen = []
    for _ in range(3):
        dialog.cues.pairs_panel.next_btn.click()
        seen.append(dialog.cues.pairs_panel.current_row().reference[0].text)
    assert len(set(seen[:2])) == 2 and seen[2] == seen[0]


def test_listen_starts_at_the_visible_start_and_the_view_follows(studio):
    film = _film()
    dialog = studio(film, film)
    dialog.goto_edit.setText("00:02:00.000")
    dialog._goto_timestamp()
    assert dialog._listen_start_ms() == pytest.approx(dialog.axis.visible_range()[0]) == pytest.approx(105_000)
    assert [len(cues) for cues in dialog.listen._cues] == [len(film), len(film)]
    for moment in (105_000.0, 134_980.0, 135_020.0):
        dialog._on_playhead(moment)
    start, stop = dialog.axis.visible_range()
    assert start <= 135_020 <= start + 0.1 * (stop - start)
    dialog.cues.view.center_on(400_000)  # vue déplacée par l'utilisateur : gardée
    shown = dialog.axis.visible_range()
    dialog._on_playhead(135_060.0)
    assert dialog.axis.visible_range() == shown


# ── Conteneur ───────────────────────────────────────────────────────────────────────────────────────────────────
from tests.test_sync_panel_state import panel_env  # noqa: E402, F401


@pytest.mark.parametrize("kind", ["edit", "zone", "measure", "own", "own_zone", "unchanged", "review"])
def test_container_positions_shown_are_those_validated(qt_app, panel_env, tmp_path, monkeypatch, kind):  # noqa: F811
    """Positions données au studio pendant le réglage = positions du panneau une fois la synchro validée."""
    from PySide6.QtWidgets import QDialog

    from core.workflows.sync_panel_state import StudioAction

    panel, tracks, _logs = panel_env
    film = _film()
    for name in ("A", "B"):
        source = panel._find_source(name)
        source.path = _srt(tmp_path / f"{name}.srt", film)
        tracks[name][1].mkv_tid = 0
    reference, target = tracks["A"][1], tracks["B"][1]
    panel._apply_sync_action(StudioAction(entry_id=reference.entry_id, measured=SyncCalibration.linear(500), reference_id=""))
    own = kind in ("own", "own_zone")
    if own:
        panel._apply_sync_action(StudioAction(entry_id=target.entry_id, measured=SyncCalibration.linear(80),
                                              reference_id=tracks["B"][2].entry_id))
    monkeypatch.setattr(panel, "_subtitle_sync_reference_choices", lambda _entry: [("A", reference)])
    monkeypatch.setattr(panel, "_same_source_reference_choices", lambda _entry: [])
    seen = {}

    def execute(dialog):
        _wait(qt_app, lambda: bool(dialog.cues.view.cues("target")) and _settled(dialog))
        if kind in ("edit", "own"):
            dialog.spin_shift.setValue(120)
        elif kind in ("zone", "own_zone"):  # blanc puis coupe faits sur la frise
            current = dialog.current_calibration
            blank = add_zone(current, 60_000, 61_500, blank=True)
            dialog.cues.view.calibration_edited.emit(add_zone(blank, 90_000, 91_000, blank=False))
            assert len(dialog.current_calibration.segments) == 3
        elif kind == "measure":
            dialog._on_auto_sub_sync_ready(SyncCalibration((SyncSegment(0, 40), SyncSegment(100_000, 1_040))))
        elif kind == "review":  # égale à la synchro affichée après retouches, encore à relire : appliquée
            dialog._on_auto_sync_review(dialog.current_calibration, ((58_000.0, 62_000.0),), "junctions")
            dialog._step_shift(10.0)
            dialog._step_shift(-10.0)
            assert dialog.review_ranges_ms
        seen["positions"] = dialog._output_positions(dialog)
        seen["scope"] = dialog._edit_scope(dialog)
        dialog.cues.refresh_positions()
        seen["elsewhere"], seen["relative"] = dict(dialog.cues.elsewhere), dialog.current_calibration
        dialog.close()
        _wait(qt_app, lambda: dialog._shutdown.done.is_set())
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(SyncStudioDialog, "exec", execute)
    panel._on_sync_studio_requested(target)
    live = {track.entry_id: panel._output_calibration(track) for track in panel._track_table.current_tracks()
            if track.track_type == "subtitle"}
    output, reference_position = seen["positions"]
    assert output == live[target.entry_id] and reference_position == live[reference.entry_id]
    assert seen["elsewhere"] == {}
    assert output.segments == compose_calibrations(seen["relative"], reference_position).segments
    assert (target.sync_own == SYNC_OWN_USER) is own
    if kind in ("edit", "zone", "own", "own_zone"):
        assert seen["scope"] == (SCOPE_TRACK if own else SCOPE_AUDIO)
    assert ("B" in panel._sync_links) is (kind in ("edit", "zone", "measure", "review"))  # sans modification : rien d'appliqué


def test_container_studio_options(panel_env, monkeypatch):  # noqa: F811
    """Durée d'image de la vidéo de sortie, réécriture désactivée en mode conteneur, couples ignorés de la session."""
    import ui.panels.remux_panel.widgets.sync_studio_dialog as module

    panel, tracks, _logs = panel_env
    seen = []
    monkeypatch.setattr(module, "SyncStudioDialog", lambda **options: seen.append(options))
    monkeypatch.setattr(panel, "_output_frame_rate", lambda: "24000/1001")
    target, reference = tracks["B"][1], tracks["A"][1]

    def build():
        panel._sync_studio_dialog(target, panel._find_source("B"), reference, panel._find_source("A"),
                                  SyncCalibration.linear(0))
        return seen[-1]

    panel._config.sync_rewrite_enabled = False
    assert build()["rewrite_disabled"] is True
    assert build()["frame_duration_ms"] == pytest.approx(1001 / 24)
    assert build()["ignored_pairs"] is panel._ignored_cue_pairs
    panel._workflow_options["sync_mode"] = "physical"
    assert build()["rewrite_disabled"] is False
    panel._workflow_options["sync_mode"] = "container"
    panel._config.sync_rewrite_enabled = True
    assert build()["rewrite_disabled"] is False


def test_frame_rate_is_the_one_of_the_kept_video(panel_env, monkeypatch):  # noqa: F811
    """Fichier à deux vidéos : la cadence de celle qui est retenue, pas de la première."""
    from types import SimpleNamespace

    panel, _tracks, _logs = panel_env
    videos = [SimpleNamespace(index=0, frame_rate="25/1"), SimpleNamespace(index=4, frame_rate="50/1")]
    monkeypatch.setattr(panel, "_find_source", lambda _file_id: SimpleNamespace(info=SimpleNamespace(video_tracks=videos)))
    for tid, expected in ((4, "50/1"), (0, "25/1"), (9, "25/1")):
        kept = TrackEntry(tid, "video", "HEVC", "", "", "", file_id="A")
        monkeypatch.setattr(panel, "_output_video", lambda kept=kept: kept)
        assert panel._output_frame_rate() == expected


def test_container_measure_outside_the_studio_skips_the_ignored_pairs(qt_app, panel_env, tmp_path, monkeypatch):  # noqa: F811
    """Couple ignoré dans le studio puis synchro lancée par le clic droit : écarté aussi, et journalisé."""
    panel, tracks, logs = panel_env
    film = _film()
    for name in ("A", "B"):
        panel._find_source(name).path = _srt(tmp_path / f"{name}.srt", film)
        tracks[name][1].mkv_tid = 0
    reference, target = tracks["A"][1], tracks["B"][1]
    from core.subtitles.cues import read_subtitle_cues
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner

    own = [read_subtitle_cues(panel._find_source(name).path, 0, codec="subrip").cues[7].cue_id for name in ("A", "B")]
    panel._ignored_cue_pairs.update({(own[0], own[1]), (("autre#0", 1), ("autre#1", 1))})
    received = []
    real = SubtitleSyncScanner.measure
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda self, *args, **options: (
        received.append(options["excluded"]), real(self, *args, **options))[1])
    monkeypatch.setattr(panel, "_subtitle_sync_reference_choices", lambda _entry: [("A", reference)])
    monkeypatch.setattr(panel, "_same_source_reference_choices", lambda _entry: [])
    monkeypatch.setattr(panel._executor, "submit", lambda callback: callback())
    panel._on_subtitle_sync_requested(target)
    assert received == [frozenset(panel._ignored_cue_pairs)]
    assert any("1 couple(s) de répliques ignoré(s)" in text for _level, text in logs)


# ── Hybrid ──────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def hybrid(qt_app):
    from core.config import AppConfig
    from ui.panels.hybrid_studio import HybridStudio

    panel = HybridStudio(AppConfig())
    yield panel
    panel.close()
    _wait(qt_app, lambda: panel._shutdown.done.is_set())
    qt_app.processEvents()


def _hybrid_plan(tmp_path, reference, target, *, master=None, donor_shift: int = 0, mode: str = "physical"):
    """Master audio + SRT, donneur audio + deux SRT en miroir ; les deux SRT lus sont des fichiers réels."""
    from tests.test_hybrid_studio_calibration import _config

    config = _config(tmp_path, mode=mode, master_position=master, donor_shift=donor_shift)
    config.sources[0].path = _srt(tmp_path / "master.srt", reference)
    config.sources[1].path = _srt(tmp_path / "donor.srt", target)
    for source in config.sources:
        source.tracks[0].mkv_tid, source.tracks[1].mkv_tid = 7, 0
    config.track_order = [(0, 7), (1, 7), (1, 0), (1, 2)]
    return config


def _hybrid_open(qt_app, panel, config):
    from tests.test_hybrid_studio_calibration import _open

    editor = _open(panel, config, target_type="subtitle", reference_type="subtitle")
    _wait(qt_app, lambda: bool(editor.cues.view.cues("target")) and _settled(editor))
    return editor


def _output(config, index):
    from core.workflows.hybrid_matrix import output_position, position_config

    return output_position(position_config(config), config.sources[1].tracks[index], 1)


def test_hybrid_master_with_a_silence(qt_app, hybrid, tmp_path):
    """Master à silence de 5 s, pistes identiques. Appariement sous la position absolue = ``sync.subtitle_compare``
    avec la position de la référence ; mesure relative à la référence brute convertie une fois ; SRT seul déplacé."""
    film = _film()
    config = _hybrid_plan(tmp_path, film, film, master=_SILENCE, donor_shift=120)
    editor = _hybrid_open(qt_app, hybrid, config)
    changes = []
    editor.calibration_changed.connect(changes.append)
    compared = _compare(tmp_path / "master.srt", tmp_path / "donor.srt", calibration=SyncCalibration.linear(120),
                        reference_calibration=_SILENCE)
    assert _ranks(editor.cues.pairs) == _service_ids(compared) and changes == []
    audio = _output(config, 0)

    editor._run_auto_subtitle_sync()
    _wait(qt_app, lambda: not editor._is_sub_sync_running and _settled(editor))
    measured = _compare(tmp_path / "master.srt", tmp_path / "donor.srt")
    free = SyncCalibration.from_dict(measured["calibration"])
    assert editor.current_calibration.segments == compose_calibrations(free, _SILENCE).segments
    assert len(editor.cues.pairs) == len(film)
    assert all(abs(row.delta_start_ms) < 1 for row in editor.cues.pairs_panel.model.rows if row.placed)
    assert _output(config, 1).segments == editor.current_calibration.segments
    assert _output(config, 0) == audio
    editor.cues.refresh_positions()
    assert editor.cues.elsewhere == {}


def test_hybrid_master_with_a_conversion_is_measured_twice_at_the_same_rate(qt_app, hybrid, tmp_path):
    """Référence convertie (25 → 23,976), pistes brutes identiques : la conversion de la référence n'est jamais prise
    pour celle de la cible, une seconde mesure rend la même position (jamais le rapport au carré)."""
    from core.workflows.cadence import detect_cadence_from_metadata

    film = _film()
    converted = SyncCalibration((SyncSegment(0, 200),), cadence_audio_method="atempo",
                                cadence_mismatch=detect_cadence_from_metadata("24000/1001", "25/1"))
    editor = _hybrid_open(qt_app, hybrid, _hybrid_plan(tmp_path, film, film, master=converted))
    ratio = converted.cadence_mismatch.time_stretch_ratio
    for _ in range(2):
        editor._run_auto_subtitle_sync()
        _wait(qt_app, lambda: not editor._is_sub_sync_running and _settled(editor))
        placed = editor.current_calibration
        assert placed.active_cadence.time_stretch_ratio == pytest.approx(ratio, abs=1e-9)
        assert [segment.shift_ms for segment in placed.segments] == pytest.approx([200], abs=1)
        assert len(editor.cues.pairs) == len(film)


def test_relative_conversion_of_two_output_positions():
    from core.workflows.cadence import detect_cadence_from_metadata
    from core.workflows.sync_calibration import relative_cadence

    pal, film = detect_cadence_from_metadata("24000/1001", "25/1"), detect_cadence_from_metadata("24/1", "24000/1001")
    target, reference = (SyncCalibration((SyncSegment(0, 0),), cadence_mismatch=item) for item in (film, pal))
    both = compose_calibrations(target, reference)
    assert relative_cadence(both, reference).time_stretch_ratio == pytest.approx(film.time_stretch_ratio, abs=1e-12)
    assert relative_cadence(reference, reference) is None
    assert relative_cadence(target, SyncCalibration.linear(500)) is film


def test_hybrid_preparation_receives_the_ignored_pairs(hybrid):
    pair = (("master#0", 4), ("donor#0", 4))
    hybrid._ignored_cue_pairs.add(pair)
    assert hybrid._parse_preparation_args("/sortie").excluded_cue_pairs == frozenset({pair})


def test_hybrid_successive_measures_on_the_designated_target(qt_app, hybrid, tmp_path):
    """Donneur audio + SRT en miroir : chaque mesure replace la cible désignée ; l'audio du donneur et une piste sœur
    déjà réglée ne bougent pas."""
    film = _film()
    config = _hybrid_plan(tmp_path, film, _shifted(film, -300), donor_shift=100)
    sister = TrackEntry(3, "subtitle", "SUBRIP", "", "eng", "Sœur", file_id="src1", orig_codec="subrip")
    sister.sync_own, sister.sync_calibration = SYNC_OWN_USER, SyncCalibration.linear(77).to_dict()
    sister.time_shift_ms = 77
    config.sources[1].tracks.append(sister)
    config.track_order.append((1, 3))
    editor = _hybrid_open(qt_app, hybrid, config)
    audio = _output(config, 0)
    for expected in (300, 450):
        editor._run_auto_subtitle_sync()
        _wait(qt_app, lambda: not editor._is_sub_sync_running and _settled(editor))
        assert _output(config, 1).segments[0].shift_ms == pytest.approx(expected, abs=1)
        assert _output(config, 0) == audio and _output(config, 3).segments[0].shift_ms == 77
        # Donneur remplacé entre les deux mesures (autre calage) : lecture neuve dans un nouveau studio.
        config.sources[1].path = _srt(tmp_path / "donor2.srt", _shifted(film, -450))
        hybrid._show_sync_editor()
        editor = hybrid._sync_editor
        _wait(qt_app, lambda: bool(editor.cues.view.cues("target")) and _settled(editor))


def test_hybrid_manual_edit_follows_the_plan(qt_app, hybrid, tmp_path):
    """Réglage à la main d'une cible en miroir : la sortie suit la frise (aucune réplique signalée)."""
    film = _film()
    config = _hybrid_plan(tmp_path, film, film, master=SyncCalibration.linear(500), donor_shift=800, mode="container")
    editor = _hybrid_open(qt_app, hybrid, config)
    assert editor.spin_shift.value() == 300
    editor.cues.view.shift_dragged.emit(-300.0, 0)
    editor.cues.refresh_positions()
    assert editor.cues.elsewhere == {} and _output(config, 1).segments[0].shift_ms == 500
    assert hybrid._sync_editor is editor


def test_hybrid_zones_in_absolute_position(qt_app, hybrid, tmp_path):
    """Référence du master avec un silence (studio en position absolue) : blanc fait sur la frise = blanc de la
    sortie ; portée annoncée (le son du donneur suit), gestes coupés sans synchro du donneur."""
    film = _film()
    config = _hybrid_plan(tmp_path, film, film, master=_SILENCE, donor_shift=120)
    editor = _hybrid_open(qt_app, hybrid, config)
    editor.cues.refresh_positions()
    assert editor.scope_lbl.text() == scope_text(SCOPE_AUDIO)
    edited = add_zone(editor.current_calibration, 60_000, 65_000, blank=True)
    editor.cues.view.calibration_edited.emit(edited)
    editor.cues.refresh_positions()
    assert _output(config, 1).segments == edited.segments and _output(config, 0).segments == edited.segments
    assert editor.cues.elsewhere == {}


def test_ocr_review_button_only_when_the_caller_offers_it(studio):
    """Piste image convertie (B14, étape 4b) : « Relire la conversion OCR… » ouvre la relecture de l'appelant."""
    film = _film(40)
    plain = studio(film, film)
    assert not hasattr(plain, "btn_ocr_review")
    opened: list[bool] = []
    offered = studio(film, film, ocr_review=lambda: opened.append(True))
    offered.btn_ocr_review.click()
    assert opened == [True]
