"""Relecture de la conversion OCR d'une piste image (B14, étape 4) : une entrée par image distincte, texte reconnu et
confiance, puis corrections (clé d'image → texte) à garder sur la piste."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from core.ocr.engine import OcrSession

from .ocr import recognize_states
from .ocr_text import DOUBT_CHAR_CONFIDENCE
from .sources import BitmapTrack


@dataclass(frozen=True)
class ReviewItem:
    """Image distincte de la piste : clé, première apparition et nombre d'apparitions (axe source, ms), texte reconnu
    (lignes, vide si rien), confiance du caractère le plus faible."""

    key: str
    start_ms: float
    end_ms: float
    count: int
    lines: tuple[str, ...]
    weakest: float

    @property
    def recognized(self) -> str:
        return "\n".join(self.lines)

    @property
    def doubtful(self) -> bool:
        """À relire : caractère sous le seuil des répliques douteuses, ou image sans texte reconnu."""
        return not self.lines or self.weakest < DOUBT_CHAR_CONFIDENCE


def review_items(bitmap: BitmapTrack, session: OcrSession, language: str, *,
                 observation_end_ms: float | None = None,
                 cancel: Callable[[], bool] | None = None) -> list[ReviewItem]:
    """Images de la piste dans l'ordre de leur première apparition, avec le texte de l'OCR (cache de l'OCR repris :
    mêmes textes que la conversion)."""
    with session.use:
        texts = recognize_states(bitmap, session.engine(), language, cancel=cancel)
    first: dict[str, list] = {}
    for cue in bitmap.cues(observation_end_ms=observation_end_ms):
        if not cue.image:
            continue
        seen = first.setdefault(cue.image, [cue.start_ms, cue.end_ms, 0])
        seen[2] += 1
    items = []
    for key, (start, end, count) in first.items():
        text = texts.get(key)
        items.append(ReviewItem(key, start, end, count, text.lines if text else (), text.weakest if text else 0.0))
    return items


def normalized_text(text: str) -> str:
    """Texte d'une réplique tel que la conversion l'écrit : lignes sans blancs de bord, lignes vides retirées."""
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def merged_corrections(existing: Mapping[str, str], items: list[ReviewItem],
                       edited: Mapping[str, str]) -> dict[str, str]:
    """Corrections après relecture : celles des images relues remplacées (texte identique à l'OCR : aucune
    correction ; vide : réplique supprimée), celles des autres clés gardées."""
    reviewed = {item.key: item for item in items}
    result = {key: text for key, text in existing.items() if key not in edited}
    for key, text in edited.items():
        item = reviewed.get(key)
        text = normalized_text(text)
        if item is not None and text == item.recognized:  # rien à corriger (image vide laissée vide : omise)
            result.pop(key, None)
        else:
            result[key] = text
    return dict(sorted(result.items()))
