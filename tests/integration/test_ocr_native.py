"""Extension mvo-ocr réelle (MUXIVEO_OCR_PLUGIN : dossier d'un paquet construit) : lignes rendues
(tests/corpus/ocr) passées par le prétraitement de Muxiveo puis lues par ncnn et Tesseract."""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pytest

from core import plugins
from core.ocr.engine import OcrUnavailable
from core.subtitles.ocr import state_lines

PLUGIN = os.environ.get("MUXIVEO_OCR_PLUGIN", "")
FIXTURE = Path(__file__).resolve().parents[1] / "corpus" / "ocr" / "rendered_lines.npz"
pytestmark = pytest.mark.skipif(not PLUGIN, reason="MUXIVEO_OCR_PLUGIN : dossier d'un paquet mvo-ocr")


@pytest.fixture
def engine():
    from core.ocr.native import NativeOcrEngine

    folder = Path(PLUGIN)
    opened = NativeOcrEngine(folder / plugins.OCR_LIBRARIES[plugins.platform_tag() or ""], folder)
    yield opened
    opened.close()


def test_rendered_lines_are_read_exactly(engine) -> None:
    images = np.load(FIXTURE)
    french = state_lines(images["fra"], engine)
    assert len(french) == 2 and all(line.shape[0] == engine.line_height for line in french)
    assert [line.text for line in engine.recognize(french, "fra")] == [
        "Je ne sais pas où il est allé.", "- Attends-moi ici !"]
    (hebrew,) = engine.recognize(state_lines(images["heb"], engine), "heb")  # Tesseract
    assert hebrew.text == "שלום לכולם, מה שלומכם?" and 0 < hebrew.confidence <= 1


def test_language_without_route_is_unavailable(engine) -> None:
    assert engine.model("srp") is None and engine.model("und") is None
    with pytest.raises(OcrUnavailable, match="sans modèle"):
        engine.recognize(state_lines(np.load(FIXTURE)["fra"], engine)[:1], "srp")
