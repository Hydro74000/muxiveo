"""Moteur d'appariement des répliques (lot A2) : écarts, coupes, silences, cadence, langues, réancrage, repli."""
from __future__ import annotations

import random
import time

import pytest

from core.subtitles.cues import SubtitleCue, SubtitleSyncError
from core.subtitles.match import (
    CADENCE_CONFLICT_WARNING,
    COARSE_ACTIVITY_WARNING,
    CadenceOptions,
    junction_touch,
    measure_subtitle_sync,
    normalize_text,
)
from core.workflows.cadence import manual_cadence_choices
from core.workflows.sync_calibration import SyncCalibration, SyncSegment

WORDS = ("je tu il nous vous ils maison voiture partir venir rester demain hier jamais toujours pourquoi comment "
         "capitaine docteur Paris Londres argent mission vaisseau planète soleil lune nuit jour vite lentement "
         "écoute regarde attends arrête cours tire ouvre ferme porte fenêtre ciel mer terre feu eau").split()


def _track(n: int = 400, seed: int = 1, start: float = 5000.0) -> list[SubtitleCue]:
    rng = random.Random(seed)
    cues, t = [], start
    for i in range(n):
        duration = rng.uniform(900, 3500)
        text = " ".join(rng.sample(WORDS, rng.randint(3, 8))).capitalize() + rng.choice([".", "?", "!", "..."])
        cues.append(SubtitleCue(t, t + duration, text, cue_id=("r", i), plain=text, lines=(text,)))
        t += duration + rng.uniform(300, 6000)
    return cues


def _target(reference: list[SubtitleCue], place, *, prefix: str = "t", text=None) -> list[SubtitleCue]:
    out = []
    for i, cue in enumerate(reference):
        placed = place(cue)
        if placed is None:
            continue
        body = text(i, cue) if text else cue.plain
        out.append(SubtitleCue(placed[0], placed[1], body, cue_id=(prefix, i), plain=body, lines=(body,)))
    return out


def _shift_at(calibration: SyncCalibration, source_ms: float) -> float:
    return max((segment for segment in calibration.segments if segment.start_ms <= source_ms),
               key=lambda segment: segment.start_ms).shift_ms


def test_normalization_drops_sound_descriptions_speakers_dashes_and_accents() -> None:
    assert normalize_text("- [Musique] JOHN : Élève, à l'école !") == "eleve a l ecole"
    assert normalize_text("{\\an8}Où\\Nes-tu ?") == "ou es tu"


def test_constant_offset_is_found_with_every_pair() -> None:
    reference = _track()
    measurement = measure_subtitle_sync(reference, _target(reference, lambda c: (c.start_ms - 1234, c.end_ms - 1234)))
    assert measurement.method == "text" and measurement.confidence >= 0.9
    assert [(s.start_ms, s.shift_ms) for s in measurement.calibration.segments] == [(0.0, 1234.0)]
    assert len(measurement.pairs) == len(reference) and not measurement.review_junctions
    assert all(abs(pair.delta_start_ms) < 1 for pair in measurement.pairs)


@pytest.mark.parametrize("jump", [-2000.0, 2000.0])
def test_cuts_both_ways_give_two_segments_with_a_safe_junction(jump) -> None:
    reference = _track()
    cut = reference[200].end_ms + 100
    target = _target(reference, lambda c: (c.start_ms + 500, c.end_ms + 500) if c.start_ms < cut
                     else (c.start_ms + 500 + jump, c.end_ms + 500 + jump))
    measurement = measure_subtitle_sync(reference, target)
    segments = measurement.calibration.segments
    assert [s.shift_ms for s in segments] == [-500.0, -500.0 - jump]
    assert target[200].end_ms <= segments[1].start_ms <= target[201].start_ms
    assert not measurement.review_junctions


def test_successive_jumps_and_detect_cuts_off() -> None:
    reference = _track(600)
    cuts = (reference[150].end_ms + 50, reference[350].end_ms + 50)

    def place(c):
        shift = 0.0 if c.start_ms < cuts[0] else (1500.0 if c.start_ms < cuts[1] else -800.0)
        return c.start_ms + shift, c.end_ms + shift

    target = _target(reference, place)
    assert [s.shift_ms for s in measure_subtitle_sync(reference, target).calibration.segments] == \
        [0.0, -1500.0, 800.0]
    single = measure_subtitle_sync(reference, target, detect_cuts=False).calibration
    assert len(single.segments) == 1


def test_pal_to_film_without_video_metadata_and_explicit_refusal() -> None:
    reference = _track(1200)  # ≈ 90 min
    pal = manual_cadence_choices()[0]
    ratio = pal.time_stretch_ratio
    target = _target(reference, lambda c: ((c.start_ms - 800) / ratio, (c.end_ms - 800) / ratio))
    measurement = measure_subtitle_sync(reference, target)
    assert measurement.cadence is not None and measurement.cadence.speed_ratio == pal.speed_ratio
    assert measurement.cadence_provenance == "inferred"
    assert measurement.calibration.cadence_mismatch == pal and abs(measurement.calibration.segments[0].shift_ms - 800) < 2
    refused = measure_subtitle_sync(reference, target, cadence=CadenceOptions(refused=True))
    assert refused.cadence is None and refused.calibration.cadence_mismatch is None


def test_video_cadence_kept_against_a_competing_inferred_ratio_with_a_warning() -> None:
    reference = _track(800)
    pal, film = manual_cadence_choices()[0], manual_cadence_choices()[1]
    ratio = pal.time_stretch_ratio
    target = _target(reference, lambda c: (c.start_ms / ratio, c.end_ms / ratio))
    measurement = measure_subtitle_sync(reference, target, cadence=CadenceOptions(video=film, video_auto=True))
    assert measurement.cadence == film and measurement.cadence_provenance == "video"
    assert CADENCE_CONFLICT_WARNING in measurement.warnings
    explicit = measure_subtitle_sync(reference, target, cadence=CadenceOptions(explicit=pal))
    assert explicit.cadence == pal and explicit.cadence_provenance == "explicit"


def test_sdh_target_matches_plain_reference() -> None:
    reference = _track()
    target = _target(reference, lambda c: (c.start_ms + 300, c.end_ms + 300),
                     text=lambda i, c: (f"[soupir] PAUL : {c.plain}" if i % 3 == 0 else f"- {c.plain}"))
    measurement = measure_subtitle_sync(reference, target)
    assert measurement.calibration.segments[0].shift_ms == -300.0 and len(measurement.pairs) >= 0.95 * len(reference)


def test_merged_and_split_cues_pair_as_groups() -> None:
    reference = _track(300)
    target: list[SubtitleCue] = []
    i = 0
    while i < len(reference):
        cue = reference[i]
        if i % 10 == 0 and i + 1 < len(reference):  # deux répliques de référence réunies dans la cible
            nxt = reference[i + 1]
            body = f"{cue.plain} {nxt.plain}"
            target.append(SubtitleCue(cue.start_ms + 200, nxt.end_ms + 200, body, cue_id=("t", i), plain=body,
                                      lines=(body,)))
            i += 2
            continue
        target.append(SubtitleCue(cue.start_ms + 200, cue.end_ms + 200, cue.plain, cue_id=("t", i), plain=cue.plain,
                                  lines=(cue.plain,)))
        i += 1
    measurement = measure_subtitle_sync(reference, target)
    groups = [pair for pair in measurement.pairs if pair.kind == "group"]
    assert groups and all(len(pair.reference_ids) == 2 for pair in groups)
    assert measurement.calibration.segments[0].shift_ms == -200.0


def test_other_language_uses_layout_indices() -> None:
    reference = _track()
    target = _target(reference, lambda c: (c.start_ms + 700, c.end_ms + 700),
                     text=lambda i, c: "Some translated words" + ("?" if "?" in c.plain else "."))
    measurement = measure_subtitle_sync(reference, target, reference_language="fre", target_language="eng")
    assert measurement.method == "layout" and measurement.calibration.segments[0].shift_ms == -700.0


def test_repeated_cards_are_not_anchors() -> None:
    reference = _track(300)
    for i in range(0, 300, 25):  # carton répété (« Vingt ans plus tard ») à travers le film
        cue = reference[i]
        reference[i] = SubtitleCue(cue.start_ms, cue.end_ms, "Vingt ans plus tard", cue_id=cue.cue_id,
                                   plain="Vingt ans plus tard", lines=("Vingt ans plus tard",))
    target = _target(reference, lambda c: (c.start_ms - 400, c.end_ms - 400))
    measurement = measure_subtitle_sync(reference, target)
    assert measurement.calibration.segments[0].shift_ms == 400.0


def test_cut_without_free_interval_is_a_review_junction() -> None:
    reference = _track(300)
    # Répliques continues autour de la coupe : aucune position ne laisse les répliques intactes.
    for i in range(140, 160):
        cue = reference[i]
        reference[i] = SubtitleCue(reference[i - 1].end_ms if i > 140 else cue.start_ms,
                                   (reference[i - 1].end_ms if i > 140 else cue.start_ms) + 2000, cue.plain,
                                   cue_id=cue.cue_id, plain=cue.plain, lines=cue.lines)
    cut = reference[150].start_ms
    target = _target(reference, lambda c: (c.start_ms, c.end_ms) if c.start_ms < cut
                     else (c.start_ms - 2500, c.end_ms - 2500))
    measurement = measure_subtitle_sync(reference, target)
    assert len(measurement.calibration.segments) == 2 and measurement.review_junctions
    assert measurement.review_ranges_ms()


def test_positive_jump_with_a_reference_cue_in_the_added_silence_is_reviewed() -> None:
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, 5_000)))
    reference = [SubtitleCue(11_000, 12_000, "dans le silence")]
    target = [SubtitleCue(2_000, 3_000, "avant"), SubtitleCue(10_500, 11_500, "après")]
    touch = junction_touch(calibration, reference, target, 1, set(), {0, 1})
    assert touch.unmatched_ms == 1000.0 and not touch.safe


def test_unmatched_forced_cue_in_a_removed_range_is_reported() -> None:
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, -3_000)))
    target = [SubtitleCue(9_000, 9_800, "avant"), SubtitleCue(11_000, 11_800, "forcé retiré"),
              SubtitleCue(14_000, 15_000, "après")]
    touch = junction_touch(calibration, [], target, 1, set(), {0, 2})
    assert touch.unmatched_ms == 800.0 and touch.matched_ms == 0.0


def test_fallback_keeps_the_historic_calibration_and_checks_its_junctions() -> None:
    reference = _track(30)
    target = _target(reference, lambda c: (c.start_ms + 10, c.end_ms + 10),
                     text=lambda i, c: "x")  # aucun texte exploitable, mêmes langues annoncées
    historic = SyncCalibration((SyncSegment(0, 0), SyncSegment(target[10].start_ms + 100, 4000)))
    measurement = measure_subtitle_sync(reference, target, reference_language="fre", target_language="fre",
                                        fallback=lambda ratio: (historic, 0.42))
    assert measurement.method == "correlation" and measurement.calibration.segments == historic.segments
    assert measurement.correlation_confidence == 0.42 and measurement.confidence == 0.42
    assert measurement.review_junctions  # silence de 4 s ajouté au milieu des répliques


def test_null_confidence_without_fallback_is_returned_as_is() -> None:
    reference = _track(30)
    target = _target(reference, lambda c: (c.start_ms + 90_000, c.end_ms + 90_000), text=lambda i, c: "x")
    measurement = measure_subtitle_sync(reference, target, reference_language="fre", target_language="fre")
    assert measurement.confidence < 0.5


def test_late_twenty_second_cut_without_text_anchor_is_reanchored() -> None:
    reference = _track(600)
    third = 400
    for i in range(third, 600):  # dernier tiers : répliques courtes (< 8 caractères), jamais ancres textuelles
        cue = reference[i]
        short = f"{random.Random(i).choice(['Oui', 'Non', 'Ah', 'Bon', 'Va'])} {i}"
        reference[i] = SubtitleCue(cue.start_ms, cue.end_ms, short, cue_id=cue.cue_id, plain=short, lines=(short,))
    cut = reference[third].start_ms - 50
    target = _target(reference, lambda c: (c.start_ms, c.end_ms) if c.start_ms < cut
                     else (c.start_ms - 20_000, c.end_ms - 20_000))
    measurement = measure_subtitle_sync(reference, target)
    shifts = [segment.shift_ms for segment in measurement.calibration.segments]
    assert shifts[0] == 0.0 and shifts[-1] == 20_000.0


def test_sparse_track_over_a_very_long_duration_stays_bounded() -> None:
    reference = [SubtitleCue(i * 5_000_000.0, i * 5_000_000.0 + 2000, f"Carton numéro {i} unique",
                             cue_id=("r", i), plain=f"Carton numéro {i} unique") for i in range(40)]
    target = [SubtitleCue(c.start_ms + 300, c.end_ms + 300, "x", cue_id=("t", i), plain="x")
              for i, c in enumerate(reference)]  # langue différente : ancrage par l'activité
    measurement = measure_subtitle_sync(reference, target, reference_language="fre", target_language="eng")
    assert COARSE_ACTIVITY_WARNING in measurement.warnings


def test_budget_and_cancellation() -> None:
    reference = _track(1500)
    target = _target(reference, lambda c: (c.start_ms + 250, c.end_ms + 250))
    started = time.perf_counter()
    measure_subtitle_sync(reference, target)
    assert time.perf_counter() - started < 3.0  # plan : < 1 s sur la machine de référence
    calls = {"n": 0}

    def cancel() -> bool:
        calls["n"] += 1
        return calls["n"] > 3

    with pytest.raises(SubtitleSyncError, match="annulée"):
        measure_subtitle_sync(reference, target, cancel=cancel)
