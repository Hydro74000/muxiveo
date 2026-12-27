"""Intégration : RPU et HDR10+ lus par un tube FFmpeg, identiques à ceux d'un fichier Annex B intermédiaire."""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from core.metadata_tools import annexb_command
from core.runner import CommandError, TaskCancelledError, TaskSignals, ToolRunner
from core.workflows.encode.models import EncodeError
from core.workflows.encode.interpolation import extract_hdr10plus_metadata
from core.workflows.encode.runtime.dovi_geometry import extract_dovi_rpu

FRAMES = 36
pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("ffmpeg", "dovi_tool", "hdr10plus_tool")),
    reason="FFmpeg, dovi_tool et hdr10plus_tool requis")


def _run(*cmd: object) -> None:
    subprocess.run([str(part) for part in cmd], check=True, capture_output=True, stdin=subprocess.DEVNULL)


def _hdr10plus(frames: int) -> dict:
    scene = [{
        "BezierCurveData": {"Anchors": [102, 205, 307, 410, 512, 614, 717, 819, 922], "KneePointX": 0, "KneePointY": 0},
        "LuminanceParameters": {
            "AverageRGB": 100 + index, "MaxScl": [1000, 1000, 1000],
            "LuminanceDistributions": {"DistributionIndex": [1, 5, 10, 25, 50, 75, 90, 95, 99],
                                       "DistributionValues": [1, 5, 10, 25, 50, 75, 90, 95, 99]}},
        "NumberOfWindows": 1, "TargetedSystemDisplayMaximumLuminance": 400,
        "SceneFrameIndex": index, "SceneId": 0, "SequenceFrameIndex": index,
    } for index in range(frames)]
    return {"JSONInfo": {"HDR10plusProfile": "B", "Version": "1.0"}, "SceneInfo": scene,
            "SceneInfoSummary": {"SceneFirstFrameIndex": [0], "SceneFrameNumbers": [frames]},
            "ToolInfo": {"Tool": "test", "Version": "1.0"}}


@pytest.fixture(scope="module")
def sources(tmp_path_factory) -> dict[str, tuple[Path, int]]:
    """Même flux Dolby Vision + HDR10+ en MP4, en TS et en seconde piste d'un MKV dont la première n'en porte pas."""
    work = tmp_path_factory.mktemp("meta")
    for name, color in (("autre", "red"), ("base", "blue")):
        _run("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color={color}:s=320x192:r=24", "-frames:v", FRAMES,
             "-pix_fmt", "yuv420p10le", "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
             "log-level=0:keyint=12:bframes=0:colorprim=bt2020:colormatrix=bt2020nc:transfer=smpte2084",
             work / f"{name}.hevc")
    (work / "gen.json").write_text(json.dumps({"cm_version": "V40", "profile": "8.1", "length": FRAMES}))
    (work / "plus.json").write_text(json.dumps(_hdr10plus(FRAMES)))
    _run("dovi_tool", "generate", "-j", work / "gen.json", "-o", work / "gen.bin")
    _run("hdr10plus_tool", "inject", "-i", work / "base.hevc", "-j", work / "plus.json", "-o", work / "plus.hevc")
    _run("dovi_tool", "inject-rpu", "-i", work / "plus.hevc", "-r", work / "gen.bin", "-o", work / "dv.hevc")
    for output in ("un.mp4", "un.ts"):
        _run("ffmpeg", "-y", "-v", "error", "-r", "24", "-i", work / "dv.hevc", "-c", "copy", work / output)
    _run("ffmpeg", "-y", "-v", "error", "-r", "24", "-i", work / "autre.hevc", "-r", "24", "-i", work / "dv.hevc",
         "-map", "0", "-map", "1", "-c", "copy", work / "deux.mkv")
    return {"mp4": (work / "un.mp4", 0), "ts": (work / "un.ts", 0), "piste 1": (work / "deux.mkv", 1)}


def _runner(tmp_path: Path, signals: TaskSignals):
    runner = ToolRunner()
    return lambda cmd: runner._run_cmd(cmd, cwd=tmp_path, label="meta", signals=signals)


@pytest.mark.parametrize("name", ["mp4", "ts", "piste 1"])
def test_piped_metadata_equal_those_of_an_intermediate_file(sources, tmp_path, qt_app, name):
    source, index = sources[name]
    _run(*annexb_command("ffmpeg", source, index, str(tmp_path / "ref.h265")))
    _run("dovi_tool", "extract-rpu", "-i", tmp_path / "ref.h265", "-o", tmp_path / "ref.bin")
    _run("hdr10plus_tool", "extract", tmp_path / "ref.h265", "-o", tmp_path / "ref.json")
    (tmp_path / "ref.h265").unlink()
    run = _runner(tmp_path, TaskSignals())
    rpu = extract_dovi_rpu(source=source, stream_index=index, ffmpeg_bin="ffmpeg", dovi_tool_bin="dovi_tool",
                           output_rpu=tmp_path / "tube.bin", run_cmd=run)
    plus = extract_hdr10plus_metadata(source=source, stream_index=index, ffmpeg_bin="ffmpeg",
                                      hdr10plus_bin="hdr10plus_tool", output_json=tmp_path / "tube.json", run_cmd=run)
    assert rpu.read_bytes() == (tmp_path / "ref.bin").read_bytes()
    assert plus.read_bytes() == (tmp_path / "ref.json").read_bytes()
    assert len(json.loads(plus.read_text())["SceneInfo"]) == FRAMES
    assert sorted(path.name for path in tmp_path.iterdir()) == ["ref.bin", "ref.json", "tube.bin", "tube.json"]


@pytest.mark.parametrize(("source", "index", "tool"), [
    ("absente.mp4", 0, "dovi_tool"),  # FFmpeg échoue
    (None, 0, "dovi_tool"),  # l'outil échoue : aucune métadonnée sur la première piste
    (None, 1, "false"),  # l'outil s'arrête sans rien lire
])
def test_failure_of_either_end_is_an_error(sources, tmp_path, qt_app, source, index, tool):
    path = tmp_path / source if source else sources["piste 1"][0].with_suffix(".mov")
    if source is None and not path.exists():
        _run("ffmpeg", "-y", "-v", "error", "-i", sources["piste 1"][0], "-map", "0", "-c", "copy", "-tag:v", "hvc1", path)
    with pytest.raises((CommandError, EncodeError)):
        extract_dovi_rpu(source=path, stream_index=index, ffmpeg_bin="ffmpeg", dovi_tool_bin=tool,
                         output_rpu=tmp_path / "tube.bin", run_cmd=_runner(tmp_path, TaskSignals()))


def test_cancelled_pipe_leaves_no_process(sources, tmp_path, qt_app):
    """FFmpeg lit une source sans fin : l'annulation arrête les deux étages."""
    slow = tmp_path / "ffmpeg-lent"
    pids = tmp_path / "pids"
    slow.write_text(f"#!/bin/sh\necho $$ >> {pids}\nexec sleep 60\n")
    tool = tmp_path / "dovi-suivi"
    tool.write_text(f"#!/bin/sh\necho $$ >> {pids}\nexec dovi_tool \"$@\"\n")
    for script in (slow, tool):
        script.chmod(0o755)
    signals = TaskSignals()
    threading.Timer(0.6, signals.cancel).start()
    started = time.monotonic()
    with pytest.raises(TaskCancelledError):
        extract_dovi_rpu(source=sources["mp4"][0], stream_index=0, ffmpeg_bin=str(slow), dovi_tool_bin=str(tool),
                         output_rpu=tmp_path / "tube.bin", run_cmd=_runner(tmp_path, signals))
    assert time.monotonic() - started < 10
    assert len(pids.read_text().split()) == 2  # FFmpeg et dovi_tool
    assert not any(Path(f"/proc/{pid}").exists() for pid in pids.read_text().split())
