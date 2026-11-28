from __future__ import annotations

import json
from typing import Any
from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from core.i18n import current_language, set_current_language
from core.workflows.common.sync_rewrite import sync_rewrite_stage_progress_line
from core.workflows.encode.progress_tracking import EncodeProgressTracker
from core.workflows.encode.progress_tracking import (
    ENCODE_INTERNAL_PROGRESS_PREFIX as _ENCODE_INTERNAL_PROGRESS_PREFIX,
    multi_encode_remaining_seconds as _multi_encode_remaining_seconds,
    select_multi_encode_label as _select_multi_encode_label,
)
from ui.main_window import (
    _is_libvmaf_noise,
    MainWindow,
    _is_encode_stage_message,
    _parse_sync_rewrite_stage_progress,
    _sync_rewrite_stage_label,
)


@pytest.fixture(autouse=True)
def _french_progress_labels():
    previous = current_language()
    set_current_language("fra")
    try:
        yield
    finally:
        set_current_language(previous)


class _FakeProgressBar:
    def __init__(self) -> None:
        self.value = 0
        # Remplacé par un MagicMock dans certains tests.
        self.setRange: Any = lambda *_args: None

    def setValue(self, value: int) -> None:
        self.value = value


class _FakeLabel:
    def __init__(self) -> None:
        self.text = ""

    def setText(self, value: str) -> None:
        self.text = value


class _FakeTimer:
    def __init__(self) -> None:
        self.active = False

    def isActive(self) -> bool:
        return self.active

    def start(self) -> None:
        self.active = True

    def stop(self) -> None:
        self.active = False


def test_select_multi_encode_label_prefers_longest_remaining_and_reswitches() -> None:
    # Stream 1 : 300s média en 100s wall (3.0x), reste 300s média → 100s wall.
    state_1: dict[str, object] = {
        "started_at": 0.0,
        "duration_s": 600.0,
        "done": False,
        "last_update": 90.0,
    }
    # Stream 2 : 100s média en 100s wall (1.0x), reste 500s média → 500s wall.
    state_2: dict[str, object] = {
        "started_at": 0.0,
        "duration_s": 600.0,
        "done": False,
        "last_update": 95.0,
    }

    # Deux échantillons par tracker pour amorcer l'EWMA (delta requis >= 0.5s).
    state_1["elapsed_video"] = 30.0
    _multi_encode_remaining_seconds(state_1, 10.0)
    state_1["elapsed_video"] = 300.0
    state_2["elapsed_video"] = 10.0
    _multi_encode_remaining_seconds(state_2, 10.0)
    state_2["elapsed_video"] = 100.0

    eta_1 = _multi_encode_remaining_seconds(state_1, 100.0)
    eta_2 = _multi_encode_remaining_seconds(state_2, 100.0)
    assert eta_1 is not None and abs(eta_1 - 100.0) < 1e-6
    assert eta_2 is not None and abs(eta_2 - 500.0) < 1e-6

    states = {"ffmpeg-video-1": state_1, "ffmpeg-video-2": state_2}
    assert _select_multi_encode_label(states, "ffmpeg-video-1", 100.0) == "ffmpeg-video-2"

    state_2["done"] = True
    assert _select_multi_encode_label(states, "ffmpeg-video-2", 100.0) == "ffmpeg-video-1"


def test_handle_encode_internal_progress_updates_longest_remaining_bar_and_legend() -> None:
    dummy = SimpleNamespace()
    dummy._running = True
    dummy._op_mode = "encode"
    dummy._op_encode_progress = EncodeProgressTracker(targets={
        1: {"duration_s": 600.0, "total_frames": None, "source_name": "a.mkv"},
        2: {"duration_s": 1200.0, "total_frames": None, "source_name": "b.mkv"},
    })
    dummy._op_encode_multi_reselect_timer = _FakeTimer()
    dummy._prog_bar = _FakeProgressBar()
    dummy._prog_lbl = _FakeLabel()
    dummy.log_requested = SimpleNamespace(emit=MagicMock())
    dummy._stop_prep_progress = MagicMock()

    dummy._op_stage_label = ""
    dummy._multi_encode_progress_parts = MethodType(MainWindow._multi_encode_progress_parts, dummy)
    dummy._reevaluate_multi_encode_progress = MethodType(MainWindow._reevaluate_multi_encode_progress, dummy)
    dummy._handle_encode_internal_progress = MethodType(MainWindow._handle_encode_internal_progress, dummy)
    dummy._format_progress_label = MethodType(MainWindow._format_progress_label, dummy)

    line_track_1 = _ENCODE_INTERNAL_PROGRESS_PREFIX + json.dumps(
        {"kind": "encode_ffmpeg", "label": "ffmpeg-video-1", "event": "line", "line": "out_time=00:05:00.000000"},
        ensure_ascii=False,
    )
    line_track_2 = _ENCODE_INTERNAL_PROGRESS_PREFIX + json.dumps(
        {"kind": "encode_ffmpeg", "label": "ffmpeg-video-2", "event": "line", "line": "out_time=00:02:00.000000"},
        ensure_ascii=False,
    )
    done_track_2 = _ENCODE_INTERNAL_PROGRESS_PREFIX + json.dumps(
        {"kind": "encode_ffmpeg", "label": "ffmpeg-video-2", "event": "done", "line": ""},
        ensure_ascii=False,
    )

    with patch("ui.main_window.time.monotonic", return_value=300.0):
        assert dummy._handle_encode_internal_progress(line_track_1) is True
    with patch("ui.main_window.time.monotonic", return_value=600.0):
        assert dummy._handle_encode_internal_progress(line_track_2) is True
    dummy._op_encode_progress.states["ffmpeg-video-2"]["started_at"] = 0.0
    with patch("ui.main_window.time.monotonic", return_value=600.0):
        dummy._reevaluate_multi_encode_progress()

    assert dummy._op_encode_progress.active_label == "ffmpeg-video-2"
    assert dummy._prog_bar.value == 10
    assert "Piste vidéo 2/2" in dummy._prog_lbl.text
    assert "10%" in dummy._prog_lbl.text

    with patch("ui.main_window.time.monotonic", return_value=601.0):
        assert dummy._handle_encode_internal_progress(done_track_2) is True

    assert dummy._op_encode_progress.active_label == "ffmpeg-video-1"
    assert dummy._prog_bar.value == 50
    assert "Piste vidéo 1/2" in dummy._prog_lbl.text


def test_nvencc_stage_is_recognized_as_encode_stage_message() -> None:
    assert _is_encode_stage_message("Encodage NVEncC")
    assert _is_encode_stage_message("Encodage NVEncC 42%")


def test_sync_rewrite_stage_progress_is_translated_with_track_name() -> None:
    line = sync_rewrite_stage_progress_line("subtitle", "Forced FR")

    parsed = _parse_sync_rewrite_stage_progress(line)

    assert parsed is not None
    assert parsed == ("subtitle", "Forced FR")
    assert _sync_rewrite_stage_label(*parsed) == "Synchro sous-titre Forced FR"


def test_on_op_progress_prefixes_sync_rewrite_stage_to_remux_metrics() -> None:
    dummy = SimpleNamespace()
    dummy._op_mode = "remux"
    dummy._op_stage_label = ""
    dummy._ffmpeg_version_logged = False
    dummy._prog_bar = _FakeProgressBar()
    dummy._prog_lbl = _FakeLabel()
    dummy._remux_panel = SimpleNamespace(get_duration_s=lambda: 10.0)
    dummy._eta_tracker_video = SimpleNamespace(update=MagicMock(), eta=MagicMock(return_value=5.0))
    dummy.log_requested = SimpleNamespace(emit=MagicMock())
    dummy._capture_verbose_progress_line = MagicMock()
    dummy._stop_prep_progress = MagicMock()
    dummy._start_prep_progress = MagicMock()
    dummy._format_progress_label = MethodType(MainWindow._format_progress_label, dummy)
    dummy._on_op_progress = MethodType(MainWindow._on_op_progress, dummy)

    dummy._on_op_progress(sync_rewrite_stage_progress_line("audio", "VF principale"))
    dummy._on_op_progress("out_time=00:00:05.000000")

    assert "Synchro piste audio VF principale" in dummy._prog_lbl.text
    assert "50%" in dummy._prog_lbl.text


def test_capture_verbose_progress_line_records_wrapped_tool_output(tmp_path) -> None:
    dummy = SimpleNamespace()
    dummy._config = SimpleNamespace(
        enable_file_logging=True,
        file_logging_level="verbose",
        app_data_dir=tmp_path,
        verbose_log_dir=tmp_path / "chosen_logs",
    )
    dummy._op_mode = "encode"
    dummy._log_panel = SimpleNamespace(log=MagicMock())
    dummy._verbose_log_file_path = None
    dummy._verbose_log_session_stamp = None
    dummy._verbose_log_file_index = 1
    dummy._verbose_log_file_error_reported = False
    dummy._encode_panel = SimpleNamespace(get_total_frames=lambda: None)

    dummy._verbose_log_part_path = MethodType(MainWindow._verbose_log_part_path, dummy)
    dummy._verbose_log_session_path = MethodType(MainWindow._verbose_log_session_path, dummy)
    dummy._prepare_verbose_log_target = MethodType(MainWindow._prepare_verbose_log_target, dummy)
    dummy._append_verbose_tool_output = MethodType(MainWindow._append_verbose_tool_output, dummy)
    dummy._capture_verbose_progress_line = MethodType(MainWindow._capture_verbose_progress_line, dummy)

    wrapped = _ENCODE_INTERNAL_PROGRESS_PREFIX + json.dumps(
        {"kind": "encode_ffmpeg", "label": "ffmpeg-video-1", "event": "line", "line": "out_time=00:00:05.000000"},
        ensure_ascii=False,
    )

    dummy._capture_verbose_progress_line(wrapped)

    log_files = sorted((tmp_path / "chosen_logs").glob("Muxiveo-verbose-*.log"))
    assert len(log_files) == 1
    content = log_files[0].read_text(encoding="utf-8")
    assert "[TOOL] [ffmpeg-video-1] out_time=00:00:05.000000" in content


def test_capture_verbose_progress_line_records_remux_ffmpeg_progress(tmp_path) -> None:
    dummy = SimpleNamespace()
    dummy._config = SimpleNamespace(
        enable_file_logging=True,
        file_logging_level="verbose",
        app_data_dir=tmp_path,
        verbose_log_dir=tmp_path / "chosen_logs",
    )
    dummy._op_mode = "remux"
    dummy._log_panel = SimpleNamespace(log=MagicMock())
    dummy._verbose_log_file_path = None
    dummy._verbose_log_session_stamp = None
    dummy._verbose_log_file_index = 1
    dummy._verbose_log_file_error_reported = False

    dummy._verbose_log_part_path = MethodType(MainWindow._verbose_log_part_path, dummy)
    dummy._verbose_log_session_path = MethodType(MainWindow._verbose_log_session_path, dummy)
    dummy._prepare_verbose_log_target = MethodType(MainWindow._prepare_verbose_log_target, dummy)
    dummy._append_verbose_tool_output = MethodType(MainWindow._append_verbose_tool_output, dummy)
    dummy._capture_verbose_progress_line = MethodType(MainWindow._capture_verbose_progress_line, dummy)

    dummy._capture_verbose_progress_line("out_time=00:00:10.000000")

    log_files = sorted((tmp_path / "chosen_logs").glob("Muxiveo-verbose-*.log"))
    assert len(log_files) == 1
    content = log_files[0].read_text(encoding="utf-8")
    assert "[TOOL] out_time=00:00:10.000000" in content


def test_capture_verbose_progress_line_records_all_nvencc_lines(tmp_path) -> None:
    dummy = SimpleNamespace()
    dummy._config = SimpleNamespace(
        enable_file_logging=True,
        file_logging_level="verbose",
        app_data_dir=tmp_path,
        verbose_log_dir=tmp_path / "chosen_logs",
    )
    dummy._op_mode = "encode"
    dummy._op_encode_config = SimpleNamespace(video=SimpleNamespace(codec="nvencc_hevc"))
    dummy._log_panel = SimpleNamespace(log=MagicMock())
    dummy._verbose_log_file_path = None
    dummy._verbose_log_session_stamp = None
    dummy._verbose_log_file_index = 1
    dummy._verbose_log_file_error_reported = False
    dummy._encode_panel = SimpleNamespace(get_total_frames=lambda: None)

    dummy._verbose_log_part_path = MethodType(MainWindow._verbose_log_part_path, dummy)
    dummy._verbose_log_session_path = MethodType(MainWindow._verbose_log_session_path, dummy)
    dummy._prepare_verbose_log_target = MethodType(MainWindow._prepare_verbose_log_target, dummy)
    dummy._append_verbose_tool_output = MethodType(MainWindow._append_verbose_tool_output, dummy)
    dummy._capture_verbose_progress_line = MethodType(MainWindow._capture_verbose_progress_line, dummy)

    dummy._capture_verbose_progress_line("encoded 191733 frames, 191.29 fps, 9310.24 kbps, 8875.45 MB")

    log_files = sorted((tmp_path / "chosen_logs").glob("Muxiveo-verbose-*.log"))
    assert len(log_files) == 1
    content = log_files[0].read_text(encoding="utf-8")
    assert "[TOOL] encoded 191733 frames, 191.29 fps, 9310.24 kbps, 8875.45 MB" in content


def test_on_tool_output_requested_records_inspector_verbose_lines(tmp_path) -> None:
    dummy = SimpleNamespace()
    dummy._config = SimpleNamespace(
        enable_file_logging=True,
        file_logging_level="verbose",
        app_data_dir=tmp_path,
        verbose_log_dir=tmp_path / "chosen_logs",
    )
    dummy._log_panel = SimpleNamespace(log=MagicMock())
    dummy._verbose_log_file_path = None
    dummy._verbose_log_session_stamp = None
    dummy._verbose_log_file_index = 1
    dummy._verbose_log_file_error_reported = False

    dummy._verbose_log_part_path = MethodType(MainWindow._verbose_log_part_path, dummy)
    dummy._verbose_log_session_path = MethodType(MainWindow._verbose_log_session_path, dummy)
    dummy._prepare_verbose_log_target = MethodType(MainWindow._prepare_verbose_log_target, dummy)
    dummy._append_verbose_tool_output = MethodType(MainWindow._append_verbose_tool_output, dummy)
    dummy._on_tool_output_requested = MethodType(MainWindow._on_tool_output_requested, dummy)

    dummy._on_tool_output_requested("inspector", "Inspection démarrée : /tmp/movie.mkv")

    log_files = sorted((tmp_path / "chosen_logs").glob("Muxiveo-verbose-*.log"))
    assert len(log_files) == 1
    content = log_files[0].read_text(encoding="utf-8")
    assert "[TOOL] [inspector] Inspection démarrée : /tmp/movie.mkv" in content


def test_standard_file_logging_skips_verbose_tool_lines(tmp_path) -> None:
    dummy = SimpleNamespace()
    dummy._config = SimpleNamespace(
        enable_file_logging=True,
        file_logging_level="standard",
        app_data_dir=tmp_path,
        verbose_log_dir=tmp_path / "chosen_logs",
    )
    dummy._op_mode = "encode"
    dummy._log_panel = SimpleNamespace(log=MagicMock())
    dummy._encode_panel = SimpleNamespace(get_total_frames=lambda: None)

    dummy._append_verbose_tool_output = MethodType(MainWindow._append_verbose_tool_output, dummy)
    dummy._capture_verbose_progress_line = MethodType(MainWindow._capture_verbose_progress_line, dummy)
    dummy._on_tool_output_requested = MethodType(MainWindow._on_tool_output_requested, dummy)

    wrapped = _ENCODE_INTERNAL_PROGRESS_PREFIX + json.dumps(
        {"kind": "encode_ffmpeg", "label": "ffmpeg-video-1", "event": "line", "line": "out_time=00:00:05.000000"},
        ensure_ascii=False,
    )
    dummy._capture_verbose_progress_line(wrapped)
    dummy._on_tool_output_requested("inspector", "Inspection démarrée : /tmp/movie.mkv")

    log_files = sorted((tmp_path / "chosen_logs").glob("Muxiveo-verbose-*.log"))
    assert not log_files


def test_matroska_assembly_progress_updates_bar_without_panel_logs() -> None:
    dummy = SimpleNamespace()
    dummy._capture_verbose_progress_line = MagicMock()
    dummy._stop_prep_progress = MagicMock()
    dummy._prog_bar = _FakeProgressBar()
    dummy._prog_bar.setRange = MagicMock()
    dummy._prog_lbl = _FakeLabel()
    dummy.log_requested = SimpleNamespace(emit=MagicMock())

    dummy._on_op_progress = MethodType(MainWindow._on_op_progress, dummy)
    # Le détail des paquets reste hors du panneau de journal.
    line = "Assemblage Matroska : 42% (1158425 paquets, 2333.0 Mio)"
    dummy._on_op_progress(line)

    dummy._stop_prep_progress.assert_called_once()
    assert dummy._prog_bar.value == 42
    assert dummy._prog_lbl.text == "42% - 2333.0 Mio"
    dummy.log_requested.emit.assert_not_called()

    dummy._on_op_progress("Écriture Matroska (commit) : 100% (500000 paquets, 1200.1 Mio)")
    assert dummy._prog_bar.value == 100
    assert dummy._prog_lbl.text == "100% - 1200.1 Mio"
    dummy.log_requested.emit.assert_not_called()

    dummy._on_op_progress("Écriture Matroska : (1000 paquets, 4.4 Mio)")
    dummy._prog_bar.setRange.assert_called_with(0, 0)
    assert dummy._prog_lbl.text == "… - 4.4 Mio"
    dummy.log_requested.emit.assert_not_called()
    # Même légende compacte dans le workflow remux.
    dummy.log_requested.emit.reset_mock()
    remux_line = "Écriture Matroska : 75% (500000 paquets, 1200.0 Mio)"
    dummy._on_op_progress(remux_line)
    assert dummy._prog_bar.value == 75
    assert dummy._prog_lbl.text == "75% - 1200.0 Mio"
    dummy.log_requested.emit.assert_not_called()


@pytest.mark.parametrize("mode", ["encode", "remux", "merge_dovi"])
def test_native_mux_progress_keeps_details_in_verbose_only(mode):
    dummy = SimpleNamespace(
        _config=SimpleNamespace(enable_file_logging=True, file_logging_level="verbose"),
        _op_mode=mode,
        _append_verbose_tool_output=MagicMock(),
    )
    line = "Assemblage Matroska : 42% (10000 paquets, 12.3 Mio)"
    MainWindow._capture_verbose_progress_line(dummy, line)
    dummy._append_verbose_tool_output.assert_called_once_with(line, label="matroska-native")

    dummy._append_verbose_tool_output.reset_mock()
    dummy._config.file_logging_level = "standard"
    MainWindow._capture_verbose_progress_line(dummy, line)
    dummy._append_verbose_tool_output.assert_not_called()



def test_pct_sentinel_progress_updates_bar_and_label() -> None:
    from core.runner import _PCT_SENTINEL

    dummy = SimpleNamespace()
    dummy._op_mode = "encode"
    dummy._op_stage_label = "Extraction RPU Dolby Vision…"
    dummy._capture_verbose_progress_line = MagicMock()
    dummy._handle_encode_internal_progress = MagicMock(return_value=False)
    dummy._stop_prep_progress = MagicMock()
    dummy._prog_bar = _FakeProgressBar()
    dummy._prog_bar.setRange = MagicMock()
    dummy._prog_lbl = _FakeLabel()
    dummy.log_requested = SimpleNamespace(emit=MagicMock())
    dummy._format_progress_label = MethodType(MainWindow._format_progress_label, dummy)
    dummy._on_op_progress = MethodType(MainWindow._on_op_progress, dummy)

    dummy._on_op_progress(f"{_PCT_SENTINEL}53")

    dummy._stop_prep_progress.assert_called_once()
    dummy._prog_bar.setRange.assert_called_once_with(0, 100)
    assert dummy._prog_bar.value == 53
    assert dummy._prog_lbl.text == "Extraction RPU Dolby Vision…  ·  53%"




def _debug_routing_dummy(tmp_path) -> SimpleNamespace:
    dummy = SimpleNamespace()
    dummy._config = SimpleNamespace(enable_file_logging=False, file_logging_level="standard",
                                    app_data_dir=tmp_path, verbose_log_dir=tmp_path)
    dummy._op_mode = "encode"
    dummy._op_encode_config = SimpleNamespace(video=SimpleNamespace(codec="nvencc_hevc"))
    dummy._op_stage_label = ""
    dummy._op_encode_progress = EncodeProgressTracker()
    dummy._capture_verbose_progress_line = MagicMock()
    dummy._handle_encode_internal_progress = MagicMock(return_value=False)
    dummy._stop_prep_progress = MagicMock()
    dummy._prog_bar = _FakeProgressBar()
    dummy._prog_lbl = _FakeLabel()
    dummy.log_requested = SimpleNamespace(emit=MagicMock())
    dummy._format_progress_label = MethodType(MainWindow._format_progress_label, dummy)
    dummy._is_debug_tool_line = MethodType(MainWindow._is_debug_tool_line, dummy)
    dummy._log_debug_only = MethodType(MainWindow._log_debug_only, dummy)
    dummy._on_op_progress = MethodType(MainWindow._on_op_progress, dummy)
    return dummy


def test_dovi_edit_config_block_goes_to_debug_only(tmp_path) -> None:
    dummy = _debug_routing_dummy(tmp_path)
    dummy._encode_panel = SimpleNamespace(parse_progress_line=lambda _cfg, _line: None)
    block = ["EditConfig {", '"mode": 0,', '"active_area": {', '"presets": [', "{", '"top": 8', "},", "],",
             '"edits": {', '"0-23": 0', "}", "}", "}"]
    for line in block:
        dummy._on_op_progress(line)
    dummy.log_requested.emit.assert_not_called()
    dummy._on_op_progress("Parsing RPU file...")
    dummy.log_requested.emit.assert_called_once_with("INFO", "[MEDIA] Parsing RPU file...")


def test_truncated_edit_config_block_released_by_next_command(tmp_path) -> None:
    """Bloc EditConfig interrompu : la commande suivante rétablit le journal."""
    dummy = _debug_routing_dummy(tmp_path)
    dummy._encode_panel = SimpleNamespace(parse_progress_line=lambda _cfg, _line: None)
    for line in ("EditConfig {", '"mode": 0,', '"active_area": {'):
        dummy._on_op_progress(line)
    dummy._on_op_progress("$ ffmpeg -i in.mkv out.mkv")
    dummy._on_op_progress("Parsing RPU file...")
    dummy.log_requested.emit.assert_any_call("INFO", "[MEDIA] Parsing RPU file...")
    assert not dummy._is_debug_tool_line("$ dovi_tool info")


def test_rife_progress_drives_bar_without_logging(tmp_path) -> None:
    from core.workflows.encode.backends.models import ProgressEvent

    dummy = _debug_routing_dummy(tmp_path)
    event = ProgressEvent(raw_line="x", percent=42.4, fps=25.0, eta_seconds=3600.0, should_log=False)
    dummy._encode_panel = SimpleNamespace(parse_progress_line=lambda _cfg, _line: event)
    dummy._on_op_progress("[muxiveo-rife] progress in=10 out=20 interpolated=9 scenes=0 static=0 fps=25.00")
    assert dummy._prog_bar.value == 42
    assert "42.4%" in dummy._prog_lbl.text and "25.0 fps" in dummy._prog_lbl.text
    dummy.log_requested.emit.assert_not_called()


_LIBVMAF_SPAM = [
    "son",
    'problem loadlibvmaf ERROR could not read model from path: "/usr/local/share/model/vmaf_v0.6.1.json"',
    "ing model file: /usr/local/share/model/vmaf_v0.6.1.json",
    'problem loading model file: libvmaf ERROR could not read model from path: "/usr/local/share/model/vmaf_v0.6.1.json"',
    'libvmaf ERROR could not read model from path: "/usr/local/share/model/vmaf_v0.6.1.json"',
]


def test_libvmaf_noise_is_recognized_even_when_torn() -> None:
    """libx265 avec libvmaf sans modèles : messages et fragments déchirés reconnus, vraies lignes gardées."""
    assert all(_is_libvmaf_noise(line) for line in _LIBVMAF_SPAM)
    for kept in ("Encodage vidéo", "x265 [warning]: --vbv-bufsize ignored", "Error while decoding stream #0:1",
                 "[aac @ 0x5600] Too many bits", ""):
        assert not _is_libvmaf_noise(kept)


def test_parallel_encode_lines_hide_libvmaf_noise() -> None:
    """Encodages vidéo parallèles (lignes internes) : le bruit libvmaf n'atteint pas le journal."""
    dummy = SimpleNamespace()
    dummy._running = True
    dummy._op_mode = "encode"
    dummy._op_encode_progress = EncodeProgressTracker(targets={
        1: {"duration_s": 600.0, "total_frames": None, "source_name": "a.mkv"},
    })
    dummy._op_encode_multi_reselect_timer = _FakeTimer()
    dummy._prog_bar = _FakeProgressBar()
    dummy._prog_lbl = _FakeLabel()
    dummy.log_requested = SimpleNamespace(emit=MagicMock())
    dummy._stop_prep_progress = MagicMock()
    dummy._op_stage_label = ""
    dummy._tool_json_depth = 0
    dummy._multi_encode_progress_parts = MethodType(MainWindow._multi_encode_progress_parts, dummy)
    dummy._reevaluate_multi_encode_progress = MethodType(MainWindow._reevaluate_multi_encode_progress, dummy)
    dummy._handle_encode_internal_progress = MethodType(MainWindow._handle_encode_internal_progress, dummy)
    dummy._format_progress_label = MethodType(MainWindow._format_progress_label, dummy)
    dummy._is_debug_tool_line = MethodType(MainWindow._is_debug_tool_line, dummy)
    for line in [*_LIBVMAF_SPAM, "x265 [warning]: --vbv-bufsize ignored"]:
        wrapped = _ENCODE_INTERNAL_PROGRESS_PREFIX + json.dumps(
            {"kind": "encode_ffmpeg", "label": "ffmpeg-video-1", "event": "line", "line": line}, ensure_ascii=False)
        with patch("ui.main_window.time.monotonic", return_value=10.0):
            assert dummy._handle_encode_internal_progress(wrapped) is True
    logged = [call.args[1] for call in dummy.log_requested.emit.call_args_list]
    assert logged == ["[MEDIA] x265 [warning]: --vbv-bufsize ignored"]


# --- Relecture Gemini Neon (c6ff7c7). ---


@pytest.mark.parametrize("codec", ["libx265", "nvencc_hevc"])
def test_command_naming_vmaf_is_logged_and_restarts_the_counters(tmp_path, codec) -> None:
    """Commande avec l'option VMAF de NVEncC (`model=vmaf_v0.6.1`) : affichée, compteurs remis à zéro
    (jamais prise pour le bruit libvmaf de libx265)."""
    dummy = _debug_routing_dummy(tmp_path)
    dummy._op_encode_config = SimpleNamespace(video=SimpleNamespace(codec=codec))
    dummy._op_encode_progress = MagicMock()
    command = "$ NVEncC64 -i in.mkv --vmaf model=vmaf_v0.6.1,threads=4 -o out.hevc"
    dummy._on_op_progress(command)
    dummy.log_requested.emit.assert_called_once_with("INFO", f"[MEDIA] {command}")
    dummy._op_encode_progress.command_started.assert_called_once()


def test_nvencc_vmaf_messages_are_not_hidden(tmp_path) -> None:
    """NVEncC : ses messages VMAF (calcul demandé) restent au journal ; le bruit visé est celui de libx265."""
    dummy = _debug_routing_dummy(tmp_path)
    dummy._encode_panel = SimpleNamespace(parse_progress_line=lambda _cfg, _line: None)
    message = 'libvmaf ERROR could not read model from path: "/usr/local/share/model/vmaf_v0.6.1.json"'
    dummy._on_op_progress(message)
    dummy.log_requested.emit.assert_called_once_with("INFO", f"[MEDIA] {message}")
    dummy.log_requested.emit.reset_mock()
    dummy._op_encode_config = SimpleNamespace(video=SimpleNamespace(codec="libx265"))
    dummy._on_op_progress(message)
    dummy.log_requested.emit.assert_not_called()


def test_parallel_encode_libvmaf_noise_kept_in_the_verbose_log(tmp_path) -> None:
    """Encodages vidéo parallèles : le bruit libvmaf, absent du journal, reste dans le journal verbeux."""
    dummy = SimpleNamespace()
    dummy._config = SimpleNamespace(enable_file_logging=True, file_logging_level="verbose",
                                    app_data_dir=tmp_path, verbose_log_dir=tmp_path / "logs")
    dummy._op_mode = "encode"
    dummy._log_panel = SimpleNamespace(log=MagicMock())
    dummy._verbose_log_file_path = None
    dummy._verbose_log_session_stamp = None
    dummy._verbose_log_file_index = 1
    dummy._verbose_log_file_error_reported = False
    dummy._verbose_log_part_path = MethodType(MainWindow._verbose_log_part_path, dummy)
    dummy._verbose_log_session_path = MethodType(MainWindow._verbose_log_session_path, dummy)
    dummy._prepare_verbose_log_target = MethodType(MainWindow._prepare_verbose_log_target, dummy)
    dummy._append_verbose_tool_output = MethodType(MainWindow._append_verbose_tool_output, dummy)
    line = _LIBVMAF_SPAM[-1]
    MainWindow._capture_verbose_progress_line(dummy, _ENCODE_INTERNAL_PROGRESS_PREFIX + json.dumps(
        {"kind": "encode_ffmpeg", "label": "ffmpeg-video-1", "event": "line", "line": line}, ensure_ascii=False))
    content = next((tmp_path / "logs").glob("Muxiveo-verbose-*.log")).read_text(encoding="utf-8")
    assert f"[TOOL] [ffmpeg-video-1] {line}" in content


# --- Relecture Codex (e11aa03..47cfc68). ---


@pytest.mark.parametrize("pointer", ["0x55d0c8a3c2c0", "000001f2a3b4c5d0"])
def test_ffmpeg_diagnostic_citing_libvmaf_is_not_hidden(tmp_path, pointer) -> None:
    """libx265 : un avertissement de FFmpeg citant libvmaf (option `libvmaf=1` inconnue) reste au journal ;
    seul le bruit de libvmaf, sans préfixe FFmpeg, est masqué."""
    dummy = _debug_routing_dummy(tmp_path)
    dummy._encode_panel = SimpleNamespace(parse_progress_line=lambda _cfg, _line: None)
    dummy._op_encode_config = SimpleNamespace(video=SimpleNamespace(codec="libx265"))
    warning = f"[libx265 @ {pointer}] Unknown option: libvmaf."
    dummy._on_op_progress(warning)
    dummy.log_requested.emit.assert_called_once_with("INFO", f"[MEDIA] {warning}")
    assert all(_is_libvmaf_noise(line) for line in _LIBVMAF_SPAM)


def test_coloured_ffmpeg_diagnostic_citing_libvmaf_is_not_hidden() -> None:
    """Couleurs forcées (AV_LOG_FORCE_COLOR) : le préfixe FFmpeg reconnu malgré les séquences ANSI ;
    le bruit libvmaf coloré reste reconnu."""
    coloured = "\x1b[0;33m[libx265 @ 0x55d0c8a3c2c0] \x1b[0m\x1b[0;33mUnknown option: libvmaf.\n\x1b[0m"
    assert not _is_libvmaf_noise(coloured)
    assert _is_libvmaf_noise(f"\x1b[0;31m{_LIBVMAF_SPAM[-1]}\x1b[0m")
