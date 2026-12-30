"""Décodage GPU interrompu en cours de travail : reprise unique, FEL conservé, résultat du décodage processeur.

Média FEL réel (une à deux secondes suffisent) et plugin ≥ 0.7.0 : MUXIVEO_TEST_FEL_SOURCE, MUXIVEO_TEST_FEL_LIBRARY.
Panne simulée par le plugin (``MVO_FEL_TEST_FAULT``) ; décodage Vulkan Video requis.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from core.fel.decoding import supports_decode_policy
from core.fel.engine import FelEngine
from core.inspector import FileInspector
from core.workflows.encode import EncodeConfig, EncodeWorkflow, VideoEncodeSettings
from tests.integration._synth import wait_task

SOURCE = os.environ.get("MUXIVEO_TEST_FEL_SOURCE", "")
LIBRARY = os.environ.get("MUXIVEO_TEST_FEL_LIBRARY", "")
FAULTS = ("decode:5", "device:3")

pytestmark = pytest.mark.skipif(
    not (SOURCE and LIBRARY and Path(SOURCE).is_file() and all(shutil.which(t) for t in ("ffmpeg", "dovi_tool"))),
    reason="Média FEL local et plugin requis (MUXIVEO_TEST_FEL_SOURCE/LIBRARY)")


@pytest.fixture(autouse=True)
def _environment(monkeypatch):
    for name in ("MVO_FEL_DECODE", "MVO_FEL_TEST_FAULT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def engine(tmp_path, monkeypatch) -> FelEngine:
    engine = FelEngine(Path(LIBRARY))
    if not supports_decode_policy(engine):
        pytest.skip("plugin antérieur à 0.7.0")
    if engine.measure(Path(SOURCE), 0, tmp_path / "sonde.jsonl", sampling="keyframes").decode_level != "g1":
        pytest.skip("décodage Vulkan Video indisponible sur cette machine")
    monkeypatch.setattr(FelEngine, "installed", classmethod(lambda cls: engine))
    return engine


@pytest.mark.parametrize("fault", FAULTS)
def test_measure(engine, tmp_path, monkeypatch, fault):
    reference, again, messages = tmp_path / "g0.jsonl", tmp_path / "reprise.jsonl", []
    assert engine.measure(Path(SOURCE), 0, reference, decode="g0", precision="exact").decode_level == "g0"
    monkeypatch.setenv("MVO_FEL_TEST_FAULT", fault)
    run = engine.measure(Path(SOURCE), 0, again, precision="exact", log=lambda *entry: messages.append(entry))
    assert run.decode_level == "g0" and [level for level, _text in messages] == ["WARN"]
    assert again.read_bytes() == reference.read_bytes()


def _encode(folder: Path, codec: str) -> tuple[list[str], list[str]]:
    folder.mkdir()
    info = FileInspector().inspect(Path(SOURCE)).video_tracks[0]
    video = VideoEncodeSettings(
        codec=codec, crf=20, preset="p1" if codec == "nvencc_hevc" else "ultrafast", bake_dovi_fel=True,
        dovi_source_profile="p7_fel", copy_dv=False, source_path=Path(SOURCE), source_bit_depth=10, bit_depth="10",
        input_frame_rate="24000/1001", source_color_transfer="smpte2084")
    output = folder / "sortie.mkv"
    workflow = EncodeWorkflow(ffmpeg_threads=4, generate_nfo=False, nvencc_bin=shutil.which("nvencc"))
    state = wait_task(workflow.run(EncodeConfig(
        source=Path(SOURCE), output=output, video=video, audio_tracks=[], copy_subtitles=False, keep_chapters=False,
        duration_s=info.duration_s, work_dir=folder)), timeout=280)
    assert state["failed"] is None, state["failed"]
    frames = subprocess.run(["ffmpeg", "-v", "error", "-i", str(output), "-map", "0:v:0", "-f", "framemd5", "-"],
                            check=True, capture_output=True, text=True).stdout.splitlines()
    return [line for line in frames if not line.startswith("#")], state["progress"]


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("codec", ["libx265", "nvencc_hevc"])
def test_encode_keeps_the_fel(qt_app, engine, tmp_path, monkeypatch, codec, fault):
    if codec == "nvencc_hevc" and not shutil.which("nvencc"):
        pytest.skip("NVEncC requis")
    monkeypatch.setenv("MVO_FEL_DECODE", "cpu")
    expected, _ = _encode(tmp_path / "processeur", codec)
    monkeypatch.delenv("MVO_FEL_DECODE")
    monkeypatch.setenv("MVO_FEL_TEST_FAULT", fault)
    frames, progress = _encode(tmp_path / "reprise", codec)
    warnings = [line for line in progress if "[WARN]" in line]
    assert len(warnings) == 1, warnings  # reprise en décodage processeur, jamais sur le BL
    assert expected and frames == expected
