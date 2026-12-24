"""Extension mvo-rife côté Muxiveo : capacités du moteur, préréglages fournis, résolution de l'outil."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from core import plugins
from core.version import MVO_RIFE_CONTRACT
from core.workflows.encode.interpolation import (
    INTERPOLATION_PRESETS,
    InterpolationPreset,
    InterpolationSource,
    RifeCapabilities,
    _legacy_capabilities,
    build_rife_stage,
    clear_rife_version_cache,
    compatible_preset,
    interpolation_preset,
    model_fallback_warning,
    rife_capabilities,
    rife_presets,
    rife_support_errors,
)

_CAPS = {
    "name": "muxiveo-rife", "version": "1.7.0", "contract": MVO_RIFE_CONTRACT,
    "options": ["factor", "model", "engine", "tta", "ultra", "uhd", "trt-plugin", "large-motion", "selector"],
    "models": ["rife-v4.6", "rife-v4.15-mvo1"], "selector": {"format": 1, "status": "ok", "families": ["v46"]},
}


@pytest.fixture(autouse=True)
def _fresh_caches():
    clear_rife_version_cache()
    yield
    clear_rife_version_cache()


def _binary(tmp_path: Path, presets: dict | None = None) -> Path:
    binary = tmp_path / "muxiveo-rife"
    binary.write_bytes(b"binaire")
    if presets is not None:
        (tmp_path / "presets.json").write_text(json.dumps(presets), encoding="utf-8")
    return binary


def _run(version: str, caps: dict | None):
    def _fake(cmd, **_kw):
        if cmd[1] == "--version":
            return subprocess.CompletedProcess(cmd, 0, stdout=f"muxiveo-rife {version} (ncnn 1)\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(caps) if caps else "illisible", stderr="")
    return _fake


def test_capabilities_read_from_recent_binary(tmp_path):
    binary = _binary(tmp_path)
    with patch("core.workflows.encode.interpolation.subprocess.run", side_effect=_run("1.7.0", _CAPS)) as run:
        caps = rife_capabilities(str(binary))
        assert rife_capabilities(str(binary)) == caps  # cache
    assert [c.args[0][1] for c in run.call_args_list] == ["--version", "--capabilities"]
    assert caps is not None and caps.version == (1, 7, 0) and caps.contract == MVO_RIFE_CONTRACT
    assert caps.supports("ultra") and not caps.supports("selector-weights")
    assert caps.models == frozenset({"rife-v4.6", "rife-v4.15-mvo1"}) and caps.selector_status == "ok"


def test_capabilities_derived_for_older_binary(tmp_path):
    binary = _binary(tmp_path)
    with patch("core.workflows.encode.interpolation.subprocess.run", side_effect=_run("1.3.0", None)) as run:
        caps = rife_capabilities(str(binary))
    assert run.call_count == 1  # --version seulement
    assert caps == _legacy_capabilities((1, 3, 0))
    assert caps.supports("engine") and caps.supports("tta") and not caps.supports("ultra") and caps.models is None


def test_unreadable_capabilities_fall_back_to_version(tmp_path):
    binary = _binary(tmp_path)
    with patch("core.workflows.encode.interpolation.subprocess.run", side_effect=_run("1.7.0", None)):
        caps = rife_capabilities(str(binary))
    assert caps is not None and caps.supports("ultra") and caps.models is None


def test_presets_come_from_extension(tmp_path):
    binary = _binary(tmp_path, {"schema": 1, "presets": {
        "quality": {"engine": "hybrid", "model": "rife-v5-mvo2", "args": ["--large-motion", "12"]},
        "ultra": {"engine": "turbo", "model": "x"},          # moteur inconnu : préréglage intégré conservé
        "light": {"engine": "rife", "model": "rife-v5-lite", "args": "--uhd"},  # args invalides
        "inconnu": {"engine": "rife", "model": "m"},         # identifiant inconnu de Muxiveo : ignoré
    }})
    presets = rife_presets(str(binary))
    assert presets["quality"] == InterpolationPreset("hybrid", "rife-v5-mvo2", args=("--large-motion", "12"))
    assert presets["ultra"] == INTERPOLATION_PRESETS["ultra"] and presets["light"] == INTERPOLATION_PRESETS["light"]
    assert "inconnu" not in presets
    assert interpolation_preset("max", str(binary)).model == "rife-v5-mvo2"  # ancien nom migré
    stage = build_rife_stage(str(binary), quality="quality", source=InterpolationSource())
    assert stage[stage.index("--model") + 1] == "rife-v5-mvo2"
    assert stage[stage.index("--engine") + 1] == "hybrid" and stage[stage.index("--large-motion") + 1] == "12"


def test_presets_keep_muxiveo_interface_rules(tmp_path):
    binary = _binary(tmp_path, {"schema": 1, "presets": {"light": {"engine": "rife", "model": "rife-v5-lite"},
                                                          "ultra": {"engine": "hybrid", "model": "rife-v5"}}})
    presets = rife_presets(str(binary))
    assert presets["light"].force_fast and presets["ultra"].ultra
    assert "--uhd" in build_rife_stage(str(binary), quality="light", source=InterpolationSource())
    assert "--ultra" in build_rife_stage(str(binary), quality="ultra", source=InterpolationSource())


def test_presets_without_file_use_builtin_table(tmp_path):
    assert rife_presets(str(_binary(tmp_path))) == INTERPOLATION_PRESETS


def _caps(**kw) -> RifeCapabilities:
    base = dict(version=(1, 7, 0), contract=MVO_RIFE_CONTRACT, options=frozenset(_CAPS["options"]),
                models=frozenset(_CAPS["models"]), selector_status="ok")
    base.update(kw)
    return RifeCapabilities(**base)  # type: ignore[arg-type]


def test_support_errors_cover_contract_options_models_and_selector(tmp_path):
    rife = str(_binary(tmp_path))
    quality = InterpolationPreset("hybrid", "rife-v4.15-mvo1")
    ultra = InterpolationPreset("hybrid", "rife-v4.15-mvo1", ultra=True)
    assert rife_support_errors(_caps(), quality, tta=2, rife_bin=rife) == []
    assert rife_support_errors(None, quality, tta=1, rife_bin=rife) == []
    contract = rife_support_errors(_caps(contract=MVO_RIFE_CONTRACT + 1), quality, tta=1, rife_bin=rife)
    assert len(contract) == 1 and "contrat" in contract[0] and "page Extensions" in contract[0]
    missing = rife_support_errors(_caps(models=frozenset({"rife-v4.6"})), quality, tta=1, rife_bin=rife)
    assert len(missing) == 1 and "rife-v4.15-mvo1" in missing[0]
    selector = rife_support_errors(_caps(selector_status="fichier introuvable"), ultra, tta=1, rife_bin=rife)
    assert len(selector) == 1 and "Ultra" in selector[0] and "fichier introuvable" in selector[0]
    args = InterpolationPreset("hybrid", "rife-v4.6", args=("--nouvelle-option", "1"))
    unknown = rife_support_errors(_caps(), args, tta=1, rife_bin=rife)
    assert len(unknown) == 1 and "--nouvelle-option" in unknown[0]
    assert rife_support_errors(_caps(), ultra, tta=1, rife_bin=rife) == []   # cache des têtes : omis, jamais bloquant


def test_config_prefers_installed_extension(tmp_path, monkeypatch):
    from core.config import AppConfig

    config = AppConfig()
    before = config.tool_muxiveo_rife
    executable = tmp_path / "ext" / "muxiveo-rife"
    monkeypatch.setattr(plugins, "rife_executable", lambda *_a, **_k: executable)
    assert config.refresh_rife_tool() == str(executable) == config.tool_muxiveo_rife
    assert config.tool_commands()["muxiveo-rife"] == str(executable)
    monkeypatch.setattr(plugins, "rife_executable", lambda *_a, **_k: None)
    assert config.refresh_rife_tool() == before


def _model(folder: Path, name: str, layers: str, weights: bytes = b"poids") -> Path:
    model = folder / "rife-models" / name
    model.mkdir(parents=True)
    (model / "flownet.param").write_text("7767517\n2 2\nInput in0 0 1 in0\n" + layers, encoding="utf-8")
    if weights:
        (model / "flownet.bin").write_bytes(weights)
    return model


_MVO2 = "rife.Warp w 2 1 a b c\nmvo.Clamp k 1 1 c d\nmvo.WarpBlend f 4 1 a b c d out0 0=1\n"


def _caps_run(version: str, **extra):
    return patch("core.workflows.encode.interpolation.subprocess.run",
                 side_effect=_run(version, {**_CAPS, "version": version, **extra}))


@pytest.mark.parametrize("case, used", [
    ("complet", "rife-v4.15-mvo2"), ("sans poids", "rife-v4.15-mvo1"), ("moteur ancien", "rife-v4.15-mvo1"),
    ("couches mal typées", "rife-v4.15-mvo1"), ("sonde muette", "rife-v4.15-mvo1"),
])
def test_quality_and_ultra_use_a_model_the_engine_can_run(tmp_path, monkeypatch, case, used):
    binary = _binary(tmp_path, {"schema": 1, "presets": {"quality": {"engine": "hybrid", "model": "rife-v4.15-mvo2"}}})
    _model(tmp_path, "rife-v4.15-mvo1", "rife.Warp w 2 1 a b c\n")
    _model(tmp_path, "rife-v4.15-mvo2", _MVO2, b"" if case == "sans poids" else b"poids")
    homonym = _model(tmp_path / "cwd", "x", "").parent.parent / "rife-v4.15-mvo2"  # homonyme dans le répertoire courant
    homonym.mkdir()
    monkeypatch.chdir(homonym.parent)
    layers = {"complet": ["rife.Warp", "mvo.WarpBlend", "mvo.Clamp"], "couches mal typées": "mvo.WarpBlend"}.get(case)
    version = "1.15.1" if case == "moteur ancien" else "1.16.0"
    with (_caps_run(version, **({"custom_layers": layers} if layers else {})) if case != "sonde muette" else
          patch("core.workflows.encode.interpolation.subprocess.run", side_effect=OSError)):
        for quality in ("quality", "ultra"):
            stage = build_rife_stage(str(binary), quality=quality, source=InterpolationSource())
            assert stage[stage.index("--model") + 1] == str(tmp_path / "rife-models" / used)
            preset = compatible_preset(quality, str(binary))
            assert preset.model == used and preset.ultra == (quality == "ultra")
            assert not [e for e in rife_support_errors(rife_capabilities(str(binary)), preset, tta=1, rife_bin=str(binary))
                        if "modèle" in e]
            assert ("rife-v4.15-mvo1" in model_fallback_warning(quality, str(binary))) == (used == "rife-v4.15-mvo1")


def test_fallback_is_announced_with_the_presets_of_the_previous_engine(tmp_path):
    """Moteur 1.15.1 : ses préréglages désignent mvo1 eux-mêmes ; le modèle attendu par Muxiveo est annoncé manquant."""
    entry = {"engine": "hybrid", "model": "rife-v4.15-mvo1"}
    binary = str(_binary(tmp_path, {"schema": 1, "presets": {"quality": entry, "ultra": entry}}))
    _model(tmp_path, "rife-v4.15-mvo1", "rife.Warp w 2 1 a b c\n")
    with _caps_run("1.15.1"):
        for quality in ("quality", "ultra"):
            assert "« rife-v4.15-mvo2 »" in model_fallback_warning(quality, binary)
    _model(tmp_path, "rife-v4.15-mvo2", _MVO2)
    with _caps_run("1.16.0", custom_layers=["rife.Warp", "mvo.WarpBlend", "mvo.Clamp"]):   # mvo2 utilisable : choix des préréglages
        assert model_fallback_warning("quality", binary) == ""


@pytest.mark.parametrize("quality, mode", [("quality", "fast"), ("quality", "normal"), ("ultra", "fast")])
def test_same_model_in_fast_and_normal_modes(tmp_path, quality, mode):
    binary = str(_binary(tmp_path))
    _model(tmp_path, "rife-v4.15-mvo1", "rife.Warp w 2 1 a b c\n")
    _model(tmp_path, "rife-v4.15-mvo2", _MVO2)
    with _caps_run("1.16.0", custom_layers=["rife.Warp", "mvo.WarpBlend", "mvo.Clamp"]):
        stage = build_rife_stage(binary, quality=quality, source=InterpolationSource(), mode=mode)
    assert stage[stage.index("--model") + 1] == str(tmp_path / "rife-models" / "rife-v4.15-mvo2")
    assert ("--uhd" in stage) == (quality == "quality" and mode == "fast")


def test_model_without_weights_is_missing_even_when_announced(tmp_path):
    binary = str(_binary(tmp_path))
    _model(tmp_path, "rife-v4.15-mvo2", _MVO2, b"")
    with _caps_run("1.16.0", models=["rife-v4.15-mvo2"], custom_layers=["rife.Warp", "mvo.WarpBlend", "mvo.Clamp"]):
        [error] = rife_support_errors(rife_capabilities(binary), compatible_preset("quality", binary), tta=1, rife_bin=binary)
    assert "rife-v4.15-mvo2" in error and "absent" in error


def test_model_without_usable_fallback_reports_its_unknown_layer(tmp_path):
    binary = str(_binary(tmp_path))
    _model(tmp_path, "rife-v4.15-mvo2", _MVO2)
    with _caps_run("1.15.1"):
        preset = compatible_preset("quality", binary)
        assert preset.model == "rife-v4.15-mvo2"
        for caps in (rife_capabilities(binary), None):
            errors = rife_support_errors(caps, preset, tta=1, rife_bin=binary)
            assert len(errors) == 1 and "mvo.WarpBlend" in errors[0] and "page Extensions" in errors[0]


def test_model_added_after_the_probe_is_available(tmp_path):
    binary = str(_binary(tmp_path))
    preset = InterpolationPreset("hybrid", "rife-v4.15")
    assert rife_support_errors(_caps(), preset, tta=1, rife_bin=binary)
    _model(tmp_path, "rife-v4.15", "rife.Warp w 2 1 a b c\n")
    assert rife_support_errors(_caps(), preset, tta=1, rife_bin=binary) == []


@pytest.mark.parametrize("args", [["--model", "x"], ["-m", "x"], ["--model=x"]])
def test_preset_arguments_cannot_replace_the_model(tmp_path, args):
    binary = _binary(tmp_path, {"schema": 1, "presets": {"quality": {"engine": "hybrid", "model": "autre", "args": args}}})
    assert rife_presets(str(binary))["quality"] == INTERPOLATION_PRESETS["quality"]


@pytest.mark.parametrize("field", [{"options": 3}, {"options": {"sharpen": 1}}, {"models": "rife"}, {"restore": {"models": 1}}])
def test_mistyped_capabilities_are_treated_as_unreadable(tmp_path, field):
    with _caps_run("1.16.0", **field):
        assert rife_capabilities(str(_binary(tmp_path))) == _legacy_capabilities((1, 16, 0))
