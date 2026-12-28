"""Accélération TensorRT écartée quand la carte graphique n'a pas assez de mémoire : règle, commande, avertissements."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.config import AppConfig
from core.workflows.encode import EncodeConfig, EncodeWorkflow, FrameInterpolationSettings, VideoEncodeSettings, with_enhancement
from core.workflows.encode import interpolation
from core.workflows.encode.engine_memory import trt_shortage
from core.workflows.encode.interpolation import GpuAcceleration, InterpolationSource, NvofCapability, TrtCapability
from core.workflows.encode.models import VideoResizeSettings
from tests.test_encode_enhance import _with_faces
from ui.panels.encode_panel.panel import EncodePanel

UHD, HD = InterpolationSource(width=3840, height=2160), InterpolationSource(width=1920, height=1080)
X2 = FrameInterpolationSettings(enabled=True, factor=2)
UHQ = "--tune uhq --lookahead 32"
GB8, GB12, GB16 = 8018, 12282, 16376      # tas annoncés par le pilote, sous la taille commerciale


def _video(**kw) -> VideoEncodeSettings:
    return with_enhancement(VideoEncodeSettings(**{"codec": "nvencc_hevc", **kw}))


def _everything(**kw) -> VideoEncodeSettings:
    return _video(enhance=True, enhance_faces=True, interpolation=X2, **kw)


@pytest.mark.parametrize("video, source, memory, kept", [
    # RTX 3070 8 Go, chaînes réellement mesurées : gardée si elle tient, écartée si elle déborde
    (_video(interpolation=X2), UHD, GB8, True),
    (_video(interpolation=X2, extra_params=UHQ), UHD, GB8, False),
    (_video(enhance=True, extra_params=UHQ), UHD, GB8, True),
    (_everything(), UHD, GB8, False),
    (_everything(extra_params=UHQ), HD, GB8, True),
    # tailles documentées
    (_everything(), UHD, GB12, True),
    (_everything(extra_params=UHQ), UHD, GB16, True),
    (_everything(extra_params=UHQ), HD, 6144, True),
    (_everything(), HD, 4096, False),
    # encodeur processeur : seule la place du moteur compte ; FEL en plus
    (_video(codec="libx265", enhance=True, interpolation=X2), UHD, 10240, True),
    (_everything(bake_dovi_fel=True), UHD, GB12, False),
    # image réduite avant le moteur
    (_everything(resize=VideoResizeSettings(enabled=True, mode="custom", width=1920, height=1080)), UHD, GB8, True),
    # recadrage saisi à la main pour NVEncC : le moteur reçoit toujours l'image entière
    (_video(interpolation=X2, extra_params=UHQ + " --crop 0,280,0,280"), UHD, GB8, False),
    # mémoire ou taille d'image inconnue : rien n'est changé
    (_everything(), UHD, 0, True),
    (_everything(), InterpolationSource(), GB8, True),
])
def test_acceleration_is_kept_only_when_it_fits(video, source, memory, kept):
    found = trt_shortage(video, source, "RTX", memory)
    assert (found is None) is kept
    assert found is None or found.need > found.have


@pytest.fixture
def card(monkeypatch, tmp_path):
    """Carte de 8 Go et extension TensorRT installée ; nombre de sondes relevé."""
    probes: list[int] = []

    def probe(_rife, **_kw):
        probes.append(1)
        return GpuAcceleration(NvofCapability(), TrtCapability(True, True, "GeForce RTX 3070", "", GB8))

    monkeypatch.setattr(interpolation, "detect_gpu_acceleration", probe)
    interpolation.clear_rife_version_cache()
    (tmp_path / "muxiveo-rife").write_text("")
    yield SimpleNamespace(rife=str(tmp_path / "muxiveo-rife"), probes=probes)
    interpolation.clear_rife_version_cache()


def _caps():
    caps = _with_faces()
    return replace(caps, options=caps.options | {"trt-plugin", "trt-cache"})


def _workflow(card, monkeypatch, source=UHD) -> EncodeWorkflow:
    wf = EncodeWorkflow(ffmpeg_bin="ffmpeg", rife_bin=card.rife)
    wf.set_rife_trt_plugin("/extension", "/cache")
    monkeypatch.setattr("core.workflows.encode.workflow._rife_capabilities", lambda *_a: _caps())
    monkeypatch.setattr(EncodeWorkflow, "_interpolation_source", lambda *_a: source)
    return wf


def test_engine_falls_back_to_vulkan_with_a_warning(qt_app, card, monkeypatch, tmp_path):
    wf = _workflow(card, monkeypatch)
    assert wf._rife_trt_args(_everything(), UHD) == ("", "")
    assert wf._rife_trt_args(_everything(), HD) == ("/extension", "/cache")
    assert len(card.probes) == 1        # carte lue une fois par session
    config = EncodeConfig(source=tmp_path / "film.mkv", output=tmp_path / "sortie.mkv", video=_everything())
    ((rank, shortage),) = wf.trt_shortages(config)
    assert rank == 1 and (shortage.device, shortage.have, shortage.need) == ("GeForce RTX 3070", 8, 11)
    assert [m for m in wf.config_warnings(config) if "TensorRT" in m] == [f"Piste vidéo #1 — {shortage.message}"]
    assert "GeForce RTX 3070 en a 8" in shortage.message and "environ 11 Go" in shortage.message
    # même décision pour les deux constructions de commande
    direct = wf._wrap_decode_with_interpolation(["ffmpeg", "-i", "x"], _everything(), Path("film.mkv"))
    assert "--trt-plugin" not in list(direct)


def test_nothing_is_said_when_the_acceleration_is_not_used(qt_app, card, monkeypatch, tmp_path):
    wf = _workflow(card, monkeypatch)
    paths = {"source": tmp_path / "film.mkv", "output": tmp_path / "sortie.mkv"}
    assert not wf.trt_shortages(EncodeConfig(**paths, video=VideoEncodeSettings(codec="nvencc_hevc")))
    config = EncodeConfig(**paths, video=_everything())
    wf.set_rife_trt_plugin(None)
    assert not wf.trt_shortages(config) and not card.probes


def test_failed_probe_is_tried_again(card, monkeypatch):
    working = interpolation.detect_gpu_acceleration
    monkeypatch.setattr(interpolation, "detect_gpu_acceleration",
                        lambda _rife, **_kw: GpuAcceleration(NvofCapability(), TrtCapability(reason="délai dépassé")))
    assert interpolation.engine_gpu_memory(card.rife) == ("", 0)
    monkeypatch.setattr(interpolation, "detect_gpu_acceleration", working)
    assert interpolation.engine_gpu_memory(card.rife) == ("GeForce RTX 3070", GB8)


def test_probe_reads_the_card_memory(tmp_path, monkeypatch):
    monkeypatch.undo()                  # vraie sonde, réponse du moteur simulée
    interpolation.clear_rife_version_cache()
    (tmp_path / "rife").write_text("")
    answer = '{"default": 0, "gpus": [{"index": 0, "name": "RTX", "memory_mb": %s, "trt_compatible": true}]}'
    for value, expected in (("8018", 8018), ("null", 0), ("true", 0), ("-1", 0)):
        with (patch.object(interpolation, "rife_capabilities",
                           return_value=replace(_caps(), options=_caps().options | {"nvof"})),
              patch.object(interpolation, "_engine_probe",
                           return_value=SimpleNamespace(returncode=0, stdout=answer % value))):
            assert interpolation._probe_acceleration(str(tmp_path / "rife"), "", -1, 5).trt.memory_mb == expected


def test_panel_shows_the_warning_in_both_places(qt_app, monkeypatch):
    monkeypatch.setattr(EncodePanel, "_detect_hw_encoders", lambda self: None)
    panel = EncodePanel(AppConfig())
    try:
        panel._trt_plugin_dir, panel._trt_state = "/extension", SimpleNamespace(ready=True)
        assert all(notice.isHidden() for notice in panel._trt_memory_notices) and panel._uses_trt()
        panel._apply_command_preview(panel._command_generation, "commande", "trop petite")
        assert [n.text() for n in panel._trt_memory_notices] == ["⚠ trop petite"] * 2
        assert not any(n.isHidden() for n in panel._trt_memory_notices) and not panel._uses_trt()
        assert panel._film_dialog.isAncestorOf(panel._trt_memory_notices[1])
        assert not panel._film_dialog.isAncestorOf(panel._trt_memory_notices[0])
        panel._apply_command_preview(panel._command_generation, "commande")
        assert all(notice.isHidden() for notice in panel._trt_memory_notices) and panel._uses_trt()
    finally:
        panel.close()


def test_cli_warnings_stand_out_in_a_terminal_only(monkeypatch):
    import io

    from cli.logging import Logger

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr("cli.logging.sys.platform", "linux")
    terminal, pipe = Terminal(), io.StringIO()
    for stream in (terminal, pipe):
        Logger(stream=stream).emit("warning", "trop petite")
        Logger(stream=stream).emit("info", "suite")
    assert terminal.getvalue() == "\033[1;33m[WARNING] trop petite\033[0m\n[INFO] suite\n"
    assert pipe.getvalue() == "[WARNING] trop petite\n[INFO] suite\n"
    monkeypatch.setenv("NO_COLOR", "1")
    plain = Terminal()
    Logger(stream=plain).emit("warning", "trop petite")
    assert plain.getvalue() == "[WARNING] trop petite\n"
