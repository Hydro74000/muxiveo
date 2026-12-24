"""Panneau Encodage : ligne Débruitage (MVO-R2 par défaut, NLMeans au choix) — disponibilité de MVO-R2 selon le
moteur, options affichées selon le filtre, niveaux, mode rapide, animation, état par piste, profils, badges."""
from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch

import pytest

from core.config import AppConfig
from core.inspector import HDRType
from core.workflows.encode import EncodePreset, ProfileManager, RestoreSettings, VideoFilterSettings
from core.workflows.encode.domain.codecs import resolve_output_bit_depth
from core.workflows.encode.interpolation import RifeCapabilities
from core.workflows.encode.vulkan import VulkanCapability
from tests.test_encode_panel_widgets import _COLOR, _PATH_A, _file_info, _select_codec, _video_entry, _video_track
from ui.panels.encode_panel.panel import EncodePanel


def _caps(models=("r2", "r2q"), options=("restore",)) -> RifeCapabilities:
    return RifeCapabilities((1, 12, 0), 1, frozenset(options), frozenset(), "ok", frozenset(models))


@pytest.fixture
def panel(qt_app, monkeypatch):
    _ = qt_app
    # Détection matérielle réelle (sondes NVENC) : au-delà de 10 s sur un GPU occupé, la fermeture échouait.
    monkeypatch.setattr(EncodePanel, "_detect_hw_encoders", lambda self: None)
    widget = EncodePanel(AppConfig())
    monkeypatch.setattr(widget, "_interpolation_tool_available", lambda: True)
    _select_codec(widget, "libx265")  # codec copy : carte des filtres désactivée
    yield widget
    widget.close()


def _sync(panel: EncodePanel, capabilities: RifeCapabilities | None) -> None:
    with patch("ui.panels.encode_panel.panel.rife_capabilities", return_value=capabilities):
        panel._sync_interpolation_availability()


def _r2_item_enabled(panel: EncodePanel) -> bool:
    model = panel._denoise_filter_combo.model()
    return model.item(panel._denoise_filter_combo.findData("mvo-r2")).isEnabled()


def _tip(panel: EncodePanel, value: str) -> str:
    combo = panel._denoise_filter_combo
    return str(combo.itemData(combo.findData(value), 3))  # Qt.ItemDataRole.ToolTipRole


def test_mvo_r2_is_the_default_filter_when_available(panel):
    _sync(panel, _caps())
    assert panel._denoise_filter() == "mvo-r2" and _r2_item_enabled(panel)
    panel._denoise_cb.setChecked(True)
    assert panel._current_restore_settings().enabled and not panel._current_filter_settings().nlmeans_enabled


def test_unavailable_engine_falls_back_to_nlmeans_without_substitution(panel, monkeypatch):
    _sync(panel, _caps())
    panel._denoise_cb.setChecked(True)
    _sync(panel, _caps(options=()))
    assert not _r2_item_enabled(panel) and "mettre à jour" in _tip(panel, "mvo-r2")
    assert panel._denoise_filter() == "nlmeans" and not panel._denoise_cb.isChecked()  # jamais NLMeans à la place
    monkeypatch.setattr(panel, "_interpolation_tool_available", lambda: False)
    _sync(panel, _caps())
    assert not _r2_item_enabled(panel) and "non installé" in _tip(panel, "mvo-r2")



def test_user_choice_of_nlmeans_survives_engine_changes(panel):
    _sync(panel, _caps(options=()))
    combo = panel._denoise_filter_combo
    combo.activated.emit(combo.findData("nlmeans"))  # choix de l'utilisateur
    _sync(panel, _caps())
    assert panel._denoise_filter() == "nlmeans"

def test_options_follow_the_selected_filter(panel):
    _sync(panel, _caps())
    r2 = (panel._restore_level_combo, panel._restore_mode_combo, panel._restore_animation_combo)
    nlmeans = (panel._nlmeans_strength_combo, panel._nlmeans_profile_combo)
    assert all(not w.isHidden() for w in r2) and all(w.isHidden() for w in nlmeans)
    panel._denoise_cb.setChecked(True)
    panel._set_combo_data(panel._denoise_filter_combo, "nlmeans")
    assert all(w.isHidden() for w in r2) and all(not w.isHidden() for w in nlmeans)
    filters = panel._current_filter_settings()
    assert filters.nlmeans_enabled and filters.denoise_filter == "nlmeans"
    assert not panel._current_restore_settings().enabled


def test_fast_mode_needs_its_graphs(panel):
    _sync(panel, _caps(models=("r2",)))
    panel._apply_denoise_settings(VideoFilterSettings(), RestoreSettings(enabled=True, mode="fast"))
    assert not panel._restore_mode_combo.isEnabled()
    assert panel._current_restore_settings().mode == "auto"  # rapide indisponible : Auto (→ normal)
    _sync(panel, _caps())
    assert panel._restore_mode_combo.isEnabled() and panel._current_restore_settings().mode == "fast"


def test_settings_roundtrip_and_animation_only_for_auto(panel):
    _sync(panel, _caps())
    settings = RestoreSettings(enabled=True, level="fort", mode="fast", animation="off")
    panel._apply_denoise_settings(VideoFilterSettings(), settings)
    assert panel._current_restore_settings() == settings
    assert not panel._restore_animation_combo.isEnabled()
    panel._restore_level_combo.setCurrentIndex(panel._restore_level_combo.findData("auto"))
    assert panel._restore_animation_combo.isEnabled()
    panel._denoise_cb.setChecked(False)
    assert not panel._current_restore_settings().enabled


def test_apply_restores_the_effective_filter(panel):
    _sync(panel, _caps())
    panel._apply_denoise_settings(VideoFilterSettings(nlmeans_enabled=True, nlmeans_strength="strong"), RestoreSettings())
    assert panel._denoise_filter() == "nlmeans" and panel._denoise_cb.isChecked()
    assert panel._current_filter_settings().nlmeans_strength == "strong"
    # Filtre processeur 8 bits : choix explicite conservé, options de NLMeans, badge distinct.
    cpu = VideoFilterSettings(nlmeans_enabled=True, denoise_filter="nlmeans-cpu")
    panel._apply_denoise_settings(cpu, RestoreSettings())
    assert panel._current_filter_settings().nlmeans_on_cpu() and not panel._nlmeans_strength_combo.isHidden()
    assert not panel._current_restore_settings().enabled
    assert "NLMeans·CPU" in panel._video_filter_badges_from_state({"codec": "libx265", "filters": cpu})
    assert "NLMeans" in panel._video_filter_badges_from_state({"codec": "nvencc_hevc", "filters": cpu})   # débruite lui-même
    piped = replace(cpu, deblock_enabled=True)
    assert "NLMeans·CPU" in panel._video_filter_badges_from_state({"codec": "nvencc_hevc", "filters": piped})
    # Filtre mémorisé, case décochée.
    panel._apply_denoise_settings(VideoFilterSettings(denoise_filter="nlmeans"), RestoreSettings())
    assert panel._denoise_filter() == "nlmeans" and not panel._denoise_cb.isChecked()
    panel._apply_denoise_settings(VideoFilterSettings(), RestoreSettings())
    assert panel._denoise_filter() == "mvo-r2" and not panel._denoise_cb.isChecked()


def test_badge_and_modified_state(panel):
    badges = panel._video_filter_badges_from_state({"restoration": RestoreSettings(enabled=True, level="fort", mode="fast")})
    assert "MVO-R2 Fort Rapide" in badges
    assert not any("MVO-R2" in badge for badge in panel._video_filter_badges_from_state({"restoration": RestoreSettings()}))


def test_track_state_reaches_the_workflow_settings(panel):
    _sync(panel, _caps())
    entry = _video_entry(0)
    entry.entry_id = "video-restore"
    panel.set_video_tracks([(_file_info(_PATH_A, [_video_track(0, HDRType.NONE, bit_depth=8)]), entry, _COLOR)])
    _select_codec(panel, "libx265")
    panel._denoise_cb.setChecked(True)
    video = panel._current_video_settings()
    assert video.restores() and not video.filters.nlmeans_enabled
    assert resolve_output_bit_depth(video) == 10  # Auto → 10 bits sous MVO-R2
    assert RestoreSettings.from_value(panel._video_settings_by_entry_id["video-restore"]["restoration"]).enabled


def test_engine_settings_survive_copy_and_a_track_change(panel):
    _sync(panel, _caps(options=("restore", "sharpen")))
    first, second = _video_entry(0), _video_entry(1)
    first.entry_id, second.entry_id = "video-a", "video-b"
    info = _file_info(_PATH_A, [_video_track(0, HDRType.NONE), _video_track(1, HDRType.NONE)])
    panel.set_video_tracks([(info, first, _COLOR), (info, second, _COLOR)])

    def show(entry_id: str) -> None:
        panel._video_list.setCurrentRow(
            next(i for i, (_info, track, _color) in enumerate(panel._video_tracks) if panel._video_entry_id(track) == entry_id))

    show("video-a")
    _select_codec(panel, "libx265")
    for box in (panel._denoise_cb, panel._sharpness_cb, panel._interp_cb):
        box.setChecked(True)
    _select_codec(panel, "copy")
    copied = panel._current_video_settings()
    assert not (copied.restoration.enabled or copied.sharpness.enabled or copied.interpolation.enabled)
    show("video-b")
    state = panel._video_settings_by_entry_id["video-a"]
    assert state["codec"] == "copy" and not panel._video_filter_badges_from_state(state)
    queued = panel._video_settings_from_state(file_info=info, track=first, state=state)
    assert not (queued.restoration.enabled or queued.sharpness.enabled or queued.interpolation.enabled)
    show("video-a")
    _select_codec(panel, "libx265")
    video = panel._current_video_settings()
    assert video.restores() and video.sharpens() and video.interpolates()


def test_profile_roundtrip(panel, tmp_path):
    _sync(panel, _caps())
    panel._profiles = ProfileManager(tmp_path / "profiles")
    panel._profiles.save(EncodePreset(name="grain", codec="libx265",
                                      restoration=RestoreSettings(enabled=True, level="leger", animation="on")))
    panel._profiles.save(EncodePreset(name="nlm", codec="libx265",
                                      filters=VideoFilterSettings(nlmeans_enabled=True, denoise_filter="nlmeans")))
    panel._refresh_profiles(select="grain")
    panel._load_profile()
    assert panel._current_restore_settings() == RestoreSettings(enabled=True, level="leger", animation="on")
    panel._refresh_profiles(select="nlm")
    panel._load_profile()
    assert panel._denoise_filter() == "nlmeans" and panel._current_filter_settings().nlmeans_enabled
    assert not panel._current_restore_settings().enabled


def test_sharpen_option_follows_the_engine(panel):
    _sync(panel, _caps())
    assert not panel._restore_sharpen_combo.isEnabled() and "mettre à jour" in panel._restore_sharpen_combo.toolTip()
    _sync(panel, _caps(options=("restore", "restore-sharpen")))
    assert panel._restore_sharpen_combo.isEnabled() and not panel._restore_sharpen_combo.isHidden()
    panel._apply_denoise_settings(VideoFilterSettings(), RestoreSettings(enabled=True, sharpen=False))
    assert panel._current_restore_settings().sharpen is False
    panel._apply_denoise_settings(VideoFilterSettings(), RestoreSettings(enabled=True))
    assert panel._current_restore_settings().sharpen is True
    panel._denoise_cb.setChecked(True)
    panel._set_combo_data(panel._denoise_filter_combo, "nlmeans")
    assert panel._restore_sharpen_combo.isHidden()


def test_mode_defaults_to_auto(panel):
    _sync(panel, _caps())
    assert panel._restore_mode_combo.currentData() == "auto" and panel._current_restore_settings().mode == "auto"


def test_unchanged_panel_gives_the_same_configuration_twice(panel):
    """Un lancement qui a attendu la détection du GPU est comparé à ses réglages : seul un vrai changement le rend caduc."""
    panel.set_output_provider(lambda: _PATH_A.with_name("sortie.mkv"))
    panel.set_video_tracks([(_file_info(_PATH_A, [_video_track(0)]), _video_entry(0), _COLOR)])
    _select_codec(panel, "libx265")
    clicked = panel.collect_config()
    assert clicked is not None
    panel.set_vulkan_capability("ffmpeg", VulkanCapability(True, nlmeans=True))
    assert panel.collect_config() == clicked
    panel._crf_spin.setValue(panel._crf_spin.value() + 3)
    assert panel.collect_config() != clicked
