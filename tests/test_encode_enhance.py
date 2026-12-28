"""« Améliorer l'image » : recette du moteur (MVO-R2 total, Netteté avec relief), réglages de la piste gardés."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.config import AppConfig
from core.fel.hdr10plus import engine_filter_label, engine_image_label
from core.jobs.batch import merge_encode_block
from core.jobs.errors import JobError
from core.jobs.json_io import deep_merge
from core.workflows.encode import (
    EncodeConfig,
    EncodePreset,
    EncodeWorkflow,
    FrameInterpolationSettings,
    ProfileManager,
    RestoreSettings,
    SharpnessSettings,
    VideoEncodeSettings,
    VideoFilterSettings,
    with_enhancement,
)
from core.workflows.encode import interpolation
from core.workflows.encode.domain.codecs import resolve_output_bit_depth
from core.workflows.encode.interpolation import (
    InterpolationSource,
    RifeCapabilities,
    engine_filter_args,
    enhance_support_errors,
    rebuilds_faces,
)
from core.workflows.encode.planning.track_settings import SourceVideoContext, default_video_state, propagate_state
from tests.test_encode_panel_widgets import _select_codec
from tests.test_encode_request import _args, _resolve
from tests.test_encode_sharpness import _errors
from ui.panels.encode_panel.panel import EncodePanel

OPTIONS = ("restore", "restore-sharpen", "sharpen", "sharpen-max", "relief", "work-depth", "output-depth")
LEVELS = ("auto", "leger", "moyen", "fort", "total")
X2 = FrameInterpolationSettings(enabled=True, factor=2)


def _caps(options=OPTIONS, levels=LEVELS, contract=1, models=("r2", "r2q")) -> RifeCapabilities:
    return RifeCapabilities((1, 16, 0), contract, frozenset(options), frozenset(), "ok", frozenset(models), frozenset(levels))


def _video(**kw) -> VideoEncodeSettings:
    return with_enhancement(VideoEncodeSettings(**{"codec": "libx265", "enhance": True, **kw}))


def _with_faces(models=("yunet", "face-encoder", "face-decoder"), options=(*OPTIONS, "faces")) -> RifeCapabilities:
    return replace(_caps(options=options), face_models=frozenset(models))


def _engine_args(video: VideoEncodeSettings, width: int = 3840, caps: RifeCapabilities | None = None) -> list[str]:
    source = InterpolationSource(width=width, height=width * 9 // 16, transfer="smpte2084")
    with patch("core.workflows.encode.interpolation.rife_capabilities", return_value=caps or _caps()):
        return engine_filter_args(video, source, rife_bin="muxiveo-rife")


# --- recette ----------------------------------------------------------------

def test_recipe_replaces_denoise_and_sharpness():
    video = _video(restoration=RestoreSettings(enabled=True, level="fort"), sharpness=SharpnessSettings(automatic=True),
                   filters=VideoFilterSettings(nlmeans_enabled=True, deblock_enabled=True))
    assert video.restoration.level == "total" and video.sharpness.level == "enhance" and video.enhance
    assert not video.filters.nlmeans_enabled and video.filters.deblock_enabled
    assert with_enhancement(video) == video and resolve_output_bit_depth(video) == 10
    assert (engine_filter_label(video), engine_image_label(video)) == ("Améliorer l'image", "l'image améliorée")


def test_no_effect_when_off_or_in_copy():
    plain = VideoEncodeSettings(codec="libx265")
    assert with_enhancement(plain) is plain
    copied = _video(codec="copy")
    assert not copied.uses_engine() and not copied.enhance
    # réglages masqués d'un preset : ils ne refusent pas la copie
    copied = _video(codec="copy", restoration=RestoreSettings(enabled=True, level="fort"),
                    sharpness=SharpnessSettings(True, "strong"), filters=VideoFilterSettings(nlmeans_enabled=True))
    assert not copied.uses_engine() and not copied.filters.is_active() and copied.restoration.level == "fort"


@pytest.mark.parametrize("width,fast", [(3840, True), (1920, False), (720, False)])
def test_engine_command(width, fast):
    args = _engine_args(_video(interpolation=X2), width)
    expected = ["--restore", "total", "--transfer", "pq", *(["--restore-fast"] if fast else []), "--restore-sharpen", "1",
                "--sharpen", "1", "--relief", "0.6", "--sharpen-max", "2", "--work-depth", "16"]
    assert args == expected


def test_engine_command_without_interpolation_in_8_bits():
    args = _engine_args(_video(bit_depth="8"), 1920)
    assert "--sharpen-max" not in args and args[-4:] == ["--output-depth", "8", "--work-depth", "16"]


@pytest.mark.parametrize("extra", [{}, {"interpolation": X2}, {"bit_depth": "8"}])
def test_faces_are_only_added_to_the_recipe(extra):
    chosen = _video(enhance_faces=True, **extra)
    plain, faces = _engine_args(_video(**extra), caps=_with_faces()), _engine_args(chosen, caps=_with_faces())
    assert faces.count("--faces") == 1 and [a for a in faces if a != "--faces"] == plain


def test_faces_of_animated_content_are_left_alone():
    """Réseau appris sur de vrais visages : genre « Animation » → recette sans ``--faces``, inchangée pour le reste."""
    source = InterpolationSource(width=3840, height=2160, transfer="smpte2084")
    with patch("core.workflows.encode.interpolation.rife_capabilities", return_value=_with_faces()):
        by_genre = engine_filter_args(_video(enhance_faces=True), source, rife_bin="muxiveo-rife", animation=True)
    video = _video(enhance_faces=True)
    resolved = replace(video, restoration=replace(video.restoration, animation="on"))
    assert video.restoration.animation == "auto"
    assert by_genre == _engine_args(resolved, caps=_with_faces()) == _engine_args(video)


@pytest.mark.parametrize("genre,animated", [("Animation, Familial", True), ("Drame", False), (None, False)])
def test_genre_is_resolved_for_the_recipe(tmp_path, genre, animated):
    source = tmp_path / "film.mkv"
    source.touch()
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg")
    video = _video(source_path=source, source_color_transfer="bt709", source_bit_depth=8, source_codec="h264", source_pix_fmt="yuv420p")
    config = EncodeConfig(source=source, output=tmp_path / "sortie.mkv", video=video, tag_overrides={"GENRE": genre} if genre else None)
    with patch.object(workflow, "_ffprobe_streams_payload", return_value={}):
        resolved = workflow.resolve_source_color_transfer(config)
    assert workflow._video_tracks(resolved)[0].restoration.animation == ("on" if animated else "off")


@pytest.mark.parametrize("fields,animated", [
    ({"tag_sources": ["donneur.mkv"]}, True),                                  # balises recopiées d'un donneur
    ({"tag_sources": ["donneur.mkv", "piste.hevc"]}, True),                    # flux brut : aucune balise
    ({"tag_sources": ["donneur.mkv", "titre.mkv"]}, True),                     # deux donneurs : le second sans genre
    ({"tag_sources": ["donneur.mkv"], "tag_overrides": {"TITLE": "x"}}, False),  # balises explicites : donneur ignoré
    ({"tag_sources": ["donneur.mkv"], "tag_overrides": {"GENRE": " "}}, False),
    ({"tag_sources": ["donneur.mkv"], "tag_overrides": {"GENRE": "Drame"}}, False),
])
def test_genre_follows_the_written_tags(tmp_path, fields, animated):
    fields = dict(fields, tag_sources=[tmp_path / name for name in fields["tag_sources"]])
    video = _video(source_path=tmp_path / "film.mkv")
    config = EncodeConfig(source=tmp_path / "film.mkv", output=tmp_path / "sortie.mkv", video=video, **fields)
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg")
    genres = {"donneur.mkv": "Animation", "film.mkv": "Drame"}
    with patch.object(workflow, "_ffprobe_streams_payload",
                      side_effect=lambda path: {"format": {"tags": {"genre": genres.get(path.name, "")}}}):
        assert workflow._is_animation(config, video) is animated


def test_empty_genre_leaves_the_source_decide(tmp_path):
    video = _video(source_path=tmp_path / "film.mkv")
    config = EncodeConfig(source=tmp_path / "film.mkv", output=tmp_path / "sortie.mkv", video=video, tag_overrides={"GENRE": ""})
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg")
    with patch.object(workflow, "_ffprobe_streams_payload", return_value={"format": {"tags": {"GENRE": "Animation"}}}):
        assert workflow._is_animation(config, video)


def test_faces_need_the_option_and_every_model():
    for caps in (_with_faces(models=("yunet", "face-encoder")), _with_faces(options=OPTIONS)):
        assert not rebuilds_faces(caps) and "--faces" not in _engine_args(_video(enhance_faces=True), caps=caps)
    alone = VideoEncodeSettings(codec="libx265", enhance_faces=True, restoration=RestoreSettings(enabled=True), interpolation=X2,
                                sharpness=SharpnessSettings(True, "strong"))
    assert "--faces" not in _engine_args(alone, caps=_with_faces())


@pytest.mark.parametrize("caps,genre,word", [
    (_with_faces(), "Drame", ""), (_with_faces(), "Animation", "film d'animation"), (_caps(), "Drame", "mettre à jour")])
def test_launch_tells_when_faces_stay_untouched(tmp_path, caps, genre, word):
    video = _video(enhance_faces=True, source_path=tmp_path / "film.mkv")
    config = EncodeConfig(source=tmp_path / "film.mkv", output=tmp_path / "sortie.mkv", video=video, tag_overrides={"GENRE": genre})
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", rife_bin="muxiveo-rife")
    with patch("core.workflows.encode.workflow._rife_capabilities", return_value=caps):
        reason = workflow._untouched_faces_reason(config, video)
        assert bool(reason) is bool(word) and word in reason
        assert workflow._untouched_faces_reason(config, _video()) == ""


# --- moteur installé --------------------------------------------------------

@pytest.mark.parametrize("caps,word", [
    (_caps(), ""), (None, ""), (_caps(contract=2), "contrat"), (_caps(levels=LEVELS[:-1]), "(--restore total)"),
    (_caps(options=OPTIONS[:4]), "(--relief)"), (_caps(models=()), "graphes")])
def test_support(caps, word):
    errors = enhance_support_errors(caps)
    assert bool(errors) is bool(word) and all(word in error and "Améliorer l'image" in error for error in errors)


def test_levels_are_read_from_the_engine():
    data = {"contract": 1, "options": list(OPTIONS), "restore": {"levels": list(LEVELS), "models": ["r2"]}}
    done = SimpleNamespace(stdout=json.dumps(data), returncode=0)
    with patch.object(interpolation, "_engine_probe", return_value=done):
        caps = interpolation._rife_capabilities_probe("rife", (1, 16, 0))
    assert caps is not None and caps.restore_levels == frozenset(LEVELS) and not enhance_support_errors(caps)


@pytest.mark.parametrize("faces,expected", [
    ({"models": ["yunet", "face-encoder", "face-decoder"]}, True), ({"models": []}, False), ({"models": "yunet"}, False),
    ([], False), (None, False)])
def test_face_models_are_read_from_the_engine(faces, expected):
    data = {"contract": 1, "options": [*OPTIONS, "faces"], "restore": {"levels": list(LEVELS), "models": ["r2"]}, "faces": faces}
    with patch.object(interpolation, "_engine_probe", return_value=SimpleNamespace(stdout=json.dumps(data), returncode=0)):
        caps = interpolation._rife_capabilities_probe("rife", (1, 16, 0))
    assert rebuilds_faces(caps) is expected and not enhance_support_errors(caps)


# --- jobs et CLI ------------------------------------------------------------

def _resolved(default: dict, track: dict | None = None) -> dict:
    block = {"video": {"default": {"codec": "libx265", **default}}}
    if track:
        block["video"]["tracks"] = [{"select": {"source": 0}, **track}]
    [video] = _resolve(block).video
    return video


def test_job_block():
    video = _resolved({"enhance": True, "restoration": {"level": "leger"}})
    assert video["enhance"] and video["restoration"]["level"] == "total" and video["sharpness"]["level"] == "enhance"
    assert not _resolved({})["enhance"] and not video["enhance_faces"]
    assert _resolved({"enhance": True, "enhance_faces": True})["enhance_faces"]
    resolved = _resolve({"video": {"default": {"codec": "libx265", "enhance_faces": True}}})   # sans effet : annoncé
    assert not resolved.video[0]["enhance_faces"] and any("enhance_faces" in warning for warning in resolved.warnings)
    video = _resolved({"enhance": True, "enhance_faces": True}, {"sharpness": {"level": "light"}})
    assert not video["enhance"] and not video["enhance_faces"]
    # piste plus précise que le défaut : ses réglages priment, sauf demande contraire
    video = _resolved({"enhance": True}, {"sharpness": {"level": "light"}})
    assert not video["enhance"] and video["sharpness"]["level"] == "light" and not video["restoration"]["enabled"]
    assert _resolved({"enhance": True}, {"crf": 20})["enhance"]


def test_merged_documents_follow_the_same_rule():
    """Modèle et job réunis avant la résolution : le réglage du document prioritaire l'emporte sur l'option."""
    model = {"encode": {"video": {"default": {"enhance": True, "crf": 18}}}}

    def merged(default: dict) -> dict:
        return deep_merge(model, {"encode": {"video": {"default": default}}})["encode"]["video"]["default"]

    assert merged({"sharpness": {"level": "light"}}) == {
        "enhance": False, "enhance_faces": False, "crf": 18, "sharpness": {"level": "light"}}
    assert merged({"restoration": {"enabled": False}})["enhance"] is False and merged({"crf": 20})["enhance"] is True
    assert merged({"enhance": True, "sharpness": {"level": "light"}})["enhance"] is True

    def track(own: dict, default: dict) -> dict:
        job = {"encode": {"video": {"tracks": [{"select": {"source": 0}, **own}]}}}
        return merge_encode_block(job, {"video": {"default": default}})["encode"]["video"]["tracks"][0]

    assert track({"sharpness": {"level": "light"}, "crf": 18}, {"enhance": True}) == {"select": {"source": 0}, "crf": 18}
    assert "enhance" not in track({"enhance": True}, {"sharpness": {"level": "light"}})


def test_applied_to_all_tracks_keeps_their_masked_settings():
    ctx = SourceVideoContext()
    own = {**default_video_state(ctx), "restoration": RestoreSettings(level="fort"), "sharpness": SharpnessSettings(True, "light"),
           "filters": VideoFilterSettings(nlmeans_enabled=True, denoise_filter="nlmeans", nlmeans_strength="strong")}
    model = {**default_video_state(ctx), "codec": "libx265", "crf": 15, "enhance": True,
             "restoration": RestoreSettings(enabled=True), "sharpness": SharpnessSettings(True, "strong"),
             "filters": VideoFilterSettings(deblock_enabled=True)}
    state = propagate_state(model, own, ctx)
    assert state["enhance"] and state["crf"] == 15
    assert (state["restoration"], state["sharpness"]) == (own["restoration"], own["sharpness"])
    assert state["filters"] == replace(own["filters"], deblock_enabled=True)
    state = propagate_state({**model, "enhance": False}, own, ctx)
    assert state["sharpness"] == model["sharpness"] and state["filters"] == model["filters"]


def test_cli():
    from cli.encode_commands import _preset_from_args
    from cli.encode_options import encode_block_from_args

    def default(*words: str) -> dict:
        return (encode_block_from_args(_args(*words)) or {})["video"]["default"]

    assert default("--enhance") == {"enhance": True} and default("--enhance", "off") == {"enhance": False}
    assert default("--sharpness", "light")["enhance"] is False    # l'option d'un job ne masque pas la demande
    assert "enhance" not in default("--crf", "20")
    assert default("--enhance-faces") == {"enhance": True, "enhance_faces": True}
    assert default("--enhance-faces", "off") == {"enhance_faces": False}
    with pytest.raises(JobError, match="--enhance-faces demande"):
        default("--enhance-faces", "--enhance", "off")
    with pytest.raises(JobError, match="--enhance remplace"):
        default("--enhance", "--denoise", "mvo-r2")
    args = _args("--video-codec", "libx265", "--enhance-faces")
    args.name, args.description = "p", ""
    preset = _preset_from_args(args)
    assert preset["enhance"] is True and preset["enhance_faces"] is True


# --- panneau Encodage -------------------------------------------------------

@pytest.fixture
def panel(qt_app, monkeypatch):
    _ = qt_app
    monkeypatch.setattr(EncodePanel, "_detect_hw_encoders", lambda self: None)
    widget = EncodePanel(AppConfig())
    monkeypatch.setattr(widget, "_interpolation_tool_available", lambda: True)
    _select_codec(widget, "libx265")
    _sync(widget)
    yield widget
    widget.close()


def _sync(panel: EncodePanel, caps: RifeCapabilities | None = None) -> None:
    with patch("ui.panels.encode_panel.panel.rife_capabilities", return_value=caps or _caps()):
        panel._sync_interpolation_availability()


OLD = _caps(options=OPTIONS[:4], levels=LEVELS[:-1])


def test_option_greys_and_keeps_the_other_settings(panel):
    panel._apply_denoise_settings(panel._current_filter_settings(), RestoreSettings(enabled=True, level="leger"))
    panel._apply_sharpness_settings(SharpnessSettings(True, "light"))
    before = panel._current_video_settings()
    assert not before.enhance
    panel._enhance_rb.click()
    video = panel._current_video_settings()
    assert video.enhance and video.restoration.level == "total" and video.sharpness.level == "enhance"
    assert not panel._denoise_row.isEnabled() and not panel._sharpness_row.isEnabled()
    badges = panel._video_filter_badges_from_state(panel._current_video_state())
    assert "Image améliorée" in badges and not any("Netteté" in b or "MVO-R2" in b for b in badges)
    panel._film_manual_rb.click()
    assert panel._current_video_settings() == before and panel._denoise_row.isEnabled()


def test_choice_survives_an_engine_without_it(panel):
    panel._enhance_rb.click()
    _sync(panel, OLD)
    assert not panel._enhance_rb.isEnabled() and "mettre à jour" in panel._enhance_rb.toolTip()
    assert panel._enhance_rb.font().strikeOut() and panel._film_mode() == "none"
    assert not panel._current_video_settings().enhance
    state = panel._current_video_state()
    assert state["enhance"] is True and "Image améliorée" not in panel._video_filter_badges_from_state(state)
    _sync(panel)
    assert panel._current_video_settings().enhance


def test_preset_roundtrip_keeps_the_masked_settings(panel, tmp_path):
    panel._profiles = ProfileManager(tmp_path / "profiles")
    panel._apply_sharpness_settings(SharpnessSettings(True, "strong"))
    panel._set_combo_data(panel._denoise_filter_combo, "nlmeans")
    panel._denoise_cb.setChecked(True)
    panel._enhance_rb.click()
    with patch("ui.panels.encode_panel.panel.QInputDialog.getText", return_value=("Net", True)):
        panel._save_profile()
    [saved] = [p for p in panel._profiles.load_all() if p.name == "Net"]
    assert saved.enhance and saved.sharpness == SharpnessSettings(True, "strong") and saved.filters.nlmeans_enabled
    panel._profiles.save(EncodePreset(name="Ancien", codec="libx265"))
    for name in ("Ancien", "Net"):
        panel._refresh_profiles(select=name)
        panel._load_profile()
        assert panel._enhance_rb.isChecked() is (name == "Net")
    panel._film_manual_rb.click()
    video = panel._current_video_settings()
    assert video.sharpness == SharpnessSettings(True, "strong") and video.filters.nlmeans_enabled


def test_validation_names_the_option(qt_app, tmp_path):
    rife = tmp_path / "muxiveo-rife"
    rife.write_text("")
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", rife_bin=str(rife))
    assert _errors(workflow, tmp_path, _video(), _caps()) == []
    [error] = _errors(workflow, tmp_path, _video(), OLD)
    assert error.startswith("Améliorer l'image") and "--relief" in error
    [vfr] = _errors(workflow, tmp_path, _video(copy_dv=True), _caps(), r_frame_rate="30/1", avg_frame_rate="29/1")
    assert "VFR" in vfr and "« Améliorer l'image »" in vfr
