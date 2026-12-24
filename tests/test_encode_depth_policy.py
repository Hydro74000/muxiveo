"""Avertissements sur les saisies avancées : réduction à 8 bits avant un filtre, marquage couleur contraire à l'image."""
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from core.workflows.encode import EncodeConfig, EncodeWorkflow
from core.workflows.encode.depth_policy import (
    contradictory_color_warnings, manual_format_warning, nvencc_reduction_warning,
)
from core.workflows.encode.interpolation import InterpolationSource
from core.workflows.encode.models import SharpnessSettings, VideoEncodeSettings, VideoFilterSettings, VideoResizeSettings


def _video(codec: str = "hevc_nvenc", extra: str = "", **kw) -> VideoEncodeSettings:
    return VideoEncodeSettings(codec=codec, extra_params=extra, **{"source_bit_depth": 10, **kw})


@pytest.mark.parametrize("extra,kw,named", [
    ("-vf format=yuv420p,unsharp=5:5:1", {"bit_depth": "8"}, "unsharp"),
    ("-filter:v 'crop=10:10,format=pix_fmts=nv12,setsar=1,scale=64:64'", {"bit_depth": "8"}, "scale=64:64"),
    ("-vf format=yuv420p", {"bit_depth": "10"}, "sortie 10 bits"),
    ("-vf format=yuv420p,unsharp", {"source_bit_depth": 8, "sharpness": SharpnessSettings(True), "bit_depth": "8"}, "unsharp"),
    ("-vf unsharp,format=yuv420p", {"bit_depth": "8"}, ""),            # réduction en dernier
    ("-vf format=yuv420p,setsar=1", {"bit_depth": "8"}, ""),           # aucun calcul après
    ("-vf format=yuv420p10le,unsharp", {}, ""),
    ("-vf format=yuv420p,unsharp", {"source_bit_depth": 8}, ""),
])
def test_typed_filter_that_reduces_before_another_stage(extra, kw, named):
    warning = manual_format_warning(_video(extra=extra, **kw))
    assert (named in warning) if named else not warning


def test_nvencc_eight_bit_output_reduces_before_its_filters():
    video = _video("nvencc_hevc", bit_depth="8", filters=VideoFilterSettings(nlmeans_enabled=True),
                   resize=VideoResizeSettings(enabled=True))
    assert "NLMeans, redimensionnement" in nvencc_reduction_warning(video, native=True)
    assert not nvencc_reduction_warning(video, native=False)  # filtres exécutés par FFmpeg avant lui
    typed = replace(video, extra_params="--vpp-unsharp radius=3")
    assert "--vpp-unsharp" in nvencc_reduction_warning(typed, native=False)
    assert not nvencc_reduction_warning(replace(typed, bit_depth="10"), native=True)
    # profondeur saisie : elle remplace celle de l'onglet dans la commande
    assert "--vpp-unsharp" in nvencc_reduction_warning(
        replace(typed, bit_depth="10", extra_params=f"{typed.extra_params} --output-depth 8"), native=True)
    assert not nvencc_reduction_warning(replace(typed, extra_params=f"{typed.extra_params} --output-depth 10"), native=True)
    # sortie HDR : la saisie est retirée de la commande, qui reste en 10 bits
    assert not nvencc_reduction_warning(replace(typed, bit_depth="auto", source_color_transfer="smpte2084", inject_hdr_meta=True,
                                                extra_params=f"{typed.extra_params} --output-depth 8"), native=True)
    assert not nvencc_reduction_warning(replace(typed, source_bit_depth=8), native=True)
    assert not nvencc_reduction_warning(_video("nvencc_hevc", bit_depth="8"), native=True)


SDR = InterpolationSource(primaries="bt709", transfer="bt709", colorspace="bt709")
PQ = InterpolationSource(primaries="bt2020", transfer="smpte2084", colorspace="bt2020nc")


@pytest.mark.parametrize("codec,extra,image,expected", [
    ("hevc_nvenc", "-color_range pc -colorspace bt709", SDR, ["-color_range"]),
    ("hevc_nvenc", "-color_range 1 -color_trc bt2020-10", SDR, []),     # 1 = tv pour FFmpeg ; même courbe SDR
    ("hevc_nvenc", "-color_trc bt709 -color_primaries bt2020", PQ, ["-color_trc"]),
    ("libx265", "range=full:colormatrix=bt2020nc:aq-mode=3", SDR, ["range", "colormatrix"]),
    ("libx265", "transfer=16:colorprim=bt2020", PQ, []),
    ("libsvtav1", "color-range=1:matrix-coefficients=9", PQ, ["color-range"]),
    ("libx264", "-x264-params fullrange=on:ref=4", SDR, ["fullrange"]),
    ("nvencc_hevc", "--colorrange full", PQ, ["--colorrange"]),
    ("nvencc_hevc", "--colorrange auto", PQ, []),
    ("hevc_nvenc", "-color_range pc", InterpolationSource(), []),       # source sans marquage : la saisie la corrige
])
def test_typed_colors_contrary_to_the_image(codec, extra, image, expected):
    kw = {"source_color_transfer": image.transfer} if image.transfer else {}
    warnings = contradictory_color_warnings(_video(codec, extra, **kw), image)
    assert [w.split()[2] for w in warnings] == expected


def test_workflow_reports_them_without_refusing(qt_app, tmp_path: Path):
    source = tmp_path / "s.mkv"
    source.write_bytes(b"")
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg")
    video = _video(extra="-vf format=yuv420p,unsharp -color_range pc", source_path=source, bit_depth="8")
    config = EncodeConfig(source=source, output=tmp_path / "o.mkv", video=video, video_tracks=[video], audio_tracks=[])
    with patch.object(workflow, "_interpolation_source", return_value=SDR):
        messages = workflow.config_warnings(config)
    assert sum("unsharp" in m or "-color_range" in m for m in messages) == 2
    clean = replace(config, video=replace(video, extra_params=""), video_tracks=[replace(video, extra_params="")])
    assert not any("8 bits avant" in m or "contraire" in m for m in workflow.config_warnings(clean))
