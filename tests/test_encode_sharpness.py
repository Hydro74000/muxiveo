"""Netteté (muxiveo-rife ``--sharpen``) : options du moteur, réduction unique à 8 bits en fin de chaîne, profondeur,
statistiques, refus, réglages CLI / API / presets et ligne du panneau Encodage."""
from __future__ import annotations

import dataclasses
import shlex
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.config import AppConfig
from core.fel.hdr10plus import (
    dynamic_metadata_adequacy,
    engine_filter_label,
    engine_image_label,
    light_level_statistics_path,
    written_light_levels,
)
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
    SHARPNESS_AUTO_MAX,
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
from tests.test_encode_restoration import _builder, _cfg, _hdr10, _payload, _statistics, _write
from tests.test_encode_runtime_failures import _Inject, _inject_config
from ui.panels.encode_panel.panel import EncodePanel

SHARP = SharpnessSettings(enabled=True)
R2 = RestoreSettings(enabled=True, level="moyen")
X2 = FrameInterpolationSettings(enabled=True, factor=2)
ALL_OPTIONS = ("restore", "restore-sharpen", "sharpen", "sharpen-max", "output-depth", "work-depth", "frame-statistics",
               "source-statistics")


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


def test_automatic_sharpness_follows_the_interpolation():
    """Aucun choix : Auto avec l'interpolation si le moteur la propose ; un choix, même « désactivée », l'emporte."""
    auto = SharpnessSettings.from_value(None)
    assert auto.automatic and not auto.is_active()
    assert auto.resolved(interpolates=True, supported=True) == SharpnessSettings(True, "auto", automatic=True)
    for case in ({"interpolates": False, "supported": True}, {"interpolates": True, "supported": False}):
        assert not auto.resolved(**case).is_active()
        assert not SharpnessSettings(True, "auto", automatic=True).resolved(**case).is_active()
    for chosen in (SharpnessSettings(), SharpnessSettings(True, "strong")):
        assert chosen.resolved(interpolates=True, supported=True) == chosen
    assert EncodePreset(name="ancien").sharpness.automatic  # preset antérieur à la Netteté
    assert EncodePreset(name="p", sharpness={"enabled": False}).sharpness == SharpnessSettings()  # type: ignore[arg-type]


@pytest.mark.parametrize("codec", ["libx265", "libx264", "hevc_nvenc", "nvencc_hevc"])
def test_automatic_sharpness_keeps_the_output_depth(codec):
    """Posée d'office, elle ne transforme pas une sortie 8 bits en 10 bits ; choisie, si."""
    kw = {"codec": codec, "source_bit_depth": 8, "interpolation": X2, "encoder_supports_10bit": True}
    plain = resolve_output_bit_depth(VideoEncodeSettings(**kw))
    auto = _video(sharpness=SharpnessSettings(True, "auto", automatic=True), **kw)
    assert plain == resolve_output_bit_depth(auto) == 8 and resolve_output_bit_depth(_video(**kw)) == 10
    args = _engine_args(auto, transfer="bt709")
    assert args[args.index("--output-depth") + 1] == "8" and "--work-depth" in args  # une seule réduction, tramée
    assert resolve_output_bit_depth(dataclasses.replace(auto, source_bit_depth=10)) == 10


# --- options du moteur ------------------------------------------------------

def test_levels_are_increasing_and_accepted_by_the_engine():
    light, medium, strong = (SHARPNESS_LEVELS[name] for name in ("light", "medium", "strong"))
    assert 0 < light < medium < strong < SHARPNESS_AUTO_MAX <= 4


@pytest.mark.parametrize("kw,options,adapted", [
    ({"interpolation": X2}, ALL_OPTIONS, True),
    ({"interpolation": X2, "restoration": R2}, ALL_OPTIONS, True),
    ({}, ALL_OPTIONS, False),                                   # aucune image interpolée
    ({"interpolation": X2}, ("sharpen", "work-depth"), False),  # moteur sans force adaptée : légère constante
])
def test_auto_adapts_the_interpolated_frames_only(kw, options, adapted):
    args = _engine_args(_video(sharpness=SharpnessSettings(True, "auto"), **kw), options)
    assert args[args.index("--sharpen") + 1] == f"{SHARPNESS_LEVELS['light']:g}"
    assert ("--sharpen-max" in args) is adapted
    if adapted:
        assert args[args.index("--sharpen-max") + 1] == f"{SHARPNESS_AUTO_MAX:g}"
    for level in SHARPNESS_LEVELS:                              # niveaux choisis : force constante
        assert "--sharpen-max" not in _engine_args(_video(sharpness=SharpnessSettings(True, level), **kw), options)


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


@pytest.mark.parametrize("declared", ["", "0,0", "1000,400"])
def test_sharpened_image_is_measured_whatever_the_source_declares(workflow, tmp_path, declared):
    """Source sans MaxCLL ou à 0 : la mesure est écrite ; valeurs déclarées : gardées si l'écart est invisible."""
    video = _hdr10(restoration=RestoreSettings(), sharpness=SHARP, max_cll=declared)
    with patch("core.workflows.encode.workflow._rife_supports", return_value=True):
        prepared = workflow._prepare_restore_statistics(video, work_dir=tmp_path, index=1)
    assert prepared.max_cll == "" and prepared.restore_source_light_levels == declared
    measured = _statistics([900.0] * 4, [700.0] * 4)
    _write(prepared.restore_statistics, measured), _write(prepared.restore_source_statistics, measured)
    assert written_light_levels(prepared, measured)[0] == ("1000,400" if declared == "1000,400" else "900,40")


@pytest.mark.parametrize("choice", ["source", "recompute"])
def test_fel_image_sharpened_then_measured_until_the_output(workflow, tmp_path, choice):
    """FEL intégré et HDR10+ : MaxCLL/MaxFALL de l'image accentuée, pas de celle du plugin ; métadonnées dynamiques
    (de la source ou recalculées avant la Netteté) contrôlées face à cette image."""
    video = _hdr10(restoration=RestoreSettings(), sharpness=SHARP, copy_hdr10plus=True, fel_hdr10plus=choice)
    video.fel_context = SimpleNamespace(statistics=tmp_path / "fel.jsonl", original_rpu=None)  # type: ignore[assignment]
    with patch("core.workflows.encode.workflow._rife_supports", return_value=True):
        prepared = workflow._prepare_restore_statistics(video, work_dir=tmp_path, index=1)
    assert light_level_statistics_path(prepared) == prepared.restore_statistics
    _write(prepared.restore_source_statistics, _statistics([900.0] * 8, [700.0] * 8))
    same = _write(prepared.restore_statistics, _statistics([905.0] * 8, [702.0] * 8))
    level, text = dynamic_metadata_adequacy(prepared)
    assert level == "INFO" and text.startswith("Netteté") and "HDR10+" in text
    _write(same, _statistics([2400.0] * 8, [2100.0] * 8))
    assert dynamic_metadata_adequacy(prepared)[0] == "WARN"


def _engine_stage(words: list[str]) -> list[str]:
    """Options du moteur dans une commande, sans les fichiers de statistiques propres au lancement."""
    start = next(i for i, word in enumerate(words) if word.endswith("muxiveo-rife"))
    stage = words[start + 1:]
    stage = stage[:stage.index("|")] if "|" in stage else stage
    for option in ("--frame-statistics", "--source-statistics"):
        if option in stage:
            del stage[stage.index(option):stage.index(option) + 2]
    return stage


@pytest.mark.parametrize("kw", [{}, {"restoration": R2, "interpolation": X2}, {"bit_depth": "8", "interpolation": X2}])
def test_the_preview_shows_the_engine_command_of_the_launch(qt_app, tmp_path, kw):
    """Source PQ, route avec injection : mêmes options du moteur dans l'aperçu et au lancement."""
    run = _Inject(tmp_path)
    rife = tmp_path / "muxiveo-rife"
    rife.write_text("")
    run.workflow._rife_bin = str(rife)
    commands: list = []
    tool = run.tool

    def record(cmd, *args, **kwargs):
        commands.append(cmd)
        return tool(cmd, *args, **kwargs)

    run.tool = record  # type: ignore[method-assign]
    config = _inject_config(tmp_path, sharpness=SHARP, source_color_transfer="smpte2084", inject_hdr_meta=True,
                            max_cll="1000,400", static_hdr_light_level_source="source", **kw)
    with patch.object(EncodeWorkflow, "_ffprobe_streams_payload", return_value=_payload(color_transfer="smpte2084")), \
            patch("core.workflows.encode.workflow._rife_capabilities", return_value=_caps()), \
            patch("core.workflows.encode.interpolation.rife_capabilities", return_value=_caps()):
        text = run.workflow.preview_command(config)
        run.run(config)
    launched = [stage for command in commands for stage in command_stages(command) if "muxiveo-rife" in stage[0]]
    shown = next(line for line in text.replace("\\\n", " ").splitlines() if "muxiveo-rife" in line)
    assert len(launched) == 1 and "--sharpen" in launched[0]
    assert _engine_stage(shlex.split(shown)) == _engine_stage(launched[0])


# --- CLI, API ---------------------------------------------------------------

def test_cli_and_job_block():
    from cli.encode_options import encode_block_from_args

    def spec(value: str) -> dict:
        block = encode_block_from_args(_args("--video-codec", "libx265", "--sharpness", value))
        assert block is not None
        return block["video"]["default"]["sharpness"]

    assert spec("strong") == {"enabled": True, "level": "strong"} and spec("off") == {"enabled": False}
    assert spec("auto") == {"enabled": True, "level": "auto"}
    [video] = _resolve({"video": {"default": {"codec": "libx265", "sharpness": {"level": "light"}}}}).video
    assert video["sharpness"] == {"enabled": True, "level": "light", "automatic": False}
    assert video["output_bit_depth"] == 10


@pytest.mark.parametrize("default,expected", [
    ({"interpolation": {"factor": 2}}, (True, "auto", True)),
    ({"interpolation": {"factor": 2}, "sharpness": {"level": "auto"}}, (True, "auto", False)),
    ({"interpolation": {"factor": 2}, "sharpness": {"enabled": False}}, (False, "medium", False)),
    ({"interpolation": {"factor": 2}, "sharpness": {"level": "strong"}}, (True, "strong", False)),
    ({}, (False, "medium", True)),
])
def test_job_without_a_choice_gets_the_automatic_level(default, expected):
    [video] = _resolve({"video": {"default": {"codec": "libx265", **default}}}).video
    assert tuple(video["sharpness"].values()) == expected


@pytest.mark.parametrize("stored", [SharpnessSettings(automatic=True), SharpnessSettings(True, "light", automatic=True),
                                    SharpnessSettings(True, "auto", automatic=True)])
def test_enabling_over_an_automatic_level_does_not_adopt_it(stored):
    from core.jobs.encode import apply_video_spec
    from core.service.schemas.encode import SharpnessSpec, VideoEncodeSpec
    from core.workflows.encode.planning.track_settings import EncoderEnvironment

    state: dict[str, object] = {"codec": "libx265", "sharpness": stored}
    apply_video_spec(state, VideoEncodeSpec(sharpness=SharpnessSpec(enabled=True)), EncoderEnvironment())
    assert state["sharpness"] == SharpnessSettings(True, "medium")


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
    with patch("ui.panels.encode_panel.panel.rife_capabilities", return_value=_caps(contract=2)):
        panel._sync_interpolation_availability()
    assert not panel._sharpness_cb.isEnabled() and not panel._current_sharpness_settings().enabled


def test_row_is_auto_with_interpolation_until_the_user_chooses(panel):
    _sync(panel)
    panel._interp_cb.setChecked(True)
    auto = SharpnessSettings(True, "auto", automatic=True)
    assert panel._sharpness_cb.isChecked() and panel._current_video_settings().sharpness == auto
    panel._interp_cb.setChecked(False)
    assert not panel._sharpness_cb.isChecked() and panel._sharpness_level_combo.currentData() == "medium"
    panel._interp_cb.setChecked(True)
    panel._sharpness_cb.click()                       # refus explicite : gardé
    panel._interp_cb.setChecked(False)
    panel._interp_cb.setChecked(True)
    assert panel._current_sharpness_settings() == SharpnessSettings(False, "auto")
    panel._apply_sharpness_settings(SharpnessSettings(True, "strong"))
    panel._interp_cb.setChecked(False)
    assert panel._current_sharpness_settings() == SharpnessSettings(True, "strong")


def test_picking_the_level_already_shown_is_a_choice(panel):
    _sync(panel)
    panel._interp_cb.setChecked(True)
    combo = panel._sharpness_level_combo
    combo.activated.emit(combo.currentIndex())
    panel._interp_cb.setChecked(False)
    assert panel._current_sharpness_settings() == SharpnessSettings(True, "auto")


def test_a_chosen_sharpness_survives_an_engine_without_it(panel):
    """Choix chargé ou coché, moteur sans Netteté : désactivée sans refus au lancement, rétablie avec le moteur."""
    _sync(panel, ("restore",))
    panel._apply_sharpness_settings(SharpnessSettings(True, "auto"))
    assert not panel._current_sharpness_settings().enabled
    _sync(panel)
    assert panel._current_sharpness_settings() == SharpnessSettings(True, "auto")
    _sync(panel, ("restore",))
    _sync(panel, ("restore",))
    _sync(panel)
    assert panel._current_sharpness_settings() == SharpnessSettings(True, "auto")
    _sync(panel, ("restore",))
    state = panel._current_video_state()                                # piste quittée puis reprise, preset enregistré
    assert state["sharpness"] == SharpnessSettings(True, "auto") == panel._chosen_sharpness()
    assert not panel._usable_sharpness(state["sharpness"]).enabled      # autre piste au lancement : aucun refus
    assert not any("Netteté" in badge for badge in panel._video_filter_badges_from_state(state))
    panel._apply_sharpness_settings(SharpnessSettings(False, "auto"))   # autre piste ou preset : son propre choix
    _sync(panel)
    assert not panel._current_sharpness_settings().enabled


def test_automatic_row_with_an_older_engine(panel):
    """Moteur sans Netteté : interpolation seule, sans refus ; rétablie d'elle-même après la mise à jour."""
    _sync(panel, ("restore",))
    panel._interp_cb.setChecked(True)
    assert not panel._current_video_settings().sharpens() and panel._encoder_environment().supports_sharpness() is False
    _sync(panel)
    assert panel._current_sharpness_settings() == SharpnessSettings(True, "auto", automatic=True)


def test_preset_without_the_field_is_automatic(panel, tmp_path):
    _sync(panel)
    panel._apply_sharpness_settings(SharpnessSettings(True, "strong"))
    panel._profiles = ProfileManager(tmp_path / "profiles")
    for name, sharpness in (("Ancien", SharpnessSettings(automatic=True)), ("Sans", SharpnessSettings())):
        panel._profiles.save(EncodePreset(name=name, codec="libx265", interpolation=X2, sharpness=sharpness))
        panel._refresh_profiles(select=name)
        panel._load_profile()
        assert panel._sharpness_cb.isChecked() is (name == "Ancien")
    badges = panel._video_filter_badges_from_state({"codec": "libx265", "interpolation": X2})
    assert "Netteté auto" in badges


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
