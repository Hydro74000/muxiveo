"""Moteur d'appariement des répliques (lot A2) : écarts, coupes, silences, cadence, langues, réancrage, repli."""
from __future__ import annotations

import random
import time

import pytest

from core.subtitles.cues import SubtitleCue, SubtitleSyncError
from core.subtitles import match as match_mod
from core.subtitles.match import (
    CADENCE_CONFLICT_WARNING,
    COARSE_ACTIVITY_WARNING,
    FALLBACK_TOO_LONG_WARNING,
    REVIEW_JUNCTION_WARNING,
    CadenceOptions,
    compare_under_calibration,
    junction_touch,
    measure_subtitle_sync,
    normalize_text,
)
from core.workflows.cadence import manual_cadence_choices
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests._budget import budget_s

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
    reference = _track(1500)  # ≈ 100 min : 24/25 et 24000/25025 divergent de 6 s, conflit net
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


def test_coherent_excursion_is_kept_when_texts_are_compared() -> None:
    """Même texte repéré par deux auteurs (±150 ms) : un aller-retour de 3 répliques à +1,5 s sur plus de 30 s (les
    répliques entre elles absentes de la cible) est prouvé par le texte, il reste un segment."""
    reference = _track(600, seed=3)
    rng = random.Random(4)
    excursion = {300, 306, 312}

    def place(cue):
        rank = cue.cue_id[1]
        if 300 < rank < 312 and rank not in excursion:
            return None
        shift = 1_500 if rank in excursion else 0
        jitter = rng.gauss(0.0, 150.0)
        return cue.start_ms + shift + jitter, cue.end_ms + shift + jitter

    assert reference[312].start_ms - reference[300].start_ms > 30_000
    measurement = measure_subtitle_sync(reference, _target(reference, place))
    assert any(abs(segment.shift_ms + 1_500) < 300 for segment in measurement.calibration.segments)


@pytest.mark.parametrize("verified", [True, False])
def test_adaptive_thresholds_are_capped_so_a_one_second_cut_stays_visible(verified) -> None:
    """95 couples très bruités (±360 ms : bande et saut adaptatifs au-delà d'une seconde sans plafond) puis 15 couples
    à +1 s : coupure trouvée sur 100 tirages (graines 27 et 72 : rupture absorbée peu à peu par la bande large) ;
    couples prouvés : deux segments exactement (graines 21 et 74 : fusion revue en arrière, bruit de la chaîne) ;
    non prouvés, deux fois le bruit réel : faux segment possible au début (graine 53)."""
    for seed in range(100):
        rng = random.Random(seed)
        offsets = [rng.gauss(0.0, 360.0) for _ in range(95)] + [1_000.0] * 15
        groups = _direct_segments(offsets, verified)
        assert _median(groups[-1]) == 1_000.0 and groups[-1].count(1_000.0) == 15, seed
        assert len(groups) == 2 or not verified, seed


@pytest.mark.parametrize("seed", range(10))
def test_pairs_spotted_one_frame_apart_are_all_published(seed) -> None:
    """Cible repérée à ±1 image (23,976 i/s) : la bande glissante (médiane des 15 derniers, souvent sur un extrême)
    en écarte à l'image opposée ; réintégrés, tous les couples sont publiés, un seul segment à moins d'une image."""
    frame = 1001 / 24
    rng = random.Random(seed)
    reference = _track(300, seed=seed)
    jitter = {cue.cue_id: rng.choice((-1, 0, 1)) * frame for cue in reference}
    measurement = measure_subtitle_sync(reference, _target(reference, lambda c: (c.start_ms + jitter[c.cue_id],
                                                                                 c.end_ms + jitter[c.cue_id])))
    assert len(measurement.pairs) == 300
    ((segment),) = measurement.calibration.segments
    assert abs(segment.shift_ms) <= frame + 0.1


def test_published_pairs_never_move_the_segments() -> None:
    """Coupe de 85 ms suivie de couples à 0 entre les couples à +85 (écartés par la bande) : publiés avec leur écart,
    décalages et coupes calculés sans eux (0, −85, 0)."""
    reference = _track(213, seed=5)
    pattern = [0.0] * 100 + [85.0] * 5 + ([0.0] * 4 + [85.0]) * 2 + [0.0] * 98
    offsets = dict(zip((cue.cue_id for cue in reference), pattern))
    measurement = measure_subtitle_sync(reference, _target(reference, lambda c: (c.start_ms + offsets[c.cue_id],
                                                                                 c.end_ms + offsets[c.cue_id])))
    assert [segment.shift_ms for segment in measurement.calibration.segments] == [0.0, -85.0, 0.0]
    assert len(measurement.pairs) == 213


def test_published_pairs_never_move_a_junction() -> None:
    """Réplique 18 retardée de 85 ms (écartée par la bande, réintégrée) qui chevauche la 19, coupe de 500 ms à la 20 :
    jonction placée sans elle (45 000 ms, comme avant la réintégration), 40 couples publiés."""
    texts = [cue.plain for cue in _track(40, seed=5)]
    reference = [SubtitleCue(5000.0 + 2000 * i, {18: 45315.0, 19: 45000.0}.get(i, 6500.0 + 2000 * i), text,
                             cue_id=("r", i), plain=text, lines=(text,)) for i, text in enumerate(texts)]
    delay = {i: 85.0 if i == 18 else (500.0 if i >= 20 else 0.0) for i in range(40)}
    measurement = measure_subtitle_sync(reference, _target(reference, lambda c: (c.start_ms + delay[c.cue_id[1]],
                                                                                 c.end_ms + delay[c.cue_id[1]])))
    assert [(segment.start_ms, segment.shift_ms) for segment in measurement.calibration.segments] == [
        (0.0, 0.0), (45_000.0, -500.0)]
    assert len(measurement.pairs) == 40


def test_a_dropped_pair_between_two_merged_levels_is_not_readmitted() -> None:
    """Segment fusionné de deux niveaux (0 puis +400 ms, seuil de 500 ms entre langues) : un faux couple à +900 ms
    entre eux n'est pas réintégré (bande des 15 couples d'avant : 0 ms)."""
    from types import SimpleNamespace

    offsets = [0.0] * 100 + [900.0] + [400.0] * 100
    reference = [SimpleNamespace(start=10_000.0 + 4_000.0 * k, end=11_500.0 + 4_000.0 * k) for k in range(201)]
    target = [SimpleNamespace(start=item.start - offset, end=item.end - offset)
              for item, offset in zip(reference, offsets)]
    edges = [match_mod._Edge(k, k, k, k, 0.8, "layout") for k in range(201)]
    group = edges[:100] + edges[101:]
    (published,) = match_mod._readmit(reference, target, [group], [edges[100]])  # type: ignore[arg-type]
    assert published == group


@pytest.mark.parametrize(("offsets", "medians", "kept"), [
    ([0.0] * 100 + [85.0] * 100, [0.0, 85.0], 200),  # coupe de 85 ms
    ([0.0] * 100 + [85.0] * 100 + [200.0] * 50, [0.0, 85.0, 200.0], 250),
    ([0.0] * 100 + [95.0, 85.0] * 5, [0.0, 95.0], 110),  # suite en attente jamais vidée par la réintégration
    ([0.0] * 100 + [85.0] * 5 + [0.0] * 100, [0.0, 85.0, 0.0], 205),  # aller-retour de cinq couples
])
def test_a_cut_just_above_the_jump_floor_is_kept_by_proven_pairs(offsets, medians, kept) -> None:
    """Saut de 85 à 95 ms entre couples prouvés (seuil de 80 ms) : coupes et aller-retour gardés, la réintégration
    des couples écartés ne touche pas à la segmentation."""
    groups = _direct_segments(offsets, True, min_jump=80.0)
    assert [_median(group) for group in groups] == medians
    assert sum(len(group) for group in groups) == kept


def test_a_cut_followed_by_noisier_proven_pairs_is_kept() -> None:
    """95 couples prouvés à 0 puis 15 à +1 s bruités de ±160 ms en alternance : les couples en attente sont jugés
    à leur propre bruit, pas aux 80 ms du segment précédent (couples non prouvés : 80 ms, voir le disque réel)."""
    groups = _direct_segments([0.0] * 95 + [1_000.0 + (160.0 if k % 2 else -160.0) for k in range(15)], True)
    assert len(groups) == 2 and 840.0 <= _median(groups[-1]) <= 1_160.0


@pytest.mark.parametrize("verified", [False, True])
def test_short_excursion_is_dropped_only_without_compared_content(verified) -> None:
    """Quatre couples à +1,5 s sur 36 s entre deux plages à 0 (repérages indépendants) : écartés sans contenu
    comparé, gardés en segment quand le texte ou l'image a été comparé."""
    offsets = [0.0] * 50 + [1_500.0] * 4 + [0.0] * 50
    groups = _direct_segments(offsets, verified, spacing_ms=12_000.0)
    assert [round(_median(group)) for group in groups] == ([0, 1_500, 0] if verified else [0])


@pytest.mark.parametrize("offsets, shifts", [
    ([0.0] * 100 + [8.0 * i for i in range(1, 51)], [0]),
    ([0.0] * 100 + [160.0, -160.0] * 15 + [0.0] * 50, [0]),
    ([-40.0, 40.0, 0.0] * 6 + [-80.0, 80.0, 0.0] * 6 + [100.0, 220.0, 160.0] * 5 + [0.0] * 100, [0, 160, 0]),
    ([-40.0, 40.0] * 40 + [160.0, 240.0] * 40, [0, 200]),
], ids=["derive", "alternance autour de 0", "aller-retour bref", "coupure entre deux alternances"])
def test_drift_noise_and_short_excursions_of_one_language(offsets, shifts) -> None:
    """Même langue, couples prouvés : une dérive ou un bruit alterné ne font aucune coupure ; un aller-retour de 15
    répliques dans un bruit régulier et une coupure entre deux bruits alternés sont gardés."""
    reference = _track(len(offsets))
    target = _target(reference, lambda c: (c.start_ms - offsets[c.cue_id[1]], c.end_ms - offsets[c.cue_id[1]]))
    measurement = measure_subtitle_sync(reference, target, reference_language="fra", target_language="fra")
    assert [round(segment.shift_ms) for segment in measurement.calibration.segments] == shifts


def _direct_segments(offsets: list[float], verified: bool, *, spacing_ms: float = 4_000.0,
                     min_jump: float = 500.0) -> list[list[float]]:
    """Écarts des segments de :func:`match._segments` sur des couples d'écarts donnés (cible = référence − écart)."""
    from types import SimpleNamespace

    reference, target, chain = [], [], []
    for k, offset in enumerate(offsets):
        start = 10_000.0 + spacing_ms * k
        reference.append(SimpleNamespace(start=start, end=start + 1_500.0))
        target.append(SimpleNamespace(start=start - offset, end=start - offset + 1_500.0))
        chain.append(match_mod._Edge(k, k, k, k, 0.8, "layout"))
    groups, _dropped, _parts = match_mod._segments(reference, target, chain, True, min_jump, verified)  # type: ignore[arg-type]
    return [[reference[edge.i0].start - target[edge.j0].start for edge in group] for group in groups]


def _median(values: list[float]) -> float:
    return sorted(values)[len(values) // 2]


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
    target = [SubtitleCue(9_000, 9_800, "avant"), SubtitleCue(11_000, 11_800, "forcé retiré", forced=True),
              SubtitleCue(14_000, 15_000, "après")]
    touch = junction_touch(calibration, [], target, 1, set(), {0, 2})
    assert touch.unmatched_ms == 800.0 and touch.matched_ms == 0.0


def test_fallback_keeps_the_historic_scan_calibration_and_checks_its_junctions(monkeypatch) -> None:
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner

    reference = _track(60)
    target = _target(reference, lambda c: (c.start_ms + 10, c.end_ms + 10), text=lambda i, c: "x")
    scanner = SubtitleSyncScanner()
    from pathlib import Path
    monkeypatch.setattr(scanner, "historic_cues",
                        lambda path, index=None: reference if Path(path).name == "r.srt" else target)

    def fallback(ratio: float):
        calibration = scanner.historic_scan(Path("r.srt"), 0, Path("t.srt"), 0, target_time_scale=ratio)
        return calibration, scanner.correlate_cues(reference, [SubtitleCue(c.start_ms * ratio, c.end_ms * ratio)
                                                              for c in target])[1]

    historic = scanner.historic_scan(Path("r.srt"), 0, Path("t.srt"), 0)
    measurement = measure_subtitle_sync(reference, target, reference_language="fre", target_language="fre",
                                        fallback=fallback)
    assert measurement.method == "correlation" and measurement.calibration == historic  # oracle : ancien scan
    assert measurement.correlation_confidence == pytest.approx(scanner.correlate_cues(reference, target)[1])
    assert measurement.confidence == measurement.correlation_confidence and not measurement.pairs


def test_fallback_junctions_are_checked_and_its_warning_follows_the_retained_calibration() -> None:
    reference = _track(30)
    target = _target(reference, lambda c: (c.start_ms + 10, c.end_ms + 10), text=lambda i, c: "x")
    historic = SyncCalibration((SyncSegment(0, 0), SyncSegment(target[10].start_ms + 100, 4000)))
    measurement = measure_subtitle_sync(reference, target, reference_language="fre", target_language="fre",
                                        fallback=lambda ratio: (historic, 0.42))
    assert measurement.calibration.segments == historic.segments and measurement.review_junctions
    linear = measure_subtitle_sync(reference, target, reference_language="fre", target_language="fre",
                                   fallback=lambda ratio: (SyncCalibration.linear(10), 0.42))
    assert not linear.review_junctions and REVIEW_JUNCTION_WARNING not in linear.warnings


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
    # Un mot ajouté à chaque réplique : aucun texte identique, similarités toutes calculées.
    target = _target(reference, lambda c: (c.start_ms + 250, c.end_ms + 250), text=lambda i, c: c.plain + " bien")
    measure_subtitle_sync(reference[:50], target[:50])  # imports et caches chauds
    started = time.perf_counter()
    measurement = measure_subtitle_sync(reference, target)
    assert time.perf_counter() - started < budget_s(1.0)  # budget du plan (1 500 × 1 500)
    assert measurement.calibration.segments[0].shift_ms == -250.0
    calls = {"n": 0}

    def cancel() -> bool:
        calls["n"] += 1
        return calls["n"] > 3

    with pytest.raises(SubtitleSyncError, match="annulée"):
        measure_subtitle_sync(reference, target, cancel=cancel)


# ── Relecture du lot A2 ─────────────────────────────────────────────────────────────────────────────────────────
def _cue(start: float, end: float, text: str = "x", **kwargs) -> SubtitleCue:
    return SubtitleCue(start, end, text, plain=text, **kwargs)


def test_successive_junctions_are_judged_on_the_whole_calibration() -> None:
    # (0, 0), (10 s, −5 s), (11 s, −4 s) : la sortie reprend à 10 s, soit 14 s de la cible ; 12–13 s disparaît.
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, -5_000), SyncSegment(11_000, -4_000)))
    target = [_cue(2_000, 3_000), _cue(12_000, 13_000), _cue(20_000, 21_000)]
    whole = match_mod.calibration_touch(calibration, [], target, set(), {0, 1, 2})
    assert not whole.safe and whole.matched_ms == pytest.approx(1_000.0)
    # Attribuée à la jonction qui la retire, contrôlée sur la calibration jusqu'à elle.
    assert not junction_touch(calibration, [], target, 1, set(), {0, 1, 2}).safe


def test_junction_search_tries_reference_bounds_brought_back_to_the_source_axis() -> None:
    reference = [_cue(9_000, 11_500), _cue(15_800, 21_000)]
    target = [_cue(8_000, 10_000), _cue(16_000, 17_000)]
    guard = match_mod._Cancel(None)

    def calibration_of(segments, confidence=1.0):
        return SyncCalibration(tuple(segments), confidence=confidence)

    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], 4_000.0, (10_000.0, 16_000.0), calibration_of,
                                               reference, target, {0, 1}, {0, 1}, 1.0, guard)
    assert touch.safe and 11_500 <= segment.start_ms <= 11_800


def test_published_deltas_follow_the_placed_pieces() -> None:
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, 4_000)))
    assert match_mod._placed_span(calibration, [_cue(9_000, 10_000)]) == (9_000, 10_000)
    assert match_mod._placed_span(calibration, [_cue(9_000, 10_000), _cue(10_500, 11_000)]) == (9_000, 15_000)


def test_pal_is_found_with_a_single_long_anchor() -> None:
    rng = random.Random(5)
    reference, t = [], 5_000.0
    for i in range(500):
        duration = rng.uniform(900, 3_000)
        text = "La seule réplique longue et unique du film" if i == 250 else f"{rng.choice(['Oui', 'Non', 'Ah'])} {i}"
        reference.append(_cue(t, t + duration, text, cue_id=("r", i)))
        t += duration + rng.uniform(300, 6_000)
    pal = manual_cadence_choices()[0]
    ratio = pal.time_stretch_ratio
    target = _target(reference, lambda c: ((c.start_ms - 500) / ratio, (c.end_ms - 500) / ratio))
    measurement = measure_subtitle_sync(reference, target)
    assert measurement.cadence == pal and len(measurement.pairs) >= 450


def test_repeated_cards_two_minutes_apart_are_never_anchors_and_dense_bands_keep_exact_texts() -> None:
    items = match_mod._items([_cue(i * 120_000.0, i * 120_000.0 + 2_000, "Vingt ans plus tard")
                              for i in range(3)], match_mod._Cancel(None))
    assert all(item.unique for item in items)  # chacun seul dans sa fenêtre de 60 s
    assert match_mod._text_anchor_pairs(items, items, match_mod._Cancel(None)) == []
    reference = match_mod._items([_cue(50_000, 50_500, "Oui")], match_mod._Cancel(None))
    target = match_mod._items([_cue(10_000 + i * 2_000, 10_500 + i * 2_000, "Oui" if i == 20 else f"Mot {i}")
                               for i in range(40)], match_mod._Cancel(None))
    aligner = match_mod._Aligner(reference, target, True, match_mod._Cancel(None), 1.0)
    assert 20 in aligner.band_positions(reference[0], 0.0, 45_000.0)


def test_groups_need_close_cues_and_are_judged_on_their_joined_text() -> None:
    guard = match_mod._Cancel(None)
    ref = match_mod._items([_cue(1_000, 6_000, "Oui je viens avec toi ce soir")], guard)
    near = match_mod._items([_cue(1_000, 1_800, "Oui"), _cue(2_000, 6_000, "je viens avec toi ce soir")], guard)
    edges = match_mod._Aligner(ref, near, True, guard, 1.0).edges([(0.0, 2_000.0)])
    assert any(edge.kind == "group" and (edge.j0, edge.j1) == (0, 1) for edge in edges)
    far = match_mod._items([_cue(1_000, 1_800, "Oui"), _cue(61_000, 65_000, "je viens avec toi ce soir")], guard)
    edges = match_mod._Aligner(ref, far, True, guard, 1.0).edges([(0.0, 2_000.0)])
    assert not any(edge.kind == "group" for edge in edges)


def test_two_successive_forty_second_ruptures_without_anchors_are_both_reanchored() -> None:
    reference = _track(600)
    for i in range(200, 600):
        cue = reference[i]
        short = f"{random.Random(i).choice(['Oui', 'Non', 'Ah', 'Bon', 'Va'])} {i}"
        reference[i] = _cue(cue.start_ms, cue.end_ms, short, cue_id=cue.cue_id)
    cuts = (reference[200].start_ms - 50, reference[400].start_ms - 50)

    def place(c):
        shift = 0.0 if c.start_ms < cuts[0] else (-40_000.0 if c.start_ms < cuts[1] else -80_000.0)
        return c.start_ms + shift, c.end_ms + shift

    shifts = [segment.shift_ms for segment in measure_subtitle_sync(reference, _target(reference, place))
              .calibration.segments]
    assert shifts[0] == 0.0 and 40_000.0 in shifts and shifts[-1] == 80_000.0


def test_missing_zone_on_the_calibrated_axis_triggers_the_fallback() -> None:
    reference = _track(60)
    # 60 répliques décalées de 120 s, les 24 dernières méconnaissables : 36 couples sur 60, zone manquante comptée
    # sur l'axe calibré (sur l'axe brut, la durée commune la masquait).
    target = _target(reference, lambda c: (c.start_ms - 120_000, c.end_ms - 120_000),
                     text=lambda i, c: c.plain if i < 36 else f"zzz qqq {i}")
    called: list[float] = []
    measurement = measure_subtitle_sync(reference, target,
                                        fallback=lambda ratio: called.append(ratio) or (SyncCalibration.linear(0), 0.3))
    assert called and measurement.method == "correlation"


def test_drifting_offsets_lower_the_confidence_and_fall_back() -> None:
    reference = _track(50)
    target = _target(reference, lambda c: (c.start_ms - 50 * c.cue_id[1], c.end_ms - 50 * c.cue_id[1]))
    measurement = measure_subtitle_sync(reference, target, detect_cuts=False)
    assert measurement.confidence < 0.5
    fallen = measure_subtitle_sync(reference, target, detect_cuts=False,
                                   fallback=lambda ratio: (SyncCalibration.linear(1_200), 0.6))
    assert fallen.method == "correlation"


def test_independent_spotting_keeps_the_text_measure_without_fallback() -> None:
    # Deux sous-titrages de la même langue repérés séparément (Star Wars III, Blu-ray face à Disney+) : chaque début
    # varie de ±4 images autour d'un décalage constant ; la mesure reste celle du texte, jamais la corrélation.
    # Traductions différentes : textes reformulés, un quart des répliques sans équivalent.
    rng = random.Random(7)
    reference = _track(400)
    target = _target(reference, lambda c: None if c.cue_id[1] % 4 == 3 else (
        c.start_ms - 1_600 + rng.gauss(0, 180), c.end_ms - 1_600 + rng.gauss(0, 180)),
        text=lambda i, c: " ".join(c.plain.split()[1:] + [WORDS[i % len(WORDS)]]))
    called: list[float] = []
    measurement = measure_subtitle_sync(reference, target, reference_language="fre", target_language="fre",
                                        fallback=lambda ratio: called.append(ratio) or (SyncCalibration.linear(0), 0.9))
    assert not called and measurement.method == "text" and measurement.confidence >= 0.5
    assert [segment.shift_ms for segment in measurement.calibration.segments] == [pytest.approx(1_600, abs=30)]


def test_start_spotting_two_frames_apart_with_steady_ends_is_not_a_cut() -> None:
    # Un tiers des débuts avancés de deux images par suites de 12 répliques, fins inchangées (Star Wars III, anglais) :
    # les fins démentent chaque saut, un seul segment.
    reference = _track(400)
    lead = 2 * 1001 / 24
    target = _target(reference, lambda c: (c.start_ms - 1_000 - (lead if c.cue_id[1] // 12 % 3 == 1 else 0.0),
                                           c.end_ms - 1_000))
    measurement = measure_subtitle_sync(reference, target, reference_language="eng", target_language="eng")
    assert len(measurement.calibration.segments) == 1 and not measurement.review_junctions
    # Débuts et fins sautent ensemble : vraie coupure de deux images, gardée.
    moved = _target(reference, lambda c: (c.start_ms - 1_000 - (lead if c.cue_id[1] >= 200 else 0.0),
                                          c.end_ms - 1_000 - (lead if c.cue_id[1] >= 200 else 0.0)))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, moved, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=1), pytest.approx(1_000 + lead, abs=1)]


def test_a_short_two_frame_cut_with_noisy_ends_is_kept() -> None:
    # Cinq derniers couples décalés de deux images, fins bruitées : leur dispersion propre empêche le démenti.
    reference = _track(100)
    lead, noise = 2 * 1001 / 24, (-180.0, -80.0, 60.0, 150.0, 240.0)
    target = _target(reference, lambda c: (
        (c.start_ms - 1_000, c.end_ms - 1_000) if c.cue_id[1] < 95
        else (c.start_ms - 1_000 - lead, c.end_ms - 1_000 - lead + noise[c.cue_id[1] - 95])))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=1), pytest.approx(1_000 + lead, abs=1)]


def test_an_end_jump_above_the_jump_floor_is_never_refuted() -> None:
    # Débuts +200 ms, fins +90 ms : les fins sautent au-delà du saut minimal, la coupure reste.
    reference = _track(100)
    target = _target(reference, lambda c: (c.start_ms - 1_000 - (200.0 if c.cue_id[1] >= 60 else 0.0),
                                           c.end_ms - 1_000 - (90.0 if c.cue_id[1] >= 60 else 0.0)))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=1), pytest.approx(1_200, abs=1)]


@pytest.mark.parametrize("detect_cuts", [True, False])
def test_a_drift_on_a_short_track_still_falls_back(detect_cuts) -> None:
    # 30 répliques dérivant de +1 000 à +1 700 ms : la pente est vue même là où les médianes locales la lissent.
    reference = _track(30)
    target = _target(reference, lambda c: (c.start_ms - 1_000 - 700 * c.cue_id[1] / 29,
                                           c.end_ms - 1_000 - 700 * c.cue_id[1] / 29))
    called: list[float] = []
    measurement = measure_subtitle_sync(reference, target, detect_cuts=detect_cuts,
                                        fallback=lambda ratio: called.append(ratio) or (SyncCalibration.linear(0), 0.9))
    assert called and measurement.method == "correlation"


def test_a_terminal_run_off_by_400_ms_still_falls_back() -> None:
    # 24 couples alternant 925 / 1 000 / 1 075 ms puis six à 1 400 ms, segment unique : la suite décalée reste vue.
    reference = _track(30)
    offsets = [(925.0, 1_000.0, 1_075.0)[i % 3] if i < 24 else 1_400.0 for i in range(30)]
    target = _target(reference, lambda c: (c.start_ms - offsets[c.cue_id[1]], c.end_ms - offsets[c.cue_id[1]]))
    called: list[float] = []
    measurement = measure_subtitle_sync(reference, target, detect_cuts=False,
                                        fallback=lambda ratio: called.append(ratio) or (SyncCalibration.linear(0), 0.9))
    assert called and measurement.method == "correlation"


def test_a_terminal_run_after_an_alternating_spotting_still_falls_back() -> None:
    # Débuts et fins alternant 840 / 1 000 / 1 160 ms (bruit anticorrélé), puis six couples à 1 400 ms.
    reference = _track(33)
    offsets = [1_000.0, 1_080.0, 920.0] + [840.0, 1_000.0, 1_160.0] * 8 + [1_400.0] * 6
    target = _target(reference, lambda c: (c.start_ms - offsets[c.cue_id[1]], c.end_ms - offsets[c.cue_id[1]]))
    called: list[float] = []
    measurement = measure_subtitle_sync(reference, target, reference_language="eng", target_language="eng",
                                        fallback=lambda ratio: called.append(ratio) or (SyncCalibration.linear(0), 0.9))
    assert called and measurement.method == "correlation"


@pytest.mark.parametrize("sizes", [(60, 8, 32), (10, 60, 32)])
def test_two_refuted_junctions_do_not_absorb_a_cut_between_their_outer_blocks(sizes) -> None:
    # (début, fin) : (1 000, 1 000), (1 252, 1 042), (1 084, 1 084) : chaque jonction est démentie seule, les blocs
    # extérieurs diffèrent pourtant de deux images sur les débuts et les fins.
    reference = _track(100)
    first, second, _third = sizes
    offsets = [(1_000.0, 1_000.0)] * first + [(1_252.0, 1_042.0)] * second + [(1_084.0, 1_084.0)] * _third
    target = _target(reference, lambda c: (c.start_ms - offsets[c.cue_id[1]][0], c.end_ms - offsets[c.cue_id[1]][1]))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert len(shifts) >= 2 and shifts[-1] == pytest.approx(1_084, abs=1)


def test_neighbour_segments_with_the_same_shift_are_one() -> None:
    # Jonction démentie puis bloc aux fins dispersées de même décalage des débuts : aucune jonction sans saut.
    reference = _track(100)
    offsets = [(1_000.0, 1_000.0)] * 60 + [(1_084.0, 1_000.0)] * 12 + [(1_000.0, 850.0), (1_000.0, 1_150.0)] * 14
    target = _target(reference, lambda c: (c.start_ms - offsets[c.cue_id[1]][0], c.end_ms - offsets[c.cue_id[1]][1]))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=1)]


def _noisy(count: int, seed: int, place) -> tuple[list[SubtitleCue], list[SubtitleCue]]:
    """Paire dont chaque réplique ``i`` reçoit les écarts (début, fin) ``place(i, rng)``."""
    rng = random.Random(seed)
    reference = _track(count)
    offsets = [place(index, rng) for index in range(count)]
    return reference, _target(reference, lambda c: (c.start_ms - offsets[c.cue_id[1]][0],
                                                    c.end_ms - offsets[c.cue_id[1]][1]))


@pytest.mark.parametrize("seed", [1, 2, 6, 8])
def test_a_cut_absorbed_by_independent_spotting_noise_falls_back(seed) -> None:
    # Bruit gaussien σ 180 ms sur débuts et fins, coupure de 450 ms sur les 40 dernières répliques, absorbée par la
    # segmentation (seuil élargi par le bruit) : le décalage unique n'est pas accepté.
    reference, target = _noisy(200, seed, lambda i, rng: tuple(
        1_000 + (450 if i >= 160 else 0) + rng.gauss(0, 180) for _side in range(2)))
    measurement = measure_subtitle_sync(reference, target, reference_language="eng", target_language="eng",
                                        fallback=lambda ratio: (SyncCalibration.linear(0), 0.9))
    shifts = [segment.shift_ms for segment in measurement.calibration.segments]
    assert measurement.method == "correlation" or len(shifts) >= 2


@pytest.mark.parametrize(("cut", "seed"), [(170, 2), (176, 6), (184, 5)])
def test_a_short_final_run_hidden_by_spotting_noise_falls_back(cut, seed) -> None:
    # Même bruit, coupure de 450 ms sur les 16 à 30 dernières répliques : trop peu de couples pour le 90ᵉ centile, et
    # une partie écartée par la bande ; la suite, décalée aux débuts comme aux fins, n'est pas acceptée.
    reference, target = _noisy(200, seed, lambda i, rng: tuple(
        1_000 + (450 if i >= cut else 0) + rng.gauss(0, 180) for _side in range(2)))
    measurement = measure_subtitle_sync(reference, target, reference_language="eng", target_language="eng",
                                        fallback=lambda ratio: (SyncCalibration.linear(0), 0.9))
    assert measurement.method == "correlation" or len(measurement.calibration.segments) >= 2


@pytest.mark.parametrize("seed", range(8))
def test_spotting_noise_alone_keeps_the_text_measurement(seed) -> None:
    # Bruit gaussien σ 180 ms seul, débuts et fins : aucune suite décalée fortuite ne fait replier.
    reference, target = _noisy(400, 1_000 + seed, lambda i, rng: tuple(
        1_600 + rng.gauss(0, 180) for _side in range(2)))
    measurement = measure_subtitle_sync(reference, target, reference_language="eng", target_language="eng",
                                        fallback=lambda ratio: pytest.fail("repli sur du bruit seul"))
    assert [round(segment.shift_ms, -2) for segment in measurement.calibration.segments] == [1_600]


def test_a_two_frame_cut_measured_under_the_floor_is_kept() -> None:
    # Coupure de deux images (fins σ 15 ms) et débuts déplacés de trois images de plus (σ 20 ms), 23,976 i/s : saut
    # des fins mesuré à 78 ms, sous le saut minimal, mais significatif ; la coupure reste.
    frame = 1_001 / 24
    reference, target = _noisy(200, 8, lambda i, rng: (1_000 + (5 * frame if i >= 120 else 0) + rng.gauss(0, 20),
                                                       1_000 + (2 * frame if i >= 120 else 0) + rng.gauss(0, 15)))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert len(shifts) == 2 and shifts[1] - shifts[0] > 4 * frame


def test_a_refuted_junction_leaves_no_residual_junction() -> None:
    # (début, fin) : 60 couples à (1 000, 1 000), 12 à (1 125, 1 000) (débuts qui hésitent), 28 à (1 003, 1 090) : les
    # fins du dernier bloc empêchent de le joindre aux deux premiers, mais ses débuts ne diffèrent que de 3 ms ; aucune
    # jonction pour ce reste.
    reference = _track(100)
    offsets = [(1_000.0, 1_000.0)] * 60 + [(1_125.0, 1_000.0)] * 12 + [(1_003.0, 1_090.0)] * 28
    target = _target(reference, lambda c: (c.start_ms - offsets[c.cue_id[1]][0], c.end_ms - offsets[c.cue_id[1]][1]))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=5)]


@pytest.mark.parametrize("seed", range(10))
def test_a_two_frame_cut_with_noisy_ends_is_kept(seed) -> None:
    # Débuts précis (σ 8 ms) déplacés de quatre images, fins bruitées (σ 90 ms) de deux : des fins qui ne prouvent pas
    # être restées en place ne démentent pas la coupure.
    reference, target = _noisy(100, seed, lambda i, rng: (1_000 + (167 if i >= 68 else 0) + rng.gauss(0, 8),
                                                          1_000 + (84 if i >= 68 else 0) + rng.gauss(0, 90)))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert len(shifts) == 2 and shifts[1] - shifts[0] > 120


@pytest.mark.parametrize("end_jump", [80, 79])
def test_exact_ends_moved_by_two_frames_keep_the_cut(end_jump) -> None:
    # Coupure de deux images à 25 i/s (fins exactes, 80 ms ou presque) et débuts déplacés de trois de plus : des fins
    # qui ont bougé de deux images ne démentent pas la coupure.
    reference, target = _noisy(200, 0, lambda i, rng: (1_000 + (200 if i >= 120 else 0) + rng.gauss(0, 8),
                                                       1_000 + (end_jump if i >= 120 else 0)))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=5), pytest.approx(1_200, abs=5)]


@pytest.mark.parametrize("lengthening", [60, 125])
def test_lengthened_cues_are_not_a_cut(lengthening) -> None:
    # 20 répliques avancées de 125 ms aux débuts et retardées aux fins (durée allongée) : les fins s'éloignent de la
    # coupure au lieu de la suivre, et reviennent ensuite ; un seul segment.
    reference, target = _noisy(200, 1, lambda i, rng: (
        1_000 + (125 if 60 <= i < 80 else 0) + rng.gauss(0, 8),
        1_000 - (lengthening if 60 <= i < 80 else 0) + rng.gauss(0, 12)))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=5)]


def test_a_slow_drift_hidden_by_spotting_noise_falls_back() -> None:
    # Dérive de 0,1 % (24 ↔ 23,976 i/s sans conversion) sous un bruit de 110 ms : le décalage unique se tromperait de
    # ±290 ms aux extrémités ; la dérive significative compte entière.
    reference = _track(110)
    reference, target = _noisy(110, 7, lambda i, rng: tuple(
        1_000 + 0.001 * (reference[i].start_ms - 5_000) + rng.gauss(0, 110) for _side in range(2)))
    measurement = measure_subtitle_sync(reference, target, reference_language="eng", target_language="eng",
                                        fallback=lambda ratio: (SyncCalibration.linear(0), 0.9))
    assert measurement.method == "correlation"


def test_majority_shortened_cues_keep_the_following_cut() -> None:
    # 100 répliques raccourcies (débuts +160, fins −160 ms, centres en place) entre 30 et 20 répliques exactes, puis une
    # vraie coupure de 160 ms : le segment joint se mesure par ses centres, ses débuts majoritaires ne l'absorbent pas.
    offsets = [(1_000, 1_000)] * 30 + [(1_160, 840)] * 100 + [(1_000, 1_000)] * 20 + [(1_160, 1_160)] * 50
    reference, target = _noisy(200, 1, lambda i, rng: tuple(value + rng.gauss(0, 8) for value in offsets[i]))
    measurement = measure_subtitle_sync(reference, target, reference_language="eng", target_language="eng")
    assert [segment.shift_ms for segment in measurement.calibration.segments] == [
        pytest.approx(1_000, abs=5), pytest.approx(1_160, abs=5)]


def test_hesitating_starts_take_the_offset_of_the_ends() -> None:
    # Blocs de 20 répliques dont deux sur trois ont des débuts deux images plus tôt, fins toujours en place (repérage
    # propre à une édition), puis cinq répliques du même motif aux fins bruitées : le décalage est celui des fins, sans
    # jonction pour la dernière suite.
    jitter = (-30.0, 25.0, 0.0, -20.0, 30.0)
    offsets = [(1_083.0 if (i // 20) % 3 else 1_000.0, 1_000.0) for i in range(180)] + [
        (1_083.0, 1_000.0 + value) for value in jitter]
    reference = _track(len(offsets))
    target = _target(reference, lambda c: (c.start_ms - offsets[c.cue_id[1]][0], c.end_ms - offsets[c.cue_id[1]][1]))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=5)]


def test_two_proven_refutations_do_not_absorb_an_outer_cut() -> None:
    # (début, fin) : (1 000, 1 000), (1 250, 1 030), (1 060, 1 060) : chaque jonction est démentie (fins à moins d'une
    # image, loin des débuts), les blocs extérieurs diffèrent pourtant de 60 ms aux débuts comme aux fins.
    offsets = [(1_000.0, 1_000.0)] * 40 + [(1_250.0, 1_030.0)] * 20 + [(1_060.0, 1_060.0)] * 40
    reference = _track(100)
    target = _target(reference, lambda c: (c.start_ms - offsets[c.cue_id[1]][0], c.end_ms - offsets[c.cue_id[1]][1]))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=1), pytest.approx(1_060, abs=1)]


def test_a_five_pair_terminal_run_hidden_by_noise_falls_back() -> None:
    # Cinq dernières répliques à +400 ms sous σ 120 ms (débuts et fins) : une fenêtre de huit couples la dilue, la suite
    # terminale de la taille d'un segment n'est pas acceptée.
    reference, target = _noisy(45, 5, lambda i, rng: tuple(
        1_000 + (400 if i >= 40 else 0) + rng.gauss(0, 120) for _side in range(2)))
    measurement = measure_subtitle_sync(reference, target, reference_language="eng", target_language="eng",
                                        fallback=lambda ratio: (SyncCalibration.linear(0), 0.9))
    assert measurement.method == "correlation" or len(measurement.calibration.segments) >= 2


def test_a_slow_drift_seen_by_the_cue_centers_falls_back() -> None:
    # Dérive de 0,1 % sous σ 120 ms indépendants aux débuts et aux fins : à peine visible aux débuts, significative sur
    # les centres des répliques, moins bruités.
    reference = _track(120)
    reference, target = _noisy(120, 5, lambda i, rng: tuple(
        1_000 + 0.001 * (reference[i].start_ms - 5_000) + rng.gauss(0, 120) for _side in range(2)))
    measurement = measure_subtitle_sync(reference, target, reference_language="eng", target_language="eng",
                                        fallback=lambda ratio: (SyncCalibration.linear(0), 0.9))
    assert measurement.method == "correlation"


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_a_cut_after_changed_durations_keeps_its_sign(seed) -> None:
    # (début, fin) : 30 couples à (1 000, 1 000), 100 à (1 250, 750), 70 à (1 125, 625), σ 8 ms. La durée change sans
    # déplacer les répliques (débuts et fins en sens contraires), puis débuts et fins reculent ensemble de 125 ms :
    # la coupure est mesurée depuis le repère établi, 1 000 − 125, jamais dans le sens inverse.
    offsets = [(1_000, 1_000)] * 30 + [(1_250, 750)] * 100 + [(1_125, 625)] * 70
    reference, target = _noisy(200, seed, lambda i, rng: tuple(value + rng.gauss(0, 8) for value in offsets[i]))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=6), pytest.approx(875, abs=6)]


def test_five_shifted_starts_do_not_move_prolonged_cues() -> None:
    # 115 couples à (1 000, 700) : fins prolongées de 300 ms, débuts en place ; cinq débuts de plus à +125 ms en bout de
    # piste, fins inchangées. Le niveau du segment joint reste celui des débuts confirmé par les fins stables.
    offsets = [(1_000, 700)] * 115 + [(1_125, 700)] * 5
    reference, target = _noisy(120, 1, lambda i, rng: tuple(value + rng.gauss(0, 8) for value in offsets[i]))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=6)]


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_a_cut_before_changed_durations_is_set_from_the_later_cues(seed) -> None:
    # Miroir du précédent : (1 125, 625) × 70, (1 250, 750) × 30, (1 000, 1 000) × 100. Les répliques du début, toutes
    # raccourcies, n'établissent aucun repère ; la coupure est recalée depuis la fin, où débuts et fins concordent.
    offsets = [(1_125, 625)] * 70 + [(1_250, 750)] * 30 + [(1_000, 1_000)] * 100
    reference, target = _noisy(200, seed, lambda i, rng: tuple(value + rng.gauss(0, 8) for value in offsets[i]))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(875, abs=6), pytest.approx(1_000, abs=6)]


def test_opposite_start_and_end_jumps_are_not_a_common_cut() -> None:
    # Débuts +125 ms à la seconde jonction, fins éparses de médiane −100 ms : rien ne prouve un déplacement commun, le
    # dernier segment garde ses débuts exacts.
    offsets = [(1_000, 1_000)] * 60 + [(1_125, 1_000)] * 12 + [(1_250, 1_000 + d) for d in (-300, -200, -100, 550, 675)]
    reference = _track(77)
    target = _target(reference, lambda c: (c.start_ms - offsets[c.cue_id[1]][0], c.end_ms - offsets[c.cue_id[1]][1]))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=1), pytest.approx(1_250, abs=1)]


def test_neighbour_segments_of_equal_offset_are_merged() -> None:
    # (1 000, 1 000) × 30, (1 250, 1 000) × 100, (1 000, 1 100) × 50 : repères différents de part et d'autre, même
    # décalage final ; aucune jonction.
    offsets = [(1_000, 1_000)] * 30 + [(1_250, 1_000)] * 100 + [(1_000, 1_100)] * 50
    reference = _track(180)
    target = _target(reference, lambda c: (c.start_ms - offsets[c.cue_id[1]][0], c.end_ms - offsets[c.cue_id[1]][1]))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=1)]


@pytest.mark.parametrize("later", [(750, 1_250), (1_125, 875)])
def test_durations_changed_both_ways_keep_the_cue_centers(later) -> None:
    # (1 250, 750) × 80 puis ``later`` × 40 : aucun bloc ne garde ses durées, les centres restent à 1 000 ms d'un bloc à
    # l'autre ; ils fixent le décalage, pas les débuts majoritaires.
    offsets = [(1_250, 750)] * 80 + [later] * 40
    reference, target = _noisy(120, 1, lambda i, rng: tuple(value + rng.gauss(0, 8) for value in offsets[i]))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=6)]


def test_a_cut_after_centered_duration_changes_is_kept() -> None:
    # (875, 1 125) × 80, (1 250, 750) × 40 : centres à 1 000 ms ; puis (875, 875) × 40 : coupure réelle de −125 ms,
    # jamais fusionnée avec le segment qui précède.
    offsets = [(875, 1_125)] * 80 + [(1_250, 750)] * 40 + [(875, 875)] * 40
    reference, target = _noisy(160, 1, lambda i, rng: tuple(value + rng.gauss(0, 8) for value in offsets[i]))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=6), pytest.approx(875, abs=6)]


@pytest.mark.parametrize("sigma", [0, 8])
def test_a_common_cut_between_approximate_confirmations_is_kept(sigma) -> None:
    # Fins à 1 000 puis 1 100 ms, débuts à 35 et −35 ms d'elles sur un bloc de chaque côté : la coupure commune de
    # 100 ms (débuts et fins) n'est ni rapprochée ni fusionnée.
    offsets = [(1_035, 1_000)] * 40 + [(1_250, 1_000)] * 80 + [(1_350, 1_100)] * 80 + [(1_065, 1_100)] * 40
    reference, target = _noisy(240, 1, lambda i, rng: tuple(value + rng.gauss(0, sigma) for value in offsets[i]))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=6), pytest.approx(1_100, abs=6)]


@pytest.mark.parametrize("sigma", [0, 8])
def test_starts_wavering_around_steady_ends_keep_the_ends(sigma) -> None:
    # Débuts de part et d'autre de fins fixes (1 125 / 875 autour de 1 000, 1 000 / 1 250 autour de 1 125) : les fins
    # fixent le décalage de chaque segment, la coupure commune de 125 ms reste.
    offsets = [(1_125, 1_000)] * 80 + [(875, 1_000)] * 40 + [(1_000, 1_125)] * 40 + [(1_250, 1_125)] * 80
    reference, target = _noisy(240, 1, lambda i, rng: tuple(value + rng.gauss(0, sigma) for value in offsets[i]))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=6), pytest.approx(1_125, abs=6)]


def test_a_final_run_confirmed_by_noisier_ends_falls_back() -> None:
    # Suite terminale de 24 répliques à +450 ms, débuts σ 180 ms, fins σ 300 ms : décelée aux débuts, confirmée par les
    # fins sans qu'elles la prouvent seules ; le décalage unique n'est pas accepté.
    reference, target = _noisy(200, 6, lambda i, rng: tuple(
        1_000 + (450 if i >= 176 else 0) + rng.gauss(0, sigma) for sigma in (180, 300)))
    measurement = measure_subtitle_sync(reference, target, reference_language="eng", target_language="eng",
                                        fallback=lambda ratio: (SyncCalibration.linear(0), 0.9))
    assert measurement.method == "correlation" or len(measurement.calibration.segments) >= 2


@pytest.mark.parametrize("seed", range(4))
def test_precise_ends_keep_a_cut_with_noisy_starts(seed) -> None:
    # Coupure de 125 ms (fins précises, σ 15 ms) et repérage des débuts déplacé de 175 ms de plus (σ 65 ms) : le seuil
    # élargi par le bruit des débuts ne fait pas passer ces fins pour stables.
    reference, target = _noisy(200, seed, lambda i, rng: (1_000 + (300 if i >= 120 else 0) + rng.gauss(0, 65),
                                                          1_000 + (125 if i >= 120 else 0) + rng.gauss(0, 15)))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert len(shifts) == 2 and shifts[1] - shifts[0] > 250


def test_a_chance_slope_on_a_five_pair_segment_is_not_a_drift() -> None:
    # 95 couples exacts, puis cinq à ≈ 3 000 ms bruités (σ 180 ms) : leur pente fortuite reste dans son incertitude.
    reference, target = _noisy(100, 212, lambda i, rng: (1_000.0, 1_000.0) if i < 95 else (
        3_000 + rng.gauss(0, 180), 3_000 + rng.gauss(0, 180)))
    measurement = measure_subtitle_sync(reference, target, reference_language="eng", target_language="eng",
                                        fallback=lambda ratio: pytest.fail("repli sur une mesure juste"))
    assert [round(segment.shift_ms, -2) for segment in measurement.calibration.segments] == [1_000, 3_000]


def test_a_cut_after_a_refuted_junction_is_kept() -> None:
    # (début, fin) : 60 couples à (1 000, 1 000), 12 à (1 084, 1 000), 28 à (930, 846). La première jonction est
    # démentie par les fins, la seconde (−154 ms sur les débuts et les fins) reste malgré la fusion des deux premiers,
    # mesurée sur le repère resté en place avant elle (les fins) : 1 000 − 154.
    reference = _track(100)

    def place(cue):
        start, end = (1_000.0, 1_000.0) if cue.cue_id[1] < 60 else (1_084.0, 1_000.0) if cue.cue_id[1] < 72 \
            else (930.0, 846.0)
        return cue.start_ms - start, cue.end_ms - end

    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, _target(reference, place), reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=1), pytest.approx(846, abs=1)]


def test_quantized_small_side_ends_do_not_refute_a_cut() -> None:
    # 95 couples à 1 000 ms, puis cinq débuts à 1 084 ms dont les fins valent 1 252, 1 040 × 3, 916 ms : trois fins
    # égales n'annulent pas la dispersion des deux autres, la coupure reste.
    reference = _track(100)
    ends = (1_252.0, 1_040.0, 1_040.0, 1_040.0, 916.0)
    target = _target(reference, lambda c: (
        (c.start_ms - 1_000, c.end_ms - 1_000) if c.cue_id[1] < 95
        else (c.start_ms - 1_084, c.end_ms - ends[c.cue_id[1] - 95])))
    shifts = [segment.shift_ms for segment in measure_subtitle_sync(
        reference, target, reference_language="eng", target_language="eng").calibration.segments]
    assert shifts == [pytest.approx(1_000, abs=1), pytest.approx(1_084, abs=1)]


def test_historic_fallback_is_not_called_beyond_the_bounded_memory() -> None:
    reference = [_cue(i * 5_000_000.0, i * 5_000_000.0 + 2_000, f"Carton numéro {i} unique", cue_id=("r", i))
                 for i in range(40)]
    target = [_cue(c.start_ms + 300, c.end_ms + 300, "x", cue_id=("t", i)) for i, c in enumerate(reference)]
    measurement = measure_subtitle_sync(reference, target, reference_language="fre", target_language="fre",
                                        fallback=lambda ratio: pytest.fail("ancien scan au-delà de la mémoire bornée"))
    assert FALLBACK_TOO_LONG_WARNING in measurement.warnings


def test_short_forced_cues_pair_against_a_full_reference() -> None:
    reference = _track(300)
    forced = [SubtitleCue(c.start_ms + 120, c.end_ms + 120, c.plain, cue_id=("f", i), plain=c.plain, forced=True)
              for i, c in enumerate(reference) if i % 15 == 0]
    measurement = measure_subtitle_sync(reference, forced)
    assert measurement.calibration.segments[0].shift_ms == -120.0
    assert len(measurement.pairs) == len(forced)


def test_cancellation_is_checked_inside_the_long_loops(monkeypatch) -> None:
    reference = _track(400)
    target = _target(reference, lambda c: (c.start_ms + 10, c.end_ms + 10))
    seen: list[str] = []
    real = match_mod._best_chain

    def watched(edges, count, cancel):
        seen.append("chain")
        return real(edges, count, cancel)

    monkeypatch.setattr(match_mod, "_best_chain", watched)
    calls = {"n": 0}

    def cancel() -> bool:
        calls["n"] += 1
        return bool(seen)  # annulation demandée dès la première programmation dynamique

    with pytest.raises(SubtitleSyncError, match="annulée"):
        measure_subtitle_sync(reference, target, cancel=cancel)


# ── Seconde relecture du lot A2 ─────────────────────────────────────────────────────────────────────────────────
def test_restored_target_cue_does_not_hide_a_new_reference_loss() -> None:
    # La seconde jonction rétablit 12–13 s de la cible mais crée un silence de 10 à 11 s sur une réplique de
    # référence : les pertes se comparent réplique par réplique, jamais en durées cumulées.
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, -5_000), SyncSegment(11_000, 0)))
    reference = [_cue(10_000, 11_000, "réf")]
    target = [_cue(12_000, 13_000)]
    assert not junction_touch(calibration, reference, target, 2, {0}, {0}).safe


def test_split_cue_trimmed_at_the_start_is_still_reported() -> None:
    calibration = SyncCalibration((SyncSegment(0, -5_000), SyncSegment(10_000, -1_000)))
    target = [_cue(4_000, 12_000)]  # rognée au départ (−5 s), puis scindée par la jonction à 10 s
    assert not junction_touch(calibration, [], target, 1, set(), {0}).safe


def test_rounded_junction_candidates_never_duplicate_the_previous_start() -> None:
    guard = match_mod._Cancel(None)

    def calibration_of(segments, confidence=1.0):
        return SyncCalibration(tuple(segments), confidence=confidence)

    segment, _touch = match_mod._place_junction([SyncSegment(0, 0), SyncSegment(10, 500)], 900.0, (10.0001, 20.0),
                                                calibration_of, [], [], set(), set(), 1.0, guard)
    assert segment.start_ms > 10


def test_short_texts_keep_their_character_similarity() -> None:
    assert match_mod.text_similarity("merci", "emrci") >= 0.5


def test_repeated_card_at_zero_ten_and_one_hundred_twenty_seconds_is_not_an_anchor() -> None:
    guard = match_mod._Cancel(None)
    items = match_mod._items([_cue(start, start + 2_000, "Vingt ans plus tard") for start in (0, 10_000, 120_000)],
                             guard)
    assert match_mod._text_anchor_pairs(items, items, guard) == []


def test_group_in_a_dense_band_is_still_considered() -> None:
    guard = match_mod._Cancel(None)
    ref = match_mod._items([_cue(74_000, 79_000, "Oui je viens avec toi ce soir")], guard)
    cues = [_cue(1_000 + i * 2_000, 1_800 + i * 2_000, f"Mot {i}") for i in range(47)]
    cues[37] = _cue(75_000, 75_800, "Oui")
    cues[38] = _cue(76_000, 79_000, "je viens avec toi ce soir")
    target = match_mod._items(cues, guard)
    edges = match_mod._Aligner(ref, target, True, guard, 1.0).edges([(0.0, 45_000.0)])
    assert any(edge.kind == "group" and (edge.j0, edge.j1) == (37, 38) for edge in edges)


def test_three_successive_forty_second_ruptures_are_all_reanchored() -> None:
    reference = _track(800)
    for i in range(200, 800):
        cue = reference[i]
        short = f"{random.Random(i).choice(['Oui', 'Non', 'Ah', 'Bon', 'Va'])} {i}"
        reference[i] = _cue(cue.start_ms, cue.end_ms, short, cue_id=cue.cue_id)
    cuts = [reference[index].start_ms - 50 for index in (200, 400, 600)]

    def place(c):
        shift = -40_000.0 * sum(1 for cut in cuts if c.start_ms >= cut)
        return c.start_ms + shift, c.end_ms + shift

    shifts = [segment.shift_ms for segment in measure_subtitle_sync(reference, _target(reference, place))
              .calibration.segments]
    assert shifts[0] == 0.0 and shifts[-1] == 120_000.0 and {40_000.0, 80_000.0} <= set(shifts)


def test_memory_guard_uses_the_converted_target_times() -> None:
    pal = manual_cadence_choices()[0]
    reference = [_cue(i * 1_000_000.0, i * 1_000_000.0 + 2_000, f"Réplique numéro {i}", cue_id=("r", i))
                 for i in range(5)]
    # Brut sous le plafond (≈ 46,6 h), au-delà après conversion PAL → cinéma.
    target = [_cue(162_000_000.0, 162_002_000.0, "x", cue_id=("t", 0))]
    measurement = measure_subtitle_sync(reference, target, cadence=CadenceOptions(explicit=pal),
                                        reference_language="fre", target_language="fre",
                                        fallback=lambda ratio: pytest.fail("ancien scan au-delà de la mémoire bornée"))
    assert FALLBACK_TOO_LONG_WARNING in measurement.warnings


def test_fully_removed_target_cue_publishes_no_pair() -> None:
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, -5_000)))
    guard = match_mod._Cancel(None)
    reference = match_mod._items([_cue(11_000, 12_000, "réf")], guard)
    target = match_mod._items([_cue(11_000, 12_000, "réf")], guard)  # source 11–12 s : retirée par le saut
    edge = match_mod._Edge(0, 0, 0, 0, 1.0, "text")
    assert match_mod._cue_pair(reference, target, edge, calibration) is None


# ── Troisième relecture du lot A2 ───────────────────────────────────────────────────────────────────────────────
def test_a_second_split_of_the_same_cue_is_a_new_loss() -> None:
    calibration = SyncCalibration((SyncSegment(0, 0), SyncSegment(10_000, 1_000), SyncSegment(14_000, 2_000)))
    target = [_cue(8_000, 18_000)]  # déjà scindée à 10 s, scindée de nouveau à 14 s
    assert not junction_touch(calibration, [], target, 2, set(), {0}).safe


def test_cadence_family_uses_the_common_duration_not_the_last_timestamp() -> None:
    pal = manual_cadence_choices()[0]
    ratio = pal.time_stretch_ratio
    reference = _track(500, start=3_000_000.0)  # mêmes 35 min communes, origine avancée de 50 min
    target = _target(reference, lambda c: ((c.start_ms - 500) / ratio, (c.end_ms - 500) / ratio))
    assert measure_subtitle_sync(reference, target).cadence == pal


def test_junction_search_keeps_positions_next_to_the_gap_bounds() -> None:
    guard = match_mod._Cancel(None)
    # Silence de 300 ms : seule la fenêtre 11,25–11,40 s l'accueille sans toucher une réplique de référence (les
    # suivantes ne laissent que 100 ms entre elles) ; des centaines de positions candidates au-delà.
    reference = [_cue(9_000, 11_250)] + [_cue(11_700 + i * 400, 12_000 + i * 400, f"r{i}") for i in range(120)]
    target = [_cue(8_000, 11_000)] + [_cue(12_000 + i * 300, 12_200 + i * 300) for i in range(150)]

    def calibration_of(segments, confidence=1.0):
        return SyncCalibration(tuple(segments), confidence=confidence)

    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], 300.0, (11_000.0, 60_000.0), calibration_of,
                                               reference, target, set(), set(), 1.0, guard)
    assert touch.safe and 11_250 <= segment.start_ms <= 11_400


def test_exact_merge_is_found_whatever_the_single_candidates_ranking() -> None:
    guard = match_mod._Cancel(None)
    ref = match_mod._items([_cue(74_000, 79_000, "Oui je viens avec toi ce soir")], guard)
    cues = [_cue(1_000 + i * 2_000, 1_800 + i * 2_000, f"Je viens avec toi {i}") for i in range(47)]
    cues[37] = _cue(75_000, 75_800, "Oui")
    cues[38] = _cue(76_000, 79_000, "je viens avec toi ce soir")
    target = match_mod._items(cues, guard)
    edges = match_mod._Aligner(ref, target, True, guard, 1.0).edges([(0.0, 45_000.0)])
    assert any(edge.kind == "group" and (edge.j0, edge.j1) == (37, 38) for edge in edges)


def test_memory_guard_sees_an_overlapping_long_cue() -> None:
    pal = manual_cadence_choices()[0]
    reference = [_cue(i * 1_000_000.0, i * 1_000_000.0 + 2_000, f"Réplique numéro {i}", cue_id=("r", i))
                 for i in range(5)]
    # Dernière par début : finit tôt ; la longue réplique qui la chevauche finit au-delà du plafond une fois convertie.
    target = [_cue(150_000_000.0, 162_000_000.0, "x", cue_id=("t", 0)),
              _cue(150_000_100.0, 150_002_000.0, "y", cue_id=("t", 1))]
    measurement = measure_subtitle_sync(reference, target, cadence=CadenceOptions(explicit=pal),
                                        reference_language="fre", target_language="fre",
                                        fallback=lambda ratio: pytest.fail("ancien scan au-delà de la mémoire bornée"))
    assert FALLBACK_TOO_LONG_WARNING in measurement.warnings


# ── Quatrième relecture du lot A2 ───────────────────────────────────────────────────────────────────────────────
def test_short_excerpt_keeps_pal_when_its_score_is_clearly_better() -> None:
    pal = manual_cadence_choices()[0]
    ratio = pal.time_stretch_ratio
    reference = [_cue(1_000 + i * 4_500, 3_000 + i * 4_500, f"Réplique numéro {i} du court extrait", cue_id=("r", i))
                 for i in range(20)]  # ≈ 90 s : rapport 1 et PAL divergent de moins de 4 s
    target = _target(reference, lambda c: (c.start_ms / ratio, c.end_ms / ratio))
    measurement = measure_subtitle_sync(reference, target)
    assert measurement.cadence == pal and len(measurement.pairs) == 20


def test_junction_search_is_exhaustive_even_with_dense_bounds_at_both_ends() -> None:
    guard = match_mod._Cancel(None)
    # Bornes denses aux deux extrémités ; seule position sûre vers 19,5 s, au milieu d'un intervalle de 40 s.
    reference = ([_cue(10_000 + i * 400, 10_300 + i * 400, f"a{i}") for i in range(23)]
                 + [_cue(19_700 + i * 400, 20_000 + i * 400, f"b{i}") for i in range(75)])
    target = [_cue(8_000, 10_000)] + [_cue(50_000 + i * 300, 50_200 + i * 300) for i in range(50)]

    def calibration_of(segments, confidence=1.0):
        return SyncCalibration(tuple(segments), confidence=confidence)

    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], 300.0, (10_000.0, 50_000.0), calibration_of,
                                               reference, target, set(), set(), 1.0, guard)
    assert touch.safe and 19_200 <= segment.start_ms <= 19_400


def test_merge_with_misspelled_halves_is_kept() -> None:
    guard = match_mod._Cancel(None)
    ref = match_mod._items([_cue(1_000, 4_000, "Viens vite avec moi")], guard)
    target = match_mod._items([_cue(1_000, 2_200, "Vien vit"), _cue(2_400, 4_000, "Avc moy")], guard)
    edges = match_mod._Aligner(ref, target, True, guard, 1.0).edges([(0.0, 2_000.0)])
    assert any(edge.kind == "group" and (edge.j0, edge.j1) == (0, 1) for edge in edges)


# ── Cinquième relecture du lot A2 ───────────────────────────────────────────────────────────────────────────────
def test_successive_cuts_report_a_cue_removed_beyond_the_nominal_jump() -> None:
    guard = match_mod._Cancel(None)

    def calibration_of(segments, confidence=1.0):
        return SyncCalibration(tuple(segments), confidence=confidence)

    # (0, 0), (10 s, −5 s) puis jonction à 12 s vers −6 s : la sortie reprend à 10 s, source 12–16 s retirée
    # (4 s, bien au-delà du saut nominal d'1 s) ; la réplique 15,2–16,0 s disparaît.
    target = [_cue(2_000, 3_000), _cue(15_200, 16_000), _cue(20_000, 21_000)]
    segment, touch = match_mod._place_junction([SyncSegment(0, 0), SyncSegment(10_000, -5_000)], -6_000.0,
                                               (12_000.0, 12_000.5), calibration_of, [], target, set(), {0, 1, 2},
                                               1.0, guard)
    assert not touch.safe and touch.matched_ms >= 800.0


def test_ratio_choice_rules() -> None:
    result = match_mod._RatioResult
    pal, film, ntsc = manual_cadence_choices()[0], manual_cadence_choices()[1], manual_cadence_choices()[2]
    unit = result(None, 1.0, 96.0, [], [], False)
    near_unit = result(pal, 1.001, 100.0, [], [], False)  # même famille que 1 sur 10 min
    rival = result(ntsc, ntsc.time_stretch_ratio, 94.0, [], [], False)
    # Meilleur dans la famille du rapport 1, famille rivale à moins de 20 % : rapport 1 (marge entre familles d'abord).
    chosen, provenance, _w = match_mod._choose_ratio([near_unit, unit, rival], CadenceOptions(), 600_000.0)
    assert chosen is unit and provenance == "none"
    # Famille rivale nettement battue : le meilleur score de la famille tranche.
    rival_low = result(ntsc, ntsc.time_stretch_ratio, 40.0, [], [], False)
    chosen, _p, _w = match_mod._choose_ratio([near_unit, unit, rival_low], CadenceOptions(), 600_000.0)
    assert chosen is near_unit
    # Écart cumulé d'exactement deux bandes (4 s) : familles distinctes.
    exact = result(film, 1.0 + 4_000.0 / 100_000.0, 100.0, [], [], False)
    chosen, _p, _w = match_mod._choose_ratio([exact, result(None, 1.0, 99.0, [], [], False)], CadenceOptions(),
                                             100_000.0)
    assert chosen.ratio == 1.0  # familles distinctes à moins de 20 % : rapport 1


def test_dense_overlaps_stay_within_the_budget() -> None:
    rng = random.Random(9)
    reference, t = [], 5_000.0
    for i in range(1500):
        text = " ".join(rng.sample(WORDS, rng.randint(3, 8))).capitalize() + "."
        reference.append(_cue(t, t + rng.uniform(4_000, 9_000), text, cue_id=("r", i)))  # chevauchements denses
        t += rng.uniform(500, 2_500)
    cut = reference[750].start_ms - 10
    target = _target(reference, lambda c: (c.start_ms, c.end_ms) if c.start_ms < cut
                     else (c.start_ms - 1_500, c.end_ms - 1_500))
    measure_subtitle_sync(reference[:50], target[:50])
    started = time.perf_counter()
    measurement = measure_subtitle_sync(reference, target)
    assert time.perf_counter() - started < budget_s(1.0)
    assert [segment.shift_ms for segment in measurement.calibration.segments] == [0.0, 1500.0]


# ── Sixième relecture du lot A2 ─────────────────────────────────────────────────────────────────────────────────
def _calibration_of(segments, confidence=1.0):
    return SyncCalibration(tuple(segments), confidence=confidence)


def test_safe_position_after_a_cut_is_judged_on_the_real_output_state() -> None:
    guard = match_mod._Cancel(None)
    # (0, 0), (10 s, −5 s) : la sortie reprend à 10 s. Jonction vers +2 s : avant 15 s, le segment précédent est
    # entièrement recouvert, le silence réel commence à 10 s (le silence nominal, dès p − 5 s, touchait 8–9 s).
    reference = [_cue(8_000, 9_000), _cue(14_500, 15_500), _cue(18_000, 19_000), _cue(21_000, 23_000)]
    target = [_cue(2_000, 3_000), _cue(16_000, 20_401)]
    segment, touch = match_mod._place_junction([SyncSegment(0, 0), SyncSegment(10_000, -5_000)], 2_000.0,
                                               (12_000.0, 20_000.0), _calibration_of, reference, target,
                                               {0, 1, 2, 3}, {0, 1}, 1.0, guard)
    assert touch.safe and segment.start_ms <= 12_500.0
    calibration = _calibration_of([SyncSegment(0, 0), SyncSegment(10_000, -5_000), segment])
    assert junction_touch(calibration, reference, target, 2, {0, 1, 2, 3}, {0, 1}).safe


def test_least_touching_junction_is_found_far_from_the_center() -> None:
    guard = match_mod._Cancel(None)
    # Répliques cibles à cheval sur toute position ; seule une réplique de 100 ms, près du bord, est la moins coûteuse.
    target = [_cue(9_000 + 1_000 * i, 10_100 + 1_000 * i) for i in range(96)]
    target += [_cue(105_050, 105_150), _cue(105_140, 106_100)]
    target += [_cue(106_000 + 1_000 * i, 107_100 + 1_000 * i) for i in range(10)]
    matched = set(range(len(target)))
    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], 300.0, (10_000.0, 110_000.0), _calibration_of,
                                               [], target, set(), matched, 1.0, guard)
    assert 105_100 <= segment.start_ms < 105_140 and touch.matched_ms == pytest.approx(100.0)


def test_successive_junction_in_dense_overlaps_stays_within_the_budget() -> None:
    guard = match_mod._Cancel(None)
    rng = random.Random(4)

    def dense(seed_offset: float) -> list[SubtitleCue]:
        cues, t = [], seed_offset
        for _ in range(1500):
            cues.append(_cue(t, t + rng.uniform(4_000, 9_000)))
            t += rng.uniform(500, 2_500)
        return cues

    reference, target = dense(5_000.0), dense(5_000.0)
    segments = [SyncSegment(0, 0), SyncSegment(300_000, -20_000)]
    started = time.perf_counter()
    segment, touch = match_mod._place_junction(segments, -25_000.0, (320_000.0, 2_000_000.0), _calibration_of,
                                               reference, target, set(range(1500)), set(range(1500)), 1.0, guard)
    assert time.perf_counter() - started < budget_s(1.0)
    calibration = _calibration_of([*segments, segment])
    exact = junction_touch(calibration, reference, target, 2, set(range(1500)), set(range(1500)))
    assert (exact.matched_ms, exact.unmatched_ms) == pytest.approx((touch.matched_ms, touch.unmatched_ms))


@pytest.mark.parametrize("seed", range(40))
@pytest.mark.parametrize("covered", [False, True])
def test_junction_placement_matches_an_exhaustive_search(seed, covered) -> None:
    guard = match_mod._Cancel(None)
    rng = random.Random(seed)

    def cues(count: int) -> list[SubtitleCue]:
        out = []
        for _ in range(count):
            start = rng.uniform(0, 40_000)
            out.append(_cue(start, start + rng.uniform(300, 4_000)))
        return sorted(out, key=lambda cue: cue.start_ms)

    reference, target = cues(rng.randint(4, 14)), cues(rng.randint(4, 14))
    matched_ref = {i for i in range(len(reference)) if rng.random() < 0.6}
    matched_tgt = {i for i in range(len(target)) if rng.random() < 0.6}
    ratio = rng.choice([1.0, 25 / 23.976])
    first = rng.uniform(5_000, 12_000)
    segments = [SyncSegment(0, rng.choice([0.0, 400.0])), SyncSegment(round(first, 3), rng.uniform(-6_000, 6_000))]
    if covered:  # saut négatif marqué avant : la jonction suivante peut tomber dans un segment recouvert
        segments[-1] = SyncSegment(segments[-1].start_ms, segments[0].shift_ms - rng.uniform(3_000, 9_000))
    shift = segments[-1].shift_ms + rng.choice([-1, 1]) * rng.uniform(200, 7_000)
    gap = (first + rng.uniform(500, 3_000), first + rng.uniform(8_000, 20_000))
    cadence = None if ratio == 1.0 else manual_cadence_choices()[0]
    if cadence is not None:
        ratio = cadence.time_stretch_ratio

    def calibration_of(segs, confidence=1.0):
        return SyncCalibration(tuple(segs), confidence=confidence, cadence_mismatch=cadence)

    segment, touch = match_mod._place_junction(segments, shift, gap, calibration_of, reference, target, matched_ref,
                                               matched_tgt, ratio, guard)
    exact = junction_touch(calibration_of([*segments, segment]), reference, target, 2, matched_ref, matched_tgt)
    assert (exact.matched_ms, exact.unmatched_ms) == pytest.approx((touch.matched_ms, touch.unmatched_ms))
    removed = max(0.0, segments[-1].shift_ms - shift) / ratio
    grid = [gap[0] - removed + step * 5.0 for step in range(int((gap[1] - gap[0] + removed) / 5.0) + 1)]
    touches = [junction_touch(calibration_of([*segments, SyncSegment(round(p, 3), shift)]), reference, target, 2,
                              matched_ref, matched_tgt) for p in grid if p > segments[-1].start_ms]
    if any(item.safe for item in touches):
        assert touch.safe
    else:
        assert touch.matched_ms <= min(item.matched_ms for item in touches) + 5.0


# ── Septième relecture du lot A2 ────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("extra", ["none", "silence_refs", "rounded_refs"])
def test_split_after_a_fully_covered_segment_is_never_chosen(extra) -> None:
    guard = match_mod._Cancel(None)
    # (0, 0), (10 s, −5 s) puis −1 s : avant 15 s le segment précédent est recouvert ; à 12 s la cible 9–13 s
    # serait scindée (morceau 9–10 s puis reprise à 11 s), à 13 s rien n'est touché.
    reference: list[SubtitleCue] = []
    if extra == "silence_refs":
        reference = [_cue(10_000, 16_000)] + [_cue(11_100 + 100 * i, 11_110 + 100 * i) for i in range(8)]
    elif extra == "rounded_refs":
        reference = [_cue(11_100.0003 + 100 * i, 11_110.0003 + 100 * i) for i in range(3)]
    target = [_cue(9_000, 13_000)]
    segments = [SyncSegment(0, 0), SyncSegment(10_000, -5_000)]
    segment, touch = match_mod._place_junction(segments, -1_000.0, (12_000.0, 14_000.0), _calibration_of,
                                               reference, target, set(), {0}, 1.0, guard)
    exact = junction_touch(_calibration_of([*segments, segment]), reference, target, 2, set(), {0})
    assert exact.matched_ms == touch.matched_ms == 0.0


def test_long_overlapping_cues_after_a_cut_stay_within_the_budget() -> None:
    guard = match_mod._Cancel(None)
    reference = [_cue(135_000 + 37.321 * i, 298_000 + 42.113 * i) for i in range(1500)]
    target = [_cue(200_000 + 37.111 * i, 350_000 + 42.105 * i) for i in range(1500)]
    segments = [SyncSegment(0, 0), SyncSegment(100_000, -50_000)]
    started = time.perf_counter()
    segment, touch = match_mod._place_junction(segments, -35_000.0, (200_001.0, 414_000.0), _calibration_of,
                                               reference, target, set(range(1500)), set(range(1500)), 1.0, guard)
    assert time.perf_counter() - started < budget_s(1.0)
    exact = junction_touch(_calibration_of([*segments, segment]), reference, target, 2, set(range(1500)),
                           set(range(1500)))
    assert touch.safe and exact.safe


# ── Huitième relecture du lot A2 ────────────────────────────────────────────────────────────────────────────────
def test_rounded_lower_bound_never_prunes_an_equal_matched_loss() -> None:
    guard = match_mod._Cancel(None)
    # Pertes appariées égales (2 000 ms) partout : la position qui épargne la référence non appariée l'emporte.
    target = [_cue(0.001, 2_000.001), _cue(400, 1_634.564)]
    reference = [_cue(0, 500)]
    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], 300.0, (250.0, 1_900.0), _calibration_of,
                                               reference, target, set(), {0, 1}, 1.0, guard)
    assert segment.start_ms == pytest.approx(1_634.564) and touch.unmatched_ms == 0.0


def test_lower_bound_is_never_above_the_detailed_loss_at_huge_timestamps() -> None:
    guard = match_mod._Cancel(None)
    a = 4e12
    reference = [_cue(a / 2 + 0.013 * i, a / 2 + 0.013 * i + 0.13) for i in range(1499)]
    reference.append(_cue(a + 500.3 - 0.6, a + 500.3 + 100))
    matched = set(range(len(reference)))
    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], 500.3, (a, a + 0.02), _calibration_of,
                                               reference, [], matched, set(), 1.0, guard)
    for point in (a, a + 0.01, a + 0.02):
        other = junction_touch(_calibration_of([SyncSegment(0, 0), SyncSegment(point, 500.3)]), reference, [], 1,
                               matched, set())
        assert round(touch.matched_ms, 1) <= round(other.matched_ms, 1)


def test_equal_losses_everywhere_are_pruned_by_an_exact_bound() -> None:
    guard = match_mod._Cancel(None)
    reference = [_cue(10_000 + 10 * i, 10_001 + 10 * i) for i in range(1500)]
    target = [_cue(8_000 + 0.1 * i, 30_000 + 0.1 * i) for i in range(1500)]
    started = time.perf_counter()
    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], -1_000.0, (10_000.0, 15_000.0),
                                               _calibration_of, reference, target, set(range(1500)),
                                               set(range(1500)), 1.0, guard)
    assert time.perf_counter() - started < budget_s(1.0)
    assert segment.start_ms == pytest.approx(12_500.0) and touch.matched_ms == pytest.approx(1_500_000.0)


def test_prefilter_keeps_a_rounding_level_overlap_at_the_threshold() -> None:
    guard = match_mod._Cancel(None)
    cadence = manual_cadence_choices()[0]
    ratio = cadence.time_stretch_ratio

    def calibration_of(segments, confidence=1.0):
        return SyncCalibration(tuple(segments), confidence=confidence, cadence_mismatch=cadence)

    target = [_cue(3_111.5, 3_311.5)]
    segment, touch = match_mod._place_junction([SyncSegment(0, 10.3)], -2_191.9, (999.0, 1_001.0), calibration_of,
                                               [], target, set(), {0}, ratio, guard)
    centre = junction_touch(calibration_of([SyncSegment(0, 10.3), SyncSegment(1_000.0, -2_191.9)]), [], target, 1,
                            set(), {0})
    assert centre.safe and touch.safe and segment.start_ms == pytest.approx(1_000.0)


# ── Neuvième relecture du lot A2 ────────────────────────────────────────────────────────────────────────────────
def _pal_calibration_of(segments, confidence=1.0):
    return SyncCalibration(tuple(segments), confidence=confidence, cadence_mismatch=manual_cadence_choices()[0])


def test_lower_bound_keeps_the_rounding_margin_at_the_threshold_under_cadence() -> None:
    guard = match_mod._Cancel(None)
    ratio = manual_cadence_choices()[0].time_stretch_ratio
    target = [_cue(3_111.5, 3_311.5), _cue(500, 3_500), _cue(800, 1_007)]
    segment, touch = match_mod._place_junction([SyncSegment(0, 10.3)], -2_191.9, (999.7, 1_000.3),
                                               _pal_calibration_of, [], target, set(), {0, 1, 2}, ratio, guard)
    centre = junction_touch(_pal_calibration_of([SyncSegment(0, 10.3), SyncSegment(1_000.0, -2_191.9)]), [], target,
                            1, set(), {0, 1, 2})
    assert touch.matched_ms <= centre.matched_ms + 1e-3 and segment.start_ms == pytest.approx(1_000.0)


def test_prefix_sums_stay_exact_with_identical_cues_at_huge_timestamps() -> None:
    guard = match_mod._Cancel(None)
    a = 6e12
    reference = [_cue(a + 0.5, a + 1.5) for _ in range(1500)]
    target = [_cue(a + 0.5, a + 700.5)]
    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], 20.0, (a + 0.4, a + 0.9), _calibration_of,
                                               reference, target, set(range(1500)), {0}, 1.0, guard)
    other = junction_touch(_calibration_of([SyncSegment(0, 0), SyncSegment(a + 0.5, 20.0)]), reference, target, 1,
                           set(range(1500)), {0})
    assert touch.matched_ms <= other.matched_ms + 1e-3


def test_matched_loss_keeps_its_priority_over_a_small_difference() -> None:
    guard = match_mod._Cancel(None)
    target = [_cue(1_000, 2_000.02), _cue(1_700, 2_700)]
    reference = [_cue(2_100, 2_250)]
    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], 300.0, (1_550.0, 2_100.0), _calibration_of,
                                               reference, target, set(), {0, 1}, 1.0, guard)
    assert touch.matched_ms == pytest.approx(1_000.0) and segment.start_ms == pytest.approx(2_000.02)


def test_equal_losses_under_cadence_at_late_timestamps_stay_within_the_budget() -> None:
    guard = match_mod._Cancel(None)
    ratio = manual_cadence_choices()[0].time_stretch_ratio
    offset = 7_000_000.0
    reference = [_cue((offset + 10_000 + 10 * i) * ratio, (offset + 10_001 + 10 * i) * ratio) for i in range(1500)]
    target = [_cue(offset + 8_000 + 0.1 * i, offset + 30_000 + 0.1 * i) for i in range(1500)]
    started = time.perf_counter()
    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], -577.0, (offset + 10_000, offset + 15_000),
                                               _pal_calibration_of, reference, target, set(range(1500)),
                                               set(range(1500)), ratio, guard)
    assert time.perf_counter() - started < budget_s(1.0)
    exact = junction_touch(_pal_calibration_of([SyncSegment(0, 0), segment]), reference, target, 1,
                           set(range(1500)), set(range(1500)))
    assert exact.matched_ms == pytest.approx(touch.matched_ms)


# ── Dixième relecture du lot A2 ─────────────────────────────────────────────────────────────────────────────────
def test_mathematically_equal_losses_at_huge_timestamps_are_compared_within_the_cell() -> None:
    guard = match_mod._Cancel(None)
    target = [_cue(0.369654, 6e12) for _ in range(200)]
    matched = set(range(200))
    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], -100.3, (1_000.0, 1_000.002), _calibration_of,
                                               [], target, set(), matched, 1.0, guard)
    cell = match_mod.loss_cell([], target, 1.0, (1_000.0, 1_000.002, -100.3))
    losses = [junction_touch(_calibration_of([SyncSegment(0, 0), SyncSegment(point, -100.3)]), [], target, 1, set(),
                             matched).matched_ms for point in (1_000.0, 1_000.001, 1_000.002)]
    assert abs(touch.matched_ms - min(losses)) <= cell  # 200 × 100,3 ms partout : écarts d'arrondi seulement


def test_near_ties_never_chain_against_the_matched_priority() -> None:
    guard = match_mod._Cancel(None)
    reference = [_cue(1_200, 1_400), _cue(950, 1_050.004), _cue(950, 1_050.004)]
    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], 300.0, (1_000.0, 1_000.002), _calibration_of,
                                               reference, [], {0}, set(), 1.0, guard)
    losses = [junction_touch(_calibration_of([SyncSegment(0, 0), SyncSegment(point, 300.0)]), reference, [], 1, {0},
                             set()).matched_ms for point in (1_000.0, 1_000.001, 1_000.002)]
    assert touch.matched_ms == pytest.approx(min(losses), abs=1e-9)


def test_equal_losses_at_a_day_long_offset_stay_within_the_budget() -> None:
    guard = match_mod._Cancel(None)
    offset = 75_000_000.0
    reference = [_cue(offset + 10_000 + 10 * i, offset + 10_001 + 10 * i) for i in range(1500)]
    target = [_cue(offset + 8_000 + 0.1 * i, offset + 30_000 + 0.1 * i) for i in range(1500)]
    started = time.perf_counter()
    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], -100.0, (offset + 10_000, offset + 15_000),
                                               _calibration_of, reference, target, set(range(1500)),
                                               set(range(1500)), 1.0, guard)
    assert time.perf_counter() - started < budget_s(1.0)
    assert touch.matched_ms == pytest.approx(150_000.0, abs=0.01)


# ── Onzième relecture du lot A2 ─────────────────────────────────────────────────────────────────────────────────
def _exhaustive_best(segments, shift, points, reference, target, matched_ref, matched_tgt, calibration_of):
    touches = [junction_touch(calibration_of([*segments, SyncSegment(point, shift)]), reference, target,
                              len(segments), matched_ref, matched_tgt) for point in points]
    return min((touch.matched_ms, touch.unmatched_ms) for touch in touches)


def test_a_cue_already_trimmed_under_the_threshold_counts_its_new_loss() -> None:
    guard = match_mod._Cancel(None)
    # La référence 1 299,6–1 300,7 ms a déjà perdu 0,4 ms dans le silence précédent : 0,25 ms de plus la font compter.
    segments = [SyncSegment(0, 0), SyncSegment(1_000, 300)]
    reference = [_cue(1_299.6, 1_300.7), _cue(1_400, 1_410)]
    segment, touch = match_mod._place_junction(segments, 600.0, (1_000.2, 1_000.7), _calibration_of, reference, [],
                                               {0}, set(), 1.0, guard)
    points = [1_000.2 + 0.001 * k for k in range(501)]
    assert (touch.matched_ms, touch.unmatched_ms) <= _exhaustive_best(segments, 600.0, points, reference, [], {0},
                                                                      set(), _calibration_of)


def test_a_split_cue_already_trimmed_counts_its_previous_loss() -> None:
    guard = match_mod._Cancel(None)
    segments = [SyncSegment(0, 0), SyncSegment(1_000, -100)]
    target = [_cue(1_099.6, 1_103.3), _cue(1_103.1, 1_106.9)]
    segment, touch = match_mod._place_junction(segments, 200.0, (1_102.6, 1_104.2), _calibration_of, [], target,
                                               set(), {0, 1}, 1.0, guard)
    exact = junction_touch(_calibration_of([*segments, segment]), [], target, 2, set(), {0, 1})
    assert exact.matched_ms == pytest.approx(touch.matched_ms)
    points = [1_102.6 + 0.001 * k for k in range(1601)]
    best = _exhaustive_best(segments, 200.0, points, [], target, set(), {0, 1}, _calibration_of)
    assert touch.matched_ms <= best[0] + 1e-3


def test_equal_losses_on_a_cell_boundary_stay_within_the_budget() -> None:
    guard = match_mod._Cancel(None)
    ratio = manual_cadence_choices()[0].time_stretch_ratio
    reference = [_cue((10_000 + 10 * i) * ratio, (10_001 + 10 * i) * ratio) for i in range(1500)]
    target = [_cue(8_000 + 0.1 * i, 30_000 + 0.1 * i) for i in range(1500)]
    started = time.perf_counter()
    match_mod._place_junction([SyncSegment(0, 0)], -135.9, (10_000.0, 15_000.0), _pal_calibration_of, reference,
                              target, set(range(1500)), set(range(1500)), ratio, guard)
    assert time.perf_counter() - started < budget_s(1.0)


def test_loss_cell_stays_at_one_microsecond_with_a_distant_cue() -> None:
    reference = [_cue(1_200, 1_400), _cue(950, 1_050.004), _cue(950, 1_050.004), _cue(7.2e9 - 10, 7.2e9)]
    assert match_mod.loss_cell(reference, [], 1.0, (1_000.0, 1_000.002, 300.0)) == match_mod._TIE_MS
    guard = match_mod._Cancel(None)
    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], 300.0, (1_000.0, 1_000.002), _calibration_of,
                                               reference, [], {0}, set(), 1.0, guard)
    assert segment.start_ms == pytest.approx(1_000.0)


# ── Douzième relecture du lot A2 ────────────────────────────────────────────────────────────────────────────────
def test_one_cue_trimmed_under_the_threshold_keeps_the_exact_model_and_the_budget() -> None:
    guard = match_mod._Cancel(None)
    segments = [SyncSegment(0, 0), SyncSegment(1_000, 300)]
    reference = [_cue(1_299.6, 20_000)] + [_cue(10_000 + 3 * i, 10_001 + 3 * i) for i in range(1499)]
    target = [_cue(8_000 + 0.1 * i, 30_000 + 0.1 * i) for i in range(1500)]
    started = time.perf_counter()
    segment, touch = match_mod._place_junction(segments, 600.0, (10_000.0, 15_000.0), _calibration_of, reference,
                                               target, {0}, set(), 1.0, guard)
    assert time.perf_counter() - started < budget_s(1.0)
    exact = junction_touch(_calibration_of([*segments, segment]), reference, target, 2, {0}, set())
    assert (exact.matched_ms, exact.unmatched_ms) == pytest.approx((touch.matched_ms, touch.unmatched_ms))
    assert touch.matched_ms == pytest.approx(300.4)  # 0,4 ms déjà perdues + 300 ms de silence nouveau


# ── Treizième relecture du lot A2 ───────────────────────────────────────────────────────────────────────────────
def test_cut_after_a_segment_starting_below_zero_is_not_hidden_by_the_initial_trim() -> None:
    # Le premier segment ne joue rien (sortie négative) ; le second joue 2–4 s en entier, la coupe en retire 500 ms.
    calibration = SyncCalibration((SyncSegment(0, -5_000), SyncSegment(1_000, 0), SyncSegment(3_000, -500)))
    touch = junction_touch(calibration, [], [_cue(2_000, 4_000)], 2, set(), {0})
    assert not touch.safe and touch.matched_ms == pytest.approx(500.0)


def test_junction_position_brought_back_from_a_bound_outside_the_gap() -> None:
    guard = match_mod._Cancel(None)
    target = [_cue(700, 1_190), _cue(1_375, 1_900), _cue(1_375, 2_000)]
    segment, touch = match_mod._place_junction([SyncSegment(0, 0)], -300.0, (1_000.0, 1_200.0), _calibration_of, [],
                                               target, set(), {0, 1, 2}, 1.0, guard)
    assert segment.start_ms == pytest.approx(1_075.0) and touch.matched_ms == pytest.approx(115.0)


def test_cadence_is_found_when_every_other_reference_cue_is_a_missing_card() -> None:
    cadence = next(choice for choice in manual_cadence_choices() if choice.time_stretch_ratio > 1.0)
    ratio = cadence.time_stretch_ratio
    rng = random.Random(5)
    reference, common, t = [], [], 5_000.0
    for i in range(600):
        if i % 2:
            text = " ".join(rng.sample(WORDS, 6)).capitalize() + "."
            common.append(len(reference))
        else:
            text = f"Carton {i} qxz vbk wpy"
        reference.append(SubtitleCue(t, t + 2_000, text, cue_id=("r", i), plain=text))
        t += 9_000
    target = [SubtitleCue(reference[i].start_ms / ratio, reference[i].end_ms / ratio, reference[i].plain,
                          cue_id=("t", i), plain=reference[i].plain) for i in common]
    measurement = measure_subtitle_sync(reference, target, cadence=CadenceOptions(choices=(cadence,)))
    assert measurement.cadence is not None and measurement.cadence.time_stretch_ratio == pytest.approx(ratio)
    assert len(measurement.pairs) >= 295


def test_sampled_positions_never_keep_a_single_parity() -> None:
    positions = match_mod._sampled_positions(600, 2)
    assert len(positions) == 300 and {position % 2 for position in positions} == {0, 1}


def test_eight_successive_cuts_are_all_reanchored() -> None:
    # Premier segment long (écart global à 0) : chaque passe de réancrage ne rattrape que la coupe suivante.
    rng = random.Random(8)
    vocabulary = ["".join(rng.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(rng.randint(3, 8)))
                  for _ in range(3000)]
    reference, t = [], 5_000.0
    for i in range(410):
        text = " ".join(rng.sample(vocabulary, rng.randint(3, 7))).capitalize() + "."
        duration = rng.uniform(900, 3_500)
        reference.append(SubtitleCue(t, t + duration, text, cue_id=("r", i), plain=text))
        t += duration + rng.uniform(300, 6_000)
    bounds = [reference[130 + 35 * k].start_ms - 100 for k in range(8)]

    def place(cue):  # 40 s retirés de la cible après chaque borne, la suite avancée d'autant
        if any(bound <= cue.start_ms < bound + 40_000.0 for bound in bounds):
            return None
        moved = 40_000.0 * sum(1 for bound in bounds if cue.start_ms >= bound)
        return cue.start_ms - moved, cue.end_ms - moved

    target = _target(reference, place)
    measurement = measure_subtitle_sync(reference, target)
    assert len(measurement.pairs) == len(target)
    assert [segment.shift_ms for segment in measurement.calibration.segments] == [40_000.0 * k for k in range(9)]


def test_merged_groups_count_the_shorter_track_own_cues() -> None:
    # 22 groupes 2↔1 entrelacés de répliques propres à chaque piste : 22 cibles appariées sur 88 (25 %), alors que
    # 44 références sur 110 le sont.
    rng = random.Random(9)
    reference, target, t = [], [], 5_000.0
    for k in range(22):
        a, b = (" ".join(rng.sample(WORDS, 5)).capitalize() + "." for _ in range(2))
        reference += [_cue(t, t + 1_500, a), _cue(t + 1_700, t + 3_200, b)]
        target.append(_cue(t, t + 3_200, f"{a} {b}"))
        for n in range(3):
            reference.append(_cue(t + 5_000 + 4_000 * n, t + 6_500 + 4_000 * n, f"Réf {k} {n} qzx"))
            target.append(_cue(t + 6_000 + 4_000 * n, t + 7_500 + 4_000 * n, f"Wkv {k} {n} pjy"))
        t += 20_000
    called: list[float] = []
    measurement = measure_subtitle_sync(reference, target,
                                        fallback=lambda ratio: called.append(ratio) or (SyncCalibration.linear(0), 0.3))
    assert called and measurement.method == "correlation"


def test_group_end_delta_uses_the_union_of_the_reference_cues() -> None:
    guard = match_mod._Cancel(None)
    reference = match_mod._items([_cue(5_000, 9_000, "un"), _cue(6_000, 7_800, "deux")], guard)
    target = match_mod._items([_cue(5_000, 9_000, "un deux")], guard)
    edge = match_mod._Edge(0, 1, 0, 0, 0.9, "group")
    pair = match_mod._cue_pair(reference, target, edge, SyncCalibration.linear(0))
    assert pair is not None and pair.delta_start_ms == 0 and pair.delta_end_ms == 0


def test_uniqueness_of_identical_texts_is_linear() -> None:
    cues = [_cue(1_000.0 * i, 1_000.0 * i + 500, "toujours la même réplique") for i in range(20_000)]
    started = time.perf_counter()
    items = match_mod._items(cues, match_mod._Cancel(None))
    assert time.perf_counter() - started < budget_s(1.0) and not any(item.unique for item in items)


def test_dense_overlapping_two_line_cues_stay_within_the_budget() -> None:
    rng = random.Random(3)

    def line() -> str:
        while True:
            text = " ".join(rng.sample(WORDS, rng.randint(4, 9)))
            if 25 <= len(text) <= 38:
                return text

    reference, target, t = [], [], 5_000.0
    for i in range(1500):
        text = f"{line().capitalize()}\n{line()}."
        duration = rng.uniform(2_500, 8_000)
        shift = 0 if i < 750 else 1_500
        reference.append(SubtitleCue(t, t + duration, text, cue_id=("r", i), plain=text))
        target.append(SubtitleCue(t - shift, t + duration - shift, text, cue_id=("t", i), plain=text))
        t += rng.uniform(2_000, 5_000)
    started = time.perf_counter()
    measurement = measure_subtitle_sync(reference, target)
    assert time.perf_counter() - started < budget_s(1.0)
    assert len(measurement.pairs) == 1500
    assert [segment.shift_ms for segment in measurement.calibration.segments] == [0.0, 1_500.0]


def test_dense_template_cues_without_anchor_stay_bounded() -> None:
    # Deux versions d'un même dialogue (« tu dois » / « il faut ») sur des gabarits proches : 1 500 répliques
    # de deux lignes, 87 min, longues pauses toutes les 60 répliques, rupture de 1,5 s. Aucune réplique ne sert
    # d'ancre : bande de ±10 s et alignement difflib partout, hors du budget de 1 s (décision du 2026-12-12) ;
    # borné à 3 s contre les régressions.
    rng = random.Random(3)
    nouns = ["ce contrat", "cette lettre", "cette maison", "cette machine", "cette valise", "ce journal", "ce dossier",
             "cette photo", "ma voiture", "ton rapport", "cette carte", "ce manuscrit", "le tableau", "ce message",
             "cette porte", "mon colis", "cette arme", "ce fil", "cet appareil", "ce sac", "ce carnet", "ce paquet",
             "ta montre", "le courrier"]
    people = ["Alexandre", "Martin", "Camille", "Antoine", "Isabelle", "Jules", "Alice", "Charlotte", "Patrick",
              "Baptiste", "Clara", "Marianne", "François", "Anne", "Éric", "Nathalie", "Christophe", "Marc", "Jacques",
              "Bernard"]
    acts = ["où tu as trouvé", "quand tu as vu", "comment tu as pris", "pourquoi tu as ouvert", "où tu as caché",
            "à qui tu as montré", "quand tu as rangé"]
    tails = ["hier soir", "ce matin", "depuis lundi", "en rentrant", "sans me le dire", "avant l'appel",
             "pendant la pause", "après le dîner"]
    reference, target, position = [], [], 10_000
    for i in range(1500):
        name, verb, obj, tail = (rng.choice(collection) for collection in (people, acts, nouns, tails))
        source = f"{name}, tu dois me dire {verb}\n{obj} {tail}."
        other = f"{name}, il faut me dire {verb}\n{obj} {tail}."
        end = position + rng.randint(1_400, 2_450)
        delay = 280 if i < 750 else 1_780
        reference.append(SubtitleCue(position, end, source, lines=tuple(source.splitlines())))
        target.append(SubtitleCue(position + delay, end + delay, other, lines=tuple(other.splitlines())))
        position += rng.randrange(950, 1_750)
        if i % 60 == 59:
            position += rng.randint(95_000, 170_000)
    started = time.perf_counter()
    measurement = measure_subtitle_sync(reference, target, reference_language="fre", target_language="fre")
    assert time.perf_counter() - started < budget_s(3.0)
    assert len(measurement.pairs) == 1500
    assert [segment.shift_ms for segment in measurement.calibration.segments] == [-280.0, -1_780.0]


# ── Quatorzième relecture du lot A2 ─────────────────────────────────────────────────────────────────────────────
def _split_cues(ratio: float = 1.0) -> tuple[list[SubtitleCue], list[SubtitleCue]]:
    """30 répliques de référence, chacune scindée en deux dans la cible (temps cibles divisés par ``ratio``)."""
    rng = random.Random(14)
    reference, target, t = [], [], 5_000.0
    for _index in range(30):
        first, second = " ".join(rng.sample(WORDS, 5)), " ".join(rng.sample(WORDS, 5))
        reference.append(_cue(t, t + 4_000, f"{first} {second}"))
        target += [_cue(t / ratio, (t + 1_900) / ratio, first), _cue((t + 2_000) / ratio, (t + 4_000) / ratio, second)]
        t += 8_000
    return reference, target


def test_split_cues_win_over_a_later_repeat_of_whole_cues() -> None:
    reference, target = _split_cues()
    repeat = [_cue(cue.start_ms + 360_000, cue.end_ms + 360_000, cue.plain) for cue in reference[:21]]
    measurement = measure_subtitle_sync(reference, sorted(target + repeat, key=lambda cue: cue.start_ms))
    assert [segment.shift_ms for segment in measurement.calibration.segments] == [0.0]
    assert sum(1 for pair in measurement.pairs if pair.kind == "group") == 30


def test_split_cues_keep_their_cadence_against_whole_cues_at_ratio_one() -> None:
    cadence = next(choice for choice in manual_cadence_choices() if abs(choice.time_stretch_ratio - 25 / 23.976) < 0.01)
    reference, target = _split_cues(cadence.time_stretch_ratio)
    repeat = [_cue(cue.start_ms + 400_000, cue.end_ms + 400_000, cue.plain) for cue in reference[:21]]
    measurement = measure_subtitle_sync(reference, sorted(target + repeat, key=lambda cue: cue.start_ms))
    assert measurement.cadence is not None
    assert measurement.cadence.time_stretch_ratio == pytest.approx(cadence.time_stretch_ratio)
    assert sum(1 for pair in measurement.pairs if pair.kind == "group") == 30


@pytest.mark.parametrize("merged_side", ["target", "reference"])
def test_nested_cue_pair_is_grouped_on_its_union(merged_side) -> None:
    reference = _track(40, seed=21)
    target = _target(reference, lambda cue: (cue.start_ms, cue.end_ms))
    t = reference[-1].end_ms + 10_000
    nested = [_cue(t, t + 4_000, "le capitaine regarde la mer depuis la porte"),
              _cue(t + 1_000, t + 2_000, "pendant que le soleil se couche sur Londres")]
    merged = [_cue(t, t + 4_000, f"{nested[0].plain} {nested[1].plain}")]
    if merged_side == "target":
        reference, target = reference + nested, target + merged
    else:
        reference, target = reference + merged, target + nested
    measurement = measure_subtitle_sync(reference, target)
    groups = [pair for pair in measurement.pairs if pair.kind == "group"]
    assert len(groups) == 1 and groups[0].delta_start_ms == 0 and groups[0].delta_end_ms == 0


def test_uniqueness_indexing_stops_on_cancellation() -> None:
    cues = [_cue(1_000.0 * i, 1_000.0 * i + 500, "toujours la même réplique") for i in range(1500)]
    guard = match_mod._Cancel(lambda: guard._count > len(cues))  # annulée dès la fin de la préparation des textes
    with pytest.raises(SubtitleSyncError, match="annulée"):
        match_mod._items(cues, guard)
    assert guard._count <= len(cues) + match_mod._CANCEL_EVERY


# ── Quinzième relecture du lot A2 ───────────────────────────────────────────────────────────────────────────────
def test_short_decoy_does_not_beat_the_aligned_cue() -> None:
    reference, target, t = [], [], 5_000.0
    for _index in range(30):
        reference.append(_cue(t, t + 1_500, "Tais-toi !"))
        target += [_cue(t, t + 1_500, "Alors tais-toi enfin !"), _cue(t + 360_000, t + 361_500, "Toi et moi.")]
        t += 8_000
    measurement = measure_subtitle_sync(reference, sorted(target, key=lambda cue: cue.start_ms),
                                        reference_language="fre", target_language="fre")
    assert [segment.shift_ms for segment in measurement.calibration.segments] == [0.0]
    assert len(measurement.pairs) == 30


def _one_group(reference: str, first: str, second: str):
    return measure_subtitle_sync([_cue(5_000, 9_000, reference)], [_cue(5_000, 6_900, first), _cue(7_000, 9_000, second)],
                                 reference_language="fre", target_language="fre").pairs


@pytest.mark.parametrize("texts", [("C'est pour toi, ici.", "C'est pour toi.", "Ici, pour toi."),
                                   ("Roule plus vite, vite !", "Plus vite, plus vite !", "Vite !")])
def test_group_is_judged_on_the_joined_text_with_difflib(texts) -> None:
    pairs = _one_group(*texts)
    assert len(pairs) == 1 and pairs[0].kind == "group" and pairs[0].delta_end_ms == 0


def test_group_with_contradictory_numbers_stays_unmatched() -> None:
    assert not _one_group("Sur la voie 23.", "Sur le quai 43.", "Ici.")


def test_upper_bounds_keep_the_exact_edges() -> None:
    reference, target = _split_cues()
    guard = match_mod._Cancel(None)
    ref_items, tgt_items = match_mod._items(reference, guard), match_mod._items(target, guard)
    offsets = [(0.0, 10_000.0)] * len(ref_items)
    bounded = match_mod._Aligner(ref_items, tgt_items, True, guard, 1.0).edges(offsets)
    exhaustive = match_mod._Aligner(ref_items, tgt_items, True, guard, 1.0)
    exhaustive.upper = exhaustive.similarity  # type: ignore[method-assign]
    assert [(e.i0, e.i1, e.j0, e.j1, e.score) for e in bounded] == [
        (e.i0, e.i1, e.j0, e.j1, e.score) for e in exhaustive.edges(offsets)]


# ── Couples ignorés dans le Synchro Studio ──────────────────────────────────────────────────────────────────────
def _pairs(measurement) -> set:
    return {(pair.reference_ids, pair.target_ids) for pair in measurement.pairs}


@pytest.mark.parametrize("same_language", [True, False])
def test_excluded_pair_is_never_matched_again(same_language: bool) -> None:
    """Couple écarté : absent de la mesure (ancres comprises) et de l'appariement sous calibration ; les autres
    couples restent ; identifiant inconnu : sans effet."""
    reference = _track(120)
    target = _target(reference, lambda cue: (cue.start_ms + 700, cue.end_ms + 700))
    languages = {"reference_language": "fre", "target_language": "fre" if same_language else "eng"}
    excluded = {(("r", 30), ("t", 30)), (("r", 999), ("t", 30))}
    for run in (lambda **options: measure_subtitle_sync(reference, target, **languages, **options),
                lambda **options: compare_under_calibration(reference, target, SyncCalibration.linear(-700), **languages,
                                                            **options)):
        full, kept = _pairs(run()), _pairs(run(excluded=excluded))
        assert ((("r", 30),), (("t", 30),)) in full
        assert kept == full - {((("r", 30),), (("t", 30),))}


def test_excluded_group_is_not_rebuilt_from_its_members() -> None:
    """« A B » ↔ « A » + « B » ignoré : ni le groupe ni un de ses membres ne reviennent."""
    reference = [_cue(5_000, 9_000, "C'est pour toi, ici.", cue_id=("r", 0))]
    target = [_cue(5_000, 6_900, "C'est pour toi.", cue_id=("t", 0)), _cue(7_000, 9_000, "Ici, pour toi.", cue_id=("t", 1))]
    found = compare_under_calibration(reference, target, SyncCalibration.linear(0), reference_language="fre",
                                      target_language="fre").pairs
    assert [pair.kind for pair in found] == ["group"]
    excluded = {(ref, tgt) for pair in found for ref in pair.reference_ids for tgt in pair.target_ids}
    assert not compare_under_calibration(reference, target, SyncCalibration.linear(0), reference_language="fre",
                                         target_language="fre", excluded=excluded).pairs
