"""
tests/test_encode_hardware.py - Tests unitaires pour la detection hardware.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from core.workflows.encode.hardware import HardwareEncoderDetector


def _completed(*, returncode: int = 0, stdout: str = "", stderr: str = "") -> MagicMock:
    proc = MagicMock()
    proc.returncode = returncode
    proc.stdout = stdout
    proc.stderr = stderr
    return proc


# Désactive le fallback système dans tous les tests (pas d'AppImage dans les tests).
_no_system_ff = patch.object(HardwareEncoderDetector, "_find_system_ffmpeg", return_value=None)


class TestHardwareEncoderDetector:

    def test_detect_windows_nvenc_and_amf_with_real_ffmpeg_probes(self):
        """
        Windows : NVENC et AMF ne doivent pas dependre de nvidia-smi.
        La detection repose sur la presence dans `ffmpeg -encoders` puis
        sur un probe FFmpeg reel pour chaque codec.
        """
        encoders = """
        V....D hevc_nvenc           NVIDIA NVENC hevc encoder
        V....D h264_amf             AMD AMF H.264 Encoder
        """
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            calls.append(list(cmd))
            if cmd == ["ffmpeg.exe", "-hide_banner", "-encoders"]:
                return _completed(stderr=encoders)
            if "hevc_nvenc" in cmd or "h264_amf" in cmd:
                return _completed(returncode=0)
            if cmd[1:3] == ["-hide_banner", "-h"]:
                return _completed(stdout="")  # presets acceptés : liste du catalogue
            raise AssertionError(f"Commande inattendue: {cmd}")

        with patch("core.workflows.encode.hardware.subprocess.run", side_effect=fake_run), \
             _no_system_ff:
            detected, used_ff = HardwareEncoderDetector().detect("ffmpeg.exe")

        assert detected == {"hevc_nvenc", "h264_amf"}
        assert used_ff == "ffmpeg.exe"
        assert all(cmd[0] != "nvidia-smi" for cmd in calls)

    def test_detect_windows_qsv_uses_explicit_adapter_index(self):
        encoders = "V....D hevc_qsv             Intel Quick Sync Video\n"
        probe_cmds: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            if cmd == ["ffmpeg.exe", "-hide_banner", "-encoders"]:
                return _completed(stdout=encoders)
            if cmd[0] == "ffmpeg.exe":  # ``subprocess.run`` remplacé pour tout le processus : autres fils ignorés
                probe_cmds.append(list(cmd))
            return _completed(returncode=0)

        with patch("core.workflows.encode.hardware.subprocess.run", side_effect=fake_run), \
             patch.object(HardwareEncoderDetector, "_qsv_device", return_value="1"), \
             _no_system_ff:
            detected, used_ff = HardwareEncoderDetector().detect("ffmpeg.exe")

        assert detected == {"hevc_qsv"}
        assert used_ff == "ffmpeg.exe"
        assert len(probe_cmds) == 1
        cmd = probe_cmds[0]
        assert "-qsv_device" in cmd
        assert cmd[cmd.index("-qsv_device") + 1] == "1"

    def test_detect_windows_amf_uses_explicit_d3d11_adapter(self):
        encoders = "V....D h264_amf             AMD AMF H.264 Encoder\n"
        probe_cmds: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            if cmd == ["ffmpeg.exe", "-hide_banner", "-encoders"]:
                return _completed(stdout=encoders)
            probe_cmds.append(list(cmd))
            return _completed(returncode=0)

        with patch("core.workflows.encode.hardware.subprocess.run", side_effect=fake_run), \
             patch.object(HardwareEncoderDetector, "_amf_device", return_value="2"), \
             _no_system_ff:
            detected, used_ff = HardwareEncoderDetector().detect("ffmpeg.exe")

        assert detected == {"h264_amf"}
        assert used_ff == "ffmpeg.exe"
        cmd = probe_cmds[0]
        assert "-init_hw_device" in cmd
        assert cmd[cmd.index("-init_hw_device") + 1] == "d3d11va=mre_amf_probe2:2"
        assert "-filter_hw_device" in cmd

    def test_detect_windows_nvenc_uses_explicit_gpu_index(self):
        encoders = "V....D h264_nvenc           NVIDIA NVENC H.264 encoder\n"
        probe_cmds: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            if cmd == ["ffmpeg.exe", "-hide_banner", "-encoders"]:
                return _completed(stdout=encoders)
            probe_cmds.append(list(cmd))
            return _completed(returncode=0)

        with patch("core.workflows.encode.hardware.subprocess.run", side_effect=fake_run), \
             patch.object(HardwareEncoderDetector, "_nvenc_device", return_value="1"), \
             _no_system_ff:
            detected, used_ff = HardwareEncoderDetector().detect("ffmpeg.exe")

        assert detected == {"h264_nvenc"}
        assert used_ff == "ffmpeg.exe"
        cmd = probe_cmds[0]
        assert "-gpu" in cmd
        assert cmd[cmd.index("-gpu") + 1] == "1"

    def test_detect_linux_nvenc_keeps_nvidia_shortcut_for_distrobox(self):
        """
        Linux : si le signal NVIDIA bas niveau est present, on garde la logique
        historique sans exiger un probe FFmpeg reussi.
        """
        encoders = "V....D hevc_nvenc           NVIDIA NVENC hevc encoder\n"
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            calls.append(list(cmd))
            if cmd == ["ffmpeg", "-hide_banner", "-encoders"]:
                return _completed(stdout=encoders)
            raise AssertionError(f"Commande inattendue: {cmd}")

        with patch("core.workflows.encode.hardware.subprocess.run", side_effect=fake_run), \
             patch("core.workflows.encode.hardware.sys.platform", "linux"), \
             patch.object(HardwareEncoderDetector, "_nvidia_ok", return_value=True), \
             _no_system_ff:
            detected, used_ff = HardwareEncoderDetector().detect("ffmpeg")

        assert detected == {"hevc_nvenc"}
        assert used_ff == "ffmpeg"
        assert calls == [["ffmpeg", "-hide_banner", "-encoders"]]

    def test_detect_linux_nvenc_falls_back_to_ffmpeg_probe_when_shortcut_is_unavailable(self):
        """Linux/macOS : sans nvidia-smi exploitable, le probe FFmpeg reste un fallback."""
        encoders = "V....D h264_nvenc           NVIDIA NVENC H.264 encoder\n"
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            calls.append(list(cmd))
            if cmd == ["ffmpeg", "-hide_banner", "-encoders"]:
                return _completed(stdout=encoders)
            if "h264_nvenc" in cmd:
                return _completed(returncode=0)
            raise AssertionError(f"Commande inattendue: {cmd}")

        with patch("core.workflows.encode.hardware.subprocess.run", side_effect=fake_run), \
             patch("core.workflows.encode.hardware.sys.platform", "linux"), \
             patch.object(HardwareEncoderDetector, "_nvidia_ok", return_value=False), \
             _no_system_ff:
            detected, used_ff = HardwareEncoderDetector().detect("ffmpeg")

        assert detected == {"h264_nvenc"}
        assert used_ff == "ffmpeg"
        assert any("h264_nvenc" in cmd for cmd in calls[1:])

    def test_detect_keeps_vaapi_specific_probe_on_linux(self):
        """
        Linux : VAAPI doit conserver sa logique dediee avec device explicite
        et upload des frames vers le GPU.
        """
        encoders = "V....D hevc_vaapi           H.265/HEVC (VAAPI)\n"
        probe_cmds: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            if cmd == ["ffmpeg", "-hide_banner", "-encoders"]:
                return _completed(stdout=encoders)
            probe_cmds.append(list(cmd))
            return _completed(returncode=0)

        with patch("core.workflows.encode.hardware.subprocess.run", side_effect=fake_run), \
             patch.object(HardwareEncoderDetector, "_vaapi_device", return_value="/dev/dri/renderD128"), \
             _no_system_ff:
            detected, used_ff = HardwareEncoderDetector().detect("ffmpeg")

        assert detected == {"hevc_vaapi"}
        assert used_ff == "ffmpeg"
        cmd, *rc_probes = probe_cmds
        assert "-rc_mode" not in cmd
        assert "-vaapi_device" in cmd
        assert cmd[cmd.index("-vaapi_device") + 1] == "/dev/dri/renderD128"
        assert "-vf" in cmd
        assert cmd[cmd.index("-vf") + 1] == "format=nv12,hwupload"
        # Lot 4 : modes -rc_mode sondés ensuite sur le même périphérique.
        assert rc_probes and all("-rc_mode" in probe for probe in rc_probes)

    def test_detect_skips_vaapi_when_device_missing_but_keeps_other_codecs(self):
        """
        Linux/macOS : si VAAPI n'est pas disponible, il ne doit pas empecher
        la detection d'autres encodeurs materiels.
        """
        encoders = """
        V....D hevc_vaapi           H.265/HEVC (VAAPI)
        V....D h264_qsv             H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10 (Intel Quick Sync Video acceleration)
        """
        probe_cmds: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            if cmd == ["ffmpeg", "-hide_banner", "-encoders"]:
                return _completed(stdout=encoders)
            probe_cmds.append(list(cmd))
            return _completed(returncode=0)

        with patch("core.workflows.encode.hardware.subprocess.run", side_effect=fake_run), \
             patch.object(HardwareEncoderDetector, "_vaapi_device", return_value=None), \
             patch.object(HardwareEncoderDetector, "_qsv_device", return_value="/dev/dri/renderD129"), \
             _no_system_ff:
            detected, used_ff = HardwareEncoderDetector().detect("ffmpeg")

        assert detected == {"h264_qsv"}
        assert all("hevc_vaapi" not in cmd for cmd in probe_cmds)
        assert any("h264_qsv" in cmd for cmd in probe_cmds)

    def test_detect_keeps_qsv_specific_probe_on_linux(self):
        """
        Linux multi-GPU : QSV doit cibler explicitement le render node Intel
        pour éviter le choix implicite du mauvais device.
        """
        encoders = "V....D hevc_qsv             H.265 / HEVC (Intel Quick Sync Video acceleration)\n"
        probe_cmds: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            if cmd == ["ffmpeg", "-hide_banner", "-encoders"]:
                return _completed(stdout=encoders)
            probe_cmds.append(list(cmd))
            return _completed(returncode=0)

        with patch("core.workflows.encode.hardware.subprocess.run", side_effect=fake_run), \
             patch.object(HardwareEncoderDetector, "_qsv_device", return_value="/dev/dri/renderD129"), \
             _no_system_ff:
            detected, used_ff = HardwareEncoderDetector().detect("ffmpeg")

        assert detected == {"hevc_qsv"}
        assert used_ff == "ffmpeg"
        assert len(probe_cmds) == 1
        cmd = probe_cmds[0]
        assert "-qsv_device" in cmd
        assert cmd[cmd.index("-qsv_device") + 1] == "/dev/dri/renderD129"

    def test_detect_skips_qsv_when_device_missing(self):
        """Sans render node Intel resolu, QSV ne doit pas etre annonce."""
        encoders = "V....D h264_qsv             H.264 / AVC (Intel Quick Sync Video acceleration)\n"

        def fake_run(cmd, **_kwargs):
            if cmd == ["ffmpeg", "-hide_banner", "-encoders"]:
                return _completed(stdout=encoders)
            raise AssertionError(f"Commande inattendue: {cmd}")

        with patch("core.workflows.encode.hardware.subprocess.run", side_effect=fake_run), \
             patch.object(HardwareEncoderDetector, "_qsv_device", return_value=None), \
             _no_system_ff:
            detected, _ff = HardwareEncoderDetector().detect("ffmpeg")

        assert detected == set()

    def test_failed_probe_does_not_mark_codec_as_available(self):
        """Un codec compile mais non utilisable ne doit pas etre expose a l'UI."""
        encoders = "V....D h264_nvenc           NVIDIA NVENC H.264 encoder\n"

        def fake_run(cmd, **_kwargs):
            if cmd == ["ffmpeg", "-hide_banner", "-encoders"]:
                return _completed(stdout=encoders)
            return _completed(returncode=1)

        with patch("core.workflows.encode.hardware.subprocess.run", side_effect=fake_run), \
             _no_system_ff:
            detected, _ff = HardwareEncoderDetector().detect("ffmpeg")

        assert detected == set()

    def test_detect_returns_empty_set_when_no_hardware_encoder_is_compiled(self):
        """macOS ou build software-only : aucun codec hardware ne doit etre annonce."""
        with patch(
            "core.workflows.encode.hardware.subprocess.run",
            return_value=_completed(stdout="V....D libx265           libx265 H.265 / HEVC\n"),
        ), _no_system_ff:
            detected, _ff = HardwareEncoderDetector().detect("ffmpeg")

        assert detected == set()

    def test_detect_falls_back_to_system_ffmpeg_when_bundled_has_no_hw_codecs(self):
        """
        AppImage : si le ffmpeg embarqué n'a pas de codec HW, le ffmpeg système
        doit être utilisé pour la détection et le chemin retourné doit être celui
        du système.
        """
        bundled_output = "V....D libx265           libx265 H.265 / HEVC\n"
        system_output  = "V....D h264_nvenc        NVIDIA NVENC H.264 encoder\n"

        def fake_run(cmd, **_kwargs):
            if cmd[0] == "/usr/bin/ffmpeg" and "-encoders" in cmd:
                return _completed(stdout=bundled_output)
            if cmd[0] == "/system/bin/ffmpeg" and "-encoders" in cmd:
                return _completed(stdout=system_output)
            if "h264_nvenc" in cmd:
                return _completed(returncode=0)
            raise AssertionError(f"Commande inattendue: {cmd}")

        with patch("core.workflows.encode.hardware.subprocess.run", side_effect=fake_run), \
             patch.object(HardwareEncoderDetector, "_find_system_ffmpeg",
                          return_value="/system/bin/ffmpeg"), \
             patch.object(HardwareEncoderDetector, "_nvidia_ok", return_value=True):
            detected, used_ff = HardwareEncoderDetector().detect("/usr/bin/ffmpeg")

        assert detected == {"h264_nvenc"}
        assert used_ff == "/system/bin/ffmpeg"

    def test_detect_and_detect_software_reuse_encoders_cache(self):
        """
        Sur une même instance, la sortie `ffmpeg -encoders` doit être réutilisée
        entre detect() et detect_software() pour éviter un subprocess redondant.
        """
        encoders = """
        V....D hevc_nvenc           NVIDIA NVENC hevc encoder
        V....D libx265              libx265 H.265 / HEVC
        """
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            calls.append(list(cmd))
            if cmd == ["ffmpeg", "-hide_banner", "-encoders"]:
                return _completed(stdout=encoders)
            raise AssertionError(f"Commande inattendue: {cmd}")

        with patch("core.workflows.encode.hardware.subprocess.run", side_effect=fake_run), \
             patch("core.workflows.encode.hardware.sys.platform", "linux"), \
             patch.object(HardwareEncoderDetector, "_nvidia_ok", return_value=True), \
             _no_system_ff:
            detector = HardwareEncoderDetector()
            detected, _ff = detector.detect("ffmpeg")
            software = detector.detect_software("ffmpeg")

        assert detected == {"hevc_nvenc"}
        assert software == {"libx265"}
        assert calls.count(["ffmpeg", "-hide_banner", "-encoders"]) == 1



def test_preset_values_parsed_from_encoder_help():
    help_text = """
  -preset            <int>        E..V....... Set the encoding preset (from 0 to 18) (default p4)
     default         0            E..V.......
     slow            1            E..V....... hq 2 passes
     p1              12           E..V....... fastest (lowest quality)
  -tune              <int>        E..V....... Set the encoding tuning info
     hq              1            E..V.......
"""
    assert HardwareEncoderDetector.parse_preset_values(help_text) == frozenset({"default", "slow", "p1"})
    assert HardwareEncoderDetector.parse_preset_values("  -preset <string> E..V....... x265 preset") == frozenset()


_MESA_DRIVER = ("[VAAPI @ 0x1] VAAPI driver: Mesa Gallium driver 26.2.2 for AMD Ryzen 7 7800X3D "
                "(radeonsi, raphael_mendocino, ACO, DRM 3.64).\n")
_INTEL_DRIVER = "[VAAPI @ 0x1] VAAPI driver: Intel iHD driver for Intel(R) Gen Graphics - 24.1.0 ().\n"


def test_vaapi_quality_mesa_offers_bitmask_presets():
    from core.workflows.encode.catalog import MESA_VAAPI_PRESETS

    stderr = _MESA_DRIVER + "[hevc_vaapi @ 0x2] Invalid quality level: valid range is 0-32, using 32.\n"
    assert HardwareEncoderDetector.parse_vaapi_quality(stderr) == ("mesa", frozenset(MESA_VAAPI_PRESETS))
    # Plage plus étroite : seuls les niveaux annoncés restent.
    stderr = _MESA_DRIVER + "valid range is 0-15, using 15.\n"
    family, presets = HardwareEncoderDetector.parse_vaapi_quality(stderr) or ("", frozenset())
    assert family == "mesa" and "15" in presets and not presets & {"29", "31"}


def test_vaapi_quality_intel_and_unsupported_driver():
    stderr = _INTEL_DRIVER + "Invalid quality level: valid range is 0-7, using 7.\n"
    assert HardwareEncoderDetector.parse_vaapi_quality(stderr) == (
        "intel", frozenset({"", *(str(i) for i in range(8))}),
    )
    unsupported = "VAAPI driver: Other\nQuality attribute is not supported: will use default quality level.\n"
    assert HardwareEncoderDetector.parse_vaapi_quality(unsupported) == ("other", frozenset({""}))
    assert HardwareEncoderDetector.parse_vaapi_quality(_MESA_DRIVER) is None


def test_detect_presets_probes_vaapi_driver_quality():
    detector = HardwareEncoderDetector()
    stderr = _MESA_DRIVER + "Invalid quality level: valid range is 0-32, using 32.\n"
    with patch.object(detector, "_cached_vaapi_device", return_value="/dev/dri/renderD128"), \
            patch("core.workflows.encode.hardware.subprocess.run", return_value=_completed(stderr=stderr)) as run:
        presets = detector.detect_presets("ffmpeg", {"hevc_vaapi"})
    command = run.call_args.args[0]
    assert command[command.index("-compression_level") + 1] == "1000"
    assert "13" in presets["hevc_vaapi"] and detector.vaapi_drivers == {"hevc_vaapi": "mesa"}
