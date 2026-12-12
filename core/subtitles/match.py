"""Appariement réplique par réplique de deux pistes de sous-titres texte (sans Qt).

La cible est recalée sur la référence : calibration ``SyncCalibration`` (sortie = instant source de la cible ×
rapport de cadence + décalage du segment). Étapes :

1. **Rapport de cadence** évalué d'abord (1, vidéos, conversions usuelles ; refus ou choix explicite respectés) :
   temps de la cible mis à l'échelle, ancrage sur tout le film (une dérive de 200 s devient un écart constant).
2. **Ancrage** : répliques uniques (≥ 8 caractères normalisés, sans doublon à ±60 s) appariées sur le texte ; écarts
   regroupés (histogramme) et pics de la corrélation d'activité ; écart global retenu avec sa marge.
3. **Alignement** monotone (chaîne de poids maximal) dans une bande autour de l'écart local (±2 s, ±10 s sans
   ancre), groupes 1↔2 et 2↔1 ; **réancrage** des zones durablement sans couple (recherche à ±45 s).
4. **Segments** d'écart constant (≥ 5 couples ou 30 s, médiane) ; **jonctions** placées là où aucune réplique cible
   n'est coupée ou retirée et où aucune réplique de référence ne tombe dans un silence ajouté (vérifié sur la
   calibration candidate), sinon jonction **à relire**.
5. **Repli** (trop peu de couples, couverture ou confiance insuffisantes) : corrélation historique fournie par
   l'appelant, calibration inchangée, ses jonctions passées au même contrôle de sûreté.

Langues différentes : indices neutres (nombres, noms propres, ♪, ponctuation, lignes, durées, écarts) au lieu du
texte (méthode ``layout``).
"""
from __future__ import annotations

import bisect
import difflib
import math
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import Callable, Sequence

import numpy as np

from core.subtitles.cues import CANCELLED_MESSAGE, SubtitleCue, SubtitleSyncError
from core.workflows.cadence import CadenceMismatch, manual_cadence_choices
from core.workflows.sync_calibration import SyncCalibration, SyncSegment

#: Seuils du plan (lot A2).
MIN_UNIQUE_CHARS = 8
UNIQUE_WINDOW_MS = 60_000.0
ANCHORED_BAND_MS = 2_000.0
FREE_BAND_MS = 10_000.0
REANCHOR_BAND_MS = 45_000.0
REANCHOR_MIN_MS = 60_000.0
REANCHOR_MIN_CUES = 20
MAX_CANDIDATES = 8
SEGMENT_MIN_PAIRS = 5
SEGMENT_MIN_MS = 30_000.0
MARGIN = 0.20
FALLBACK_MIN_PAIRS = 20
FALLBACK_MIN_SHARE = 0.30
FALLBACK_MIN_CONFIDENCE = 0.5
MIN_COVERAGE = 0.80
COVERAGE_BIN_MS = 60_000.0
#: Activité de corrélation bornée (créneaux de 20 ms, ≈ 46 h) : au-delà, créneaux plus larges.
MAX_ACTIVITY_BINS = 1 << 23
_LOCAL_WINDOW_MS = 120_000.0
_NEAREST = 5
_CANCEL_EVERY = 64
_GROUP_PENALTY = 0.05
_MIN_TEXT_SCORE = 0.5
_MIN_LAYOUT_SCORE = 0.55

LOW_MARGIN_WARNING = "Ancrage peu marqué : plusieurs écarts possibles, confiance réduite."
CADENCE_CONFLICT_WARNING = ("Les répliques suggèrent une autre conversion de cadence que celle des vidéos : "
                            "conversion des vidéos conservée.")
COARSE_ACTIVITY_WARNING = "Piste très longue : corrélation d'activité sur des créneaux élargis."
REVIEW_JUNCTION_WARNING = "Jonction à relire : aucune position ne laisse toutes les répliques intactes."
MATCH_WARNINGS = (LOW_MARGIN_WARNING, CADENCE_CONFLICT_WARNING, COARSE_ACTIVITY_WARNING, REVIEW_JUNCTION_WARNING)

CueId = tuple[str, int]


# ── Normalisation et similarité ─────────────────────────────────────────────────────────────────────────────────
_BRACKETED = re.compile(r"[\[(][^\])]{0,80}[\])]")
_SPEAKER = re.compile(r"(?m)^\s*[-–—]?\s*[A-ZÀ-ÖØ-Þ][A-ZÀ-ÖØ-Þ0-9 .'’-]{1,30}\s*:\s*")
_DASHES = re.compile(r"(?m)^\s*[-–—]+\s*")
_NON_WORD = re.compile(r"[^\w\s]+", re.UNICODE)
_SPACES = re.compile(r"\s+")
_MARKUP = re.compile(r"\{[^}]*\}|<[^>]*>")


def normalize_text(text: str) -> str:
    """Texte comparable : descriptions sonores, locuteurs (« NOM : »), tirets de dialogue et ponctuation retirés,
    NFKC + casse + diacritiques effacés, espaces fusionnées."""
    text = _MARKUP.sub("", text.replace("\\N", "\n").replace("\\n", "\n"))
    text = _BRACKETED.sub(" ", text)
    text = _SPEAKER.sub("", text)
    text = _DASHES.sub("", text)
    text = unicodedata.normalize("NFKC", text).casefold()
    text = "".join(char for char in unicodedata.normalize("NFD", text) if unicodedata.category(char) != "Mn")
    text = _NON_WORD.sub(" ", text)
    return _SPACES.sub(" ", text).strip()


def _trigrams(text: str) -> frozenset[str]:
    padded = f"  {text} "
    return frozenset(padded[index:index + 3] for index in range(len(padded) - 2))


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def text_similarity(a: str, b: str) -> float:
    """Similarité de deux textes normalisés (0–1) : trigrammes puis alignement de caractères."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    tri = _jaccard(_trigrams(a), _trigrams(b))
    if tri < 0.15:
        return tri
    return max(tri, difflib.SequenceMatcher(None, a, b, autojunk=False).ratio())


_NUMBER = re.compile(r"\d+")
_WORD = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class _Layout:
    """Indices neutres d'une réplique, comparables d'une langue à l'autre."""

    numbers: frozenset[str]
    names: frozenset[str]
    music: bool
    question: bool
    exclamation: bool
    ellipsis: bool
    lines: int


def _layout(cue: SubtitleCue) -> _Layout:
    text = cue.plain or cue.text.replace("\n", " ")
    names: set[str] = set()
    for sentence in re.split(r"[.!?…]+\s*", text):
        words = _WORD.findall(sentence)
        names.update(word.casefold() for word in words[1:] if word[:1].isupper() and len(word) > 1)
    return _Layout(frozenset(_NUMBER.findall(text)), frozenset(names), "♪" in text, "?" in text, "!" in text,
                   "…" in text or "..." in text, max(1, len(cue.lines) or text.count("\n") + 1))


def layout_similarity(a: SubtitleCue, b: SubtitleCue, la: _Layout, lb: _Layout, gap_a: float, gap_b: float,
                      ratio: float = 1.0) -> float:
    """Similarité d'indices neutres (langues différentes)."""
    score = 0.0
    if la.names or lb.names:
        score += 0.30 * _jaccard(la.names, lb.names)
    else:
        score += 0.15
    if la.numbers or lb.numbers:
        score += 0.15 * (1.0 if la.numbers == lb.numbers else 0.0)
    else:
        score += 0.10
    marks = sum(1 for x, y in ((la.music, lb.music), (la.question, lb.question), (la.exclamation, lb.exclamation),
                               (la.ellipsis, lb.ellipsis)) if x == y)
    score += 0.15 * marks / 4
    score += 0.10 * (1.0 if la.lines == lb.lines else 0.0)
    da, db = a.duration_ms, b.duration_ms * ratio
    score += 0.15 * (min(da, db) / max(da, db) if max(da, db) > 0 else 1.0)
    ga, gb = min(gap_a, 10_000.0), min(gap_b * ratio, 10_000.0)
    score += 0.15 * (1.0 - min(1.0, abs(ga - gb) / 2_000.0))
    return score


# ── Résultat ────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class CuePair:
    """Couple apparié : identifiants des répliques (groupes 1↔2 / 2↔1), écarts sur l'axe de la référence (ms ;
    cible mise à l'échelle et décalée par la calibration), score et nature (``text``, ``layout``, ``group``)."""

    reference_ids: tuple[CueId, ...]
    target_ids: tuple[CueId, ...]
    delta_start_ms: float
    delta_end_ms: float
    score: float
    kind: str


@dataclass(frozen=True)
class ReviewJunction:
    """Jonction sans position sûre : index du segment qui commence, instant de sortie, durées de répliques touchées
    (appariées, non appariées) à la meilleure position retenue."""

    segment_index: int
    output_ms: float
    touched_matched_ms: float
    touched_unmatched_ms: float

    def output_range_ms(self, margin_ms: float = 2_000.0) -> tuple[float, float]:
        return max(0.0, self.output_ms - margin_ms), self.output_ms + margin_ms


@dataclass(frozen=True)
class SubtitleSyncMeasurement:
    calibration: SyncCalibration
    pairs: tuple[CuePair, ...]
    unmatched_reference: tuple[CueId, ...]
    unmatched_target: tuple[CueId, ...]
    review_junctions: tuple[ReviewJunction, ...]
    cadence: CadenceMismatch | None
    #: ``none``, ``explicit``, ``video`` ou ``inferred``.
    cadence_provenance: str
    confidence: float
    #: ``text``, ``layout`` ou ``correlation`` (repli).
    method: str
    correlation_confidence: float | None = None
    warnings: tuple[str, ...] = ()

    def review_ranges_ms(self) -> tuple[tuple[float, float], ...]:
        return tuple(junction.output_range_ms() for junction in self.review_junctions)


@dataclass(frozen=True)
class CadenceOptions:
    """Rapports de cadence à évaluer. ``explicit`` : choix imposé ; ``refused`` : refus explicite (rapport 1 seul) ;
    ``video`` : conversion d'après les vidéos, prioritaire si ``video_auto`` (conversion automatique active)."""

    video: CadenceMismatch | None = None
    video_auto: bool = False
    explicit: CadenceMismatch | None = None
    refused: bool = False
    choices: tuple[CadenceMismatch, ...] = field(default_factory=manual_cadence_choices)


#: Repli historique : ``(rapport de cadence) -> (calibration de l'ancien scan, confiance de la corrélation)``.
HistoricFallback = Callable[[float], tuple[SyncCalibration, float]]


# ── Préparation ─────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class _Item:
    index: int
    cue: SubtitleCue
    start: float
    end: float
    norm: str
    grams: frozenset[str]
    layout: _Layout
    gap: float
    unique: bool = False


def _items(cues: Sequence[SubtitleCue], ratio: float = 1.0) -> list[_Item]:
    items: list[_Item] = []
    previous_end: float | None = None
    for index, cue in enumerate(cues):
        norm = normalize_text(cue.plain or cue.text)
        gap = cue.start_ms - previous_end if previous_end is not None else 10_000.0
        items.append(_Item(index, cue, cue.start_ms * ratio, cue.end_ms * ratio, norm, _trigrams(norm),
                           _layout(cue), max(0.0, gap)))
        previous_end = cue.end_ms
    by_text: dict[str, list[float]] = defaultdict(list)
    for item in items:
        by_text[item.norm].append(item.start)
    for item in items:
        if len(item.norm) < MIN_UNIQUE_CHARS:
            continue
        starts = by_text[item.norm]
        item.unique = sum(1 for start in starts if abs(start - item.start) <= UNIQUE_WINDOW_MS) == 1
    return items


def _cue_id(item: _Item) -> CueId:
    return item.cue.cue_id if item.cue.cue_id is not None else ("", item.index)


class _Cancel:
    def __init__(self, cancel: Callable[[], bool] | None) -> None:
        self._cancel = cancel
        self._count = 0

    def tick(self) -> None:
        self._count += 1
        if self._cancel is not None and self._count % _CANCEL_EVERY == 0 and self._cancel():
            raise SubtitleSyncError(CANCELLED_MESSAGE)

    def check(self) -> None:
        if self._cancel is not None and self._cancel():
            raise SubtitleSyncError(CANCELLED_MESSAGE)


def same_language(reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue], reference_language: str | None,
                  target_language: str | None) -> bool:
    """Même langue d'après les étiquettes (``language_key``) ; ``und`` tranché par le recouvrement des trigrammes
    des deux pistes."""
    from core.lang_tags import language_key

    a, b = language_key(reference_language), language_key(target_language)
    if a and b and a != "und" and b != "und":
        return a == b
    sample_a = frozenset().union(*(_trigrams(normalize_text(cue.plain or cue.text)) for cue in reference[:400]))
    sample_b = frozenset().union(*(_trigrams(normalize_text(cue.plain or cue.text)) for cue in target[:400]))
    return _jaccard(sample_a, sample_b) >= 0.35


# ── Corrélation d'activité (pics) ───────────────────────────────────────────────────────────────────────────────
def activity_peaks(reference: Sequence[_Item], target: Sequence[_Item], *, max_offset_ms: float,
                   count: int = 3) -> tuple[list[tuple[float, float]], bool]:
    """Pics de corrélation des activités (écart à ajouter à la cible, score normalisé), du meilleur au moins bon ;
    second élément : créneaux élargis (mémoire bornée)."""
    if not reference or not target:
        return [], False
    total = max(max(item.end for item in reference), max(item.end for item in target)) + max_offset_ms + 1000.0
    bin_ms = 20.0
    coarse = False
    while total / bin_ms > MAX_ACTIVITY_BINS:
        bin_ms *= 2
        coarse = True
    n = int(math.ceil(total / bin_ms))

    def activity(items: Sequence[_Item]) -> np.ndarray:
        values = np.zeros(n, dtype=np.float32)
        for item in items:
            a = max(0, min(n - 1, int(round(item.start / bin_ms))))
            b = max(0, min(n, int(round(item.end / bin_ms))))
            if b > a:
                values[a:b] = 1.0
        return values - float(values.mean())

    a, b = activity(reference), activity(target)
    size = 1 << (2 * n - 1).bit_length()
    corr = np.fft.irfft(np.fft.rfft(a, size) * np.conj(np.fft.rfft(b, size)), size)
    limit = max(1, int(round(max_offset_ms / bin_ms)))
    lags = np.arange(-limit, limit + 1)
    norm = float(np.sqrt(float((a * a).sum()) * float((b * b).sum()))) or 1.0
    scores = corr[lags % size] / norm
    peaks: list[tuple[float, float]] = []
    order = np.argsort(-scores)
    for position in order:
        lag_ms = float(lags[position] * bin_ms)
        if all(abs(lag_ms - other) > 1000.0 for other, _score in peaks):
            peaks.append((lag_ms, float(scores[position])))
        if len(peaks) >= count:
            break
    return peaks, coarse


# ── Ancrage ─────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class _Anchor:
    ref_time: float
    offset: float
    score: float


def _text_anchors(reference: list[_Item], target: list[_Item], cancel: _Cancel) -> list[tuple[_Item, _Item, float]]:
    """Couples de répliques uniques au texte identique ou très proche, sans contrainte de temps."""
    unique_targets = [item for item in target if item.unique]
    exact: dict[str, list[_Item]] = defaultdict(list)
    for item in unique_targets:
        exact[item.norm].append(item)
    index = _rare_gram_index(unique_targets)
    anchors: list[tuple[_Item, _Item, float]] = []
    for ref in reference:
        cancel.tick()
        if not ref.unique:
            continue
        same = exact.get(ref.norm)
        if same is not None and len(same) == 1:
            anchors.append((ref, same[0], 1.0))
            continue
        counts: dict[int, int] = defaultdict(int)
        for gram in ref.grams:
            for position in index.get(gram, ()):
                counts[position] += 1
        if not counts:
            continue
        best = max(counts, key=lambda position: counts[position])
        candidate = unique_targets[best]
        score = _jaccard(ref.grams, candidate.grams)
        if score >= 0.6:
            anchors.append((ref, candidate, score))
    return anchors


def _rare_gram_index(items: Sequence[_Item]) -> dict[str, list[int]]:
    """Index trigramme → positions, limité aux trigrammes rares (fréquence ≤ max(20, 2 %)) : recherche bornée."""
    index: dict[str, list[int]] = defaultdict(list)
    for position, item in enumerate(items):
        for gram in item.grams:
            index[gram].append(position)
    limit = max(20, int(0.02 * len(items)))
    return {gram: positions for gram, positions in index.items() if len(positions) <= limit}


def _offset_peaks(offsets: Sequence[float], weights: Sequence[float], *, width_ms: float = 300.0,
                  count: int = 5) -> list[tuple[float, float]]:
    """Écarts les plus soutenus (fenêtre glissante ``width_ms``) : (écart médian du pic, poids)."""
    if not offsets:
        return []
    pairs = sorted(zip(offsets, weights))
    values = [value for value, _weight in pairs]
    cumulative = np.cumsum([0.0, *(weight for _value, weight in pairs)])
    windows: list[tuple[float, float]] = []
    for start, value in enumerate(values):
        stop = bisect.bisect_right(values, value + width_ms)
        windows.append((float(cumulative[stop] - cumulative[start]), float(np.median(values[start:stop]))))
    windows.sort(reverse=True)
    peaks: list[tuple[float, float]] = []
    for weight, center in windows:
        if all(abs(center - other) > 1000.0 for other, _weight in peaks):
            peaks.append((center, weight))
        if len(peaks) >= count:
            break
    return peaks


def _margin(scores: Sequence[float]) -> float:
    ordered = sorted(scores, reverse=True)
    if not ordered or ordered[0] <= 0:
        return 0.0
    if len(ordered) == 1:
        return 1.0
    return (ordered[0] - ordered[1]) / ordered[0]


# ── Alignement ──────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class _Edge:
    i0: int
    i1: int
    j0: int
    j1: int
    score: float
    kind: str


class _MaxTree:
    """Arbre de Fenwick du maximum (préfixes) : (valeur, index d'arête)."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.tree: list[tuple[float, int]] = [(0.0, -1)] * (size + 1)

    def update(self, position: int, value: tuple[float, int]) -> None:
        position += 1
        while position <= self.size:
            if value[0] > self.tree[position][0]:
                self.tree[position] = value
            position += position & -position

    def query(self, position: int) -> tuple[float, int]:
        """Maximum sur les positions ``0..position`` (``-1`` : vide)."""
        best = (0.0, -1)
        position += 1
        while position > 0:
            if self.tree[position][0] > best[0]:
                best = self.tree[position]
            position -= position & -position
        return best


def _best_chain(edges: list[_Edge], target_count: int) -> list[_Edge]:
    """Chaîne monotone de poids maximal (références et cibles strictement croissantes, groupes compris)."""
    if not edges:
        return []
    by_start = sorted(range(len(edges)), key=lambda k: (edges[k].i0, edges[k].j0))
    by_end = sorted(range(len(edges)), key=lambda k: edges[k].i1)
    tree = _MaxTree(target_count)
    best = [0.0] * len(edges)
    previous = [-1] * len(edges)
    pointer = 0
    for k in by_start:
        edge = edges[k]
        while pointer < len(by_end) and edges[by_end[pointer]].i1 < edge.i0:
            done = by_end[pointer]
            tree.update(edges[done].j1, (best[done], done))
            pointer += 1
        value, origin = tree.query(edge.j0 - 1) if edge.j0 > 0 else (0.0, -1)
        best[k] = value + edge.score
        previous[k] = origin
    chain: list[_Edge] = []
    k = max(range(len(edges)), key=lambda position: best[position])
    while k >= 0:
        chain.append(edges[k])
        k = previous[k]
    return chain[::-1]


class _Aligner:
    def __init__(self, reference: list[_Item], target: list[_Item], same: bool, cancel: _Cancel,
                 ratio: float) -> None:
        self.reference, self.target, self.same, self.cancel, self.ratio = reference, target, same, cancel, ratio
        self.target_starts = [item.start for item in target]
        self.index = _rare_gram_index(target) if same else {}

    def similarity(self, ref: _Item, tgt: _Item) -> float:
        if self.same:
            if not ref.norm or not tgt.norm:
                return 0.0
            if ref.norm == tgt.norm:
                return 1.0
            tri = _jaccard(ref.grams, tgt.grams)
            if tri < 0.15:
                return tri
            score = max(tri, difflib.SequenceMatcher(None, ref.norm, tgt.norm, autojunk=False).ratio())
            # Nombres différents (« 412 » / « 415 ») : textes proches mais distincts.
            if ref.layout.numbers and tgt.layout.numbers and ref.layout.numbers != tgt.layout.numbers:
                score *= 0.5
            return score
        return layout_similarity(ref.cue, tgt.cue, ref.layout, tgt.layout, ref.gap, tgt.gap, self.ratio)

    def candidates(self, ref: _Item, offset: float, band: float) -> list[tuple[int, float]]:
        """Cibles dans la bande (début mis à l'échelle + écart local), les ``MAX_CANDIDATES`` meilleures."""
        low = bisect.bisect_left(self.target_starts, ref.start - offset - band)
        high = bisect.bisect_right(self.target_starts, ref.start - offset + band)
        if high <= low:
            return []
        positions: Sequence[int] = range(low, high)
        if self.same and high - low > MAX_CANDIDATES * 3:
            shared: dict[int, int] = defaultdict(int)
            for gram in ref.grams:
                for position in self.index.get(gram, ()):
                    if low <= position < high:
                        shared[position] += 1
            positions = sorted(shared, key=lambda position: -shared[position])[:MAX_CANDIDATES * 3]
        threshold = _MIN_TEXT_SCORE if self.same else _MIN_LAYOUT_SCORE
        scored = []
        for position in positions:
            tgt = self.target[position]
            score = self.similarity(ref, tgt)
            deviation = abs(ref.start - tgt.start - offset)
            score -= 0.1 * min(1.0, deviation / max(band, 1.0))
            if score >= threshold:
                scored.append((position, score))
        scored.sort(key=lambda value: -value[1])
        return scored[:MAX_CANDIDATES]

    def edges(self, offsets: Sequence[tuple[float, float]]) -> list[_Edge]:
        """Arêtes candidates (1↔1, puis groupes 1↔2 / 2↔1 meilleurs que leurs composantes) ; ``offsets`` :
        (écart local, bande) par réplique de référence."""
        kind = "text" if self.same else "layout"
        edges: list[_Edge] = []
        singles: dict[tuple[int, int], float] = {}
        for i, ref in enumerate(self.reference):
            self.cancel.tick()
            offset, band = offsets[i]
            for j, score in self.candidates(ref, offset, band):
                singles[(i, j)] = score
                edges.append(_Edge(i, i, j, j, score, kind))
        if not self.same:
            return edges
        for (i, j), score in list(singles.items()):
            ref, tgt = self.reference[i], self.target[j]
            if j + 1 < len(self.target):
                nxt = self.target[j + 1]
                joined = text_similarity(ref.norm, f"{tgt.norm} {nxt.norm}".strip()) - _GROUP_PENALTY
                if joined > max(score, singles.get((i, j + 1), 0.0)) + 0.1:
                    edges.append(_Edge(i, i, j, j + 1, joined, "group"))
            if i + 1 < len(self.reference):
                nxt_ref = self.reference[i + 1]
                joined = text_similarity(f"{ref.norm} {nxt_ref.norm}".strip(), tgt.norm) - _GROUP_PENALTY
                if joined > max(score, singles.get((i + 1, j), 0.0)) + 0.1:
                    edges.append(_Edge(i, i + 1, j, j, joined, "group"))
        return edges


def _local_offsets(reference: list[_Item], anchors: list[_Anchor], global_offset: float,
                   zones: set[int] | None = None) -> list[tuple[float, float]]:
    """(écart, bande) par réplique de référence : médiane des ancres à ±120 s (bande ±2 s), sinon écart global
    (±10 s) ; réplique d'une zone à réancrer : écart global, bande ±45 s."""
    times = [anchor.ref_time for anchor in anchors]
    values: list[tuple[float, float]] = []
    for position, item in enumerate(reference):
        if zones is not None and position in zones:
            values.append((global_offset, REANCHOR_BAND_MS))
            continue
        low = bisect.bisect_left(times, item.start - _LOCAL_WINDOW_MS)
        high = bisect.bisect_right(times, item.start + _LOCAL_WINDOW_MS)
        if high > low:
            # Médiane des ancres les plus proches (et non de toute la fenêtre) : juste après une coupe, l'écart des
            # répliques qui suivent l'emporte sur celui des répliques d'avant.
            nearest = sorted(anchors[low:high], key=lambda anchor: abs(anchor.ref_time - item.start))[:_NEAREST]
            values.append((float(np.median([anchor.offset for anchor in nearest])), ANCHORED_BAND_MS))
        else:
            values.append((global_offset, FREE_BAND_MS))
    return values


def _unmatched_zones(reference: list[_Item], matched: set[int]) -> set[int]:
    """Répliques de référence des zones durablement sans couple (≥ 60 s ou ≥ 20 répliques consécutives)."""
    zones: set[int] = set()
    run: list[int] = []
    for position, item in enumerate([*reference, None]):
        if item is not None and position not in matched:
            run.append(position)
            continue
        if run:
            span = reference[run[-1]].end - reference[run[0]].start
            if len(run) >= REANCHOR_MIN_CUES or span >= REANCHOR_MIN_MS:
                zones.update(run)
            run = []
    return zones


def _coverage(reference: list[_Item], target: list[_Item], chain: list[_Edge]) -> float:
    """Part des créneaux de 60 s de la durée commune portant au moins un couple."""
    if not chain:
        return 0.0
    start = max(reference[0].start, target[0].start)
    stop = min(reference[-1].end, target[-1].end)
    if stop <= start:
        return 0.0
    bins = {int((reference[position].start - start) // COVERAGE_BIN_MS)
            for position in range(len(reference)) if start <= reference[position].start < stop}
    if not bins:
        return 0.0
    covered = {int((reference[edge.i0].start - start) // COVERAGE_BIN_MS) for edge in chain}
    return len(bins & covered) / len(bins)


# ── Segments et jonctions ───────────────────────────────────────────────────────────────────────────────────────
def _pair_offset(reference: list[_Item], target: list[_Item], edge: _Edge) -> float:
    return reference[edge.i0].start - target[edge.j0].start


def _segments(reference: list[_Item], target: list[_Item], chain: list[_Edge],
              detect_cuts: bool) -> tuple[list[list[_Edge]], list[_Edge]]:
    """Segments d'écart constant (≥ 5 couples ou 30 s) et couples écartés comme aberrants."""
    if not chain:
        return [], []
    if not detect_cuts:
        offsets = np.array([_pair_offset(reference, target, edge) for edge in chain])
        median = float(np.median(offsets))
        mad = float(np.median(np.abs(offsets - median)))
        limit = max(250.0, 6 * mad)
        kept = [edge for edge, value in zip(chain, offsets) if abs(value - median) <= limit]
        return [kept or chain], [edge for edge in chain if edge not in kept]
    segments: list[list[_Edge]] = [[]]
    pending: list[_Edge] = []
    outliers: list[_Edge] = []

    def band_of(group: list[_Edge]) -> tuple[float, float]:
        values = np.array([_pair_offset(reference, target, edge) for edge in group[-15:]])
        median = float(np.median(values))
        mad = float(np.median(np.abs(values - median)))
        return median, max(80.0, 4 * mad)

    for edge in chain:
        value = _pair_offset(reference, target, edge)
        current = segments[-1]
        if not current:
            current.append(edge)
            continue
        center, tol = band_of(current)
        if abs(value - center) <= tol:
            outliers.extend(pending)
            pending = []
            current.append(edge)
            continue
        pending.append(edge)
        pending_values = np.array([_pair_offset(reference, target, item) for item in pending])
        pending_median = float(np.median(pending_values))
        while pending and abs(_pair_offset(reference, target, pending[0]) - pending_median) > 80.0:
            outliers.append(pending.pop(0))
            if pending:
                pending_median = float(np.median([_pair_offset(reference, target, item) for item in pending]))
        if pending:
            span = reference[pending[-1].i1].end - reference[pending[0].i0].start
            if len(pending) >= SEGMENT_MIN_PAIRS or span >= SEGMENT_MIN_MS:
                segments.append(pending)
                pending = []
    outliers.extend(pending)

    def group_span(group: list[_Edge]) -> float:
        return reference[group[-1].i1].end - reference[group[0].i0].start

    def group_median(group: list[_Edge]) -> float:
        return float(np.median([_pair_offset(reference, target, edge) for edge in group]))

    valid = [group for group in segments
             if group and (len(group) >= SEGMENT_MIN_PAIRS or group_span(group) >= SEGMENT_MIN_MS)]
    if not valid:
        valid = [max(segments, key=len)] if any(segments) else []
    outliers.extend(edge for group in segments if group not in valid for edge in group)
    # Segments voisins de même écart (séparés par un groupe écarté) : réunis.
    merged: list[list[_Edge]] = []
    for group in valid:
        if merged and abs(group_median(merged[-1]) - group_median(group)) <= 80.0:
            merged[-1] = merged[-1] + group
        else:
            merged.append(group)
    return merged, outliers


@dataclass(frozen=True)
class _Touch:
    matched_ms: float
    unmatched_ms: float

    @property
    def safe(self) -> bool:
        return self.matched_ms <= 0.5 and self.unmatched_ms <= 0.5


def junction_touch(calibration: SyncCalibration, reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue],
                   junction_index: int, matched_reference: set[int], matched_target: set[int]) -> _Touch:
    """Répliques touchées par la jonction ``junction_index`` (début du segment) de ``calibration`` : cible à cheval sur
    l'instant source de la jonction ou dont une partie n'est plus jouée (saut négatif), référence tombant dans un
    silence ajouté (saut positif). Durées touchées (ms) des répliques appariées et non appariées."""
    segments = calibration.segments
    source = segments[junction_index].start_ms
    previous, current = segments[junction_index - 1], segments[junction_index]
    ratio = calibration.cadence_mismatch.time_stretch_ratio if calibration.cadence_mismatch else 1.0
    matched = unmatched = 0.0
    jump = current.shift_ms - previous.shift_ms
    removed_end = source + max(0.0, -jump) / ratio
    for position, cue in enumerate(target):
        touched = 0.0
        if cue.start_ms < source < cue.end_ms:
            touched = cue.duration_ms
        elif jump < 0 and cue.start_ms < removed_end and cue.end_ms > source:
            touched = min(cue.end_ms, removed_end) - max(cue.start_ms, source)
        if touched > 0:
            if position in matched_target:
                matched += touched
            else:
                unmatched += touched
    if jump > 0:
        silence_start = source * ratio + previous.shift_ms
        silence_end = source * ratio + current.shift_ms
        for position, cue in enumerate(reference):
            touched = min(cue.end_ms, silence_end) - max(cue.start_ms, silence_start)
            if touched > 0:
                if position in matched_reference:
                    matched += touched
                else:
                    unmatched += touched
    return _Touch(matched, unmatched)


def _place_junction(segments: list[SyncSegment], shift: float, gap: tuple[float, float],
                    calibration_of: Callable[[list[SyncSegment]], SyncCalibration],
                    reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue], matched_reference: set[int],
                    matched_target: set[int]) -> tuple[SyncSegment, _Touch]:
    """Instant source de la jonction dans l'intervalle ``gap`` (fin de la dernière réplique du segment précédent,
    début de la première du suivant) : position sûre la plus centrale, sinon celle qui touche le moins de répliques
    appariées puis non appariées."""
    low, high = gap
    if high <= low:
        high = low + 1.0
    points = {low, high, (low + high) / 2}
    for cue in target:
        if low <= cue.end_ms <= high:
            points.add(cue.end_ms)
        if low <= cue.start_ms <= high:
            points.add(cue.start_ms)
    ratio_jump = shift - segments[-1].shift_ms
    candidates = sorted(points)
    if ratio_jump < 0:  # saut négatif : la plage retirée commence au plus tôt après la dernière réplique
        candidates += [point + 1.0 for point in candidates]
    center = (low + high) / 2
    best: tuple[tuple[float, float, float], SyncSegment, _Touch] | None = None
    for point in candidates:
        if point <= segments[-1].start_ms:
            continue
        segment = SyncSegment(round(point, 3), shift)
        calibration = calibration_of([*segments, segment])
        touch = junction_touch(calibration, reference, target, len(segments), matched_reference, matched_target)
        key = (touch.matched_ms, touch.unmatched_ms, abs(point - center))
        if best is None or key < best[0]:
            best = (key, segment, touch)
    assert best is not None
    return best[1], best[2]


# ── Point d'entrée ──────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class _RatioResult:
    cadence: CadenceMismatch | None
    ratio: float
    score: float
    peaks: list[tuple[float, float]]
    anchors: list[_Anchor]
    coarse: bool


def _ratio_candidates(options: CadenceOptions) -> list[CadenceMismatch | None]:
    if options.explicit is not None:
        return [options.explicit]
    if options.refused:
        return [None]
    values: list[CadenceMismatch | None] = [None]
    for cadence in (options.video, *options.choices):
        if cadence is None:
            continue
        if all(abs(_ratio(cadence) - _ratio(other)) > 1e-6 for other in values):
            values.append(cadence)
    return values


def _ratio(cadence: CadenceMismatch | None) -> float:
    return cadence.time_stretch_ratio if cadence is not None else 1.0


def measure_subtitle_sync(
    reference: Sequence[SubtitleCue],
    target: Sequence[SubtitleCue],
    *,
    reference_language: str | None = None,
    target_language: str | None = None,
    detect_cuts: bool = True,
    cadence: CadenceOptions | None = None,
    fallback: HistoricFallback | None = None,
    cancel: Callable[[], bool] | None = None,
) -> SubtitleSyncMeasurement:
    """Mesure la synchro de ``target`` sur ``reference`` (voir le module). ``fallback`` : corrélation historique
    (ancien ``scan``) utilisée quand l'appariement ne suffit pas ; sans elle, l'appariement est rendu tel quel."""
    guard = _Cancel(cancel)
    options = cadence or CadenceOptions()
    if not reference or not target:
        raise SubtitleSyncError("Sous-titres insuffisants pour la corrélation.")
    reference = sorted(reference, key=lambda cue: (cue.start_ms, cue.end_ms))
    target = sorted(target, key=lambda cue: (cue.start_ms, cue.end_ms))
    same = same_language(reference, target, reference_language, target_language)
    ref_items = _items(reference)
    guard.check()

    # 1–2. Rapport de cadence et ancrage global, évalués ensemble.
    results: list[_RatioResult] = []
    for cadence_value in _ratio_candidates(options):
        ratio = _ratio(cadence_value)
        tgt_items = _items(target, ratio)
        anchors: list[_Anchor] = []
        peaks: list[tuple[float, float]] = []
        coarse = False
        if same:
            text_pairs = _text_anchors(ref_items, tgt_items, guard)
            anchors = sorted((_Anchor(ref.start, ref.start - tgt.start, score) for ref, tgt, score in text_pairs),
                             key=lambda anchor: anchor.ref_time)
            peaks = _offset_peaks([anchor.offset for anchor in anchors], [anchor.score for anchor in anchors])
        if not peaks:
            span = max(ref_items[-1].end, tgt_items[-1].end)
            peaks, coarse = activity_peaks(ref_items, tgt_items, max_offset_ms=min(span, 600_000.0), count=5)
        score = peaks[0][1] if peaks else 0.0
        results.append(_RatioResult(cadence_value, ratio, score, peaks, anchors, coarse))
        guard.check()
    results.sort(key=lambda result: -result.score)
    chosen = results[0]
    warnings: list[str] = []
    provenance = "none"
    if options.explicit is not None:
        chosen, provenance = results[0], "explicit"
    else:
        video = next((result for result in results if options.video is not None
                      and abs(result.ratio - _ratio(options.video)) < 1e-6), None)
        best_margin = _margin([result.score for result in results])
        if options.video_auto and video is not None:
            if video is not chosen and best_margin >= MARGIN and chosen.score > video.score * (1 + MARGIN):
                warnings.append(CADENCE_CONFLICT_WARNING)
            chosen, provenance = video, "video"
        elif len(results) > 1 and best_margin < MARGIN and chosen.ratio != 1.0:
            # Rapport inféré sans marge nette : rapport 1 conservé.
            chosen = next(result for result in results if result.ratio == 1.0)
        if provenance == "none" and chosen.ratio != 1.0:
            provenance = "inferred"
    ratio = chosen.ratio
    tgt_items = _items(target, ratio)
    aligner = _Aligner(ref_items, tgt_items, same, guard, ratio)
    if chosen.coarse:
        warnings.append(COARSE_ACTIVITY_WARNING)

    # Écart global : chaque pic candidat évalué par l'alignement complet ; marge entre les deux meilleurs.
    evaluations: list[tuple[float, float, list[_Edge]]] = []
    for offset, _weight in chosen.peaks[:5] or [(0.0, 0.0)]:
        anchors = [anchor for anchor in chosen.anchors if abs(anchor.offset - offset) <= REANCHOR_BAND_MS] \
            or [_Anchor(item.start, offset, 0.0) for item in ref_items[:1]]
        local = _local_offsets(ref_items, anchors if chosen.anchors else [], offset)
        chain = _best_chain(aligner.edges(local), len(tgt_items))
        evaluations.append((sum(edge.score for edge in chain), offset, chain))
        guard.check()
    evaluations.sort(key=lambda value: -value[0])
    total, global_offset, chain = evaluations[0]
    # Marge face au meilleur alignement réellement différent (deux pics voisins menant aux mêmes couples, autour
    # d'une coupe par exemple, ne sont pas des écarts concurrents).
    chosen_pairs = {(edge.i0, edge.j0) for edge in chain}
    rivals = [value[0] for value in evaluations[1:]
              if len(chosen_pairs & {(edge.i0, edge.j0) for edge in value[2]}) < 0.9 * max(1, len(chosen_pairs))]
    margin = _margin([total, *rivals[:1]])
    if rivals and margin < MARGIN:
        warnings.append(LOW_MARGIN_WARNING)

    # 3. Réancrage des zones durablement sans couple retenu (couples aberrants compris).
    groups, outliers = _segments(ref_items, tgt_items, chain, detect_cuts)
    zones = _unmatched_zones(ref_items, {position for group in groups for edge in group
                                         for position in range(edge.i0, edge.i1 + 1)})
    if zones:
        anchors = [anchor for anchor in chosen.anchors if abs(anchor.offset - global_offset) <= REANCHOR_BAND_MS]
        local = _local_offsets(ref_items, anchors, global_offset, zones)
        chain = _best_chain(aligner.edges(local), len(tgt_items))
        groups, outliers = _segments(ref_items, tgt_items, chain, detect_cuts)

    # 4. Segments, calibration et jonctions.
    kept = [edge for group in groups for edge in group]
    matched_ref = {position for edge in kept for position in range(edge.i0, edge.i1 + 1)}
    matched_tgt = {position for edge in kept for position in range(edge.j0, edge.j1 + 1)}
    coverage = _coverage(ref_items, tgt_items, kept)
    shorter = min(len(reference), len(target))
    mean_score = float(np.mean([edge.score for edge in kept])) if kept else 0.0
    confidence = max(0.0, min(1.0, mean_score * min(1.0, len(matched_ref) / max(1, shorter)) / 0.8))
    if LOW_MARGIN_WARNING in warnings:
        confidence = min(confidence, 0.49)
    cadence_mismatch = chosen.cadence

    def calibration_of(segments: list[SyncSegment]) -> SyncCalibration:
        return SyncCalibration(tuple(segments), confidence=confidence, cadence_mismatch=cadence_mismatch)

    review: list[ReviewJunction] = []
    segments: list[SyncSegment] = []
    for index, group in enumerate(groups):
        shift = float(np.median([_pair_offset(ref_items, tgt_items, edge) for edge in group]))
        if index == 0:
            segments.append(SyncSegment(0.0, round(shift, 1)))
            continue
        previous_last = groups[index - 1][-1]
        first = group[0]
        gap = (target[previous_last.j1].end_ms, target[first.j0].start_ms)
        segment, touch = _place_junction(segments, round(shift, 1), gap, calibration_of, reference, target,
                                         matched_ref, matched_tgt)
        segments.append(segment)
        if not touch.safe:
            calibration = calibration_of(segments)
            review.append(ReviewJunction(len(segments) - 1, calibration.output_start_ms(len(segments) - 1),
                                         touch.matched_ms, touch.unmatched_ms))
    if review:
        warnings.append(REVIEW_JUNCTION_WARNING)

    insufficient = (len(kept) < FALLBACK_MIN_PAIRS or len(matched_ref) < FALLBACK_MIN_SHARE * shorter
                    or confidence < FALLBACK_MIN_CONFIDENCE or coverage < MIN_COVERAGE or not segments)
    if insufficient and fallback is not None:
        return _historic(fallback, reference, target, chosen, provenance, warnings, guard)
    calibration = calibration_of(segments or [SyncSegment(0.0, round(global_offset, 1))])
    pairs = tuple(_cue_pair(ref_items, tgt_items, edge, calibration) for edge in kept)
    return SubtitleSyncMeasurement(
        calibration=calibration,
        pairs=pairs,
        unmatched_reference=tuple(_cue_id(item) for position, item in enumerate(ref_items)
                                  if position not in matched_ref),
        unmatched_target=tuple(_cue_id(item) for position, item in enumerate(tgt_items)
                               if position not in matched_tgt),
        review_junctions=tuple(review),
        cadence=cadence_mismatch,
        cadence_provenance=provenance,
        confidence=confidence,
        method="text" if same else "layout",
        warnings=tuple(dict.fromkeys(warnings)),
    )


def _cue_pair(reference: list[_Item], target: list[_Item], edge: _Edge, calibration: SyncCalibration) -> CuePair:
    ref_start = reference[edge.i0].cue.start_ms
    ref_end = reference[edge.i1].cue.end_ms
    tgt_first, tgt_last = target[edge.j0].cue, target[edge.j1].cue
    placed_start = calibration.output_time_ms(tgt_first.start_ms)
    placed_end = calibration.output_time_ms(tgt_last.end_ms)
    return CuePair(
        tuple(_cue_id(reference[position]) for position in range(edge.i0, edge.i1 + 1)),
        tuple(_cue_id(target[position]) for position in range(edge.j0, edge.j1 + 1)),
        round(placed_start - ref_start, 3), round(placed_end - ref_end, 3), round(edge.score, 4), edge.kind,
    )


def _historic(fallback: HistoricFallback, reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue],
              chosen: _RatioResult, provenance: str, warnings: list[str], guard: _Cancel) -> SubtitleSyncMeasurement:
    """Repli : calibration de la corrélation historique, inchangée ; ses jonctions passent le contrôle de sûreté
    (jonctions à relire ajoutées). Rapport de cadence retenu : corrélation sur les temps convertis, cadence posée."""
    guard.check()
    calibration, correlation_confidence = fallback(chosen.ratio)
    if chosen.cadence is not None and calibration.cadence_mismatch is None:
        calibration = replace(calibration, cadence_mismatch=chosen.cadence)
    review: list[ReviewJunction] = []
    for index in range(1, len(calibration.segments)):
        touch = junction_touch(calibration, reference, target, index, set(), set())
        if not touch.safe:
            review.append(ReviewJunction(index, calibration.output_start_ms(index), touch.matched_ms,
                                         touch.unmatched_ms))
    if review:
        warnings = [*warnings, REVIEW_JUNCTION_WARNING]
    return SubtitleSyncMeasurement(
        calibration=calibration,
        pairs=(),
        unmatched_reference=tuple(cue.cue_id or ("", index) for index, cue in enumerate(reference)),
        unmatched_target=tuple(cue.cue_id or ("", index) for index, cue in enumerate(target)),
        review_junctions=tuple(review),
        cadence=chosen.cadence,
        cadence_provenance=provenance if chosen.cadence is not None else "none",
        confidence=float(correlation_confidence),
        method="correlation",
        correlation_confidence=float(correlation_confidence),
        warnings=tuple(dict.fromkeys(warnings)),
    )
