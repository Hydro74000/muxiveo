"""Intégration : une image 10 bits traverse chaque chaîne construite par Muxiveo sans passer par 8 bits.

Rampe de luma mobile qui parcourt tous les codes 10 bits, encodée sans perte : après un passage en 8 bits, il ne
resterait que des codes multiples de 4, ou 219 niveaux au plus si un étage suivant les a redistribués. NLMeans processeur, réduit par nature, sert de contre-épreuve. Les chaînes du moteur vidéo
exigent ``MUXIVEO_RIFE_BIN`` ; NVEncC, ``MUXIVEO_TEST_HW=nvencc``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from core.workflows.encode import EncodeConfig, EncodeWorkflow, FrameInterpolationSettings, QualityMode, VideoEncodeSettings
from core.workflows.encode.interpolation import rife_capabilities
from core.workflows.encode.models import SharpnessSettings, VideoFilterSettings
from core.workflows.encode.vulkan import detect_vulkan
from tests.integration._synth import wait_task

W, H, FRAMES = 1024, 256, 8  # NVDEC : 144 lignes au moins
RIFE_BIN = os.environ.get("MUXIVEO_RIFE_BIN") or shutil.which("muxiveo-rife")

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg requis")


@pytest.fixture(scope="module")
def ramp(tmp_path_factory) -> Path:
    """Rampe horizontale PQ 10 bits de 64 à 940, un code par pixel environ."""
    path = tmp_path_factory.mktemp("rampe") / "ramp.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=black:s={W}x{H}:r=24,format=yuv420p10le,"
                    "geq=lum='64+876*mod(X+4*N\\,W)/W':cb=512:cr=512,setparams=color_primaries=bt2020:color_trc=smpte2084:"
                    "colorspace=bt2020nc:range=tv", "-frames:v", str(FRAMES), "-c:v", "libx265", "-preset", "ultrafast",
                    "-x265-params", "lossless=1:log-level=none", str(path)], check=True, timeout=60)
    return path


def _luma(path: Path) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0", "-pix_fmt", "yuv420p10le",
                          "-f", "rawvideo", "-"], check=True, capture_output=True, timeout=60).stdout
    frames = np.frombuffer(raw, "<u2").reshape(-1, W * H * 3 // 2)
    return frames[:, :W * H]


def _off_grid(luma: np.ndarray) -> float:
    """Part des échantillons de luma qui ne viennent pas d'un code 8 bits."""
    return float(np.mean(luma % 4 != 0))


def _encode(tmp_path: Path, source: Path, codec: str, video: dict) -> Path:
    out = tmp_path / "out.mkv"
    lossless = {"libx265": "lossless=1", "nvencc_hevc": "--lossless"}[codec]
    settings = VideoEncodeSettings(
        codec=codec, quality_mode=QualityMode.CRF if codec == "libx265" else QualityMode.CQ, crf=0, cq=1,
        preset="ultrafast" if codec == "libx265" else "P4", extra_params=lossless, source_color_transfer="smpte2084",
        source_bit_depth=10, **video)
    config = EncodeConfig(source=source, output=out, video=settings, audio_tracks=[], copy_subtitles=False,
                          keep_chapters=False, duration_s=FRAMES / 24, work_dir=tmp_path / "work")
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", nvencc_bin=shutil.which("nvencc"), rife_bin=RIFE_BIN,
                              ffmpeg_threads=2, generate_nfo=False)
    if settings.filters.nlmeans_enabled and not settings.filters.nlmeans_on_cpu():
        capability = detect_vulkan("ffmpeg")
        if capability.nlmeans_refusal(W, H, 10):
            pytest.skip("nlmeans_vulkan indisponible")
        workflow.set_vulkan_capability("ffmpeg", capability)
    assert workflow.validate(config) == []
    state = wait_task(workflow.run(config), timeout=120.0)
    assert state["failed"] is None, state["failed"]
    return out


_NLMEANS = VideoFilterSettings(nlmeans_enabled=True, denoise_filter="nlmeans", nlmeans_strength="ultralight")
_X2 = FrameInterpolationSettings(enabled=True, factor=2, quality="fast")
CHAINS = {
    "tonemap": {"tonemap_to_sdr": True},
    "tonemap-interpolation": {"tonemap_to_sdr": True, "interpolation": _X2},
    "nlmeans": {"filters": _NLMEANS},
    "nlmeans-tonemap-interpolation": {"filters": _NLMEANS, "tonemap_to_sdr": True, "interpolation": _X2},
    "nlmeans-interpolation-nettete": {"filters": _NLMEANS, "interpolation": _X2, "sharpness": SharpnessSettings(True)},
    "deblock-tonemap": {"filters": VideoFilterSettings(deblock_enabled=True), "tonemap_to_sdr": True},
}


def _require_engine(video: dict) -> None:
    if "interpolation" in video or "sharpness" in video:
        capabilities = rife_capabilities(RIFE_BIN) if RIFE_BIN and Path(RIFE_BIN).is_file() else None
        if capabilities is None or ("sharpness" in video and not capabilities.supports("sharpen")):
            pytest.skip("muxiveo-rife requis")


@pytest.mark.parametrize("codec", ["libx265", pytest.param("nvencc_hevc", marks=pytest.mark.skipif(
    "nvencc" not in os.environ.get("MUXIVEO_TEST_HW", "").split(",") or not shutil.which("nvencc"),
    reason="Activer MUXIVEO_TEST_HW=nvencc (NVEncC requis)"))])
@pytest.mark.parametrize("chain", CHAINS)
def test_ten_bits_survive_every_built_chain(tmp_path: Path, ramp: Path, qt_app, codec: str, chain: str) -> None:
    video = CHAINS[chain]
    _require_engine(video)
    luma = _luma(_encode(tmp_path, ramp, codec, video))
    assert len(luma) == FRAMES * (2 if "interpolation" in video else 1)
    levels = len(np.unique(luma[0]))
    print(chain, codec, _off_grid(luma), levels)
    assert _off_grid(luma) > 0.5 and levels > 256
    if "interpolation" in video:   # image calculée entre deux images, jamais l'une des deux répétée
        assert all((luma[1] != other).mean() > 0.5 for other in (luma[0], luma[2]))


_NLMEANS_CPU = VideoFilterSettings(nlmeans_enabled=True, denoise_filter="nlmeans-cpu", nlmeans_strength="ultralight")


def test_processor_nlmeans_is_the_only_eight_bit_stage(tmp_path: Path, ramp: Path, qt_app) -> None:
    """Contre-épreuve : le choix explicite « NLMeans processeur (8 bits) » réduit bien l'image."""
    assert _off_grid(_luma(_encode(tmp_path, ramp, "libx265", {"filters": _NLMEANS_CPU}))) < 0.05


@pytest.mark.parametrize("video", [{}, {"interpolation": _X2, "sharpness": SharpnessSettings(True)}], ids=["seul", "interpolation-nettete"])
def test_eight_bit_stage_shows_through_the_following_ones(tmp_path: Path, ramp: Path, qt_app, video: dict) -> None:
    """Contre-épreuve de la mesure : une réduction en tête reste visible après l'interpolation et la Netteté."""
    _require_engine(video)
    luma = _luma(_encode(tmp_path, ramp, "libx265", {"filters": _NLMEANS_CPU, **video}))
    assert len(np.unique(luma[0])) <= 256
