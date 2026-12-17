"""Artefact texte de la conversion OCR (B14) relu par FFmpeg : mêmes instants et même texte que les répliques."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from core.subtitles.ocr_text import projected, srt_content, write_ocr_text
from core.workflows.sync_calibration import SyncCalibration
from tests.test_ocr_text import _session, _sup

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg absent")


def test_ffmpeg_reads_the_text_artifact_back(tmp_path: Path) -> None:
    artifact = write_ocr_text(_sup(tmp_path), None, SyncCalibration.linear(250.0), tmp_path / "piste.mks",
                              session=_session(), language="fre")
    out = tmp_path / "relu.srt"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(artifact.path), "-map", "0:s:0", "-c:s", "srt", str(out)],
                   check=True)
    expected = srt_content(projected(artifact.text, SyncCalibration.linear(250.0)))
    assert out.read_text(encoding="utf-8").replace("\r\n", "\n").strip() == expected.strip()
