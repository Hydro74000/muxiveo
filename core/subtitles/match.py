"""Appariement réplique par réplique de deux pistes de sous-titres (sans Qt).

Cadence d'abord, ancrage sur les répliques uniques, alignement monotone, segments et jonctions (sûres ou à relire) ;
repli sur la corrélation fournie par l'appelant. Langues différentes et image ↔ texte : indices de mise en page ;
image ↔ image : empreintes (:mod:`core.subtitles.signature`).
"""
from __future__ import annotations

import bisect
import difflib
import itertools
import math
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import Callable, Collection, Iterable, Mapping, Sequence

import numpy as np

from core.subtitles.cues import CANCELLED_MESSAGE, SubtitleCue, SubtitleSyncError
from core.subtitles.signature import THUMB_COLUMNS, THUMB_ROWS, ImageSignature, similarity as image_similarity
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
#: Préfiltre des jonctions : perte jugée certaine au-delà de 0,5 ms plus cette marge (erreurs d'arrondi de la
#: vérification détaillée, cadence comprise).
_CERTAIN_MARGIN_MS = 1e-3
_EPSILON = 2.0 ** -52
#: Erreur d'arrondi de la vérification détaillée par réplique, en ulps de son plus grand horodatage.
_ULP_ERROR = 8.0
#: Cellule minimale de comparaison des pertes de jonction (deux pertes de la même cellule sont égales).
_TIE_MS = 1e-3
#: Échelle des entiers exacts des sommes préfixes (2⁻³² ms).
_FIXED_SCALE = 2.0 ** 32
_GROUP_PENALTY = 0.05
#: Groupe 1↔2 / 2↔1 : répliques du groupe rapprochées et durée totale proche de celle de l'autre côté.
_GROUP_MAX_GAP_MS = 2_000.0
#: Gain minimal d'un groupe sur la meilleure de ses composantes seules (texte réuni plus proche).
_GROUP_GAIN = 0.02
#: Préfiltre d'un groupe : recouvrement des trigrammes réunis (avant l'alignement de caractères).
_GROUP_PREFILTER = 0.15
_GROUP_MAX_SPAN_ERROR_MS = 1_500.0
#: Saut entre deux segments (:func:`_segments`) : 80 ms, 500 ms entre deux langues connues (repérées séparément, elles
#: varient sans coupure de plusieurs centaines de ms : Blu-ray réel, médianes par 5 min de −84 à +334 ms), plafond
#: 800 ms (une coupure d'une seconde reste vue).
_JUMP_FLOOR_MS = 80.0
#: Réintégration d'un couple écarté par la bande glissante (:func:`_segments`) : deux images à 23,976 i/s (83,4 ms) et
#: marge. Repérés à ±1 image, la médiane des 15 derniers écarts tombe souvent sur un extrême (MAD nul).
_READMIT_FLOOR_MS = 90.0
_INDEPENDENT_JUMP_MS = 500.0
_MAX_JUMP_MS = 800.0
_MIN_TEXT_SCORE = 0.5
_MIN_LAYOUT_SCORE = 0.55
#: Images (lot B9) : couple retenu, ancre (empreintes uniques, marge sur la suivante), doublon dans la piste, image
#: assez fournie pour une ancre (largeur des lignes / hauteur de ligne cumulée : ≈ 6 caractères), position opposée.
_MIN_IMAGE_SCORE = 0.6
_IMAGE_ANCHOR_SCORE = 0.9
_IMAGE_ANCHOR_MARGIN = 0.05
_IMAGE_DUPLICATE = 0.92
_IMAGE_RICH = 3.0
_IMAGE_POSITION_FACTOR = 0.7
#: Ancres d'empreinte qui prouvent un même rendu (sinon : mise en page) : 20, ou 10 % de la plus courte piste.
_MIN_IMAGE_ANCHORS = 20
_MIN_IMAGE_ANCHOR_SHARE = 0.10
_IMAGE_CHUNK = 256
#: Écart admis entre la corrélation des vignettes en flottants 32 bits et celle de la ressemblance (64 bits).
_IMAGE_BOUND_SLACK = 1e-4

LOW_MARGIN_WARNING = "Ancrage peu marqué : plusieurs écarts possibles, confiance réduite."
CADENCE_CONFLICT_WARNING = ("Les répliques suggèrent une autre conversion de cadence que celle des vidéos : "
                            "conversion des vidéos conservée.")
COARSE_ACTIVITY_WARNING = "Piste très longue : corrélation d'activité sur des créneaux élargis."
REVIEW_JUNCTION_WARNING = "Jonction à relire : aucune position ne laisse toutes les répliques intactes."
FALLBACK_TOO_LONG_WARNING = ("Appariement insuffisant et piste trop longue pour la corrélation historique : "
                             "résultat de l'appariement conservé.")
MATCH_WARNINGS = (LOW_MARGIN_WARNING, CADENCE_CONFLICT_WARNING, COARSE_ACTIVITY_WARNING, REVIEW_JUNCTION_WARNING,
                  FALLBACK_TOO_LONG_WARNING)

CueId = tuple[str, int]
#: Empreintes des répliques image, par clé d'image (``SubtitleCue.image``) ; ``None`` : état sans empreinte.
ImageSignatures = Mapping[str, ImageSignature | None]
#: Couples écartés par l'utilisateur (« Ignorer ce couple ») : (réplique de référence, réplique cible).
ExcludedPairs = Collection[tuple[CueId, CueId]]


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


def _char_masks(text: str) -> dict[str, int]:
    """Positions de chaque caractère de ``text`` (un bit par position) : préparation de :func:`_lcs_ratio`."""
    masks: dict[str, int] = {}
    for position, char in enumerate(text):
        masks[char] = masks.get(char, 0) | (1 << position)
    return masks


def _lcs_ratio(a: str, b: str, masks: dict[str, int] | None = None) -> float:
    """``2 × LCS / (|a| + |b|)`` : plus longue sous-suite commune de caractères, calculée bit à bit (un entier par
    position de ``a``, une addition par caractère de ``b`` : algorithme d'Allison-Dix / Hyyrö) ; ``masks`` : ceux de
    ``a`` (:func:`_char_masks`), s'ils sont déjà connus. Majorant exact de ``SequenceMatcher.ratio`` (ses blocs
    forment une sous-suite commune) : écarte sans calcul un texte qui ne peut atteindre le score demandé."""
    if not a or not b:
        return 0.0
    masks = masks if masks is not None else _char_masks(a)
    full = (1 << len(a)) - 1
    row = full
    for char in b:
        matches = row & masks.get(char, 0)
        row = ((row + matches) | (row - matches)) & full
    common = len(a) - row.bit_count()
    return 2.0 * common / (len(a) + len(b))


def _char_ratio(a: str, b: str) -> float:
    """Alignement de caractères (``difflib.SequenceMatcher``, sans heuristique d'éléments fréquents)."""
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def text_similarity(a: str, b: str) -> float:
    """Similarité de deux textes normalisés (0–1) : trigrammes puis alignement de caractères."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    tri = _jaccard(_trigrams(a), _trigrams(b))
    if tri < 0.15:
        return tri
    return max(tri, _char_ratio(a, b))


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
    #: ``text``, ``ocr`` (texte reconnu d'une piste image), ``layout`` (langues différentes, image ↔ texte), ``image``
    #: (image ↔ image), ``correlation`` (repli) ou ``acoustic`` (référence audio, cible sous-titre).
    method: str
    correlation_confidence: float | None = None
    warnings: tuple[str, ...] = ()

    def review_ranges_ms(self) -> tuple[tuple[float, float], ...]:
        return tuple(junction.output_range_ms() for junction in self.review_junctions)

    @classmethod
    def unpaired(cls, calibration: SyncCalibration, *, method: str, confidence: float,
                 warnings: tuple[str, ...] = ()) -> SubtitleSyncMeasurement:
        """Mesure sans couple (branche acoustique, résultat historique) : calibration et confiance seules."""
        return cls(calibration=calibration, pairs=(), unmatched_reference=(), unmatched_target=(),
                   review_junctions=(), cadence=calibration.cadence_mismatch,
                   cadence_provenance="none" if calibration.cadence_mismatch is None else "explicit",
                   confidence=float(confidence), method=method, correlation_confidence=float(confidence),
                   warnings=warnings)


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
    masks: dict[str, int] = field(default_factory=dict)  # positions des caractères du texte (:func:`_char_masks`)
    signature: ImageSignature | None = None  # réplique image : empreinte (``None`` : aucune)
    #: Identité exacte : texte normalisé, ou clé d'image (préfixée) ; vide : aucune.
    identity: str = ""


def _items(cues: Sequence[SubtitleCue], cancel: _Cancel, signatures: ImageSignatures | None = None) -> list[_Item]:
    """Répliques préparées une fois (texte normalisé, trigrammes, indices, unicité ; empreinte d'une réplique
    image) ; temps non mis à l'échelle."""
    items: list[_Item] = []
    previous_end: float | None = None
    for index, cue in enumerate(cues):
        cancel.tick()
        gap = cue.start_ms - previous_end if previous_end is not None else 10_000.0
        previous_end = cue.end_ms
        if _image_only(cue):
            signature = signatures.get(cue.image) if signatures is not None and cue.image else None
            items.append(_Item(index, cue, cue.start_ms, cue.end_ms, "", frozenset(), _layout(cue), max(0.0, gap),
                               signature=signature, identity=f"\0{cue.image}" if cue.image else ""))
            continue
        norm = normalize_text(cue.plain or cue.text)
        items.append(_Item(index, cue, cue.start_ms, cue.end_ms, norm, _trigrams(norm), _layout(cue), max(0.0, gap),
                           masks=_char_masks(norm), identity=norm))
    if items and all(_image_only(item.cue) for item in items):
        _image_uniqueness(items, cancel)
        return items
    by_text: dict[str, list[float]] = defaultdict(list)
    for item in items:
        cancel.tick()
        by_text[item.norm].append(item.start)
    for starts in by_text.values():
        # Débuts déjà croissants (répliques triées) : vérifiés avec annulation, triés seulement sinon.
        ordered = True
        for earlier, later in zip(starts, starts[1:]):
            cancel.tick()
            if later < earlier:
                ordered = False
                break
        if not ordered:
            starts.sort()
    for item in items:
        cancel.tick()
        if len(item.norm) >= MIN_UNIQUE_CHARS:
            # Même texte à ±60 s : débuts triés, deux recherches dichotomiques (jamais toutes les occurrences).
            starts = by_text[item.norm]
            item.unique = (bisect.bisect_right(starts, item.start + UNIQUE_WINDOW_MS)
                           - bisect.bisect_left(starts, item.start - UNIQUE_WINDOW_MS)) == 1
    return items


def known_pairs(excluded: ExcludedPairs, reference: Iterable[SubtitleCue],
                target: Iterable[SubtitleCue]) -> set[tuple[CueId, CueId]]:
    """Couples écartés dont les deux répliques appartiennent à ces pistes."""
    if not excluded:
        return set()
    references, targets = {cue.cue_id for cue in reference}, {cue.cue_id for cue in target}
    return {pair for pair in excluded if pair[0] in references and pair[1] in targets}


def _excluded_positions(reference: Sequence[_Item], target: Sequence[_Item],
                        excluded: ExcludedPairs) -> frozenset[tuple[int, int]]:
    """Rangs des couples écartés par l'utilisateur (identifiants inconnus ignorés)."""
    if not excluded:
        return frozenset()
    references = {_cue_id(item): position for position, item in enumerate(reference)}
    targets = {_cue_id(item): position for position, item in enumerate(target)}
    return frozenset((references[ref_id], targets[tgt_id]) for ref_id, tgt_id in excluded
                     if ref_id in references and tgt_id in targets)


def _scaled(items: list[_Item], ratio: float) -> list[_Item]:
    """Mêmes répliques, temps multipliés par le rapport de cadence (texte et indices partagés)."""
    if ratio == 1.0:
        return items
    return [replace(item, start=item.cue.start_ms * ratio, end=item.cue.end_ms * ratio) for item in items]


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


def _other_languages(reference_language: str | None, target_language: str | None) -> bool:
    """Deux langues connues et différentes : pistes repérées séparément (traductions)."""
    from core.lang_tags import language_key

    a, b = language_key(reference_language), language_key(target_language)
    return bool(a and b and "und" not in (a, b) and a != b)


def _activity_bin_ms(*tracks: Sequence[SubtitleCue], extra_ms: float = 0.0) -> float:
    """Créneau de corrélation (20 ms, doublé jusqu'à tenir dans ``MAX_ACTIVITY_BINS``)."""
    total = max((cue.end_ms for track in tracks for cue in track), default=0.0) + extra_ms + 1000.0
    bin_ms = 20.0
    while total / bin_ms > MAX_ACTIVITY_BINS:
        bin_ms *= 2
    return bin_ms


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
    for position in np.argsort(-scores):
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


def _rare_gram_index(items: Sequence[_Item]) -> dict[str, list[int]]:
    """Index trigramme → positions, limité aux trigrammes rares (fréquence ≤ max(20, 2 %)) : recherche bornée."""
    index: dict[str, list[int]] = defaultdict(list)
    for position, item in enumerate(items):
        for gram in item.grams:
            index[gram].append(position)
    limit = max(20, int(0.02 * len(items)))
    return {gram: positions for gram, positions in index.items() if len(positions) <= limit}


def _text_anchor_pairs(reference: list[_Item], target: list[_Item], cancel: _Cancel) -> list[tuple[int, int, float]]:
    """Couples (réf., cible, score) de répliques uniques au texte identique ou très proche, sans contrainte de temps
    (indépendants du rapport de cadence). Texte présent plusieurs fois dans la cible (cartons répétés à plus de
    60 s) ou candidat le plus proche non départagé : aucune ancre."""
    target_counts: dict[str, int] = defaultdict(int)
    for item in target:
        target_counts[item.norm] += 1
    reference_counts: dict[str, int] = defaultdict(int)
    for item in reference:
        reference_counts[item.norm] += 1
    # Texte présent plusieurs fois dans toute la piste (même à plus de 60 s) : jamais une ancre.
    positions = [position for position, item in enumerate(target) if item.unique and target_counts[item.norm] == 1]
    exact: dict[str, list[int]] = defaultdict(list)
    for position in positions:
        exact[target[position].norm].append(position)
    index = _rare_gram_index([target[position] for position in positions])
    pairs: list[tuple[int, int, float]] = []
    for i, ref in enumerate(reference):
        cancel.tick()
        if not ref.unique or reference_counts[ref.norm] > 1:
            continue
        if target_counts.get(ref.norm, 0) > 1:
            continue  # texte exact répété dans la cible : ambigu
        same = exact.get(ref.norm)
        if same is not None:
            pairs.append((i, same[0], 1.0))
            continue
        counts: dict[int, int] = defaultdict(int)
        for gram in ref.grams:
            for local in index.get(gram, ()):
                counts[local] += 1
        if not counts:
            continue
        ranked = sorted(counts.items(), key=lambda value: -value[1])
        if len(ranked) > 1 and ranked[1][1] == ranked[0][1]:
            continue
        position = positions[ranked[0][0]]
        score = _jaccard(ref.grams, target[position].grams)
        if score >= 0.6:
            pairs.append((i, position, score))
    return pairs


# ── Images ──────────────────────────────────────────────────────────────────────────────────────────────────────
def _image_only(cue: SubtitleCue) -> bool:
    """Réplique image sans texte (sans OCR, ou image non reconnue)."""
    return cue.image is not None and not cue.text


def _pairing_mode(reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue]) -> str:
    """``text`` (deux pistes texte, texte OCR compris), ``image`` (deux pistes image sans texte) ou ``mixed``."""
    images = [all(_image_only(cue) for cue in cues) for cues in (reference, target)]
    return "image" if all(images) else "mixed" if any(images) else "text"


def _read_by_ocr(*tracks: Sequence[SubtitleCue]) -> bool:
    """Texte d'au moins une piste reconnu par OCR (réplique image qui porte un texte)."""
    return any(cue.image is not None and cue.text for cues in tracks for cue in cues)


def _image_vectors(items: Sequence[_Item]) -> np.ndarray:
    """Vignettes centrées et normées (une ligne par réplique ; nulle sans empreinte ou vignette uniforme) : le produit
    scalaire de deux lignes est leur corrélation."""
    vectors = np.zeros((len(items), THUMB_ROWS * THUMB_COLUMNS), dtype=np.float32)
    for row, item in enumerate(items):
        if item.signature is None or np.ptp(item.signature.thumb) == 0:
            continue  # vignette uniforme : jugée avant normalisation (résidu d'arrondi jamais normé)
        values = item.signature.thumb.ravel().astype(np.float32)
        values = values - values.mean()
        norm = float(np.linalg.norm(values))
        if norm > 0:
            vectors[row] = values / norm
    return vectors


def _rich(signature: ImageSignature | None) -> bool:
    """Image assez fournie pour une ancre : largeur de ses lignes, en hauteurs de ligne, ≥ :data:`_IMAGE_RICH`."""
    if signature is None or not signature.lines:
        return False
    return signature.aspect * len(signature.lines) >= _IMAGE_RICH


def _image_uniqueness(items: list[_Item], cancel: _Cancel) -> None:
    """Réplique image unique : image fournie, clé présente une seule fois dans la piste et aucune image presque
    identique (corrélation ≥ :data:`_IMAGE_DUPLICATE`) à ±60 s."""
    counts: dict[str, int] = defaultdict(int)
    for item in items:
        counts[item.identity] += 1
    vectors = _image_vectors(items)
    starts = [item.start for item in items]
    for position, item in enumerate(items):
        cancel.tick()
        if not item.identity or counts[item.identity] > 1 or not _rich(item.signature) or not vectors[position].any():
            continue  # vignette uniforme (vecteur nul) : sa corrélation ne borne pas sa ressemblance
        low = bisect.bisect_left(starts, item.start - UNIQUE_WINDOW_MS)
        high = bisect.bisect_right(starts, item.start + UNIQUE_WINDOW_MS)
        near = vectors[low:high] @ vectors[position]
        near[position - low] = 0.0
        item.unique = not near.size or float(near.max()) < _IMAGE_DUPLICATE


def _image_score(ref: _Item, tgt: _Item) -> float:
    """Ressemblance de deux répliques image : même clé = 1 ; sinon empreintes (:func:`image_similarity`), réduite si
    l'une est en haut et l'autre en bas."""
    if ref.identity and ref.identity == tgt.identity:
        return 1.0
    if ref.signature is None or tgt.signature is None:
        return 0.0
    score = image_similarity(ref.signature, tgt.signature)
    if ref.signature.position != tgt.signature.position:
        score *= _IMAGE_POSITION_FACTOR
    return score


def _same_rendering(anchors: Sequence[tuple[int, int, float]], reference: Sequence[_Item],
                    target: Sequence[_Item]) -> bool:
    """Même rendu (même langue, même police) : ancres d'empreinte ou clés communes ≥ min(20, 10 % de la plus courte)."""
    needed = min(_MIN_IMAGE_ANCHORS, max(1, round(_MIN_IMAGE_ANCHOR_SHARE * min(len(reference), len(target)))))
    shared = len({item.identity for item in reference if item.identity}
                 & {item.identity for item in target if item.identity})
    return max(len(anchors), shared) >= needed


def _image_mode(reference: list[_Item], target: list[_Item],
                cancel: _Cancel) -> tuple[str, list[tuple[int, int, float]]]:
    """Paire image ↔ image jugée sur les pistes entières, sans exclusion (mesure et comparaison) : ``image`` et ses
    ancres si :func:`_same_rendering`, sinon ``mixed`` (autre langue : mise en page)."""
    anchors = _image_anchor_pairs(reference, target, cancel)
    return ("image", anchors) if _same_rendering(anchors, reference, target) else ("mixed", [])


def _image_anchor_pairs(reference: list[_Item], target: list[_Item],
                        cancel: _Cancel) -> list[tuple[int, int, float]]:
    """Couples (réf., cible, score) d'images uniques identiques ou presque, sans contrainte de temps : même clé, ou
    meilleure ressemblance ≥ :data:`_IMAGE_ANCHOR_SCORE` avec une marge sur la suivante. Les deux meilleures
    ressemblances qui décident sont exactes : candidats examinés par corrélation décroissante (majorant de la
    ressemblance) tant qu'un suivant peut changer la décision ; corrélations par tranches de :data:`_IMAGE_CHUNK`
    lignes."""
    ref_positions = [position for position, item in enumerate(reference) if item.unique]
    tgt_positions = [position for position, item in enumerate(target) if item.unique]
    if not ref_positions or not tgt_positions:
        return []
    exact = {target[position].identity: position for position in tgt_positions}
    ref_vectors = _image_vectors([reference[position] for position in ref_positions])
    tgt_vectors = _image_vectors([target[position] for position in tgt_positions])
    pairs: list[tuple[int, int, float]] = []
    for low in range(0, len(ref_positions), _IMAGE_CHUNK):
        cancel.check()
        block = ref_vectors[low:low + _IMAGE_CHUNK] @ tgt_vectors.T
        # Seules les images dont la corrélation (majorant de la ressemblance) atteint T − marge peuvent décider.
        floor = _IMAGE_ANCHOR_SCORE - _IMAGE_ANCHOR_MARGIN - _IMAGE_BOUND_SLACK
        for row in range(block.shape[0]):
            cancel.tick()
            i = ref_positions[low + row]
            same = exact.get(reference[i].identity)
            if same is not None:
                pairs.append((i, same, 1.0))
                continue
            columns = np.flatnonzero(block[row] >= floor)
            columns = columns[np.argsort(-block[row, columns], kind="stable")]
            best = second = 0.0
            chosen = -1
            for column in columns.tolist():
                cancel.tick()
                bound = float(block[row, column]) + _IMAGE_BOUND_SLACK
                # Suite décroissante : arrêt dès qu'aucune image restante ne peut changer la décision (ancre retenue
                # que l'une réduirait sous la marge, ou ancre possible que l'une ferait naître).
                accepted = best >= _IMAGE_ANCHOR_SCORE and best - second >= _IMAGE_ANCHOR_MARGIN
                if not (bound > best - _IMAGE_ANCHOR_MARGIN if accepted
                        else bound >= max(_IMAGE_ANCHOR_SCORE, best + _IMAGE_ANCHOR_MARGIN)):
                    break
                score = _image_score(reference[i], target[tgt_positions[column]])
                if score > best:
                    best, second, chosen = score, best, tgt_positions[column]
                elif score > second:
                    second = score
            if chosen >= 0 and best >= _IMAGE_ANCHOR_SCORE and best - second >= _IMAGE_ANCHOR_MARGIN:
                pairs.append((i, chosen, best))
    return pairs


def _amount(item: _Item) -> float | None:
    """Quantité de texte d'une réplique, comparable entre image et texte après normalisation par la piste : image =
    largeur encrée de ses lignes en hauteurs de ligne (part couverte × largeur / hauteur) ; texte = caractères
    visibles. ``None`` : inconnue (image sans empreinte, texte vide)."""
    if _image_only(item.cue):
        signature = item.signature
        if signature is None or not signature.lines:
            return None
        width, height = signature.pixels
        total = sum(ink * width / max(1.0, (bottom - top) * height)
                    for (top, bottom), ink in zip(signature.lines, signature.ink))
        return total or None
    count = len(_SPACES.sub("", item.cue.plain or item.cue.text))
    return float(count) or None


def _normalized_amounts(items: Sequence[_Item]) -> list[float | None]:
    """Quantités rapportées à la médiane de la piste (police, définition et largeur de caractère neutralisées)."""
    amounts = [_amount(item) for item in items]
    known = [value for value in amounts if value is not None]
    median = float(np.median(known)) if known else 0.0
    return [value / median if value is not None and median > 0 else None for value in amounts]


def _lines_of(item: _Item) -> int | None:
    if _image_only(item.cue):
        return len(item.signature.lines) if item.signature is not None and item.signature.lines else None
    return item.layout.lines


def _position_of(item: _Item) -> str:
    if item.signature is not None:
        return item.signature.position
    return item.cue.position


def mixed_similarity(ref: _Item, tgt: _Item, ref_amount: float | None, tgt_amount: float | None,
                     ratio: float = 1.0) -> float:
    """Similarité image ↔ texte (indices neutres) : quantité de texte normalisée, nombre de lignes, position, durée et
    écart précédent (cible mise à l'échelle)."""
    score = 0.0
    if ref_amount is not None and tgt_amount is not None:
        score += 0.35 * max(0.0, 1.0 - abs(math.log(ref_amount / tgt_amount)) / math.log(2.0))
    lines = (_lines_of(ref), _lines_of(tgt))
    score += 0.15 * (1.0 if lines[0] is not None and lines[0] == lines[1] else 0.0)
    positions = (_position_of(ref), _position_of(tgt))
    score += 0.10 * (1.0 if positions[0] == positions[1] else 0.5 if "free" in positions else 0.0)
    da, db = ref.cue.duration_ms, tgt.cue.duration_ms * ratio
    score += 0.20 * (min(da, db) / max(da, db) if max(da, db) > 0 else 1.0)
    ga, gb = min(ref.gap, 10_000.0), min(tgt.gap * ratio, 10_000.0)
    score += 0.20 * (1.0 - min(1.0, abs(ga - gb) / 2_000.0))
    return score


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


def _best_chain(edges: list[_Edge], target_count: int, cancel: _Cancel) -> list[_Edge]:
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
        cancel.tick()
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


@dataclass
class _TextCache:
    """Similarités de texte d'une mesure (même langue), indépendantes du rapport de cadence et de l'écart : couples
    simples ``(i, j)`` (exactes, et majorants), groupes ``(sorte, i, j)``."""

    singles: dict[tuple[int, int], float] = field(default_factory=dict)
    single_bounds: dict[tuple[int, int], float] = field(default_factory=dict)
    groups: dict[tuple[int, int, int], _GroupText] = field(default_factory=dict)


class _Aligner:
    """Candidats et arêtes pour un rapport de cadence ; similarités mémorisées (indépendantes de l'écart)."""

    def __init__(self, reference: list[_Item], target: list[_Item], same: bool, cancel: _Cancel,
                 ratio: float, texts: _TextCache | None = None,
                 excluded: frozenset[tuple[int, int]] = frozenset(), mode: str = "text") -> None:
        self.reference, self.target, self.same, self.cancel, self.ratio = reference, target, same, cancel, ratio
        self.mode = mode  # ``text``, ``image`` ou ``mixed`` (:func:`_pairing_mode`)
        self.excluded = excluded  # rangs (référence, cible) jamais rapprochés, seuls ou dans un groupe
        # Similarités de texte ou d'image indépendantes du rapport de cadence : partagées par les alignements.
        self.texts = texts if texts is not None else _TextCache()
        self.target_starts = [item.start for item in target]
        self.index = _rare_gram_index(target) if same else {}
        self.exact: dict[str, list[int]] = defaultdict(list)
        for position, item in enumerate(target):
            if item.identity:
                self.exact[item.identity].append(position)
        self.amounts = ((_normalized_amounts(reference), _normalized_amounts(target)) if mode == "mixed"
                        else ([], []))
        self._cache: dict[tuple[int, int], float] = {}

    def similarity(self, i: int, j: int) -> float:
        key = (i, j)
        cache = self.texts.singles if self.same or self.mode == "image" else self._cache
        cached = cache.get(key)
        if cached is not None:
            return cached
        ref, tgt = self.reference[i], self.target[j]
        if self.mode == "image":
            score = _image_score(ref, tgt)
        elif self.mode == "mixed":
            score = mixed_similarity(ref, tgt, self.amounts[0][i], self.amounts[1][j], self.ratio)
        elif self.same:
            score = self._text(ref.norm, tgt.norm, ref.grams, tgt.grams) * self._number_factor(ref, tgt)
        else:
            score = layout_similarity(ref.cue, tgt.cue, ref.layout, tgt.layout, ref.gap, tgt.gap, self.ratio)
        cache[key] = score
        return score

    def upper(self, i: int, j: int) -> float:
        """Majorant de :meth:`similarity` (exact s'il est déjà connu, ou si les trigrammes seuls décident) : plus
        longue sous-suite commune au lieu de l'alignement de ``difflib`` (même langue seulement)."""
        cache = self.texts.singles if self.same else self._cache
        cached = cache.get((i, j))
        if cached is not None or not self.same:
            return cached if cached is not None else self.similarity(i, j)
        bound = self.texts.single_bounds.get((i, j))
        if bound is None:
            ref, tgt = self.reference[i], self.target[j]
            if not ref.norm or not tgt.norm or ref.norm == tgt.norm:
                return self.similarity(i, j)
            tri = _jaccard(ref.grams, tgt.grams)
            if tri < 0.15:
                return self.similarity(i, j)
            bound = max(tri, _lcs_ratio(ref.norm, tgt.norm, ref.masks)) * self._number_factor(ref, tgt)
            self.texts.single_bounds[(i, j)] = bound
        return bound

    @staticmethod
    def _number_factor(ref: _Item, tgt: _Item) -> float:
        """Nombres différents (« 412 » / « 415 ») : textes proches mais distincts, score réduit de moitié."""
        return 0.5 if ref.layout.numbers and tgt.layout.numbers and ref.layout.numbers != tgt.layout.numbers else 1.0

    @staticmethod
    def _text(a: str, b: str, ga: frozenset[str], gb: frozenset[str]) -> float:
        if not a or not b:
            return 0.0
        if a == b:
            return 1.0
        tri = _jaccard(ga, gb)
        if tri < 0.15:
            return tri
        return max(tri, _char_ratio(a, b))

    def band_positions(self, ref: _Item, offset: float, band: float) -> list[int]:
        """Cibles dont le début (mis à l'échelle + écart) tombe dans la bande ; bande chargée (> 24 cibles) : textes
        identiques, trigrammes rares partagés et les 24 plus proches de l'instant attendu (recherche bornée)."""
        low = bisect.bisect_left(self.target_starts, ref.start - offset - band)
        high = bisect.bisect_right(self.target_starts, ref.start - offset + band)
        if high - low <= MAX_CANDIDATES * 3:
            return list(range(low, high))
        chosen: set[int] = set()
        same = self.exact.get(ref.identity, []) if ref.identity else []
        left, right = bisect.bisect_left(same, low), bisect.bisect_left(same, high)
        chosen.update(same[left:right][:MAX_CANDIDATES * 3])
        if self.same:
            shared: dict[int, int] = defaultdict(int)
            for gram in ref.grams:
                for position in self.index.get(gram, ()):
                    if low <= position < high:
                        shared[position] += 1
            chosen.update(sorted(shared, key=lambda position: -shared[position])[:MAX_CANDIDATES * 3])
        expected = bisect.bisect_left(self.target_starts, ref.start - offset)
        chosen.update(range(max(low, expected - MAX_CANDIDATES * 3 // 2),
                            min(high, expected + MAX_CANDIDATES * 3 // 2)))
        return sorted(chosen)

    def edges(self, offsets: Sequence[tuple[float, float]]) -> list[_Edge]:
        """Arêtes : couples 1↔1 au-dessus du seuil (``MAX_CANDIDATES`` meilleurs par réplique), puis groupes 1↔2 et
        2↔1 évalués sur leur texte réuni et leurs bornes, indépendamment des couples simples ; ``offsets`` : (écart
        local, bande) par réplique de référence."""
        kind = "image" if self.mode == "image" else "text" if self.same else "layout"
        threshold = (_MIN_IMAGE_SCORE if self.mode == "image" else _MIN_TEXT_SCORE if self.same
                     else _MIN_LAYOUT_SCORE)
        edges: list[_Edge] = []
        singles: dict[tuple[int, int], float] = {}
        bands: list[list[int]] = []
        for i, ref in enumerate(self.reference):
            self.cancel.tick()
            offset, band = offsets[i]
            positions = self.band_positions(ref, offset, band)
            bands.append(positions)
            # Majorants d'abord : scores exacts calculés du plus prometteur au moins prometteur, tant qu'un candidat
            # peut encore entrer parmi les ``MAX_CANDIDATES`` meilleurs (mêmes arêtes qu'un calcul complet).
            bounded = []
            for order, j in enumerate(positions):
                if (i, j) in self.excluded:
                    continue
                penalty = 0.1 * min(1.0, abs(ref.start - self.target[j].start - offset) / max(band, 1.0))
                bound = self.upper(i, j) - penalty
                if bound >= threshold:
                    bounded.append((bound, order, j, penalty))
            bounded.sort(key=lambda value: (-value[0], value[1]))
            scored: list[tuple[int, int, float]] = []
            for bound, order, j, penalty in bounded:
                if len(scored) >= MAX_CANDIDATES and sorted(score for _o, _j, score in scored)[-MAX_CANDIDATES] > bound:
                    break
                score = self.similarity(i, j) - penalty
                if score >= threshold:
                    scored.append((order, j, score))
            scored.sort(key=lambda value: (-value[2], value[0]))  # égalité : ordre des positions (tri stable)
            for _order, j, score in scored[:MAX_CANDIDATES]:
                singles[(i, j)] = score
                edges.append(_Edge(i, i, j, j, score, kind))
        if self.same:
            edges.extend(self._groups(bands, offsets, singles, threshold))
        return edges

    def _groups(self, bands: list[list[int]], offsets: Sequence[tuple[float, float]],
                singles: dict[tuple[int, int], float], threshold: float) -> list[_Edge]:
        groups: list[_Edge] = []
        for i, positions in enumerate(bands):
            self.cancel.tick()
            ref = self.reference[i]
            offset, band = offsets[i]
            for j in positions:
                tgt = self.target[j]
                if j + 1 < len(self.target):  # 1 ↔ 2 : deux répliques cibles consécutives et rapprochées
                    nxt = self.target[j + 1]
                    if (not self.excluded & {(i, j), (i, j + 1)}
                            and nxt.start - tgt.end <= _GROUP_MAX_GAP_MS
                            and abs((max(tgt.end, nxt.end) - tgt.start) - (ref.end - ref.start))
                            <= _GROUP_MAX_SPAN_ERROR_MS):
                        best_single = max(singles.get((i, j), 0.0), singles.get((i, j + 1), 0.0))
                        joined = self._group((1, i, j), ref, (tgt, nxt), best_single, threshold)
                        if joined is not None:
                            groups.append(_Edge(i, i, j, j + 1, joined, "group"))
                if i + 1 < len(self.reference):  # 2 ↔ 1
                    nxt_ref = self.reference[i + 1]
                    if (not self.excluded & {(i, j), (i + 1, j)}
                            and nxt_ref.start - ref.end <= _GROUP_MAX_GAP_MS
                            and abs((max(ref.end, nxt_ref.end) - ref.start) - (tgt.end - tgt.start))
                            <= _GROUP_MAX_SPAN_ERROR_MS
                            and abs(ref.start - tgt.start - offset) <= band):
                        best_single = max(singles.get((i, j), 0.0), singles.get((i + 1, j), 0.0))
                        joined = self._group((2, i, j), tgt, (ref, nxt_ref), best_single, threshold)
                        if joined is not None:
                            groups.append(_Edge(i, i + 1, j, j, joined, "group"))
        return groups

    def _group(self, key: tuple[int, int, int], single: _Item, pair: tuple[_Item, _Item], best_single: float,
               threshold: float) -> float | None:
        """Score d'un groupe (texte de ``single`` face aux deux répliques de ``pair`` réunies, moins la pénalité), s'il
        bat le meilleur couple simple ; sinon ``None``. Score exact : trigrammes du texte réuni, puis alignement de
        ``difflib`` (``single`` en premier pour un groupe 1↔2, en second pour 2↔1). Majorants d'abord (trigrammes à
        une réplique près de la jonction, longueur puis plus longue sous-suite commune) : le score exact n'est
        calculé que s'il peut atteindre le score demandé ; tout est mémorisé pour la mesure."""
        needed = max(threshold, best_single + _GROUP_GAIN) + _GROUP_PENALTY
        if needed > 1.0:
            return None  # même un texte identique ne battrait pas le meilleur couple simple
        entry = self.texts.groups.get(key)
        if entry is None:
            entry = self.texts.groups[key] = _GroupText(single, pair)
        score = entry.score(needed, key[0] == 1)
        if score is None:
            return None
        score -= _GROUP_PENALTY
        return score if score >= threshold and score > best_single + _GROUP_GAIN else None


@dataclass
class _GroupText:
    """Similarité d'un groupe, calculée paresseusement : préfiltre et majorants, puis score exact."""

    single: _Item
    pair: tuple[_Item, _Item]
    union_score: float = -1.0
    tri_bound: float = -1.0
    length_bound: float | None = None
    common_bound: float | None = None
    exact: float | None = None

    def score(self, needed: float, single_first: bool) -> float | None:
        """Score exact, ou ``None`` si le préfiltre l'écarte ou s'il ne peut atteindre ``needed``."""
        if self.exact is not None:
            return self.exact
        single, (first, second) = self.single, self.pair
        if self.union_score < 0.0:
            union = first.grams | second.grams
            shared, total = len(single.grams & union), len(single.grams | union)
            self.union_score = shared / total if total else 0.0
            # Texte réuni « a b » : trigrammes des deux répliques, à un près de chaque côté de la jonction.
            self.tri_bound = min(1.0, (shared + 1) / max(1, total - 1))
        if self.union_score < _GROUP_PREFILTER:
            return None
        joined = " ".join(item.norm for item in self.pair if item.norm)
        if single.norm and joined and single.norm != joined and self.tri_bound < needed:
            # Alignement majoré par la longueur (2 × min / somme), puis par la plus longue sous-suite commune.
            if self.length_bound is None:
                self.length_bound = 2.0 * min(len(single.norm), len(joined)) / (len(single.norm) + len(joined))
            if self.length_bound < needed:
                return None
            if self.common_bound is None:
                self.common_bound = _lcs_ratio(single.norm, joined, single.masks)
            if self.common_bound < needed:
                return None
        a, b = (single.norm, joined) if single_first else (joined, single.norm)
        if a and b and a != b:
            tri = _jaccard(_trigrams(a), _trigrams(b))
            self.exact = max(tri, _char_ratio(a, b)) if tri >= 0.15 else tri
        else:
            self.exact = _Aligner._text(a, b, frozenset(), frozenset())
        return self.exact


def _local_offsets(reference: list[_Item], anchors: list[_Anchor], global_offset: float,
                   zones: dict[int, float] | None = None) -> list[tuple[float, float]]:
    """(écart, bande) par réplique de référence : médiane des ancres les plus proches à ±120 s (bande ±2 s), sinon
    écart global (±10 s) ; réplique d'une zone à réancrer : écart de la zone (``zones``), bande ±45 s."""
    times = [anchor.ref_time for anchor in anchors]
    values: list[tuple[float, float]] = []
    for position, item in enumerate(reference):
        if zones is not None and position in zones:
            values.append((zones[position], REANCHOR_BAND_MS))
            continue
        low = bisect.bisect_left(times, item.start - _LOCAL_WINDOW_MS)
        high = bisect.bisect_right(times, item.start + _LOCAL_WINDOW_MS)
        if high > low:
            # Ancres les plus proches (et non toute la fenêtre) : juste après une coupe, l'écart des répliques qui
            # suivent l'emporte sur celui des répliques d'avant.
            nearest = sorted(anchors[low:high], key=lambda anchor: abs(anchor.ref_time - item.start))[:_NEAREST]
            values.append((float(np.median([anchor.offset for anchor in nearest])), ANCHORED_BAND_MS))
        else:
            values.append((global_offset, FREE_BAND_MS))
    return values


def _unmatched_runs(reference: list[_Item], matched: set[int]) -> list[list[int]]:
    """Suites de répliques de référence durablement sans couple (≥ 60 s ou ≥ 20 répliques consécutives)."""
    runs: list[list[int]] = []
    run: list[int] = []
    for position, item in enumerate([*reference, None]):
        if item is not None and position not in matched:
            run.append(position)
            continue
        if run:
            span = reference[run[-1]].end - reference[run[0]].start
            if len(run) >= REANCHOR_MIN_CUES or span >= REANCHOR_MIN_MS:
                runs.append(run)
            run = []
    return runs


def _zone_offsets(reference: list[_Item], target: list[_Item], runs: list[list[int]], kept: list[_Edge],
                  global_offset: float) -> dict[int, float]:
    """Écart de recherche de chaque zone : celui du couple confirmé le plus proche avant la zone (sinon après,
    sinon l'écart global) ; une coupe tardive se cherche autour de l'écart local, pas de l'écart global."""
    ordered = sorted(kept, key=lambda edge: edge.i0)
    starts = [edge.i0 for edge in ordered]
    zones: dict[int, float] = {}
    for run in runs:
        before = bisect.bisect_left(starts, run[0]) - 1
        after = bisect.bisect_right(starts, run[-1])
        if before >= 0:
            # Couple confirmé le plus proche avant la zone : la réplique de référence juste avant la zone.
            offset = _pair_offset(reference, target, ordered[before])
        elif after < len(ordered):
            offset = _pair_offset(reference, target, ordered[after])
        else:
            offset = global_offset
        zones.update({position: offset for position in run})
    return zones


def _coverage(reference: list[_Item], target: list[_Item], kept: list[_Edge],
              calibration: SyncCalibration) -> float:
    """Part des créneaux de 60 s de la durée commune (référence ∩ cible placée par la calibration) portant au moins
    un couple retenu."""
    if not kept:
        return 0.0
    placed_first = calibration.output_time_ms(target[0].cue.start_ms)
    placed_last = calibration.output_time_ms(target[-1].cue.end_ms)
    start = max(reference[0].start, placed_first)
    stop = min(reference[-1].end, placed_last)
    if stop <= start:
        return 0.0
    bins = {int((item.start - start) // COVERAGE_BIN_MS) for item in reference if start <= item.start < stop}
    if not bins:
        return 0.0
    covered = {int((reference[edge.i0].start - start) // COVERAGE_BIN_MS) for edge in kept}
    return len(bins & covered) / len(bins)


# ── Segments et jonctions ───────────────────────────────────────────────────────────────────────────────────────
def _pair_offset(reference: list[_Item], target: list[_Item], edge: _Edge) -> float:
    return reference[edge.i0].start - target[edge.j0].start


def _spotting_noise(groups: list[np.ndarray]) -> float:
    """Bruit du repérage : écart absolu médian des couples à la médiane de leur segment."""
    deviations = [np.abs(values - np.median(values)) for values in groups if len(values)]
    return float(np.median(np.concatenate(deviations))) if deviations else 0.0


def _trend(side: np.ndarray) -> float:
    """Pente médiane (Theil-Sen) d'une suite d'écarts, en ms par couple."""
    first, second = np.triu_indices(len(side), 1)
    return float(np.median((side[second] - side[first]) / (second - first))) if len(first) else 0.0


def _chain_noise(reference: list[_Item], target: list[_Item], chain: list[_Edge], groups: list[list[_Edge]]) -> float:
    """Bruit de tous les couples de la chaîne, écartés compris : écart médian à la médiane du segment qui les entoure
    (le précédent entre deux segments), au-delà de 800 ms ignoré."""
    order = {id(edge): index for index, edge in enumerate(chain)}
    starts = [order[id(group[0])] for group in groups]
    medians = [float(np.median([_pair_offset(reference, target, edge) for edge in group])) for group in groups]
    deviations = [abs(_pair_offset(reference, target, edge)
                      - medians[max(0, bisect.bisect_right(starts, index) - 1)]) for index, edge in enumerate(chain)]
    kept = [value for value in deviations if value <= _MAX_JUMP_MS]
    return float(np.median(kept)) if kept else 0.0


def _pair_end_offset(reference: list[_Item], target: list[_Item], edge: _Edge) -> float:
    return reference[edge.i1].end - target[edge.j1].end


def _robust_sigma(values: np.ndarray, bound: float) -> float:
    """Écart type robuste d'une suite d'écarts, jamais nul sur un petit échantillon quantifié : MAD, ou écart absolu
    moyen à la médiane, chaque écart borné à ``bound`` (une valeur isolée compte sans peser plus qu'un saut minimal)."""
    deviations = np.abs(values - np.median(values))
    return max(1.4826 * float(np.median(deviations)), 1.2533 * float(np.mean(np.minimum(deviations, bound))))


def _pair_center_offset(reference: list[_Item], target: list[_Item], edge: _Edge) -> float:
    return (_pair_offset(reference, target, edge) + _pair_end_offset(reference, target, edge)) / 2


def _side_jump(reference: list[_Item], target: list[_Item], left: list[_Edge], right: list[_Edge], floor: float,
               offset: Callable[[list[_Item], list[_Item], _Edge], float] = _pair_end_offset) -> tuple[float, float]:
    """Saut d'un repère des couples (fins par défaut) entre deux segments voisins (différence des médianes) et son
    écart type, dispersion propre à chaque côté ; ``floor`` borne la dispersion d'une valeur isolée."""
    values = [np.array([offset(reference, target, edge) for edge in side]) for side in (left, right)]
    error = 1.25 * math.sqrt(sum(_robust_sigma(side, floor) ** 2 / len(side) for side in values))
    return float(np.median(values[1]) - np.median(values[0])), error


def _ends_refute(reference: list[_Item], target: list[_Item], left: list[_Edge], right: list[_Edge],
                 floor: float) -> bool:
    """Saut des débuts entre deux segments voisins démenti par les fins : une coupure déplace débuts et fins ensemble,
    dans le même sens. Deux motifs, chacun prouvé : repérage des débuts qui hésite, fins restées à moins d'une image
    (moitié de :data:`_JUMP_FLOOR_MS`) et de la moitié du saut des débuts, trois écarts types compris, et
    significativement loin du saut des débuts (des fins bruitées gardent la jonction, des fins exactes déplacées de deux
    images font une coupure) ; durée changée (répliques allongées ou raccourcies), fins significativement déplacées en
    sens inverse des débuts, centre des répliques resté à moins d'une image."""
    starts = [np.array([_pair_offset(reference, target, edge) for edge in side]) for side in (left, right)]
    step = float(np.median(starts[1]) - np.median(starts[0]))
    end_step, error = _side_jump(reference, target, left, right, floor)
    if abs(end_step) + 3 * error <= min(abs(step) / 2, _JUMP_FLOOR_MS / 2) and abs(step - end_step) > 3 * error:
        return True
    center_step, _error = _side_jump(reference, target, left, right, floor, _pair_center_offset)
    return end_step * step < 0 and abs(end_step) > 3 * error and abs(center_step) <= _JUMP_FLOOR_MS / 2


def _block_medians(reference: list[_Item], target: list[_Item], blocks: Sequence[list[_Edge]],
                   offset: Callable[[list[_Item], list[_Item], _Edge], float]) -> list[float]:
    return [float(np.median([offset(reference, target, edge) for edge in block])) for block in blocks]


def _steady_side(reference: list[_Item], target: list[_Item],
                 blocks: Sequence[list[_Edge]]) -> Callable[[list[_Item], list[_Item], _Edge], float]:
    """Repère des couples resté en place d'un bloc à l'autre d'un segment joint par des démentis (:func:`_ends_refute`) :
    fins (débuts qui hésitent) ou centres (durée changée), celui dont les médianes des blocs s'écartent le moins ;
    débuts à égalité, donc pour un bloc seul."""
    sides = (_pair_offset, _pair_end_offset, _pair_center_offset)
    return min(sides, key=lambda side: float(np.ptp(_block_medians(reference, target, blocks, side))))


def _side_median(reference: list[_Item], target: list[_Item], blocks: Sequence[list[_Edge]],
                 side: Callable[[list[_Item], list[_Item], _Edge], float]) -> float:
    return float(np.median([side(reference, target, edge) for block in blocks for edge in block]))


def _segment_level(reference: list[_Item], target: list[_Item], blocks: Sequence[list[_Edge]]) -> tuple[float, bool]:
    """Décalage propre d'un segment et s'il est confirmé. Un bloc : médiane des débuts, confirmée si celle des fins
    concorde (à une demi-image : durées inchangées). Segment joint par des démentis : médiane de son repère resté en
    place (:func:`_steady_side`), confirmée — centres (durées changées en sens contraires), fins (débuts qui hésitent,
    autour d'elles ou à leur niveau) ; sauf fins prolongées ou raccourcies d'une valeur constante, débuts de tous les
    blocs du même côté des fins à plus d'une demi-image : débuts du bloc le plus fourni (le premier à égalité ; jamais
    un niveau entre deux blocs), non confirmés."""
    starts = _side_median(reference, target, blocks, _pair_offset)
    if len(blocks) < 2:
        return starts, abs(starts - _side_median(reference, target, blocks, _pair_end_offset)) <= _JUMP_FLOOR_MS / 2
    side = _steady_side(reference, target, blocks)
    steady = _side_median(reference, target, blocks, side)
    levels = _block_medians(reference, target, blocks, _pair_offset)
    gaps = [level - steady for level in levels]
    if side is _pair_end_offset and (min(gaps) > _JUMP_FLOOR_MS / 2 or max(gaps) < -_JUMP_FLOOR_MS / 2):
        return levels[max(range(len(blocks)), key=lambda index: len(blocks[index]))], False
    return steady, True


def _joint_jump(reference: list[_Item], target: list[_Item], left: list[_Edge], right: list[_Edge]) -> bool:
    """Coupure sans changement du repérage entre deux blocs voisins : débuts et fins prouvés déplacés (trois écarts
    types), dans le même sens et d'autant (trois écarts types, au moins une demi-image)."""
    start_step, start_error = _side_jump(reference, target, left, right, _JUMP_FLOOR_MS, _pair_offset)
    end_step, end_error = _side_jump(reference, target, left, right, _JUMP_FLOOR_MS)
    return (start_step * end_step > 0 and abs(start_step) > 3 * start_error and abs(end_step) > 3 * end_error
            and abs(start_step - end_step) <= max(_JUMP_FLOOR_MS / 2, 3 * math.hypot(start_error, end_error)))


def _segment_offsets(reference: list[_Item], target: list[_Item],
                     parts: Sequence[Sequence[list[_Edge]]]) -> tuple[list[float], list[bool]]:
    """Décalage de chaque segment (``parts`` : blocs de chacun) et, pour chaque jonction (rang du segment qui la suit),
    si elle est une coupure sans changement du repérage (:func:`_joint_jump`). Segments ainsi reliés : écarts entre eux
    fixés par les sauts, mesurés sur le repère resté en place du segment le plus proche du repère établi ; chacun
    recalé depuis le segment confirmé le plus proche (:func:`_segment_level`, le précédent à égalité), dans un sens ou
    dans l'autre — des répliques raccourcies avant ou après une coupure gardent leur écart, la coupure garde son sens ;
    aucun confirmé : depuis le premier. Segment confirmé, ou isolé : décalage propre."""
    own = [_segment_level(reference, target, blocks) for blocks in parts]
    sides = [_steady_side(reference, target, blocks) for blocks in parts]

    def step(index: int, measured_on: int) -> float:
        side = sides[measured_on]
        return (_side_median(reference, target, [parts[index][0]], side)
                - _side_median(reference, target, [parts[index - 1][-1]], side))

    # Sauts cumulés depuis le premier segment : vers l'avant (repère du segment qui précède chaque jonction) et vers
    # l'arrière (repère de celui qui la suit) ; zéro aux jonctions qui ne relient pas.
    joint = [False] + [_joint_jump(reference, target, parts[index - 1][-1], parts[index][0])
                       for index in range(1, len(parts))]
    forward, backward = [0.0], [0.0]
    for index in range(1, len(parts)):
        forward.append(forward[-1] + (step(index, index - 1) if joint[index] else 0.0))
        backward.append(backward[-1] + (step(index, index) if joint[index] else 0.0))
    # Segment confirmé le plus proche dans la suite reliée : le précédent, puis le suivant (deux parcours).
    previous: list[int | None] = []
    for index, (_level, confirmed) in enumerate(own):
        previous.append(index if confirmed else previous[-1] if index and joint[index] else None)
    following: list[int | None] = [None] * len(parts)
    for index in reversed(range(len(parts))):
        following[index] = index if own[index][1] else (
            following[index + 1] if index + 1 < len(parts) and joint[index + 1] else None)
    offsets: list[float] = []
    first = 0
    for index in range(len(parts)):
        first = first if index and joint[index] else index
        before, after = previous[index], following[index]
        if before is not None and (after is None or index - before <= after - index):
            anchor = before
        else:
            anchor = after if after is not None else first
        offsets.append(own[anchor][0] + (forward[index] - forward[anchor] if anchor <= index
                                         else backward[index] - backward[anchor]))
    return offsets, joint


def _consolidated(reference: list[_Item], target: list[_Item], groups: list[list[_Edge]],
                  parts: list[list[list[_Edge]]]) -> tuple[list[list[_Edge]], list[list[list[_Edge]]], list[float]]:
    """Segments et leurs décalages (:func:`_segment_offsets`), voisins de même décalage (à une demi-image) fusionnés :
    deux repères différents de part et d'autre d'une jonction peuvent donner le même décalage ; jamais par-dessus une
    coupure prouvée sur les débuts et les fins (:func:`_joint_jump`)."""
    while True:
        offsets, joint = _segment_offsets(reference, target, parts)
        index = next((index for index in range(1, len(parts)) if not joint[index]
                      and abs(offsets[index] - offsets[index - 1]) <= _JUMP_FLOOR_MS / 2), None)
        if index is None:
            return groups, parts, offsets
        groups = [*groups[:index - 1], groups[index - 1] + groups[index], *groups[index + 1:]]
        parts = [*parts[:index - 1], parts[index - 1] + parts[index], *parts[index + 1:]]


def _covering(blocks: Sequence[list[_Edge]], edges: Sequence[_Edge]) -> list[int]:
    """Bloc qui couvre chaque couple (le précédent entre deux blocs, le premier avant eux)."""
    starts = [(block[0].i0, block[0].j0) for block in blocks]
    return [max(0, bisect.bisect_right(starts, (edge.i0, edge.j0)) - 1) for edge in edges]


#: Bruit gaussien indépendant d'écart type σ : 1,4826 × médiane |écart − médiane de 5 voisins| ≈ 0,733 σ et 90ᵉ centile
#: |médiane de 5| ≈ 0,876 σ (simulation, 400 × 400 tirages).
_MEDIAN5_RESIDUAL = 0.733
_MEDIAN5_P90 = 0.876
#: Suites locales de couples consécutifs examinées (longueurs) et seuil de signification de leur médiane, en écarts
#: types d'une médiane de bruit (essais multiples : quelques centaines de fenêtres par segment).
_RUN_LENGTHS = (8, 16, 32, 64)
_RUN_SIGNIFICANCE = 4.5
#: Suites plus courtes examinées en bout de piste seulement (au milieu, une fenêtre de 8 couples les contient) :
#: de la plus petite suite d'un segment à la plus petite fenêtre glissante.
_EDGE_RUN_LENGTHS = tuple(range(SEGMENT_MIN_PAIRS, _RUN_LENGTHS[0]))


def _median5(values: np.ndarray) -> np.ndarray:
    """Médiane de 5 valeurs consécutives autour de chaque valeur (fenêtre gardée entière aux bords)."""
    size = len(values)
    width = min(5, size)
    medians = np.median(np.lib.stride_tricks.sliding_window_view(values, width), axis=1)
    return medians[np.clip(np.arange(size) - width // 2, 0, size - width)]


def _structured_spread(reference: list[_Item], target: list[_Item], groups: list[list[_Edge]],
                       blocks: Sequence[list[_Edge]], outside: Sequence[_Edge] = ()) -> float:
    """Écart résiduel structuré autour des décalages retenus, chaque couple jugé face au bloc qui le couvre (``blocks`` :
    blocs des segments, ceux d'un segment joint par des démentis gardant leurs débuts propres). Le bruit propre à chaque
    réplique (deux sous-titrages repérés séparément) s'efface dans la médiane de 5 couples consécutifs
    (:func:`_median5`) ; une suite de couples décalés, une coupure absorbée, une dérive ou une ondulation y restent.
    Bruit estimé par l'écart de chaque couple à cette médiane (une suite décalée n'y compte pas) ; retenu : 90ᵉ centile
    des médianes, diminué de ce qu'y laisserait ce bruit, dérive de chaque segment (pente de Theil-Sen des débuts ou
    des centres des répliques, moins bruités quand débuts et fins le sont séparément) au-delà de son incertitude, et
    suite de couples décalée (:func:`_shifted_runs`, ``outside`` : couples écartés non réintégrés)."""
    local: list[np.ndarray] = []
    residual: list[np.ndarray] = []
    drift = 0.0
    references = {side: _block_medians(reference, target, blocks, side)
                  for side in (_pair_offset, _pair_center_offset)}
    for group in groups:
        if not group:
            continue
        numbers = _covering(blocks, group)
        for side, medians in references.items():
            values = np.array([side(reference, target, edge) - medians[number] for edge, number in zip(group, numbers)])
            size = len(values)
            smoothed = _median5(values)
            deviations = np.abs(values - smoothed)
            if side is _pair_offset:
                local.append(np.abs(smoothed))
                residual.append(deviations)
            sample = values[np.linspace(0, size - 1, min(size, 400)).round().astype(int)] if size > 400 else values
            count = len(sample)
            sigma = 1.4826 * float(np.median(deviations)) / _MEDIAN5_RESIDUAL
            # Écart type de la dérive (pente × demi-longueur) d'un bruit σ, moindres carrés ; Theil-Sen ≈ 10 % de plus.
            error = sigma * math.sqrt(3 * (count - 1) / (count * (count + 1))) if count > 1 else 0.0
            amplitude = abs(_trend(sample)) * (count - 1) / 2
            if amplitude > 3.3 * error:  # dérive significative : comptée entière, comme une suite décalée
                drift = max(drift, amplitude)
    if not local:
        return math.inf
    noise = _MEDIAN5_P90 * 1.4826 * float(np.median(np.concatenate(residual))) / _MEDIAN5_RESIDUAL
    smoothed_p90 = float(np.percentile(np.concatenate(local), 90))
    return max(math.sqrt(max(0.0, smoothed_p90 ** 2 - noise ** 2)), drift,
               _shifted_runs(reference, target, groups, blocks, outside))


def _shifted_runs(reference: list[_Item], target: list[_Item], groups: list[list[_Edge]],
                  blocks: Sequence[list[_Edge]], outside: Sequence[_Edge]) -> float:
    """Suite de couples consécutifs, écartés par la bande compris (une coupure absorbée par un fort bruit y laisse une
    partie de ses couples), décalée du bloc qui la couvre : médiane d'un côté (débuts ou fins) au-delà du saut minimal
    et de ce que le bruit y laisserait (:data:`_RUN_SIGNIFICANCE`), confirmée par l'autre côté dans le même sens au-delà
    d'une image et de deux écarts types (un repérage des débuts qui hésite ne déplace pas les fins ; des fins plus
    bruitées confirment sans prouver seules) : plus petite des deux médianes, retenue entière ; 0 sinon. Fenêtres
    glissantes de :data:`_RUN_LENGTHS` couples, et plus courtes (:data:`_EDGE_RUN_LENGTHS`) en bout de piste."""
    edges = sorted([*(edge for group in groups for edge in group), *outside], key=lambda edge: (edge.i0, edge.j0))
    if len(edges) < _RUN_LENGTHS[0]:
        return 0.0
    numbers = _covering(blocks, edges)
    sides = []
    for side in (_pair_offset, _pair_end_offset):
        levels = _block_medians(reference, target, blocks, side)
        values = np.array([side(reference, target, edge) - levels[number] for edge, number in zip(edges, numbers)])
        sigma = 1.4826 * float(np.median(np.abs(values - _median5(values)))) / _MEDIAN5_RESIDUAL
        sides.append((values, sigma))

    def windows(length: int, edge_only: bool) -> np.ndarray:
        return np.array([0, len(edges) - length]) if edge_only else np.arange(len(edges) - length + 1)

    best = 0.0
    lengths = [(length, False) for length in _RUN_LENGTHS if length <= len(edges)]
    for length, edge_only in [*lengths, *((length, True) for length in _EDGE_RUN_LENGTHS)]:
        medians = []
        for values, sigma in sides:
            error = 1.2533 * sigma / math.sqrt(length)  # écart type d'une médiane de bruit
            run = np.median(np.lib.stride_tricks.sliding_window_view(values, length), axis=1)[windows(length, edge_only)]
            medians.append((run, np.abs(run) > max(_JUMP_FLOOR_MS, _RUN_SIGNIFICANCE * error),
                            np.abs(run) > max(_JUMP_FLOOR_MS / 2, 2 * error)))
        (start_runs, start_shown, start_seen), (end_runs, end_shown, end_seen) = medians
        shifted = (start_runs * end_runs > 0) & ((start_shown & end_seen) | (end_shown & start_seen))
        if shifted.any():
            best = max(best, float(np.minimum(np.abs(start_runs), np.abs(end_runs))[shifted].max()))
    return best


def _split_steps(values: np.ndarray, floor: float) -> list[int]:
    """Ruptures d'un segment absorbées par une bande large : situées entre les 15 couples de part et d'autre, puis
    retenues si l'écart des médianes de 15 ou de 60 couples de chaque côté dépasse ``floor``, le bruit et la pente de
    chaque côté (une dérive n'en donne aucune)."""
    size = len(values)
    if size < 2 * SEGMENT_MIN_PAIRS:
        return []
    steps = [abs(float(np.median(values[cut:cut + 15])) - float(np.median(values[max(0, cut - 15):cut])))
             for cut in range(SEGMENT_MIN_PAIRS, size - SEGMENT_MIN_PAIRS + 1)]
    cut = SEGMENT_MIN_PAIRS + int(np.argmax(steps))
    low, high = float(np.median(values[max(0, cut - 15):cut])), float(np.median(values[cut:cut + 15]))
    window = range(max(SEGMENT_MIN_PAIRS, cut - 7), min(size - SEGMENT_MIN_PAIRS, cut + 7) + 1)
    lo, hi = window.start - SEGMENT_MIN_PAIRS, window.stop - 1 + SEGMENT_MIN_PAIRS
    cut = min(window, key=lambda at: float(np.abs(values[lo:at] - low).sum() + np.abs(values[at:hi] - high).sum()))
    sigma = 1.4826 * float(np.median(np.abs(values - np.median(values))))
    for reach in (15, 60):  # court : aller-retour bref ; long : coupure dans un fort bruit
        left, right = values[max(0, cut - reach):cut], values[cut:cut + reach]
        step = abs(float(np.median(right)) - float(np.median(left)))
        error = 1.25 * sigma * math.sqrt(1 / len(left) + 1 / len(right))  # écart type d'une différence de médianes
        slope = max(abs(_trend(left)) * len(left), abs(_trend(right)) * len(right))
        if step > max(floor, 3 * error, 1.5 * slope):
            return [*_split_steps(values[:cut], floor), cut, *(cut + at for at in _split_steps(values[cut:], floor))]
    return []


def _segments(reference: list[_Item], target: list[_Item], chain: list[_Edge], detect_cuts: bool,
              min_jump: float = _JUMP_FLOOR_MS, verified: bool = True,
              ) -> tuple[list[list[_Edge]], list[_Edge], list[list[list[_Edge]]]]:
    """Segments d'écart constant (≥ 5 couples ou 30 s), couples écartés par la bande glissante (à réintégrer par
    :func:`_readmit`, les autres écartés restent perdus) et blocs de chaque segment (plusieurs : joints par des démentis,
    décalages :func:`_segment_offsets`). Bande d'un segment
    min(800 ms, max(80 ms, 4 × MAD des 15 derniers couples)) ; saut = min(800 ms, max(``min_jump``, 4 × bruit))
    (bruit : :func:`_spotting_noise`, couples prouvés : au moins :func:`_chain_noise`) : ruptures absorbées par la
    bande retrouvées (:func:`_split_steps`), deux segments
    voisins plus proches fusionnés ; contenu non comparé
    (``verified`` faux) et saut > 80 ms : aller-retour de moins de 5 couples écarté."""
    if not chain:
        return [], [], []
    if not detect_cuts:
        offsets = np.array([_pair_offset(reference, target, edge) for edge in chain])
        median = float(np.median(offsets))
        mad = float(np.median(np.abs(offsets - median)))
        limit = max(250.0, 6 * mad)
        kept = [edge for edge, value in zip(chain, offsets) if abs(value - median) <= limit] or chain
        return [kept], [], [[kept]]
    segments: list[list[_Edge]] = [[]]
    pending: list[_Edge] = []
    dropped: list[_Edge] = []

    def band_of(group: list[_Edge]) -> tuple[float, float]:
        values = np.array([_pair_offset(reference, target, edge) for edge in group[-15:]])
        median = float(np.median(values))
        mad = float(np.median(np.abs(values - median)))
        return median, min(_MAX_JUMP_MS, max(_JUMP_FLOOR_MS, 4 * mad))

    def spread(median: float, center: float) -> float:
        """Couples en attente cohérents à 80 ms ; prouvés, jusqu'à la moitié de leur distance au segment courant
        (loin : coupure bruitée ; proches : simple bruit). Non prouvés : jamais plus (entre deux langues, des suites de
        faux couples deviendraient des segments)."""
        return min(_MAX_JUMP_MS, max(_JUMP_FLOOR_MS, abs(median - center) / 2)) if verified else _JUMP_FLOOR_MS

    for edge in chain:
        value = _pair_offset(reference, target, edge)
        current = segments[-1]
        if not current:
            current.append(edge)
            continue
        center, tol = band_of(current)
        if abs(value - center) <= tol:
            dropped.extend(pending)
            pending = []
            current.append(edge)
            continue
        pending.append(edge)
        pending_median = float(np.median([_pair_offset(reference, target, item) for item in pending]))
        while pending and abs(_pair_offset(reference, target, pending[0]) - pending_median) > spread(pending_median,
                                                                                                        center):
            dropped.append(pending.pop(0))
            if pending:
                pending_median = float(np.median([_pair_offset(reference, target, item) for item in pending]))
        if pending:
            span = reference[pending[-1].i1].end - reference[pending[0].i0].start
            if len(pending) >= SEGMENT_MIN_PAIRS or span >= SEGMENT_MIN_MS:
                segments.append(pending)
                pending = []
    dropped.extend(pending)

    def group_span(group: list[_Edge]) -> float:
        return reference[group[-1].i1].end - reference[group[0].i0].start

    def group_median(group: list[_Edge]) -> float:
        return float(np.median([_pair_offset(reference, target, edge) for edge in group]))

    valid = [group for group in segments
             if group and (len(group) >= SEGMENT_MIN_PAIRS or group_span(group) >= SEGMENT_MIN_MS)]
    if not valid:
        valid = [max(segments, key=len)] if any(segments) else []
    noise = _spotting_noise([np.array([_pair_offset(reference, target, edge) for edge in group]) for group in valid])
    if verified and valid:  # bande étroite : couples bruités écartés, bruit des seuls segments sous-estimé
        noise = max(noise, _chain_noise(reference, target, chain, valid))
    floor = min(_MAX_JUMP_MS, max(min_jump, 4 * noise))
    split: list[list[_Edge]] = []
    for group in valid:
        bounds = [0, *_split_steps(np.array([_pair_offset(reference, target, edge) for edge in group]), floor),
                  len(group)]
        split.extend(group[a:b] for a, b in zip(bounds, bounds[1:]))
    valid = split
    k = 1
    while not verified and floor > _JUMP_FLOOR_MS and k < len(valid) - 1:
        if (len(valid[k]) < SEGMENT_MIN_PAIRS
                and abs(group_median(valid[k - 1]) - group_median(valid[k + 1])) <= floor):
            valid.pop(k)
            k = max(1, k - 1)
        else:
            k += 1
    merged: list[list[_Edge]] = []
    for group in valid:  # fusion revue en arrière : un groupe fusionné change de médiane
        merged.append(group)
        while len(merged) > 1 and abs(group_median(merged[-2]) - group_median(merged[-1])) <= floor:
            last = merged.pop()
            merged[-1] = merged[-1] + last
    # Jonctions démenties par les fins, chacune jugée entre les deux segments qui la bordent, jamais après une fusion
    # (le segment fusionné prend la médiane de son plus grand côté et masquerait la coupure suivante) ; une suite de
    # démentis n'est gardée que si aucun de ses segments ne fait de coupure avec le suivant joint (débuts à plus d'une
    # image et fins qui ne le démentent pas : deux petits sauts des fins, admis chacun, peuvent faire une coupure ; une
    # durée allongée puis rendue, non).
    def no_cut(first: list[_Edge], last: list[_Edge]) -> bool:
        return (abs(group_median(last) - group_median(first)) <= _JUMP_FLOOR_MS / 2
                or _ends_refute(reference, target, first, last, floor))

    joined = [[block] for block in merged[:1]]
    for left, right in zip(merged, merged[1:]):
        if _ends_refute(reference, target, left, right, floor) and all(no_cut(block, right)
                                                                       for block in joined[-1][:-1]):
            joined[-1].append(right)
        else:
            joined.append([right])
    # Segments voisins de même décalage après un démenti (à moins d'une image ; la segmentation ne sépare que des sauts
    # d'au moins :data:`_JUMP_FLOOR_MS`) : aucune jonction, elle ne déplacerait les répliques que de ce reste. Comparés
    # sur le repère resté en place de chacun (:func:`_steady_side`) : des répliques raccourcies majoritaires n'imposent
    # pas leurs débuts, la coupure qui suit reste ; des débuts qui hésitent encore après le dernier démenti, fins en
    # place, ne font pas de jonction.
    def same_offset(first: list[list[_Edge]], second: list[list[_Edge]]) -> bool:
        return all(abs(_side_median(reference, target, first, side) - _side_median(reference, target, second, side))
                   <= _JUMP_FLOOR_MS / 2
                   for side in (_steady_side(reference, target, first), _steady_side(reference, target, second)))

    result = joined[:1]
    for blocks in joined[1:]:
        if same_offset(result[-1], blocks):
            result[-1] = result[-1] + blocks
        else:
            result.append(blocks)
    return [[edge for block in blocks for edge in block] for blocks in result], dropped, result


def _readmit(reference: list[_Item], target: list[_Item], groups: list[list[_Edge]],
             dropped: list[_Edge]) -> list[list[_Edge]]:
    """Segments complétés des couples écartés par la bande glissante (vue des 15 derniers seulement : repérés à
    ±1 image, leur médiane tombe souvent sur un extrême) : dans un segment, ou avant le premier / après le dernier,
    jamais entre deux ; réintégré s'il tombe dans la bande des 15 couples retenus avant **et** de ceux d'après
    (médiane, max(:data:`_READMIT_FLOOR_MS`, 4 × MAD), 800 ms au plus). Couples publiés et comptés (confiance, repli)
    seulement : décalages, jonctions et réancrage restent ceux des segments d'origine."""
    def key(edge: _Edge) -> tuple[int, int]:
        return edge.i0, edge.j0

    def fits(value: float, side: list[_Edge]) -> bool:
        values = np.array([_pair_offset(reference, target, edge) for edge in side])
        median = float(np.median(values))
        band = min(_MAX_JUMP_MS, max(_READMIT_FLOOR_MS, 4 * float(np.median(np.abs(values - median)))))
        return abs(value - median) <= band

    starts = [key(group[0]) for group in groups]
    added: list[list[_Edge]] = [[] for _group in groups]
    for edge in dropped:
        number = max(0, bisect.bisect_right(starts, key(edge)) - 1)
        group = groups[number]
        if key(group[-1]) < key(edge) and number < len(groups) - 1:
            continue  # entre deux segments
        at = bisect.bisect_left(group, key(edge), key=key)
        sides = [side for side in (group[max(0, at - 15):at], group[at:at + 15]) if side]
        value = _pair_offset(reference, target, edge)
        if all(fits(value, side) for side in sides):
            added[number].append(edge)
    return [sorted(group + extra, key=key) if extra else group for group, extra in zip(groups, added)]


@dataclass(frozen=True)
class _Touch:
    matched_ms: float
    unmatched_ms: float

    @property
    def safe(self) -> bool:
        return self.matched_ms <= 0.5 and self.unmatched_ms <= 0.5


def _cue_losses(calibration: SyncCalibration, reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue],
                cancel: _Cancel | None = None, *, reference_positions: Sequence[int] | None = None,
                target_positions: Sequence[int] | None = None,
                threshold: float = 0.5) -> dict[tuple[str, int], float]:
    """Perte (ms) par réplique sous toute la calibration (sauts précédents compris), d'après ses plages réelles :
    cible dont une partie n'est plus jouée (``source_intervals``, rognage à zéro compris : il se retrouve dans la
    perte d'avant la jonction et s'annule dans la comparaison de :func:`_touch_from`) ou coupée en morceaux par un
    silence, référence tombant dans un silence entre deux plages jouées (``output_ranges``). Seules les pertes
    au-delà de ``threshold`` sont rendues."""
    ratio = calibration.cadence_mismatch.time_stretch_ratio if calibration.cadence_mismatch else 1.0
    losses: dict[tuple[str, int], float] = {}
    for position in range(len(target)) if target_positions is None else target_positions:
        cue = target[position]
        if cancel is not None:
            cancel.tick()
        pieces = list(calibration.source_intervals(cue.start_ms, cue.end_ms))
        placed = sum(b - a for a, b, _source in pieces)
        expected = cue.duration_ms * ratio
        # Morceaux séparés par un silence : réplique scindée, perte comptée à chaque scission.
        splits = sum(1 for earlier, later in zip(pieces, pieces[1:]) if later[0] - earlier[1] > 0.5)
        loss = cue.duration_ms * splits + max(0.0, expected - placed) / ratio
        if loss > threshold:
            losses[("t", position)] = loss
    ranges = sorted((start, stop) for start, stop, _index in calibration.output_ranges())
    silences = [(stop, nxt) for (_start, stop), (nxt, _end) in zip(ranges, ranges[1:]) if nxt > stop]
    for position in range(len(reference)) if reference_positions is None else reference_positions:
        if cancel is not None:
            cancel.tick()
        cue = reference[position]
        loss = sum(max(0.0, min(cue.end_ms, high) - max(cue.start_ms, low)) for low, high in silences)
        if loss > threshold:
            losses[("r", position)] = loss
    return losses


def _touch_from(losses: dict[tuple[str, int], float], baseline: dict[tuple[str, int], float],
                matched_reference: set[int], matched_target: set[int]) -> _Touch:
    """Pertes nouvelles par réplique (jamais compensées par une réplique rétablie ailleurs)."""
    matched = unmatched = 0.0
    for (side, position), loss in losses.items():
        extra = loss - baseline.get((side, position), 0.0)
        if extra <= 0.5:
            continue
        if position in (matched_target if side == "t" else matched_reference):
            matched += extra
        else:
            unmatched += extra
    return _Touch(matched, unmatched)


def calibration_touch(calibration: SyncCalibration, reference: Sequence[SubtitleCue],
                      target: Sequence[SubtitleCue], matched_reference: set[int], matched_target: set[int],
                      cancel: _Cancel | None = None) -> _Touch:
    """Répliques touchées par toute la calibration (voir :func:`_cue_losses`) : durées appariées et non appariées."""
    return _touch_from(_cue_losses(calibration, reference, target, cancel), {}, matched_reference, matched_target)


def junction_touch(calibration: SyncCalibration, reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue],
                   junction_index: int, matched_reference: set[int], matched_target: set[int],
                   cancel: _Cancel | None = None) -> _Touch:
    """Répliques nouvellement touchées par l'ajout de la jonction ``junction_index`` : pertes par réplique sous la
    calibration jusqu'à elle, comparées réplique par réplique à la calibration jusqu'à la précédente."""
    upto = replace(calibration, segments=calibration.segments[:junction_index + 1])
    before = replace(calibration, segments=calibration.segments[:junction_index])
    return _touch_from(_cue_losses(upto, reference, target, cancel), _cue_losses(before, reference, target, cancel),
                       matched_reference, matched_target)


def _place_junction(segments: list[SyncSegment], shift: float, gap: tuple[float, float],
                    calibration_of: Callable[[list[SyncSegment]], SyncCalibration],
                    reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue], matched_reference: set[int],
                    matched_target: set[int], ratio: float, cancel: _Cancel) -> tuple[SyncSegment, _Touch]:
    """Instant source de la jonction dans ``gap`` (fin de la dernière réplique cible appariée du segment précédent,
    début de la première du suivant) : position sûre la plus centrale, sinon celle qui touche le moins de répliques
    appariées puis non appariées. Positions essayées : bornes des répliques cibles, bornes des répliques de
    référence ramenées sur l'axe source (des deux côtés du saut), bornes de la plage retirée d'un saut négatif,
    reprise du dernier segment. Chaque position est d'abord estimée d'après l'état réel de la sortie (``effects``),
    puis vérifiée en détail (pertes par réplique) si elle est sûre ou parmi les mieux classées."""
    low, high = gap
    if high <= low:
        high = low + 1.0
    previous_shift = segments[-1].shift_ms
    jump = shift - previous_shift
    removed = max(0.0, -jump) / ratio
    points = {low, high, (low + high) / 2}
    for cue in target:
        cancel.tick()
        for bound in (cue.start_ms, cue.end_ms):
            # Borne et borne ramenée avant la plage retirée, chacune gardée si elle tombe dans la recherche.
            if low - removed - 1.0 <= bound <= high + removed + 1.0:
                points.add(bound)
                points.add(bound - removed)
    for cue in reference:
        cancel.tick()
        for bound in (cue.start_ms, cue.end_ms):
            for applied in (previous_shift, shift):
                source = (bound - applied) / ratio
                if low <= source <= high:
                    points.add(source)
    before = calibration_of(segments)
    base_ranges = before.output_ranges()
    last = len(segments) - 1
    # Départ réel du dernier segment (toujours joué : il s'étend à l'infini) et plages jouées avant lui.
    old_effective = next(start for start, _stop, index in base_ranges if index == last)
    has_prior = any(index < last for _start, _stop, index in base_ranges)
    # Frontière entre « segment précédent encore joué » et « entièrement recouvert » : position essayée aussi.
    points.add((old_effective - previous_shift) / ratio)
    # Répliques déjà entamées sous le seuil de 0,5 ms (non comptées avant la jonction) : toute perte nouvelle s'y
    # ajoute à l'ancienne ; le modèle direct ne les couvre pas, la vérification détaillée les tranche.
    raw = _cue_losses(before, reference, target, cancel, threshold=0.0)
    target_spans = _Spans(target, matched_target, cancel, _entamed(raw, "t", target))
    reference_spans = _Spans(reference, matched_reference, cancel, _entamed(raw, "r", reference))

    def regions(point: float) -> tuple[tuple[float, float] | None, tuple[float, float] | None, bool, float]:
        """Effets directs de la jonction en ``point`` d'après l'état réel de la sortie (sauts précédents compris),
        comme ``output_ranges`` : plage source cible nouvellement retirée, silence de sortie nouveau, scission des
        répliques cibles à cheval (segment précédent encore joué), plage source retirée après ``point``."""
        old_stop = point * ratio + previous_shift
        new_start = point * ratio + shift
        if old_stop > old_effective:  # le segment précédent joue encore jusqu'à la jonction
            if jump < 0:
                return (point, point - jump / ratio), None, False, -jump / ratio
            return None, ((old_stop, new_start) if jump > 0 else None), jump > 0.5, 0.0
        # Segment précédent entièrement recouvert : le nouveau reprend après la sortie déjà jouée.
        new_effective = max(new_start, old_effective)
        tail = (old_effective - previous_shift) / ratio
        resumed = (new_effective - shift) / ratio
        removed_range = (tail, resumed) if resumed > tail else None
        silence = (old_effective, new_start) if has_prior and new_start > old_effective else None
        return removed_range, silence, False, max(0.0, resumed - point)

    def certainly_unsafe(point: float) -> bool:
        """Condition suffisante de perte : une réplique y perd nettement plus de 0,5 ms (marge d'arrondi
        :data:`_CERTAIN_MARGIN_MS` ; arrêt à la première trouvée)."""
        removed_range, silence, split, _reach = regions(point)
        return ((removed_range is not None and target_spans.exceeds(*removed_range))
                or (silence is not None and reference_spans.exceeds(*silence))
                or (split and target_spans.straddles(point)))

    def model(point: float) -> tuple[float, float] | None:
        """Pertes (appariées, non appariées) du modèle direct, exactes quand le segment précédent joue encore
        jusqu'à la jonction : plage retirée, silence nouveau, scissions (seuil de 0,5 ms par réplique, perte déjà
        subie sous le seuil comprise, comme :func:`_touch_from`). ``None`` : vérification détaillée nécessaire."""
        if point * ratio + previous_shift <= old_effective:
            return None
        removed_range, silence, split, _reach = regions(point)
        matched = unmatched = 0.0
        for spans, interval in ((target_spans, removed_range), (reference_spans, silence)):
            if interval is not None:
                values = spans.model(*interval)
                entamed = spans.entamed_model(*interval)
                if values is None or entamed is None:
                    return None
                matched, unmatched = matched + values[0] + entamed[0], unmatched + values[1] + entamed[1]
        if split:
            entamed = target_spans.entamed_split(point)
            if entamed is None or target_spans.straddle_ambiguous(point):
                return None
            m, u = target_spans.straddling(point)
            matched, unmatched = matched + m + entamed[0], unmatched + u + entamed[1]
        return matched, unmatched

    def lower(point: float) -> tuple[float, float]:
        """Minorant des pertes de la vérification détaillée (effets directs, seuil et arrondis à la marge près ;
        répliques entamées omises)."""
        removed_range, silence, split, _reach = regions(point)
        matched = unmatched = 0.0
        for spans, interval in ((target_spans, removed_range), (reference_spans, silence)):
            if interval is not None:
                m, u = spans.lower(*interval)
                matched, unmatched = matched + m, unmatched + u
        if split:
            m, u = target_spans.straddling(point, margin=True)
            matched, unmatched = matched + m, unmatched + u
        return matched, unmatched

    def touch_of(segment: SyncSegment) -> _Touch:
        """Vérification détaillée (pertes par réplique, :func:`_cue_losses`) sur les répliques voisines."""
        point = segment.start_ms
        reach = regions(point)[3]
        targets = target_spans.positions(point - 1.0, point + reach + 1.0)
        out_low = point * ratio + min(previous_shift, shift) - 1.0
        out_high = point * ratio + max(previous_shift, shift) + 1.0
        references = reference_spans.positions(out_low, out_high)
        losses_before = _cue_losses(before, reference, target, cancel,
                                    reference_positions=references, target_positions=targets)
        losses_after = _cue_losses(calibration_of([*segments, segment]), reference, target, cancel,
                                   reference_positions=references, target_positions=targets)
        return _touch_from(losses_after, losses_before, matched_reference, matched_target)

    center = (low + high) / 2

    rounded: set[float] = set()
    for point in points:
        cancel.tick()
        if point <= segments[-1].start_ms or not (low - removed - 1.0 <= point <= high + 1.0):
            continue
        # Positions au millième de part et d'autre de la borne : l'arrondi ne fait jamais passer une borne de
        # réplique du mauvais côté (une réplique finissant juste après la jonction serait scindée).
        rounded.update((math.floor(point * 1000.0) / 1000.0, math.ceil(point * 1000.0) / 1000.0))
    candidates = [SyncSegment(start, shift) for start in sorted(rounded) if start > segments[-1].start_ms]
    if not candidates:  # aucune position après la jonction précédente : milieu de l'intervalle
        segment = SyncSegment(round(max(center, segments[-1].start_ms + 1.0), 3), shift)
        return segment, touch_of(segment)
    cell = loss_cell(reference, target, ratio, (low, high, shift), cancel)

    def key_of(matched: float, unmatched: float, point: float) -> tuple[float, float, float]:
        # Arrondi au plus proche : une perte ronde (multiple de la cellule) n'est jamais à une frontière.
        return round(matched / cell), round(unmatched / cell), abs(point - center)

    # 1. Du centre vers les bords : positions sans perte certaine vérifiées en détail, la première sûre retenue.
    best: tuple[tuple[float, float, float], SyncSegment, _Touch | None] | None = None
    verified: set[float] = set()
    for segment in sorted(candidates, key=lambda item: abs(item.start_ms - center)):
        cancel.tick()
        if certainly_unsafe(segment.start_ms):
            continue
        touch = touch_of(segment)
        verified.add(segment.start_ms)
        key = key_of(touch.matched_ms, touch.unmatched_ms, segment.start_ms)
        if best is None or key < best[0]:
            best = (key, segment, touch)
        if touch.safe:
            return segment, touch
    # 2. Aucune position sûre : positions classées par le modèle direct quand il est exact ; les autres sont
    # vérifiées en détail dans l'ordre de leur minorant, tant qu'elles peuvent faire mieux.
    pending: list[tuple[tuple[float, float, float], SyncSegment]] = []
    for segment in candidates:
        cancel.tick()
        if segment.start_ms in verified:
            continue
        exact = model(segment.start_ms)
        if exact is None:
            pending.append((key_of(*lower(segment.start_ms), segment.start_ms), segment))
            continue
        key = key_of(*exact, segment.start_ms)
        if best is None or key < best[0]:
            best = (key, segment, None)
    pending.sort(key=lambda item: item[0])
    for minimum, segment in pending:
        cancel.tick()
        if best is not None and minimum >= best[0]:
            if minimum[0] > best[0][0]:
                break  # minorants triés : aucune position restante ne perd moins de répliques appariées
            continue
        touch = touch_of(segment)
        key = key_of(touch.matched_ms, touch.unmatched_ms, segment.start_ms)
        if best is None or key < best[0]:
            best = (key, segment, touch)
    assert best is not None
    return best[1], best[2] if best[2] is not None else touch_of(best[1])


def _entamed(raw: dict[tuple[str, int], float], side: str, cues: Sequence[SubtitleCue]) -> dict[int, float]:
    """Répliques dont la perte avant la jonction est réelle mais sous le seuil de 0,5 ms (au-delà des arrondis),
    avec cette perte."""
    return {position: loss for (kind, position), loss in raw.items()
            if kind == side and _ULP_ERROR * 4.0 * _EPSILON * max(abs(cues[position].start_ms),
                                                                     abs(cues[position].end_ms), 1.0) < loss <= 0.5}


def loss_cell(reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue], ratio: float,
              extra: Sequence[float] = (), cancel: _Cancel | None = None) -> float:
    """Précision de comparaison des pertes d'une jonction (ms) : :data:`_TIE_MS`, ou l'erreur d'arrondi cumulée
    de la vérification détaillée quand elle la dépasse (horodatages très grands). Deux pertes arrondies à la même
    cellule sont égales (ordre transitif)."""
    magnitude = max([abs(value) for value in extra] + [1.0])
    for cue in itertools.chain(reference, target):
        if cancel is not None:
            cancel.tick()
        magnitude = max(magnitude, abs(cue.start_ms), abs(cue.end_ms))
    count = len(reference) + len(target) + 2
    return max(_TIE_MS, count * _ULP_ERROR * _EPSILON * magnitude * max(ratio, 1.0))


def _fixed(value: float) -> int:
    """Horodatage en entier exact (2⁻³² ms) : sommes préfixes sans erreur d'arrondi."""
    return round(value * _FIXED_SCALE)


class _Coverage:
    """Pertes par réplique sur ``[low, high[`` (chevauchement compté s'il dépasse 0,5 ms) : intégrale de la
    couverture par sommes préfixes exactes des débuts et des fins triés, répliques des bords (chevauchement
    possiblement sous le seuil) traitées une à une. Répliques de 0,5 ms au plus exclues (jamais comptées)."""

    def __init__(self, spans: Sequence[tuple[float, float]], cancel: _Cancel) -> None:
        kept = []
        for start, end in spans:
            cancel.tick()
            if end - start > 0.5:
                kept.append((start, end))
        self.by_start = sorted(kept)
        self.by_end = sorted((end, start) for start, end in kept)
        self.starts = [start for start, _end in self.by_start]
        self.ends = [end for end, _start in self.by_end]
        self.start_sums = [0]
        for value in self.starts:
            cancel.tick()
            self.start_sums.append(self.start_sums[-1] + _fixed(value))
        self.end_sums = [0]
        for value in self.ends:
            cancel.tick()
            self.end_sums.append(self.end_sums[-1] + _fixed(value))
        self.magnitude = max((abs(value) for value in self.starts + self.ends), default=0.0)
        self.error = (len(kept) + 2) * 4.0 / _FIXED_SCALE  # conversion en entiers : un demi-pas par borne
        self.cancel = cancel

    def _total(self, low: float, high: float) -> float:
        """Somme des chevauchements de toutes les répliques avec ``[low, high[``."""
        def integral(x: float) -> int:
            fixed = _fixed(x)
            started, ended = bisect.bisect_left(self.starts, x), bisect.bisect_left(self.ends, x)
            return (started * fixed - self.start_sums[started]) - (ended * fixed - self.end_sums[ended])
        return (integral(high) - integral(low)) / _FIXED_SCALE

    def _edge_overlaps(self, low: float, high: float, width: float):
        """Chevauchements des répliques finissant dans ]low, low + width] ou commençant dans [high − width, high[
        (les seules dont le chevauchement peut rester sous ``width``), chaque réplique une fois."""
        first, last = bisect.bisect_right(self.ends, low), bisect.bisect_right(self.ends, low + width)
        for index in range(first, last):
            self.cancel.tick()
            end, start = self.by_end[index]
            yield start, end, min(end, high) - max(start, low)
        first, last = bisect.bisect_left(self.starts, high - width), bisect.bisect_left(self.starts, high)
        for index in range(first, last):
            self.cancel.tick()
            start, end = self.by_start[index]
            if not low < end <= low + width:
                yield start, end, min(end, high) - max(start, low)

    def model(self, low: float, high: float) -> float | None:
        """Somme exacte du modèle : chevauchements au-delà de 0,5 ms ; ``None`` si un chevauchement est au seuil
        à l'arrondi près (la vérification détaillée tranche)."""
        margin = _CERTAIN_MARGIN_MS + 64.0 * _EPSILON * max(abs(low), abs(high), self.magnitude)
        if high - low <= 0.5 - margin:
            return 0.0
        if high - low <= 0.5 + margin:
            return None
        total = self._total(low, high)
        for _start, _end, overlap in self._edge_overlaps(low, high, 0.5 + margin):
            if abs(overlap - 0.5) <= margin:
                return None
            if 0.0 < overlap < 0.5:
                total -= overlap
        return max(0.0, total)

    def lower(self, low: float, high: float) -> float:
        """Minorant de la vérification détaillée : chevauchements proches du seuil retirés, arrondis retranchés."""
        if high - low <= 0.5:
            return 0.0
        margin = 0.5 + _CERTAIN_MARGIN_MS + 64.0 * _EPSILON * max(abs(low), abs(high))
        total = self._total(low, high)
        touched = max(0, bisect.bisect_left(self.starts, high) - bisect.bisect_right(self.ends, low))
        first, last = bisect.bisect_right(self.ends, low), bisect.bisect_right(self.ends, low + margin)
        total -= ((self.end_sums[last] - self.end_sums[first]) - (last - first) * _fixed(low)) / _FIXED_SCALE
        first, last = bisect.bisect_left(self.starts, high - margin), bisect.bisect_left(self.starts, high)
        total -= ((last - first) * _fixed(high) - (self.start_sums[last] - self.start_sums[first])) / _FIXED_SCALE
        rounding = touched * _ULP_ERROR * _EPSILON * max(self.magnitude, abs(low), abs(high), 1.0) + self.error
        return max(0.0, total - rounding)


class _Spans:
    """Répliques triées par début, avec le maximum préfixe des fins : répliques touchant un intervalle sans
    parcourir toute la piste ; couvertures appariées et non appariées ; répliques entamées sous le seuil."""

    def __init__(self, cues: Sequence[SubtitleCue], matched: set[int], cancel: _Cancel,
                 entamed: dict[int, float] | None = None) -> None:
        self.cancel = cancel
        bounds: list[tuple[float, float, int]] = []
        sides: tuple[list[tuple[float, float]], list[tuple[float, float]]] = ([], [])
        flags: dict[int, bool] = {}
        for position, cue in enumerate(cues):  # une lecture de chaque réplique, annulation vérifiée
            cancel.tick()
            flags[position] = position in matched
            bounds.append((cue.start_ms, cue.end_ms, position))
            if entamed is None or position not in entamed:  # répliques entamées : comptées une à une
                sides[0 if flags[position] else 1].append((cue.start_ms, cue.end_ms))
        bounds.sort()
        self.order = [position for _start, _end, position in bounds]
        self.starts = [start for start, _end, _position in bounds]
        self.ends = [end for _start, end, _position in bounds]
        self.matched = [flags[position] for position in self.order]
        self.max_end = list(itertools.accumulate(self.ends, max))
        self.longest = max((end - start for start, end in zip(self.starts, self.ends)), default=0.0)
        self.coverage = tuple(_Coverage(spans, cancel) for spans in sides)
        self.magnitude = max(coverage.magnitude for coverage in self.coverage)
        self.entamed = sorted((cues[position].start_ms, cues[position].end_ms, loss, position in matched)
                              for position, loss in (entamed or {}).items())
        # Scissions : durée des répliques (> 0,5 ms) commencées avant / finies avant un instant (sommes exactes).
        self.by_start = [sorted((start, end - start) for start, end in spans if end - start > 0.5) for spans in sides]
        self.by_end = [sorted((end, end - start) for start, end in spans if end - start > 0.5) for spans in sides]
        self.start_durations = [self._sums(rows, cancel) for rows in self.by_start]
        self.end_durations = [self._sums(rows, cancel) for rows in self.by_end]
        self.duration_error = [(len(rows) + 2) * 2.0 / _FIXED_SCALE for rows in self.by_start]

    @staticmethod
    def _sums(rows: list[tuple[float, float]], cancel: _Cancel) -> list[int]:
        sums = [0]
        for _time, duration in rows:
            cancel.tick()
            sums.append(sums[-1] + _fixed(duration))
        return sums

    def _around(self, low: float, before: float):
        """Rangs (ordre des débuts, décroissant) des répliques commençant avant ``before`` et finissant après
        ``low``."""
        index = bisect.bisect_left(self.starts, before) - 1
        floor = low - self.longest - 1.0
        while index >= 0 and self.max_end[index] > low and self.starts[index] >= floor:
            self.cancel.tick()
            if self.ends[index] > low:
                yield index
            index -= 1

    def exceeds(self, low: float, high: float) -> bool:
        """Une réplique au moins chevauche ``[low, high[`` nettement plus que 0,5 ms."""
        limit = 0.5 + _CERTAIN_MARGIN_MS + 64.0 * _EPSILON * max(abs(low), abs(high))
        return any(min(self.ends[index], high) - max(self.starts[index], low) > limit
                   for index in self._around(low + limit, high - limit))

    def straddles(self, point: float) -> bool:
        """Une réplique de nettement plus de 0,5 ms au moins est nettement à cheval sur ``point``."""
        margin = _CERTAIN_MARGIN_MS + 64.0 * _EPSILON * abs(point)
        return any(self.ends[index] - self.starts[index] > 0.5 + margin and self.starts[index] < point - margin
                   for index in self._around(point + margin, point - margin))

    def _entamed_sum(self, amounts) -> tuple[float, float] | None:
        """Pertes nouvelles des répliques entamées : perte déjà subie + ``amount``, comptée au-delà de 0,5 ms ;
        ``None`` si le total est au seuil à l'arrondi près."""
        matched = unmatched = 0.0
        for start, end, loss, is_matched, amount in amounts:
            self.cancel.tick()
            if amount <= 0.0:
                continue
            total = loss + amount
            margin = _CERTAIN_MARGIN_MS + 64.0 * _EPSILON * max(abs(start), abs(end), 1.0)
            if abs(total - 0.5) <= margin:
                return None
            if total > 0.5:
                if is_matched:
                    matched += total
                else:
                    unmatched += total
        return matched, unmatched

    def entamed_model(self, low: float, high: float) -> tuple[float, float] | None:
        """Répliques entamées touchant ``[low, high[`` : chevauchement ajouté à leur perte."""
        index = bisect.bisect_left(self.entamed, (high, -math.inf))
        return self._entamed_sum((start, end, loss, is_matched, min(end, high) - max(start, low))
                                 for start, end, loss, is_matched in self.entamed[:index])

    def entamed_split(self, point: float) -> tuple[float, float] | None:
        """Répliques entamées à cheval sur ``point`` : durée entière ajoutée à leur perte ; ``None`` si une borne
        est à ``point`` à l'arrondi près."""
        margin = _CERTAIN_MARGIN_MS + 64.0 * _EPSILON * max(abs(point), self.magnitude)
        rows = []
        for start, end, loss, is_matched in self.entamed:
            self.cancel.tick()
            if abs(start - point) <= margin or abs(end - point) <= margin:
                return None
            rows.append((start, end, loss, is_matched, end - start if start < point < end else 0.0))
        return self._entamed_sum(rows)

    def model(self, low: float, high: float) -> tuple[float, float] | None:
        """Pertes du modèle direct sur ``[low, high[`` (appariées, non appariées), ``None`` si indéterminées."""
        matched, unmatched = (coverage.model(low, high) for coverage in self.coverage)
        return None if matched is None or unmatched is None else (matched, unmatched)

    def straddle_ambiguous(self, point: float) -> bool:
        """Une réplique (> 0,5 ms) commence ou finit à ``point`` à l'arrondi près : scission indéterminée."""
        margin = _CERTAIN_MARGIN_MS + 64.0 * _EPSILON * max(abs(point), self.magnitude)
        for rows in (*self.by_start, *self.by_end):
            index = bisect.bisect_left(rows, (point - margin, -math.inf))
            if index < len(rows) and rows[index][0] <= point + margin:
                return True
        return False

    def lower(self, low: float, high: float) -> tuple[float, float]:
        """Minorants des pertes de la vérification détaillée sur ``[low, high[``."""
        matched, unmatched = (coverage.lower(low, high) for coverage in self.coverage)
        return matched, unmatched

    def straddling(self, point: float, *, margin: bool = False) -> tuple[float, float]:
        """Durée des répliques (> 0,5 ms) à cheval sur ``point`` (scindées), appariées et non appariées ; avec
        ``margin`` : minorant (répliques nettement à cheval, arrondis retranchés)."""
        width = _CERTAIN_MARGIN_MS + 64.0 * _EPSILON * max(abs(point), self.magnitude) if margin else 0.0
        sums = []
        for side in (0, 1):
            started = bisect.bisect_left(self.by_start[side], (point - width, -math.inf))
            ended = bisect.bisect_right(self.by_end[side], (point + width, math.inf))
            total = (self.start_durations[side][started] - self.end_durations[side][ended]) / _FIXED_SCALE
            sums.append(max(0.0, total - (self.duration_error[side] if margin else 0.0)))
        return sums[0], sums[1]

    def positions(self, low: float, high: float) -> list[int]:
        """Positions d'origine des répliques qui touchent ``[low, high]``."""
        return sorted(self.order[index] for index in self._around(low, high + 1e-9))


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


def _sampled_positions(count: int, sample: int) -> set[int]:
    """Une réplique sur ``sample``, à une place différente dans chaque tranche (suite de Weyl du nombre d'or) :
    une alternance régulière (cartons absents de l'autre piste une réplique sur deux) n'est jamais seule retenue."""
    golden = (math.sqrt(5.0) - 1.0) / 2.0
    positions = set()
    for slot in range(0, count, sample):
        position = slot + int(((slot // sample) * golden) % 1.0 * sample)
        positions.add(min(position, count - 1))
    return positions


def _evaluate(aligner: _Aligner, reference: list[_Item], anchors: list[_Anchor], offset: float,
              sample: int = 1, *, global_only: bool = False) -> tuple[float, list[_Edge]]:
    """Score d'alignement autour de l'écart ``offset`` (ancres voisines de cet écart), sur une réplique de référence
    sur ``sample``. ``global_only`` (comparaison des rapports de cadence) : écart unique, bande ±2 s, sans ancre
    locale (les ancres suivraient la dérive d'un rapport voisin et l'effaceraient)."""
    near = [anchor for anchor in anchors if abs(anchor.offset - offset) <= REANCHOR_BAND_MS]
    local = ([(offset, ANCHORED_BAND_MS)] * len(reference) if global_only
             else _local_offsets(reference, near, offset))
    if sample > 1:
        kept = _sampled_positions(len(reference), sample)
        local = [value if position in kept else (offset, -1.0) for position, value in enumerate(local)]
    edges = aligner.edges(local)
    chain = _best_chain(edges, len(aligner.target), aligner.cancel)
    return sum(edge.score for edge in chain), chain


def _choose_ratio(results: list[_RatioResult], options: CadenceOptions,
                  duration: float) -> tuple[_RatioResult, str, list[str]]:
    """Rapport retenu, provenance et avertissements.

    Rapports indiscernables sur la durée commune (écart cumulé < deux bandes d'alignement, 24/25 et 24000/25025 sur
    un court métrage) : même famille, le meilleur score tranche (égalité : rapport 1). Entre familles, marge de 20 %,
    sinon rapport 1. Choix explicite imposé ; conversion des vidéos prioritaire si automatique (conflit net : gardée,
    avertissement).
    """
    results = sorted(results, key=lambda result: -result.score)
    chosen = results[0]
    warnings: list[str] = []
    provenance = "none"

    def distinct(a: _RatioResult, b: _RatioResult) -> bool:
        # Dès deux bandes d'écart cumulé, l'alignement autour d'un écart unique les départage nettement.
        return abs(a.ratio - b.ratio) * duration >= 2 * ANCHORED_BAND_MS

    rivals_ratio = [result for result in results[1:] if distinct(result, chosen)]
    unit_family = next((result for result in results if result.ratio == 1.0), None)
    if options.explicit is None and unit_family is not None:
        if rivals_ratio and _margin([chosen.score, rivals_ratio[0].score]) < MARGIN:
            chosen = unit_family  # aucune famille ne se détache nettement des autres : rapport 1 conservé
        elif not distinct(unit_family, chosen) and unit_family.score >= chosen.score - 1e-9:
            chosen = unit_family  # même famille, scores égaux : aucune conversion (le meilleur score tranche)
    if options.explicit is not None:
        provenance = "explicit"
    else:
        video = next((result for result in results if options.video is not None
                      and abs(result.ratio - _ratio(options.video)) < 1e-6), None)
        best = results[0]
        if options.video_auto and video is not None:
            if distinct(best, video) and _margin([best.score, video.score]) >= MARGIN:
                warnings.append(CADENCE_CONFLICT_WARNING)
            chosen = video
        if chosen.cadence is not None:
            provenance = "video" if (options.video_auto and chosen is video) else "inferred"
    return chosen, provenance, warnings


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
    excluded: ExcludedPairs = (),
    signatures: ImageSignatures | None = None,
) -> SubtitleSyncMeasurement:
    """Mesure la synchro de ``target`` sur ``reference`` (voir le module). ``fallback`` : corrélation historique
    (ancien ``scan``, ou activité des états d'écran d'une piste image) utilisée quand l'appariement ne suffit pas ;
    sans elle, l'appariement est rendu tel quel. ``excluded`` : couples écartés par l'utilisateur, ni ancres ni
    couples (la corrélation, sans couple, les ignore). ``signatures`` : empreintes des répliques image."""
    guard = _Cancel(cancel)
    options = cadence or CadenceOptions()
    if not reference or not target:
        raise SubtitleSyncError("Sous-titres insuffisants pour la corrélation.")
    reference = sorted(reference, key=lambda cue: (cue.start_ms, cue.end_ms))
    target = sorted(target, key=lambda cue: (cue.start_ms, cue.end_ms))
    mode = _pairing_mode(reference, target)
    same = mode == "text" and same_language(reference, target, reference_language, target_language)
    ref_items = _items(reference, guard, signatures)
    base_targets = _items(target, guard, signatures)
    forbidden = _excluded_positions(ref_items, base_targets, excluded)
    if mode == "image":
        mode, unique_pairs = _image_mode(ref_items, base_targets, guard)
    else:
        unique_pairs = _text_anchor_pairs(ref_items, base_targets, guard) if same else []
    text_pairs = [pair for pair in unique_pairs if pair[:2] not in forbidden]

    # 1–2. Rapports de cadence comparés sur un score d'alignement commun (pics de l'histogramme des ancres et de la
    # corrélation d'activité, alignement échantillonné), puis marge et priorités de provenance.
    sample = max(1, len(ref_items) // 300)
    results: list[_RatioResult] = []
    aligners: dict[float, _Aligner] = {}
    texts = _TextCache()
    for cadence_value in _ratio_candidates(options):
        guard.check()
        ratio = _ratio(cadence_value)
        tgt_items = _scaled(base_targets, ratio)
        anchors = sorted((_Anchor(ref_items[i].start, ref_items[i].start - tgt_items[j].start, score)
                          for i, j, score in text_pairs), key=lambda anchor: anchor.ref_time)
        text_peaks = _offset_peaks([anchor.offset for anchor in anchors], [anchor.score for anchor in anchors])
        span = max(ref_items[-1].end, tgt_items[-1].end)
        activity, coarse = activity_peaks(ref_items, tgt_items, max_offset_ms=min(span, 600_000.0), count=3)
        # Candidats : les deux meilleurs pics textuels puis le meilleur pic d'activité, puis le reste en alternance.
        peaks: list[tuple[float, float]] = []
        for offset, weight in [*text_peaks[:2], *activity[:1], *text_peaks[2:], *activity[1:]]:
            if all(abs(offset - other) > 1000.0 for other, _weight in peaks):
                peaks.append((offset, weight))
        aligner = _Aligner(ref_items, tgt_items, same, guard, ratio, texts, forbidden, mode)
        aligners[ratio] = aligner
        score = max((_evaluate(aligner, ref_items, anchors, offset, sample, global_only=True)[0]
                     for offset, _w in peaks[:5]), default=0.0)
        results.append(_RatioResult(cadence_value, ratio, score, peaks, anchors, coarse))
    ref_span = max(item.end for item in ref_items) - ref_items[0].start
    tgt_span = max(item.end for item in base_targets) - base_targets[0].start
    chosen, provenance, warnings = _choose_ratio(results, options, max(1.0, min(ref_span, tgt_span)))
    ratio = chosen.ratio
    tgt_items = _scaled(base_targets, ratio)
    aligner = aligners[ratio]
    if chosen.coarse:
        warnings.append(COARSE_ACTIVITY_WARNING)

    # Écart global : chaque pic évalué par l'alignement complet ; marge face au meilleur alignement différent.
    evaluations = []
    for offset, _weight in chosen.peaks[:5] or [(0.0, 0.0)]:
        total, chain = _evaluate(aligner, ref_items, chosen.anchors, offset)
        evaluations.append((total, offset, chain))
    evaluations.sort(key=lambda value: -value[0])
    total, global_offset, chain = evaluations[0]
    chosen_pairs = {(edge.i0, edge.j0) for edge in chain}
    rivals = [value[0] for value in evaluations[1:]
              if len(chosen_pairs & {(edge.i0, edge.j0) for edge in value[2]}) < 0.9 * max(1, len(chosen_pairs))]
    if rivals and _margin([total, rivals[0]]) < MARGIN:
        warnings.append(LOW_MARGIN_WARNING)

    # 3. Réancrage itératif des zones sans couple retenu, autour des écarts confirmés voisins.
    near = [anchor for anchor in chosen.anchors if abs(anchor.offset - global_offset) <= REANCHOR_BAND_MS]
    min_jump = _INDEPENDENT_JUMP_MS if _other_languages(reference_language, target_language) else _JUMP_FLOOR_MS
    verified = same or mode == "image"  # contenu comparé (texte, OCR, empreintes) : chaque couple est prouvé
    groups, dropped, parts = _segments(ref_items, tgt_items, chain, detect_cuts, min_jump, verified)
    zones: dict[int, float] = {}
    # Chaque passe gagne au moins une réplique de référence : nombre de passes borné par la piste.
    for _pass in range(len(ref_items)):
        kept = [edge for group in groups for edge in group]
        runs = _unmatched_runs(ref_items, {position for edge in kept for position in range(edge.i0, edge.i1 + 1)})
        if not runs:
            break
        # Zones déjà réancrées : leur écart reste en place ; les nouvelles se cherchent autour du couple confirmé le
        # plus proche (une suite de coupes se rattrape de proche en proche).
        zones.update(_zone_offsets(ref_items, tgt_items, runs, kept, global_offset))
        retry = _best_chain(aligner.edges(_local_offsets(ref_items, near, global_offset, zones)), len(tgt_items),
                            guard)
        new_groups, new_dropped, new_parts = _segments(ref_items, tgt_items, retry, detect_cuts, min_jump, verified)
        before = {(edge.i0, edge.j0) for edge in kept}
        gained = [edge for group in new_groups for edge in group if (edge.i0, edge.j0) not in before]
        gained_span = (max(ref_items[edge.i1].end for edge in gained) - min(ref_items[edge.i0].start for edge in gained)
                       if gained else 0.0)
        if sum(len(group) for group in new_groups) <= len(kept) or (
                len(gained) < SEGMENT_MIN_PAIRS and gained_span < SEGMENT_MIN_MS):
            break  # passe sans gain réel (ni un segment de couples, ni 30 s de couples nouveaux)
        groups, dropped, parts = new_groups, new_dropped, new_parts

    # 4. Segments, calibration et jonctions (d'après les segments d'origine).
    groups, parts, offsets = _consolidated(ref_items, tgt_items, groups, parts)
    shifts = [round(offset, 1) for offset in offsets]
    kept = [edge for group in groups for edge in group]
    matched_ref = {position for edge in kept for position in range(edge.i0, edge.i1 + 1)}
    matched_tgt = {position for edge in kept for position in range(edge.j0, edge.j1 + 1)}
    cadence_mismatch = chosen.cadence

    def calibration_of(segments: list[SyncSegment], confidence: float = 1.0) -> SyncCalibration:
        return SyncCalibration(tuple(segments), confidence=confidence, cadence_mismatch=cadence_mismatch)

    review: list[ReviewJunction] = []
    segments: list[SyncSegment] = []
    for index, (group, shift) in enumerate(zip(groups, shifts)):
        if index == 0:
            segments.append(SyncSegment(0.0, shift))
            continue
        gap = (target[groups[index - 1][-1].j1].end_ms, target[group[0].j0].start_ms)
        segment, touch = _place_junction(segments, shift, gap, calibration_of, reference, target, matched_ref,
                                         matched_tgt, ratio, guard)
        segments.append(segment)
        if not touch.safe:
            review.append(ReviewJunction(len(segments) - 1, calibration_of(segments).output_start_ms(len(segments) - 1),
                                         touch.matched_ms, touch.unmatched_ms))
    if not segments:
        segments = [SyncSegment(0.0, round(global_offset, 1))]

    # Couples publiés, et comptés par la suite (confiance, repli) : segments complétés des écartés par la bande
    # glissante, décalages et jonctions déjà placés.
    groups = _readmit(ref_items, tgt_items, groups, dropped)
    kept = [edge for group in groups for edge in group]
    matched_ref = {position for edge in kept for position in range(edge.i0, edge.i1 + 1)}
    matched_tgt = {position for edge in kept for position in range(edge.j0, edge.j1 + 1)}

    # Couples dont la cible n'est plus jouée du tout (retirée par une coupe) : ni publiés, ni comptés.
    placed = calibration_of(segments)
    removed = {id(edge) for edge in kept if _cue_pair(ref_items, tgt_items, edge, placed) is None}
    if removed:
        groups = [[edge for edge in group if id(edge) not in removed] for group in groups]
        kept = [edge for edge in kept if id(edge) not in removed]
        matched_ref = {position for edge in kept for position in range(edge.i0, edge.i1 + 1)}
        matched_tgt = {position for edge in kept for position in range(edge.j0, edge.j1 + 1)}

    # Confiance mesurée : scores, part appariée et écart résiduel structuré autour des décalages retenus.
    retained = {id(edge) for edge in kept}
    outside = [edge for edge in dropped
               if id(edge) not in retained and _cue_pair(ref_items, tgt_items, edge, placed) is not None]
    spread = _structured_spread(ref_items, tgt_items, groups, [block for blocks in parts for block in blocks], outside)
    # Part appariée de la piste la plus courte (ses propres répliques : un groupe 2↔1 n'en apparie qu'une) ;
    # longueurs égales : la plus faible des deux parts.
    shares = [len(matched) / len(cues) for matched, cues in ((matched_ref, reference), (matched_tgt, target))
              if len(cues) == min(len(reference), len(target))]
    share = min(shares)
    mean_score = float(np.mean([edge.score for edge in kept])) if kept else 0.0
    confidence = mean_score * min(1.0, share) / 0.8
    confidence *= max(0.0, 1.0 - spread / 500.0) if math.isfinite(spread) else 0.0
    confidence = max(0.0, min(1.0, confidence))
    if LOW_MARGIN_WARNING in warnings:
        confidence = min(confidence, 0.49)
    calibration = calibration_of(segments, confidence)
    coverage = _coverage(ref_items, tgt_items, kept, calibration)

    # Mise en page seule (autre langue, rendus différents) : la corrélation ne compare que les mêmes instants, déjà
    # candidats de l'ancrage, et lit chaque variation du repérage comme une coupure ; repli faute de couples seulement.
    weak = confidence < FALLBACK_MIN_CONFIDENCE and verified
    insufficient = (len(kept) < FALLBACK_MIN_PAIRS or share < FALLBACK_MIN_SHARE or weak
                    or coverage < MIN_COVERAGE)
    if insufficient and fallback is not None:
        # Ancien scan : corrélation globale sur créneaux de 20 ms ; au-delà de la mémoire bornée, diagnostic.
        latest = max(target, key=lambda cue: cue.end_ms)
        scaled = [SubtitleCue(latest.start_ms * ratio, latest.end_ms * ratio)]
        if _activity_bin_ms(reference, scaled, extra_ms=30_000.0) > 20.0:
            warnings.append(FALLBACK_TOO_LONG_WARNING)
        else:
            return _historic(fallback, reference, target, chosen, provenance,
                             [warning for warning in warnings if warning != REVIEW_JUNCTION_WARNING], guard)
    if review:
        warnings.append(REVIEW_JUNCTION_WARNING)
    pairs = tuple(pair for pair in (_cue_pair(ref_items, tgt_items, edge, calibration) for edge in kept)
                  if pair is not None)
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
        method=_method(mode, same, _read_by_ocr(reference, target)),
        warnings=tuple(dict.fromkeys(warnings)),
    )


def _method(mode: str, same: bool, ocr: bool = False) -> str:
    """``image``, ``ocr`` (texte reconnu d'une piste image, même langue), ``text`` ou ``layout``."""
    if mode == "image":
        return "image"
    if same:
        return "ocr" if ocr else "text"
    return "layout"


def _placed_span(calibration: SyncCalibration, cues: Sequence[SubtitleCue]) -> tuple[float, float] | None:
    """Début et fin réellement joués (union des morceaux placés) d'une réplique ou d'un groupe ; ``None`` si rien
    n'est joué."""
    pieces = [(a, b) for cue in cues for a, b, _source in calibration.source_intervals(cue.start_ms, cue.end_ms)]
    if not pieces:
        return None
    return min(a for a, _b in pieces), max(b for _a, b in pieces)


def _cue_pair(reference: list[_Item], target: list[_Item], edge: _Edge,
              calibration: SyncCalibration) -> CuePair | None:
    """Couple publié ; ``None`` si la cible n'est plus jouée du tout (aucun écart réel à publier)."""
    ref_start = reference[edge.i0].cue.start_ms
    ref_end = max(reference[position].cue.end_ms for position in range(edge.i0, edge.i1 + 1))  # union du groupe
    span = _placed_span(calibration, [target[position].cue for position in range(edge.j0, edge.j1 + 1)])
    if span is None:
        return None
    return CuePair(
        tuple(_cue_id(reference[position]) for position in range(edge.i0, edge.i1 + 1)),
        tuple(_cue_id(target[position]) for position in range(edge.j0, edge.j1 + 1)),
        round(span[0] - ref_start, 3), round(span[1] - ref_end, 3), round(edge.score, 4), edge.kind,
    )


# ── Couples sous des calibrations données ───────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class SubtitleComparison:
    """Couples cherchés sous des calibrations données (« Réapparier » du Synchro Studio, ``sync.subtitle_compare``) :
    écarts sur l'axe où les deux pistes sont placées, répliques sans couple et répliques que leur calibration ne joue
    plus (retirées par une coupe ou avant le départ)."""

    pairs: tuple[CuePair, ...]
    unmatched_reference: tuple[CueId, ...]
    unmatched_target: tuple[CueId, ...]
    removed_reference: tuple[CueId, ...]
    removed_target: tuple[CueId, ...]
    #: ``text`` (même langue), ``ocr`` (texte reconnu d'une image), ``layout`` (indices neutres) ou ``image``.
    method: str
    warnings: tuple[str, ...] = ()


#: Plus grand instant placé admis (ms, ≈ 115 jours) : en double précision, la milliseconde y reste exacte à mieux
#: que 10⁻⁵ ms ; au-delà (décalage ou jonction absurde), débuts et fins deviennent indiscernables ou infinis.
MAX_PLACED_MS = 1e10


class CalibrationUnusableError(SubtitleSyncError):
    """Calibration donnée qui place des répliques ou ses jonctions hors de ±:data:`MAX_PLACED_MS` : refusée, jamais
    d'écart infini ni de réplique retirée par perte de précision. ``side`` : ``target`` ou ``reference``."""

    def __init__(self, side: str) -> None:
        self.side = side
        what = "de la cible" if side == "target" else "de la référence"
        super().__init__(f"Calibration {what} inutilisable : elle place des répliques ou des jonctions au-delà de "
                         f"{MAX_PLACED_MS:.0e} ms.")


def _check_placeable(calibration: SyncCalibration | None, cues: Sequence[SubtitleCue], side: str) -> None:
    """Chaque segment de ``calibration``, appliqué à ses deux bornes et à la réplique la plus lointaine, place son
    instant à ±:data:`MAX_PLACED_MS` au plus (sinon :class:`CalibrationUnusableError`)."""
    if calibration is None or not cues:
        return
    ratio = calibration.cadence_mismatch.time_stretch_ratio if calibration.cadence_mismatch else 1.0
    horizon = max(max(abs(cue.start_ms), abs(cue.end_ms)) for cue in cues)
    segments = calibration.segments
    for index, segment in enumerate(segments):
        bounds = (segment.start_ms, segments[index + 1].start_ms if index + 1 < len(segments) else horizon, horizon)
        # « not <= » : un résultat NaN est refusé comme un débordement.
        if not all(abs(moment * ratio + segment.shift_ms) <= MAX_PLACED_MS for moment in bounds):
            raise CalibrationUnusableError(side)


def median_delta_ms(pairs: Sequence[CuePair]) -> float | None:
    """Écart médian des débuts des couples (``None`` sans couple)."""
    deltas = sorted(pair.delta_start_ms for pair in pairs)
    if not deltas:
        return None
    middle = len(deltas) // 2
    return round(deltas[middle] if len(deltas) % 2 else (deltas[middle - 1] + deltas[middle]) / 2, 3)


def _identified(cues: Sequence[SubtitleCue]) -> list[SubtitleCue]:
    """Répliques triées comme par la mesure, identifiant de rang posé quand la lecture n'en donne pas (mêmes
    identifiants que les couples d'une mesure libre)."""
    ordered = sorted(cues, key=lambda cue: (cue.start_ms, cue.end_ms))
    return [cue if cue.cue_id is not None else replace(cue, cue_id=("", index)) for index, cue in enumerate(ordered)]


def _placed(cues: Sequence[SubtitleCue], calibration: SyncCalibration | None, guard: _Cancel
            ) -> tuple[list[SubtitleCue], tuple[CueId, ...]]:
    """Répliques placées par ``calibration`` (début et fin réellement joués ; ``None`` : à leurs temps) et
    identifiants de celles qu'elle ne joue plus."""
    if calibration is None:
        return list(cues), ()
    placed: list[SubtitleCue] = []
    removed: list[CueId] = []
    for cue in cues:
        guard.tick()
        span = _placed_span(calibration, [cue])
        if span is None:
            assert cue.cue_id is not None
            removed.append(cue.cue_id)
        else:
            placed.append(replace(cue, start_ms=span[0], end_ms=span[1]))
    placed.sort(key=lambda cue: (cue.start_ms, cue.end_ms))
    return placed, tuple(removed)


def compare_under_calibration(
    reference: Sequence[SubtitleCue],
    target: Sequence[SubtitleCue],
    calibration: SyncCalibration,
    *,
    reference_calibration: SyncCalibration | None = None,
    reference_language: str | None = None,
    target_language: str | None = None,
    cancel: Callable[[], bool] | None = None,
    excluded: ExcludedPairs = (),
    signatures: ImageSignatures | None = None,
) -> SubtitleComparison:
    """Couples de ``target`` placée par ``calibration`` face à ``reference`` (à ses temps, ou placée par
    ``reference_calibration`` : position de la référence, mode absolu du Hybrid Studio), sans rien mesurer :
    alignement monotone dans une bande de ±2 s autour des positions données, écarts sous ces calibrations (une autre
    calibration donne d'autres couples). Même similarité que la mesure (texte, indices neutres, empreintes).
    ``excluded`` : couples écartés par l'utilisateur ; ``signatures`` : empreintes des répliques image."""
    guard = _Cancel(cancel)
    guard.check()
    reference, target = _identified(reference), _identified(target)
    _check_placeable(reference_calibration, reference, "reference")
    _check_placeable(calibration, target, "target")
    mode = _pairing_mode(reference, target)
    same = mode == "text" and same_language(reference, target, reference_language, target_language)
    ref_placed, ref_removed = _placed(reference, reference_calibration, guard)
    tgt_placed, tgt_removed = _placed(target, calibration, guard)
    guard.check()
    ref_items, tgt_items = _items(ref_placed, guard, signatures), _items(tgt_placed, guard, signatures)
    if mode == "image":  # décision de la mesure : pistes entières, sans exclusion

        def by_time(cue: SubtitleCue) -> tuple[float, float]:
            return cue.start_ms, cue.end_ms

        mode = _image_mode(_items(sorted(reference, key=by_time), guard, signatures),
                           _items(sorted(target, key=by_time), guard, signatures), guard)[0]
    method = _method(mode, same, _read_by_ocr(reference, target))
    if not ref_placed or not tgt_placed:
        return SubtitleComparison((), tuple(cue.cue_id for cue in ref_placed if cue.cue_id is not None),
                                  tuple(cue.cue_id for cue in tgt_placed if cue.cue_id is not None),
                                  ref_removed, tgt_removed, method)
    aligner = _Aligner(ref_items, tgt_items, same, guard, 1.0,
                       excluded=_excluded_positions(ref_items, tgt_items, excluded), mode=mode)
    chain = _best_chain(aligner.edges([(0.0, ANCHORED_BAND_MS)] * len(ref_items)), len(tgt_items), guard)
    pairs = []
    for edge in chain:
        ref_end = max(ref_items[position].end for position in range(edge.i0, edge.i1 + 1))
        tgt_end = max(tgt_items[position].end for position in range(edge.j0, edge.j1 + 1))
        pairs.append(CuePair(
            tuple(_cue_id(ref_items[position]) for position in range(edge.i0, edge.i1 + 1)),
            tuple(_cue_id(tgt_items[position]) for position in range(edge.j0, edge.j1 + 1)),
            round(tgt_items[edge.j0].start - ref_items[edge.i0].start, 3), round(tgt_end - ref_end, 3),
            round(edge.score, 4), edge.kind,
        ))
    matched_ref = {position for edge in chain for position in range(edge.i0, edge.i1 + 1)}
    matched_tgt = {position for edge in chain for position in range(edge.j0, edge.j1 + 1)}
    guard.check()
    return SubtitleComparison(
        pairs=tuple(pairs),
        unmatched_reference=tuple(_cue_id(item) for position, item in enumerate(ref_items)
                                  if position not in matched_ref),
        unmatched_target=tuple(_cue_id(item) for position, item in enumerate(tgt_items)
                               if position not in matched_tgt),
        removed_reference=ref_removed,
        removed_target=tgt_removed,
        method=method,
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
        touch = junction_touch(calibration, reference, target, index, set(), set(), guard)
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
