"""Netteté (muxiveo-rife ``--sharpen``) : options du moteur, réduction unique à 8 bits en fin de chaîne, profondeur,
statistiques, refus, réglages CLI / API / presets et ligne du panneau Encodage."""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.config import AppConfig
from core.fel.hdr10plus import engine_filter_label, engine_image_label
from core.pipeline_command import PipelineCommand, command_stages
from core.workflows.encode import (
    EncodeConfig,
    EncodePreset,
    EncodeWorkflow,
    FrameInterpolationSettings,
    ProfileManager,
    RestoreSettings,
    SharpnessSettings,
    VideoEncodeSettings,
)
from core.workflows.encode.domain.codecs import build_vf, resolve_output_bit_depth
from core.workflows.encode.interpolation import (
    SHARPNESS_LEVELS,
    InterpolationSource,
    RifeCapabilities,
    engine_filter_args,
    sharpen_support_errors,
)
from core.workflows.encode.planning.track_settings import is_pure_copy
from core.workflows.encode.workflow import _interpolation_decode_cmd
from tests.test_encode_panel_widgets import _select_codec
from tests.test_encode_request import _args, _resolve
from tests.test_encode_restoration import _builder, _cfg, _payload
from ui.panels.encode_panel.panel import EncodePanel

SHARP = SharpnessSettings(enabled=True)
R2 = RestoreSettings(enabled=True, level="moyen")
X2 = FrameInterpolationSettings(enabled=True, factor=2)
ALL_OPTIONS = ("restore", "restore-sharpen", "sharpen", "output-depth", "work-depth", "frame-statistics", "source-statistics")


def _video(**kw) -> VideoEncodeSettings:
    return VideoEncodeSettings(**{"codec": "libx265", "sharpness": SHARP, **kw})


def _caps(options=ALL_OPTIONS, contract=1) -> RifeCapabilities:
    return RifeCapabilities((1, 16, 0), contract, frozenset(options), frozenset(), "ok", frozenset({"r2", "r2q"}))


def _engine_args(video: VideoEncodeSettings, options=ALL_OPTIONS, transfer="smpte2084") -> list[str]:
    with patch("core.workflows.encode.interpolation.rife_capabilities", return_value=_caps(options)):
        return engine_filter_args(video, InterpolationSource(transfer=transfer), rife_bin="/opt/rife")


# --- modèle -----------------------------------------------------------------

def test_disabled_by_default_and_ignored_in_copy():
    video = VideoEncodeSettings(codec="libx265")
    assert not video.sharpens() and not video.uses_engine() and engine_filter_args(video, InterpolationSource()) == []
    copy = _video(codec="copy")
    assert not copy.sharpens() and not copy.uses_engine()
    assert not is_pure_copy(SimpleNamespace(video_tracks=[copy], audio_tracks=[]))  # refusé, jamais remuxé en silence


def test_uses_the_engine_without_changing_the_rate():
    video = _video()
    assert video.sharpens() and video.engine_filters() and video.uses_engine() and video.has_video_transform()
    assert not video.restores() and not video.interpolates() and video.frame_ratio() == 1


def test_unknown_level_falls_back_to_medium_and_preset_roundtrip():
    assert SharpnessSettings.from_value({"enabled": True, "level": "max"}).level == "medium"
    preset = EncodePreset(name="p", sharpness={"enabled": True, "level": "strong"})  # type: ignore[arg-type]
    assert preset.to_video_settings().sharpness == SharpnessSettings(True, "strong")


# --- options du moteur ------------------------------------------------------

def test_levels_are_increasing_and_accepted_by_the_engine():
    light, medium, strong = (SHARPNESS_LEVELS[name] for name in ("light", "medium", "strong"))
    assert 0 < light < medium < strong <= 4


@pytest.mark.parametrize("level", ["light", "medium", "strong"])
def test_sharpness_alone(level):
    args = _engine_args(_video(sharpness=SharpnessSettings(True, level)))
    assert args == ["--transfer", "pq", "--sharpen", f"{SHARPNESS_LEVELS[level]:g}"]


@pytest.mark.parametrize("kw,dither,reduced", [
    ({"sharpness": SharpnessSettings(), "restoration": R2}, True, False),               # MVO-R2 seul : inchangé
    ({"restoration": R2}, False, True),
    ({"sharpness": SharpnessSettings(), "restoration": R2, "interpolation": X2}, False, True),
    ({"restoration": R2, "interpolation": X2}, False, True),
    ({}, False, True),
])
def test_eight_bit_output_is_reduced_once_at_the_end(kw, dither, reduced):
    args = _engine_args(_video(bit_depth="8", **kw))
    assert ("--restore-dither" in args) is dither and ("--output-depth" in args) is reduced
    old = _engine_args(_video(bit_depth="8", **kw), options=("restore", "sharpen"))
    assert ("--restore-dither" in old) is dither and "--output-depth" not in old  # réduction par l'encodeur
    ten = _engine_args(_video(bit_depth="10", **kw))
    assert "--restore-dither" not in ten and "--output-depth" not in ten


@pytest.mark.parametrize("kw,deep", [
    ({}, False),
    ({"sharpness": SharpnessSettings(), "restoration": R2}, False),
    ({"sharpness": SharpnessSettings(), "restoration": R2, "interpolation": X2}, True),
    ({"interpolation": X2}, True),
    ({"restoration": R2}, True),
    ({"restoration": R2, "interpolation": X2}, True),
])
def test_chained_treatments_run_in_16_bits(kw, deep):
    """Aucun arrondi entre deux traitements ; un seul traitement, ou un moteur antérieur : commande inchangée."""
    args = _engine_args(_video(**kw))
    assert ("--work-depth" in args) is deep
    if deep:
        assert args[args.index("--work-depth") + 1] == "16"
        assert "--restore-dither" not in _engine_args(_video(bit_depth="8", **kw))  # refusé avec --work-depth
    assert "--work-depth" not in _engine_args(_video(**kw), options=("restore", "sharpen", "output-depth"))


def test_statistics_are_requested_for_sharpness_alone(tmp_path):
    args = _engine_args(_video(restore_statistics=tmp_path / "s", restore_source_statistics=tmp_path / "t"))
    assert args[args.index("--frame-statistics") + 1] == str(tmp_path / "s")
    assert args[args.index("--source-statistics") + 1] == str(tmp_path / "t")


# --- profondeur de la chaîne ------------------------------------------------

def test_the_chain_stays_in_10_bits():
    assert resolve_output_bit_depth(_video(source_bit_depth=8)) == 10
    assert resolve_output_bit_depth(_video(source_bit_depth=8, bit_depth="8")) == 8
    vf = build_vf(_video(tonemap_to_sdr=True, bit_depth="8"))
    assert "format=yuv420p10le" in vf and "format=yuv420p," not in vf
    decode = ["ffmpeg", "-i", "s.mkv", "-map", "0:0", "-f", "yuv4mpegpipe", "-"]
    cmd = _interpolation_decode_cmd(decode, InterpolationSource(), _video(codec="nvencc_hevc", bit_depth="8"))
    assert cmd[cmd.index("-vf") + 1] == "format=yuv420p10le"


@pytest.mark.parametrize("depth", ["8", "10"])
def test_ffmpeg_pipeline(tmp_path, depth):
    video = _video(source_bit_depth=8, bit_depth=depth, interpolation=X2)
    cfg = EncodeConfig(source=tmp_path / "s.mkv", output=tmp_path / "o.mkv", video=video)
    with patch("core.workflows.encode.interpolation.rife_capabilities", return_value=_caps()):
        [cmd] = _builder().build_video_only_mkv_commands(cfg, video, cfg.source, tmp_path / "v.mkv")
    assert isinstance(cmd, PipelineCommand)
    decode, rife, _encode = command_stages(cmd)
    assert decode[decode.index("-vf") + 1].endswith("format=yuv420p10le")
    assert rife[rife.index("--factor") + 1] == "2" and "--sharpen" in rife
    assert ("--output-depth" in rife) is (depth == "8")


# --- contrôles et messages --------------------------------------------------

@pytest.fixture
def workflow(qt_app, tmp_path):
    _ = qt_app
    rife = tmp_path / "muxiveo-rife"
    rife.write_text("")
    return EncodeWorkflow(ffmpeg_bin="ffmpeg", rife_bin=str(rife))


def _errors(workflow, tmp_path, video, caps=None, **payload) -> list[str]:
    with patch.object(EncodeWorkflow, "_ffprobe_streams_payload", return_value=_payload(**payload)), \
            patch.object(EncodeWorkflow, "_load_mediainfo_video_track", return_value={}), \
            patch("core.workflows.encode.workflow._rife_capabilities", return_value=caps or _caps()):
        return workflow._restoration_validation_errors(_cfg(tmp_path, video))


def test_validation(workflow, tmp_path):
    assert _errors(workflow, tmp_path, _video()) == []
    [old] = _errors(workflow, tmp_path, _video(), _caps(("restore",)))
    assert old.startswith("Netteté") and "1.16.0" in old
    [copy] = _errors(workflow, tmp_path, _video(codec="copy"))
    assert copy.startswith("Netteté") and "COPY" in copy
    [vfr] = _errors(workflow, tmp_path, _video(copy_dv=True), r_frame_rate="30/1", avg_frame_rate="29/1")
    assert "VFR" in vfr and "la Netteté" in vfr
    [interlaced] = _errors(workflow, tmp_path, _video(restoration=R2), field_order="tt")
    assert interlaced.startswith("MVO-R2 et Netteté") and "entrelacée" in interlaced
    assert sharpen_support_errors(None) == [] and "contrat 2" in sharpen_support_errors(_caps(contract=2))[0]


def test_light_levels_measured_on_the_sharpened_image(workflow, tmp_path):
    video = _video(source_color_transfer="smpte2084", inject_hdr_meta=True, max_cll="1000,400",
                   static_hdr_light_level_source="source")
    messages: list[str] = []
    workflow.log_message.connect(lambda _level, text: messages.append(text))
    with patch("core.workflows.encode.workflow._rife_supports", return_value=True):
        prepared = workflow._prepare_restore_statistics(video, work_dir=tmp_path, index=1)
    assert prepared.restore_statistics == tmp_path / "restore_statistics_1.jsonl" and prepared.max_cll == ""
    assert any("l'image accentuée" in text for text in messages)
    both = dataclasses.replace(video, restoration=R2)
    assert engine_filter_label(both) == "MVO-R2 et Netteté" and "débruitée et accentuée" in engine_image_label(both)


# --- CLI, API ---------------------------------------------------------------

def test_cli_and_job_block():
    from cli.encode_options import encode_block_from_args

    def spec(value: str) -> dict:
        block = encode_block_from_args(_args("--video-codec", "libx265", "--sharpness", value))
        assert block is not None
        return block["video"]["default"]["sharpness"]

    assert spec("strong") == {"enabled": True, "level": "strong"} and spec("off") == {"enabled": False}
    [video] = _resolve({"video": {"default": {"codec": "libx265", "sharpness": {"level": "light"}}}}).video
    assert video["sharpness"] == {"enabled": True, "level": "light"} and video["output_bit_depth"] == 10


def test_encode_preset_save_keeps_the_field():
    from cli.encode_commands import _preset_from_args

    args = _args("--video-codec", "libx265", "--sharpness", "light")
    args.name, args.description = "p", ""
    assert _preset_from_args(args)["sharpness"] == {"enabled": True, "level": "light"}


# --- panneau Encodage -------------------------------------------------------

@pytest.fixture
def panel(qt_app, monkeypatch):
    _ = qt_app
    monkeypatch.setattr(EncodePanel, "_detect_hw_encoders", lambda self: None)
    widget = EncodePanel(AppConfig())
    monkeypatch.setattr(widget, "_interpolation_tool_available", lambda: True)
    _select_codec(widget, "libx265")
    yield widget
    widget.close()


def _sync(panel: EncodePanel, options=ALL_OPTIONS) -> None:
    with patch("ui.panels.encode_panel.panel.rife_capabilities", return_value=_caps(options)):
        panel._sync_interpolation_availability()


def test_row_follows_the_engine(panel):
    _sync(panel, ("restore", "restore-sharpen"))
    assert not panel._sharpness_cb.isEnabled() and "mettre à jour" in panel._sharpness_cb.toolTip()
    assert not panel._clean_sharp_btn.isEnabled()
    _sync(panel, ("restore", "sharpen"))
    assert panel._sharpness_cb.isEnabled() and not panel._clean_sharp_btn.isEnabled()  # compensation absente
    assert "compensation" in panel._clean_sharp_btn.toolTip()
    _sync(panel)
    assert panel._clean_sharp_btn.isEnabled() and not panel._sharpness_cb.isChecked()
    panel._sharpness_cb.setChecked(True)
    _sync(panel, ("restore",))
    assert not panel._current_sharpness_settings().enabled


def test_clean_and_sharp_button_sets_both_filters(panel):
    _sync(panel)
    panel._denoise_cb.setChecked(True)
    panel._set_combo_data(panel._denoise_filter_combo, "nlmeans")
    panel._set_combo_data(panel._restore_sharpen_combo, False)
    panel._clean_sharp_btn.click()
    settings = panel._current_video_settings()
    assert settings.restoration == RestoreSettings(enabled=True, level="moyen", mode="auto", sharpen=True)
    assert settings.sharpness == SharpnessSettings(True, "medium") and not settings.filters.nlmeans_enabled
    state = {"codec": "libx265", "restoration": settings.restoration, "sharpness": settings.sharpness}
    badges = panel._video_filter_badges_from_state(state)
    assert "MVO-R2 Moyen" in badges and "Netteté moyenne" in badges


def test_level_is_kept_when_unchecked_and_profile_roundtrip(panel, tmp_path):
    _sync(panel)
    panel._apply_sharpness_settings(SharpnessSettings(False, "strong"))
    assert panel._current_sharpness_settings() == SharpnessSettings(False, "strong")
    panel._profiles = ProfileManager(tmp_path / "profiles")
    panel._profiles.save(EncodePreset(name="Net", codec="libx265", sharpness=SharpnessSettings(True, "light")))
    panel._refresh_profiles(select="Net")
    panel._load_profile()
    assert panel._current_sharpness_settings() == SharpnessSettings(True, "light")
