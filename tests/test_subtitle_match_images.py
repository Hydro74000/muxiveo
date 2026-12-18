"""Appariement des sous-titres image (lot B9) : empreintes image ↔ image, indices image ↔ texte, ancres, repli."""
from __future__ import annotations

import random

import numpy as np
import pytest

from core.subtitles.cues import SubtitleCue
from core.subtitles.match import (
    CadenceOptions,
    compare_under_calibration,
    measure_subtitle_sync,
)
from core.subtitles.signature import ImageSignature
from core.workflows.sync_calibration import SyncCalibration

WORDS = ("je tu il nous vous ils maison voiture partir venir rester demain hier jamais toujours pourquoi comment "
         "capitaine docteur Paris Londres argent mission vaisseau planète soleil lune nuit jour vite lentement").split()


def _thumb(rng: np.random.Generator, lines: int) -> np.ndarray:
    """Vignette « texte » : mots (plages encrées) sur chaque bande de ligne."""
    thumb = np.zeros((16, 128), dtype=np.float32)
    height = 16 // lines
    for line in range(lines):
        x, stop = 0, int(rng.integers(60, 128))
        while x < stop:
            width = int(rng.integers(5, 20))
            thumb[line * height + 1:(line + 1) * height - 1, x:x + width] = rng.uniform(0.3, 0.8)
            x += width + int(rng.integers(2, 5))
    return thumb


def _signature(thumb: np.ndarray, texts: tuple[str, ...], position: str = "bottom") -> ImageSignature:
    """Empreinte cohérente avec ``texts`` : lignes, part encrée proportionnelle à la longueur de chaque ligne."""
    longest = max(len(text) for text in texts)
    lines = len(texts)
    return ImageSignature(
        box=(0.2, 0.8, 0.6, 0.1 * lines), lines=tuple((index / lines, (index + 0.9) / lines) for index in range(lines)),
        ink=tuple(0.4 * len(text) / longest for text in texts), position=position, thumb=thumb,
        pixels=(20 * longest, 50 * lines))


def _bitmap_track(n: int = 300, seed: int = 3, start: float = 5000.0, prefix: str = "r"):
    """Piste image : répliques (texte de vérité gardé à part), empreintes par clé."""
    rng, words = np.random.default_rng(seed), random.Random(seed)
    cues, signatures, texts, t = [], {}, [], start
    for i in range(n):
        duration = words.uniform(900, 3500)
        lines = 1 if words.random() < 0.6 else 2
        body = tuple(" ".join(words.sample(WORDS, words.randint(2, 6))) for _ in range(lines))
        key = f"{prefix}{i:04d}"
        position = "top" if words.random() < 0.05 else "bottom"
        signatures[key] = _signature(_thumb(rng, lines), body, position)
        cues.append(SubtitleCue(t, t + duration, "", cue_id=(prefix, i), image=key, position=position))
        texts.append(body)
        t += duration + words.uniform(300, 6000)
    return cues, signatures, texts


def _other_master(cues, signatures, place, *, prefix: str = "t", noise: float = 0.05, seed: int = 9):
    """Même piste issue d'un autre master : images rééchantillonnées (clés différentes, vignettes bruitées)."""
    rng = np.random.default_rng(seed)
    out, out_signatures = [], {}
    for i, cue in enumerate(cues):
        placed = place(cue)
        if placed is None:
            continue
        source = signatures[cue.image]
        key = f"{prefix}{i:04d}"
        thumb = np.clip(source.thumb + rng.normal(0.0, noise, source.thumb.shape), 0.0, 1.0).astype(np.float32)
        out_signatures[key] = ImageSignature(source.box, source.lines, source.ink, source.position, thumb,
                                             source.pixels)
        out.append(SubtitleCue(placed[0], placed[1], "", cue_id=(prefix, i), image=key, position=cue.position))
    return out, out_signatures


def test_same_images_from_another_master_give_the_offset_with_every_pair() -> None:
    reference, signatures, _texts = _bitmap_track()
    target, target_signatures = _other_master(reference, signatures, lambda c: (c.start_ms - 1234, c.end_ms - 1234))
    measurement = measure_subtitle_sync(reference, target, signatures={**signatures, **target_signatures})
    assert measurement.method == "image" and measurement.confidence >= 0.9
    assert [(s.start_ms, s.shift_ms) for s in measurement.calibration.segments] == [(0.0, 1234.0)]
    assert len(measurement.pairs) == len(reference)
    assert all(pair.kind == "image" and abs(pair.delta_start_ms) < 1 for pair in measurement.pairs)
    assert all(pair.reference_ids[0][1] == pair.target_ids[0][1] for pair in measurement.pairs)


def test_identical_keys_pair_even_without_signatures() -> None:
    """Même disque : mêmes images, mêmes clés ; empreintes absentes (états incomplets) : la clé suffit."""
    reference, _signatures, _texts = _bitmap_track(seed=4)
    target = [SubtitleCue(cue.start_ms + 700, cue.end_ms + 700, "", cue_id=("t", index), image=cue.image)
              for index, cue in enumerate(reference)]
    measurement = measure_subtitle_sync(reference, target)
    assert measurement.method == "image"
    assert [s.shift_ms for s in measurement.calibration.segments] == [-700.0]
    assert len(measurement.pairs) == len(reference)


@pytest.mark.parametrize("jump", [-2000.0, 2000.0])
def test_a_cut_between_two_masters_gives_two_segments(jump) -> None:
    reference, signatures, _texts = _bitmap_track()
    cut = reference[150].end_ms + 100
    target, target_signatures = _other_master(
        reference, signatures, lambda c: (c.start_ms + 500, c.end_ms + 500) if c.start_ms < cut
        else (c.start_ms + 500 + jump, c.end_ms + 500 + jump))
    measurement = measure_subtitle_sync(reference, target, signatures={**signatures, **target_signatures})
    segments = measurement.calibration.segments
    assert [s.shift_ms for s in segments] == [-500.0, -500.0 - jump]
    assert target[150].end_ms <= segments[1].start_ms <= target[151].start_ms


def test_pal_images_are_found_without_video_metadata_and_refused_explicitly() -> None:
    reference, signatures, _texts = _bitmap_track(n=400)
    ratio = 25 / 24
    target, target_signatures = _other_master(reference, signatures,
                                              lambda c: (c.start_ms / ratio + 300, c.end_ms / ratio + 300))
    both = {**signatures, **target_signatures}
    measurement = measure_subtitle_sync(reference, target, signatures=both)
    assert measurement.cadence is not None and abs(measurement.cadence.time_stretch_ratio - ratio) < 1e-3
    assert measurement.cadence_provenance == "inferred"
    assert len(measurement.pairs) >= 0.95 * len(reference)
    refused = measure_subtitle_sync(reference, target, signatures=both, cadence=CadenceOptions(refused=True))
    assert refused.cadence is None


def test_repeated_and_near_identical_images_are_not_anchors() -> None:
    from core.subtitles import match as match_mod

    reference, signatures, _texts = _bitmap_track(n=40)
    # Carton répété (même clé) et quasi-doublon (même vignette, autre clé) à 20 s d'écart.
    reference[10] = SubtitleCue(reference[10].start_ms, reference[10].end_ms, "", cue_id=("r", 10),
                                image=reference[3].image)
    signatures["near"] = signatures[reference[20].image]
    reference[21] = SubtitleCue(reference[21].start_ms, reference[21].end_ms, "", cue_id=("r", 21), image="near")
    guard = match_mod._Cancel(None)
    items = match_mod._items(reference, guard, signatures)
    assert not items[3].unique and not items[10].unique
    assert not items[20].unique and not items[21].unique
    assert items[4].unique


def test_images_pair_with_text_by_layout_indices() -> None:
    """Image ↔ texte (sans OCR) : quantité de texte, lignes, position, durées et écarts."""
    reference, signatures, texts = _bitmap_track(n=300)
    target = []
    for index, (cue, body) in enumerate(zip(reference, texts)):
        text = "\n".join(body)
        target.append(SubtitleCue(cue.start_ms + 2500, cue.end_ms + 2500, text, cue_id=("t", index), plain=text,
                                  lines=body, position=cue.position))
    measurement = measure_subtitle_sync(reference, target, signatures=signatures)
    assert measurement.method == "layout"
    assert [s.shift_ms for s in measurement.calibration.segments] == [-2500.0]
    assert len(measurement.pairs) >= 0.95 * len(reference)
    assert all(pair.kind == "layout" for pair in measurement.pairs)
    good = sum(pair.reference_ids[0][1] == pair.target_ids[0][1] for pair in measurement.pairs)
    assert good >= 0.95 * len(measurement.pairs)


def test_text_reference_and_image_target_pair_too() -> None:
    reference_images, signatures, texts = _bitmap_track(n=300, seed=7)
    reference = [SubtitleCue(cue.start_ms, cue.end_ms, "\n".join(body), cue_id=("r", index),
                             plain="\n".join(body), lines=body, position=cue.position)
                 for index, (cue, body) in enumerate(zip(reference_images, texts))]
    target = [SubtitleCue(cue.start_ms - 800, cue.end_ms - 800, "", cue_id=("t", index), image=cue.image,
                          position=cue.position) for index, cue in enumerate(reference_images)]
    measurement = measure_subtitle_sync(reference, target, signatures=signatures)
    assert measurement.method == "layout"
    assert [s.shift_ms for s in measurement.calibration.segments] == [800.0]


def test_insufficient_image_pairing_uses_the_state_activity_fallback() -> None:
    reference, signatures, _texts = _bitmap_track(n=12)
    target, target_signatures = _other_master(reference, signatures, lambda c: (c.start_ms + 400, c.end_ms + 400))
    calls = []

    def fallback(ratio: float):
        calls.append(ratio)
        return SyncCalibration.linear(-400), 0.8

    measurement = measure_subtitle_sync(reference, target, signatures={**signatures, **target_signatures},
                                        fallback=fallback)
    assert calls == [1.0] and measurement.method == "correlation"
    assert [s.shift_ms for s in measurement.calibration.segments] == [-400.0]


def _other_language(cues, signatures, place, *, seed: int = 11, prefix: str = "t"):
    """Même disque, autre langue : autres images (même nombre de lignes, encre ±30 %), repérage propre à la langue,
    à l'image près comme sur un Blu-ray : tendance de ±200 ms par tranche de 5 min, puis ±180 ms par réplique (15 %
    des débuts identiques)."""
    rng, jitter = np.random.default_rng(seed), random.Random(seed)
    frame = 1001 / 24
    trend = [round(jitter.uniform(-200.0, 200.0) / frame) * frame for _ in range(64)]
    out, out_signatures = [], {}
    for i, cue in enumerate(cues):
        source = signatures[cue.image]
        ink = tuple(min(1.0, value * jitter.uniform(0.7, 1.3)) for value in source.ink)
        key = f"{prefix}{i:04d}"
        out_signatures[key] = ImageSignature(source.box, source.lines, ink, source.position,
                                             _thumb(rng, len(source.lines)), source.pixels)
        placed = place(cue)
        if placed is None:
            continue
        bias = trend[int(cue.start_ms // 300_000)]
        start, end = (value + bias + (round(jitter.gauss(0.0, 180.0) / frame) * frame if jitter.random() < 0.85
                                      else 0.0) for value in placed)
        out.append(SubtitleCue(start, end, "", cue_id=(prefix, i), image=key, position=cue.position))
    return out, out_signatures


def test_image_tracks_of_two_languages_are_compared_by_layout_without_false_cuts() -> None:
    """Deux langues du même disque : aucune empreinte commune (mise en page), repérage indépendant (≈ ±180 ms) ; un
    seul segment, aucun repli, et un aller-retour de 3 répliques sur une minute (les autres sans équivalent) n'est pas
    une coupure."""
    reference, signatures, _texts = _bitmap_track(n=600, seed=5)
    excursion = {reference[k].cue_id for k in (300, 306, 312)}
    missing = {reference[k].cue_id for k in range(300, 313)} - excursion

    def place(cue):
        if cue.cue_id in missing:
            return None
        return (cue.start_ms + 1_500, cue.end_ms + 1_500) if cue.cue_id in excursion else (cue.start_ms, cue.end_ms)

    assert reference[312].start_ms - reference[300].start_ms > 30_000
    target, target_signatures = _other_language(reference, signatures, place)
    both = {**signatures, **target_signatures}
    measurement = measure_subtitle_sync(reference, target, signatures=both, reference_language="fre",
                                        target_language="eng",
                                        fallback=lambda ratio: pytest.fail("repli de corrélation"))
    assert measurement.method == "layout" and not measurement.review_junctions
    assert len(measurement.calibration.segments) == 1
    assert abs(measurement.calibration.segments[0].shift_ms) < 200
    comparison = compare_under_calibration(reference, target, SyncCalibration.linear(0), signatures=both,
                                           reference_language="fre", target_language="eng")
    assert comparison.method == "layout" and len(comparison.pairs) > 300


def test_real_one_second_cut_between_two_languages_is_found() -> None:
    """Même repérage bruité entre langues, mais une vraie coupure d'une seconde à mi-film : deux segments."""
    reference, signatures, _texts = _bitmap_track(n=600, seed=5)
    middle = reference[300].start_ms
    target, target_signatures = _other_language(
        reference, signatures, lambda c: (c.start_ms + 1_000, c.end_ms + 1_000) if c.start_ms >= middle
        else (c.start_ms, c.end_ms))
    measurement = measure_subtitle_sync(reference, target, signatures={**signatures, **target_signatures},
                                        reference_language="fre", target_language="eng")
    shifts = [segment.shift_ms for segment in measurement.calibration.segments]
    assert len(shifts) == 2 and 700 < shifts[0] - shifts[1] < 1_300


@pytest.mark.parametrize(("shared", "expected"), [(10, True), (9, False)])
def test_same_rendering_needs_ten_percent_of_identical_images(shared, expected) -> None:
    """100 images de part et d'autre : 10 identiques (10 %) prouvent un même rendu, 9 non."""
    from types import SimpleNamespace

    from core.subtitles.match import _same_rendering

    reference = [SimpleNamespace(identity=f"r{k}") for k in range(100)]
    target = [SimpleNamespace(identity=f"r{k}" if k < shared else f"t{k}") for k in range(100)]
    assert _same_rendering([], reference, target) is expected  # type: ignore[arg-type]


def test_excluded_pairs_do_not_change_the_rendering_decision() -> None:
    """Même rendu, 91 couples sur 100 écartés par l'utilisateur : mesure et comparaison restent en mode image."""
    reference, signatures, _texts = _bitmap_track(n=100, seed=8)
    target, target_signatures = _other_master(reference, signatures, lambda c: (c.start_ms + 300, c.end_ms + 300))
    excluded = [(ref.cue_id, tgt.cue_id) for ref, tgt in zip(reference[:91], target[:91])]
    both = {**signatures, **target_signatures}
    measurement = measure_subtitle_sync(reference, target, signatures=both, excluded=excluded)
    comparison = compare_under_calibration(reference, target, SyncCalibration.linear(-300), signatures=both,
                                           excluded=excluded)
    assert measurement.method == comparison.method == "image"


def test_comparison_under_a_calibration_pairs_images() -> None:
    reference, signatures, _texts = _bitmap_track(n=120)
    target, target_signatures = _other_master(reference, signatures, lambda c: (c.start_ms - 900, c.end_ms - 900))
    both = {**signatures, **target_signatures}
    comparison = compare_under_calibration(reference, target, SyncCalibration.linear(900), signatures=both)
    assert comparison.method == "image" and len(comparison.pairs) == len(reference)
    assert all(abs(pair.delta_start_ms) < 1 for pair in comparison.pairs)
    unshifted = compare_under_calibration(reference, target, SyncCalibration.linear(0), signatures=both)
    assert all(abs(pair.delta_start_ms + 900) < 1 for pair in unshifted.pairs)  # écarts sous cette calibration


def test_many_unique_images_are_anchored_in_bounded_chunks(monkeypatch) -> None:
    """Corrélations des ancres par tranches (mémoire bornée) : même résultat avec des tranches de 7 lignes."""
    from core.subtitles import match as match_mod

    reference, signatures, _texts = _bitmap_track(n=200, seed=5)
    target, target_signatures = _other_master(reference, signatures, lambda c: (c.start_ms + 60_000,
                                                                                 c.end_ms + 60_000))
    both = {**signatures, **target_signatures}
    guard = match_mod._Cancel(None)
    ref_items, tgt_items = match_mod._items(reference, guard, both), match_mod._items(target, guard, both)
    full = match_mod._image_anchor_pairs(ref_items, tgt_items, guard)
    monkeypatch.setattr(match_mod, "_IMAGE_CHUNK", 7)
    assert match_mod._image_anchor_pairs(ref_items, tgt_items, guard) == full
    assert len(full) >= 0.9 * len(reference) and all(i == j for i, j, _score in full)
    measurement = measure_subtitle_sync(reference, target, signatures=both)
    assert [s.shift_ms for s in measurement.calibration.segments] == [-60_000.0]


def _as_text(cues, texts, place, prefix: str = "t"):
    """Piste texte des mêmes répliques (texte de vérité), placée par ``place``."""
    out = []
    for index, (cue, body) in enumerate(zip(cues, texts)):
        placed = place(cue)
        if placed is None:
            continue
        text = "\n".join(body)
        out.append(SubtitleCue(placed[0], placed[1], text, cue_id=(prefix, index), plain=text, lines=body,
                               position=cue.position))
    return out


def test_late_twenty_second_cut_between_images_and_text_is_reanchored() -> None:
    """Image ↔ texte, aucune ancre (indices neutres seulement) : rupture de 20 s au dernier tiers retrouvée."""
    reference, signatures, texts = _bitmap_track(n=450, seed=11)
    cut = reference[300].start_ms - 50
    target = _as_text(reference, texts, lambda c: (c.start_ms, c.end_ms) if c.start_ms < cut
                      else (c.start_ms - 20_000, c.end_ms - 20_000))
    measurement = measure_subtitle_sync(reference, target, signatures=signatures)
    shifts = [segment.shift_ms for segment in measurement.calibration.segments]
    assert measurement.method == "layout" and shifts[0] == 0.0 and shifts[-1] == 20_000.0


def test_sparse_image_track_over_a_very_long_duration_stays_bounded() -> None:
    from core.subtitles.match import COARSE_ACTIVITY_WARNING

    reference, signatures, texts = _bitmap_track(n=40, seed=12)
    spread = [SubtitleCue(i * 5_000_000.0, i * 5_000_000.0 + cue.duration_ms, "", cue_id=cue.cue_id,
                          image=cue.image, position=cue.position) for i, cue in enumerate(reference)]
    target = _as_text(spread, texts, lambda c: (c.start_ms + 300, c.end_ms + 300))
    measurement = measure_subtitle_sync(spread, target, signatures=signatures)
    assert COARSE_ACTIVITY_WARNING in measurement.warnings


def test_anchor_margin_is_judged_on_final_scores_beyond_the_raw_preselection() -> None:
    """Trois images très corrélées mais pénalisées (lignes, position) devant la vraie concurrente : la marge se juge
    sur les deux meilleures ressemblances définitives, jamais sur une présélection brute."""
    from core.subtitles import match as match_mod

    rng = np.random.default_rng(21)
    base = _thumb(rng, 1)
    signature = _signature(base, ("un deux trois quatre",))
    reference = [SubtitleCue(1000, 2000, "", cue_id=("r", 0), image="ref")]
    target, signatures = [], {"ref": signature}
    for index in range(3):  # corrélation brute ≈ 1, ressemblance divisée par les pénalités
        key = f"penalized{index}"
        signatures[key] = ImageSignature(signature.box, ((0.0, 0.4), (0.6, 1.0)), (0.4, 0.4), "top",
                                         np.clip(base + rng.normal(0, 0.002, base.shape), 0, 1).astype(np.float32),
                                         signature.pixels)
        target.append(SubtitleCue(10_000 * (index + 1), 10_000 * (index + 1) + 1000, "", cue_id=("t", index),
                                  image=key))
    for index, noise in ((3, 0.03), (4, 0.035)):  # deux concurrentes proches : marge réelle < 0,05
        key = f"close{index}"
        signatures[key] = ImageSignature(signature.box, signature.lines, signature.ink, signature.position,
                                         np.clip(base + rng.normal(0, noise, base.shape), 0, 1).astype(np.float32),
                                         signature.pixels)
        target.append(SubtitleCue(10_000 * (index + 1), 10_000 * (index + 1) + 1000, "", cue_id=("t", index),
                                  image=key))
    guard = match_mod._Cancel(None)
    ref_items, tgt_items = match_mod._items(reference, guard, signatures), match_mod._items(target, guard, signatures)
    for item in (*ref_items, *tgt_items):
        item.unique = True
    scores = sorted((match_mod._image_score(ref_items[0], item) for item in tgt_items), reverse=True)
    assert scores[0] >= 0.9 and scores[0] - scores[1] < 0.05  # cas construit
    assert match_mod._image_anchor_pairs(ref_items, tgt_items, guard) == []
    signatures["close4"] = ImageSignature(signature.box, (), (), "top", base, (1, 100))  # concurrente écartée
    tgt_items = match_mod._items(target, guard, signatures)
    for item in tgt_items:
        item.unique = True
    assert [(i, j) for i, j, _score in match_mod._image_anchor_pairs(ref_items, tgt_items, guard)] == [(0, 3)]


def test_anchor_search_stops_once_no_candidate_can_change_the_decision(monkeypatch) -> None:
    """Cinquante images quasi identiques (corrélations ≈ 0,99) : deux ressemblances suffisent à rendre la marge
    impossible, l'examen s'arrête là (coût borné) ; aucune ancre."""
    from core.subtitles import match as match_mod

    rng = np.random.default_rng(33)
    base = _thumb(rng, 1)
    signature = _signature(base, ("un deux trois quatre",))
    signatures = {"ref": signature}
    target = []
    for index in range(50):
        key = f"twin{index}"
        signatures[key] = ImageSignature(signature.box, signature.lines, signature.ink, signature.position,
                                         np.clip(base + rng.normal(0, 0.002, base.shape), 0, 1).astype(np.float32),
                                         signature.pixels)
        target.append(SubtitleCue(70_000 * (index + 1), 70_000 * (index + 1) + 1000, "", cue_id=("t", index),
                                  image=key))
    reference = [SubtitleCue(1000, 2000, "", cue_id=("r", 0), image="ref")]
    guard = match_mod._Cancel(None)
    ref_items, tgt_items = match_mod._items(reference, guard, signatures), match_mod._items(target, guard, signatures)
    assert ref_items[0].unique and all(item.unique for item in tgt_items)
    calls = []
    real = match_mod._image_score
    monkeypatch.setattr(match_mod, "_image_score", lambda a, b: calls.append(1) or real(a, b))
    assert match_mod._image_anchor_pairs(ref_items, tgt_items, guard) == [] and len(calls) == 2


def test_uniform_thumbnails_are_never_anchors() -> None:
    """Vignette uniforme fractionnaire (0,3 partout) : jamais une ancre, quel que soit le résidu d'arrondi."""
    from core.subtitles import match as match_mod

    uniform = np.full((16, 128), 0.3, dtype=np.float32)
    signatures = {"u": _signature(uniform, ("un deux trois quatre cinq",))}
    cues = [SubtitleCue(1000, 2000, "", cue_id=("r", 0), image="u")]
    items = match_mod._items(cues, match_mod._Cancel(None), signatures)
    assert not items[0].unique and not match_mod._image_vectors(items).any()
