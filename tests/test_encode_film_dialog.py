"""« Améliorations MVO-Film » : case principale, fenêtre de réglages, choix exclusif de l'image, options impossibles."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from core.config import AppConfig
from core.workflows.encode import EncodePreset, RestoreSettings, SharpnessSettings, VideoFilterSettings
from core.workflows.encode.interpolation import RifeCapabilities
from core.workflows.encode.planning.track_settings import SourceVideoContext, apply_preset_to_state
from tests.test_encode_enhance import _caps, _with_faces
from tests.test_encode_panel_widgets import _COLOR, _PATH_A, _file_info, _select_codec, _video_entry, _video_track
from ui.panels.encode_panel.panel import EncodePanel


@pytest.fixture
def panel(qt_app, monkeypatch):
    _ = qt_app
    monkeypatch.setattr(EncodePanel, "_detect_hw_encoders", lambda self: None)
    widget = EncodePanel(AppConfig())
    monkeypatch.setattr(widget, "_interpolation_tool_available", lambda: True)
    entries = [_video_entry(0), _video_entry(1)]
    for index, entry in enumerate(entries):
        entry.entry_id = f"video-{index}"
    info = _file_info(_PATH_A, [_video_track(0), _video_track(1)])
    widget.set_video_tracks([(info, entry, _COLOR) for entry in entries])
    _select_codec(widget, "libx265")
    _sync(widget)
    yield widget
    widget._film_dialog.close()     # fenêtre modale : laissée ouverte, elle bloquerait les popups des tests suivants
    widget.close()


def _sync(panel: EncodePanel, caps: RifeCapabilities | None = None, errors=lambda preset: []) -> None:
    with (patch("ui.panels.encode_panel.panel.rife_capabilities", return_value=caps or _with_faces()),
          patch("ui.panels.encode_panel.panel.rife_support_errors", side_effect=lambda _c, preset, **_kw: errors(preset))):
        panel._sync_interpolation_availability()


def _open(panel: EncodePanel) -> None:
    (panel._film_button if panel._film_cb.isChecked() else panel._film_cb).click()
    assert panel._film_open and panel._film_dialog.isVisible()


# --- case principale --------------------------------------------------------

def test_first_tick_opens_the_window_on_an_untouched_image(panel):
    assert not panel._film_cb.isChecked() and not panel._film_button.isEnabled()
    before = panel._current_video_settings()
    _open(panel)
    assert panel._film_none_rb.isChecked() and not panel._faces_cb.isChecked()
    assert not panel._denoise_row.isEnabled() and not panel._sharpness_row.isEnabled()
    panel._film_dialog.accept()     # rien de choisi : la case se décoche d'elle-même
    assert not panel._film_cb.isChecked() and panel._current_video_settings() == before


def test_unticking_cuts_everything_and_ticking_brings_it_back(panel):
    _open(panel)
    panel._interp_cb.click()
    panel._enhance_rb.click()
    panel._faces_cb.click()
    panel._film_dialog.accept()
    chosen = panel._current_video_settings()
    assert chosen.interpolates() and chosen.enhance and chosen.enhance_faces
    assert panel._film_summary.text() == "×2 Qualité · Image améliorée + visages"
    panel._film_cb.click()
    cut = panel._current_video_settings()
    assert not cut.uses_engine() and not cut.enhance and not panel._film_summary.text() and not panel._film_button.isEnabled()
    # réglages gardés par piste, même après l'affichage d'une autre
    panel._video_list.setCurrentRow(1)
    assert panel._film_paused is None
    panel._video_list.setCurrentRow(0)
    panel._film_cb.click()
    assert not panel._film_open and panel._current_video_settings() == chosen


# --- fenêtre ----------------------------------------------------------------

def test_cancel_restores_every_setting(panel):
    panel._apply_film_state({"restoration": RestoreSettings(enabled=True, level="fort"), "sharpness": SharpnessSettings(True, "light")})
    panel._rebuild_preview()
    before = panel._current_video_settings()
    _open(panel)
    panel._interp_cb.click()
    panel._enhance_rb.click()
    panel._film_none_rb.click()
    assert panel._current_video_settings() != before
    panel._film_dialog.reject()
    assert panel._current_video_settings() == before and panel._film_mode() == "manual" and panel._film_cb.isChecked()


def test_cancel_restores_the_other_tracks_too(panel):
    own = panel._video_settings_by_entry_id["video-1"]
    own["restoration"] = RestoreSettings(enabled=True, level="leger")
    with patch.object(panel, "_should_propagate_global_state", return_value=True):
        _open(panel)
        panel._film_manual_rb.click()
        panel._denoise_cb.click()
        assert panel._video_settings_by_entry_id["video-1"]["restoration"].level == "auto"
    panel._film_dialog.reject()
    assert panel._video_settings_by_entry_id["video-1"]["restoration"] == RestoreSettings(enabled=True, level="leger")


def test_image_choices_are_exclusive_and_manual_settings_remembered(panel):
    _open(panel)
    panel._film_manual_rb.click()
    panel._denoise_cb.click()
    panel._sharpness_cb.click()
    manual = panel._current_video_settings()
    assert manual.restores() and manual.sharpens() and not manual.enhance
    panel._enhance_rb.click()
    assert panel._current_video_settings().enhance and not panel._denoise_row.isEnabled()
    panel._film_none_rb.click()
    assert not panel._current_video_settings().engine_filters() and not panel._denoise_cb.isChecked()
    panel._film_manual_rb.click()
    assert panel._current_video_settings() == manual


def test_automatic_sharpness_shows_as_manual_until_refused(panel):
    _open(panel)
    panel._interp_cb.click()
    assert panel._film_manual_rb.isChecked() and panel._sharpness_cb.isChecked()
    panel._interp_cb.click()
    assert panel._film_none_rb.isChecked()
    panel._interp_cb.click()
    panel._film_none_rb.click()
    panel._film_dialog.accept()
    video = panel._current_video_settings()
    assert video.interpolates() and not video.engine_filters() and panel._film_summary.text() == "×2 Qualité"


def test_sharpness_added_by_the_interpolation_is_explained_and_optional(panel):
    _open(panel)
    panel._film_manual_rb.click()
    assert not panel._sharpness_hint.text()
    panel._interp_cb.click()
    assert panel._sharpness_cb.isChecked() and panel._sharpness_level_combo.currentData() == "auto"
    assert "par défaut avec l'interpolation" in panel._sharpness_hint.text()
    panel._sharpness_cb.click()                     # refusée : l'interpolation reste seule
    video = panel._current_video_settings()
    assert video.interpolates() and not video.sharpens()
    panel._interp_cb.click()
    assert not panel._sharpness_hint.text()


@pytest.mark.parametrize("first", ["_interp_cb", "_enhance_rb"])
def test_enhancement_can_replace_the_automatic_sharpness(panel, first):
    _open(panel)
    for name in (first, "_enhance_rb" if first == "_interp_cb" else "_interp_cb"):
        assert getattr(panel, name).isEnabled()
        getattr(panel, name).click()
    video = panel._current_video_settings()
    assert panel._enhance_rb.isChecked() and video.interpolates() and video.sharpness.level == "enhance"
    assert not panel._sharpness_hint.text()
    panel._film_manual_rb.click()                   # retour : netteté par défaut de l'interpolation
    assert panel._current_video_settings().sharpness == SharpnessSettings(True, "auto", automatic=True)


def test_unchecked_settings_are_greyed_not_struck(panel):
    _open(panel)
    panel._film_manual_rb.click()
    assert panel._denoise_cb.isEnabled() and not panel._restore_level_combo.isEnabled()
    panel._denoise_cb.click()
    assert panel._restore_level_combo.isEnabled() and not panel._sharpness_level_combo.isEnabled()
    assert not any(w.font().strikeOut() for w in (panel._denoise_cb, panel._sharpness_cb, panel._enhance_rb, panel._faces_cb))
    labels = [panel._restore_mode_combo.itemText(i) for i in range(3)]
    assert labels == ["Vitesse : Auto", "Vitesse : Qualité", "Vitesse : Rapide"]
    assert all(combo.itemText(0).startswith("Force : ") for combo in (panel._restore_level_combo, panel._nlmeans_strength_combo))


def _applied_to_all(panel: EncodePanel):
    return patch.object(panel, "_should_propagate_global_state", return_value=True)


def test_other_tracks_keep_their_masked_settings_when_cancelled_or_cut(panel):
    """« Appliquer à toutes » : débruitage que l'option remplace, propre à chaque piste."""
    strong, light = RestoreSettings(enabled=True, level="fort"), RestoreSettings(enabled=True, level="leger")
    other = panel._video_settings_by_entry_id["video-1"]
    other.update(restoration=strong, enhance=True)
    panel._apply_film_state({"enhance": True, "restoration": light})
    with _applied_to_all(panel):
        panel._rebuild_preview()
        _open(panel)
        panel._film_manual_rb.click()
        panel._denoise_cb.click()
        panel._film_dialog.reject()
        assert panel._video_settings_by_entry_id["video-1"]["restoration"] == strong
        panel._film_cb.click()
        assert not panel._video_settings_by_entry_id["video-1"]["enhance"]
        panel._film_cb.click()
    assert panel._video_settings_by_entry_id["video-1"]["restoration"] == strong
    assert panel._current_video_state()["restoration"] == light and panel._current_video_settings().enhance


def test_removed_engine_treats_every_track_alike(panel, monkeypatch):
    for row in (1, 0):
        panel._video_list.setCurrentRow(row)
        _select_codec(panel, "libx265")
        panel._interp_cb.setChecked(True)
    monkeypatch.setattr(panel, "_interpolation_tool_available", lambda: False)
    _sync(panel)
    assert [video.uses_engine() for video in panel._current_video_settings_list()] == [False, False]
    assert not panel._film_cb.isChecked()
    monkeypatch.setattr(panel, "_interpolation_tool_available", lambda: True)
    _sync(panel)
    assert [video.interpolates() for video in panel._current_video_settings_list()] == [True, True]


def test_preset_replaces_the_settings_kept_aside(panel):
    panel._apply_film_state({"enhance": True})
    panel._film_cb.click()
    state = apply_preset_to_state(panel._current_video_state(), EncodePreset(codec="libx265"), SourceVideoContext())
    panel._apply_video_state(state)
    assert panel._film_paused is None


def test_choosing_untouched_again_is_a_refusal(panel):
    _open(panel)
    panel._film_none_rb.click()
    panel._interp_cb.click()
    assert panel._film_none_rb.isChecked() and not panel._current_video_settings().sharpens()


def test_untouched_after_both_manual_settings(panel):
    _open(panel)
    panel._film_manual_rb.click()
    panel._denoise_cb.click()
    panel._sharpness_cb.click()
    for _ in range(2):
        panel._film_none_rb.click()
        assert panel._film_none_rb.isChecked() and not panel._current_video_settings().uses_engine()
    panel._enhance_rb.click()
    panel._film_none_rb.click()
    panel._film_manual_rb.click()
    assert panel._denoise_cb.isChecked() and panel._sharpness_cb.isChecked()


def test_cancel_puts_the_paused_settings_aside_again(panel, monkeypatch):
    panel._interp_cb.click()
    panel._film_cb.click()          # tout coupé, réglages gardés
    monkeypatch.setattr(panel, "_interpolation_tool_available", lambda: False)
    _sync(panel)
    _open(panel)                    # rien d'utilisable sans le moteur : la fenêtre s'ouvre
    panel._film_dialog.reject()
    monkeypatch.setattr(panel, "_interpolation_tool_available", lambda: True)
    _sync(panel)
    assert not panel._film_cb.isChecked() and not panel._current_video_settings().uses_engine()
    panel._film_cb.click()
    assert panel._current_video_settings().interpolates() and not panel._film_open


def test_cancel_restores_the_mode_kept_under_ultra(panel):
    panel._interp_cb.setChecked(True)
    panel._set_combo_data(panel._interp_mode_combo, "fast")
    panel._set_combo_data(panel._interp_quality_combo, "ultra")
    _open(panel)
    panel._set_combo_data(panel._interp_quality_combo, "quality")
    panel._set_combo_data(panel._interp_mode_combo, "normal")
    panel._film_dialog.reject()
    panel._set_combo_data(panel._interp_quality_combo, "quality")
    assert panel._interp_mode_combo.currentData() == "fast"


# --- options impossibles ----------------------------------------------------

def test_without_the_engine_only_nlmeans_is_offered(panel, monkeypatch):
    monkeypatch.setattr(panel, "_interpolation_tool_available", lambda: False)
    _sync(panel)
    _open(panel)
    for widget in (panel._enhance_rb, panel._faces_cb, panel._sharpness_cb, panel._interp_cb):
        assert not widget.isEnabled() and widget.font().strikeOut() and "page Extensions" in widget.toolTip()
    assert not panel._rife_hint.isHidden()
    panel._film_manual_rb.click()
    panel._denoise_cb.click()
    panel._film_dialog.accept()
    assert panel._current_video_settings().filters.nlmeans_enabled and panel._film_summary.text() == "Débruitage NLMeans"


@pytest.mark.parametrize("caps,genre,word", [(_caps(), "", "mettre à jour"), (_with_faces(), "Animation, Comédie", "animation")])
def test_impossible_faces_are_struck_with_the_reason(panel, caps, genre, word):
    panel._film_state()
    _sync(panel, caps)
    panel._tag_overrides_provider = lambda: {"GENRE": genre}
    _open(panel)
    panel._enhance_rb.click()
    assert not panel._faces_cb.isEnabled() and panel._faces_cb.font().strikeOut() and word in panel._faces_cb.toolTip()
    panel._apply_film_state({"enhance": True, "enhance_faces": True})
    assert panel._film_state()["enhance_faces"] is True and not panel._current_video_settings().enhance_faces


def test_genre_of_another_source_does_not_matter(panel):
    other = _file_info(_PATH_A, [_video_track(0)])
    other.global_tags = {"GENRE": "Animation"}
    panel._apply_film_state({"enhance": True, "enhance_faces": True})
    assert not panel._usable_faces(True, True, other) and panel._usable_faces(True, True)
    panel._video_tracks[1] = (other, *panel._video_tracks[1][1:])
    assert panel._current_video_settings().enhance_faces


def test_faces_follow_a_genre_changed_later(panel):
    panel._apply_film_state({"enhance": True, "enhance_faces": True})
    assert panel._current_video_settings().enhance_faces
    panel._tag_overrides_provider = lambda: {"GENRE": "Animation"}
    panel.follow_output_genre()
    assert panel._faces_cb.font().strikeOut() and "visages" not in panel._film_summary.text()


def test_unsupported_interpolation_presets_are_struck(panel):
    _sync(panel, errors=lambda preset: ["trop ancien"] if preset.ultra else [])
    model = panel._interp_quality_combo.model()
    items = {value: model.item(panel._interp_quality_combo.findData(value)) for value in ("quality", "ultra")}
    assert items["quality"].isEnabled() and not items["quality"].font().strikeOut()
    assert not items["ultra"].isEnabled() and items["ultra"].font().strikeOut() and items["ultra"].toolTip() == "trop ancien"


def test_links_leave_the_window(panel):
    shown: list[str] = []
    panel.extensions_page_requested.connect(lambda: shown.append("page"))
    _open(panel)
    panel._film_manual_rb.click()
    panel._denoise_cb.click()
    panel._rife_hint.linkActivated.emit("manage")
    assert shown == ["page"] and not panel._film_dialog.isVisible() and panel._denoise_cb.isChecked()


# --- états enregistrés ------------------------------------------------------

def test_older_state_without_the_new_fields(panel):
    panel._apply_film_state({"filters": VideoFilterSettings(nlmeans_enabled=True, denoise_filter="nlmeans"), "enhance": False})
    assert panel._film_mode() == "manual" and panel._film_cb.isChecked()
    panel._apply_film_state({})
    assert panel._film_mode() == "none" and not panel._film_cb.isChecked()
    panel._apply_film_state({"enhance": True})
    assert panel._film_mode() == "auto" and not panel._current_video_settings().enhance_faces


def test_copy_keeps_the_settings(panel):
    panel._apply_film_state({"enhance": True, "enhance_faces": True})
    panel._rebuild_preview()
    chosen = panel._current_video_settings()
    _select_codec(panel, "copy")
    assert not panel._film_cb.isEnabled() and not panel._current_video_settings().enhance_faces
    _select_codec(panel, "libx265")
    assert panel._current_video_settings() == chosen
    assert "Image améliorée + visages" in panel._video_filter_badges_from_state(panel._current_video_state())
