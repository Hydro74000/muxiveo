from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from core.workflows.merge_dovi import (
    DoviProfile,
    FrameCountResult,
    HDRFlags,
    HdrState,
    MergeDoviWorkflow,
    StaticHdrMetadata,
    ValidationContext,
    WorkflowError,
    WorkflowStep,
    _WorkflowPaths,
    _format_master_display_from_mediainfo,
    _format_max_cll_from_mediainfo,
)


def _paths(tmp_path: Path, film1: Path, basename: str = "out") -> _WorkflowPaths:
    work_dir = tmp_path / "work"
    output_dir = tmp_path / "output"
    work_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    return _WorkflowPaths.from_config(work_dir, output_dir, film1, basename)


def test_required_tools_uses_ffmpeg_stack() -> None:
    assert MergeDoviWorkflow.required_tools() == [
        "mediainfo",
        "ffmpeg",
        "ffprobe",
        "dovi_tool",
        "hdr10plus_tool",
    ]


def test_extract_hevc_uses_ffmpeg_command(tmp_path: Path) -> None:
    wf = MergeDoviWorkflow(ffmpeg_bin="ffmpeg")
    source = tmp_path / "src.mkv"
    dest = tmp_path / "video.hevc"
    source.write_bytes(b"x")

    calls: list[list[str]] = []

    def _fake_run_raw(cmd: list[str]) -> str:
        calls.append(cmd)
        return ""

    wf._run_raw = _fake_run_raw  # type: ignore[method-assign, assignment]

    msg = wf._extract_hevc(source, dest, lambda _: None)

    assert msg == "HEVC extrait → video.hevc"
    assert calls == [[
        "ffmpeg",
        "-hide_banner",
        "-y",
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-c:v",
        "copy",
        "-bsf:v",
        "hevc_mp4toannexb",
        "-an",
        "-sn",
        "-dn",
        "-f",
        "hevc",
        str(dest),
    ]]


def test_step_remux_executes_native_mux_and_assembly(tmp_path: Path) -> None:
    film1 = tmp_path / "film1.mkv"
    film1.write_bytes(b"film1")
    paths = _paths(tmp_path, film1)
    flags = HDRFlags(has_dovi=False, has_hdr10plus=True)
    paths.film1_final.write_bytes(b"hevc")

    wf = MergeDoviWorkflow()
    mux_calls: list[dict] = []
    assemble_calls: list[dict] = []

    def _fake_mux(final_hevc, src_film1, step_paths, video_props, dovi_rec, colour_elem, **_kw):
        mux_calls.append({
            "final_hevc": final_hevc,
            "source_for_timestamps": src_film1,
            "output": step_paths.film1_wrapped_video,
            "video_props": video_props,
            "dovi_record": dovi_rec,
            "colour_element": colour_elem,
        })
        step_paths.film1_wrapped_video.write_bytes(b"wrapped")

    def _fake_assemble(plan, dovi_rec, **_kw):
        assemble_calls.append({
            "plan": plan,
            "dovi_record": dovi_rec,
        })
        plan.output.parent.mkdir(parents=True, exist_ok=True)
        plan.output.write_bytes(b"final_mkv")

    cast(Any, wf)._mux_native_video = _fake_mux
    cast(Any, wf)._assemble_final_mkv = _fake_assemble
    cast(Any, wf)._read_video_track_props = lambda _f: {
        "pixel_width": 3840,
        "pixel_height": 2160,
        "language": "und",
        "name": "",
    }

    class _FakeTrack:
        track_type = 2
        language = "fre"
        language_bcp47 = "fr"
        name = "Audio FR"
        flag_enabled = True
        flag_default = True
        flag_forced = False
        flag_hearing_impaired = False
        flag_visual_impaired = False
        flag_original = False
        flag_commentary = False

    class _FakeReader:
        def __init__(self, _p): pass
        def tracks(self): return [_FakeTrack()]
        def raw_top_level(self, _id): return []
        def attachment_headers(self): return []
        def segment_title(self): return "My Movie"

    with patch("core.workflows.merge_dovi.MatroskaReader", _FakeReader):
        wf._step_remux(film1, paths, flags)

    assert len(mux_calls) == 1
    assert mux_calls[0]["final_hevc"] == paths.film1_final
    assert mux_calls[0]["output"] == paths.film1_wrapped_video
    assert len(assemble_calls) == 1
    plan = assemble_calls[0]["plan"]
    assert plan.output == paths.output_mkv
    assert len(plan.ordered_tracks) == 2
    assert plan.ordered_tracks[0].artifact == paths.film1_wrapped_video
    assert plan.ordered_tracks[1].artifact == film1
    assert plan.segment_title == "My Movie"


def test_step_remux_passes_dovi_record_to_native_video_muxer(tmp_path: Path) -> None:
    film1 = tmp_path / "film1.mkv"
    film1.write_bytes(b"film1")
    paths = _paths(tmp_path, film1)
    flags = HDRFlags(has_dovi=True, has_hdr10plus=False)
    paths.film1_with_dovi.write_bytes(b"hevc")
    paths.film2_rpu.write_bytes(b"rpu")

    wf = MergeDoviWorkflow()
    compat_ids: list[int | None] = []
    fake_record = object()

    def _fake_record_fn(_rpu: Path, *, forced_compat_id: int | None = None):
        compat_ids.append(forced_compat_id)
        return fake_record

    cast(Any, wf)._build_dovi_record_from_rpu = _fake_record_fn

    mux_records: list[object] = []
    def _record_mux(_fh, _f1, p, _vp, d_rec, _c, **_kw):
        mux_records.append(d_rec)
        return p.film1_wrapped_video.write_bytes(b"wrapped")

    cast(Any, wf)._mux_native_video = _record_mux
    cast(Any, wf)._assemble_final_mkv = lambda p, _d, **_kw: p.output.write_bytes(b"out")
    cast(Any, wf)._read_video_track_props = lambda _f: {"pixel_width": 3840, "pixel_height": 2160}

    class _FakeReader:
        def __init__(self, _p): pass
        def tracks(self): return []
        def raw_top_level(self, _id): return []
        def attachment_headers(self): return []
        def segment_title(self): return ""

    with patch("core.workflows.merge_dovi.MatroskaReader", _FakeReader):
        wf._step_remux(film1, paths, flags, dovi_profile=DoviProfile.P8_1)

    assert compat_ids == [1]
    assert mux_records == [fake_record]


def test_step_remux_incorporates_chapters_from_film2(tmp_path: Path) -> None:
    film1 = tmp_path / "film1.mkv"
    film1.write_bytes(b"film1")
    film2 = tmp_path / "film2.mkv"
    film2.write_bytes(b"film2")
    paths = _paths(tmp_path, film1)
    flags = HDRFlags(has_dovi=False, has_hdr10plus=False)
    paths.film1_hevc_input.write_bytes(b"hevc")

    wf = MergeDoviWorkflow()
    cast(Any, wf)._mux_native_video = lambda _fh, _f1, p, _vp, _d, _c, **_kw: p.film1_wrapped_video.write_bytes(b"wrapped")
    cast(Any, wf)._read_video_track_props = lambda _f: {"pixel_width": 3840, "pixel_height": 2160}

    captured_plans = []
    def _capture_plan(p, _d, **_kw):
        captured_plans.append(p)
        return p.output.write_bytes(b"out")

    cast(Any, wf)._assemble_final_mkv = _capture_plan

    class _FakeReader:
        def __init__(self, p): self.p = p
        def tracks(self): return []
        def raw_top_level(self, _id):
            return [b"chapter_bytes"] if self.p == film2 else []
        def attachment_headers(self): return []
        def segment_title(self): return ""

    with patch("core.workflows.merge_dovi.MatroskaReader", _FakeReader):
        wf._step_remux(film1, paths, flags, film2=film2)

    assert len(captured_plans) == 1
    assert captured_plans[0].chapter_source == film2


def test_patch_video_timecodes_invokes_patcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf = MergeDoviWorkflow()
    patch_calls: list[tuple[Path, Path]] = []

    class _PatchResult:
        patched_blocks = 100
        last_pts_ms = 4200

    class _Patcher:
        def __init__(self, *, ffprobe_bin: str) -> None: pass
        def patch(self, *, target_mkv: Path, source_for_timestamps: Path):
            patch_calls.append((target_mkv, source_for_timestamps))
            return _PatchResult()

    monkeypatch.setattr("core.workflows.merge_dovi.MatroskaVideoTimecodePatcher", _Patcher)
    wf._patch_video_timecodes(tmp_path / "out.mkv", tmp_path / "src.mkv", WorkflowStep.REMUX)
    assert patch_calls == [(tmp_path / "out.mkv", tmp_path / "src.mkv")]


def test_patch_dovi_block_addition_invokes_editor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    film1 = tmp_path / "film1.mkv"
    paths = _paths(tmp_path, film1)
    paths.film2_rpu.write_bytes(b"rpu")
    wf = MergeDoviWorkflow()
    record = object()
    cast(Any, wf)._build_dovi_record_from_rpu = lambda _rpu, **_kw: record
    patched: list[tuple[Path, object]] = []

    class _PatchResult:
        applied = True
        skipped = False
        patched_track_number = 1
        bytes_delta = 42
        reason = ""

    class _Editor:
        def patch(self, output: Path, *, record: object):
            patched.append((output, record))
            return _PatchResult()

    monkeypatch.setattr("core.workflows.merge_dovi.MatroskaDoviBlockAdditionEditor", lambda: _Editor())
    wf._patch_dovi_block_addition(paths, dovi_profile=DoviProfile.P8_1, step=WorkflowStep.REMUX)
    assert patched == [(paths.output_mkv, record)]


def test_verify_raises_when_injected_framecount_is_outside_tolerance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Audit FrameCountGuard : encoded != source → abort."""
    film1 = tmp_path / "film1.mkv"
    film1.write_bytes(b"film1")
    paths = _paths(tmp_path, film1)
    paths.film1_final.write_bytes(b"hevc")  # le step exige que le final existe
    flags = HDRFlags(has_dovi=False, has_hdr10plus=True)

    # Frame counts contrôlés via le lecteur mediainfo de FrameCountGuard.
    def _fake_run(cmd, capture_output=True, check=False, **kw):
        class _R:
            returncode = 0
            stderr = ""
            stdout = ""
        binary = Path(cmd[0]).name
        if binary == "mediainfo" or "-count_packets" in cmd:
            target = Path(cmd[-1])
            _R.stdout = "1000" if target == film1 else "1005"
        return _R()

    monkeypatch.setattr(MergeDoviWorkflow, "_run_probe", lambda self, cmd, **kw: _fake_run(cmd, **kw))

    wf = MergeDoviWorkflow()
    with pytest.raises(WorkflowError, match="frame count"):
        wf._step_verify(film1, paths, flags)


def test_verify_passes_when_frame_counts_align(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VERIFY relit le RPU du flux final : comptages identiques → pas d'exception."""
    film1 = tmp_path / "film1.mkv"
    film1.write_bytes(b"film1")
    paths = _paths(tmp_path, film1)
    paths.film1_with_dovi.write_bytes(b"hevc")
    paths.film2_rpu.write_bytes(b"rpu")
    flags = HDRFlags(has_dovi=True, has_hdr10plus=False)
    extracted: list[list[str]] = []

    def _fake_run_raw(cmd: list[str], step=None) -> str:
        extracted.append(cmd)
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"rpu-final")
        return ""

    def _fake_run(cmd, capture_output=True, check=False, **kw):
        class _R:
            returncode = 0
            stderr = ""
            stdout = ""
        binary = Path(cmd[0]).name
        if binary == "mediainfo" or "-count_packets" in cmd:
            _R.stdout = "1000"
        elif binary == "dovi_tool":
            _R.stdout = "Frames: 1000\n"
        return _R()

    monkeypatch.setattr(MergeDoviWorkflow, "_run_probe", lambda self, cmd, **kw: _fake_run(cmd, **kw))

    wf = MergeDoviWorkflow()
    cast(Any, wf)._run_raw = _fake_run_raw
    wf._step_verify(film1, paths, flags)  # ne lève pas

    # Le RPU relu provient du flux final (pas du RPU extrait de Film 2).
    assert extracted and extracted[0][extracted[0].index("-i") + 1] == str(paths.film1_with_dovi)
    assert not paths.verify_rpu.exists()


def test_validate_sdr_film1_enables_assisted_hdr10_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    film1 = tmp_path / "film1_sdr.mkv"
    film2 = tmp_path / "film2_hdr10.mkv"
    film1.write_bytes(b"film1")
    film2.write_bytes(b"film2")

    monkeypatch.setattr("core.workflows.merge_dovi.shutil.which", lambda _cmd: "/bin/tool")
    wf = MergeDoviWorkflow()

    def _mediainfo(path: Path, query: str) -> str:
        if query == "Video;%Format%":
            return "HEVC"
        if query == "Video;%HDR_Format%":
            return ""
        if query == "Video;%transfer_characteristics%":
            return "BT.709" if path == film1 else "PQ"
        return ""

    wf._mediainfo = _mediainfo  # type: ignore[method-assign, assignment]
    cast(Any, wf)._read_static_hdr_metadata = lambda path: (
        StaticHdrMetadata()
        if path == film1
        else StaticHdrMetadata(
            master_display="G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(10000000,50)",
            max_cll="1000,400",
        )
    )

    result = wf._step_validate(film1, film2, DoviProfile.DISABLED)

    assert result.film1_needs_sdr_to_hdr10 is True
    assert result.flags.has_hdr10plus is False
    assert result.film2_has_hdr10_reference is True


def test_validate_hdr10_film1_keeps_hdr10plus_injection_without_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    film1 = tmp_path / "film1_hdr10.mkv"
    film2 = tmp_path / "film2_hdr10plus.mkv"
    film1.write_bytes(b"film1")
    film2.write_bytes(b"film2")

    monkeypatch.setattr("core.workflows.merge_dovi.shutil.which", lambda _cmd: "/bin/tool")
    wf = MergeDoviWorkflow()

    def _mediainfo(path: Path, query: str) -> str:
        if query == "Video;%Format%":
            return "HEVC"
        if query == "Video;%HDR_Format%":
            return "SMPTE ST 2094 App 4" if path == film2 else "HDR10"
        if query == "Video;%transfer_characteristics%":
            return "PQ"
        return ""

    wf._mediainfo = _mediainfo  # type: ignore[method-assign, assignment]
    wf._read_static_hdr_metadata = lambda _path: StaticHdrMetadata(  # type: ignore[method-assign, assignment]
        master_display="G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(10000000,50)",
        max_cll="1000,400",
    )
    cast(Any, wf)._has_dovi_rpu = lambda _path: False

    result = wf._step_validate(film1, film2, DoviProfile.DISABLED)

    assert result.film1_needs_sdr_to_hdr10 is False
    assert result.flags.has_hdr10plus is True
    assert result.flags.has_dovi is False
    assert result.film1_has_dovi is False


def test_framecount_large_delta_allowed_for_sdr_conversion_only(tmp_path: Path) -> None:
    film1 = tmp_path / "film1_sdr.mkv"
    film2 = tmp_path / "film2_hdr10plus.mkv"
    film1.write_bytes(b"film1")
    film2.write_bytes(b"film2")

    wf = MergeDoviWorkflow()
    counts = {film1: 1000, film2: 1020}
    cast(Any, wf)._get_framecount = lambda path: counts[path]

    with pytest.raises(WorkflowError, match="Écart de 20 frames"):
        wf._step_framecount(film1, film2)

    result = wf._step_framecount(film1, film2, allow_hdr10_fallback=True)

    assert result.diff == 20
    assert result.compatible is False


def test_run_sdr_large_frame_delta_converts_without_metadata_injection(tmp_path: Path) -> None:
    film1 = tmp_path / "film1_sdr.mkv"
    film2 = tmp_path / "film2_hdr10plus_dovi.mkv"
    film1.write_bytes(b"film1")
    film2.write_bytes(b"film2")
    paths = _paths(tmp_path, film1)
    static = StaticHdrMetadata(
        master_display="G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(10000000,50)",
        max_cll="1000,400",
    )
    wf = MergeDoviWorkflow()
    calls: list[str] = []
    remux_flags: list[HDRFlags] = []

    cast(Any, wf)._step_validate = lambda *_args: ValidationContext(
        flags=HDRFlags(has_dovi=True, has_hdr10plus=True),
        static_film1=StaticHdrMetadata(),
        static_film2=static,
        film1_needs_sdr_to_hdr10=True,
        film2_has_hdr10_reference=True,
    )
    cast(Any, wf)._step_detect_dovi = lambda *_args: None
    cast(Any, wf)._step_framecount = lambda *_args, **_kwargs: FrameCountResult(1000, 1020, 20)

    def _extract_hevc(_film1, _film2, step_paths, flags, routing, *, sdr) -> None:
        calls.append("extract_hevc")
        assert flags.has_dovi is False
        assert flags.has_hdr10plus is False
        assert routing is None
        assert sdr is True
        step_paths.film1_hevc.write_bytes(b"hevc")

    def _convert_sdr(step_paths, _static_hdr) -> None:
        calls.append("convert_sdr")
        step_paths.film1_hdr10_hevc.write_bytes(b"\0\0\0\1\x26\x01\x80" + b"\x55" * 500)

    def _extract_metadata(*_args) -> None:
        calls.append("extract_metadata")

    def _inject_dovi(*_args) -> None:
        calls.append("inject_dovi")

    def _inject_hdr10plus(*_args) -> None:
        calls.append("inject_hdr10plus")

    def _remux(_film1, _paths, flags, **_kwargs) -> None:
        calls.append("remux")
        remux_flags.append(flags)
        # Vidéo convertie gardée pour l'assemblage, outils sur sa miniature, extrait SDR déjà supprimé.
        assert _paths.slices is not None and _paths.slices.path == _paths.film1_hdr10_hevc
        assert _paths.film1_hevc_input == _paths.film1_miniature
        assert _paths.film1_miniature.stat().st_size < 100 and not _paths.film1_hevc.exists()

    wf._step_extract_hevc = _extract_hevc  # type: ignore[method-assign, assignment]
    wf._step_convert_sdr_to_hdr10 = _convert_sdr  # type: ignore[method-assign, assignment]
    wf._step_extract_metadata = _extract_metadata  # type: ignore[method-assign, assignment]
    wf._step_inject_dovi = _inject_dovi  # type: ignore[method-assign, assignment]
    wf._step_inject_hdr10plus = _inject_hdr10plus  # type: ignore[method-assign, assignment]
    cast(Any, wf)._step_inject_static_hdr = lambda *_args: False
    cast(Any, wf)._step_verify = lambda *_args, **_kwargs: calls.append("verify")
    wf._step_remux = _remux  # type: ignore[method-assign, assignment]
    cast(Any, wf)._step_cleanup = lambda *_args: calls.append("cleanup")

    wf._run(film1, film2, paths, DoviProfile.P8_1)

    assert "convert_sdr" in calls
    assert "remux" in calls
    assert "extract_metadata" not in calls
    assert "inject_dovi" not in calls
    assert "inject_hdr10plus" not in calls
    assert remux_flags
    assert remux_flags[0].has_dovi is False
    assert remux_flags[0].has_hdr10plus is False


def test_step_convert_sdr_to_hdr10_builds_ffmpeg_hdr10_command(tmp_path: Path) -> None:
    film1 = tmp_path / "film1.mkv"
    film1.write_bytes(b"film1")
    paths = _paths(tmp_path, film1)
    paths.film1_hevc.write_bytes(b"hevc")
    static = StaticHdrMetadata(
        master_display="G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(10000000,50)",
        max_cll="1000,400",
    )
    wf = MergeDoviWorkflow(ffmpeg_bin="ffmpeg")
    calls: list[list[str]] = []

    def _fake_run_cmd(cmd: list[str], _step: WorkflowStep) -> str:
        calls.append(cmd)
        Path(cmd[-1]).write_bytes(b"hdr10")
        return ""

    wf._run_cmd = _fake_run_cmd  # type: ignore[method-assign, assignment]

    wf._step_convert_sdr_to_hdr10(paths, static)

    cmd = calls[0]
    assert cmd[:3] == ["ffmpeg", "-hide_banner", "-y"]
    assert "-vf" in cmd
    assert "smpte2084" in cmd[cmd.index("-vf") + 1]
    assert "-x265-params" in cmd
    params = cmd[cmd.index("-x265-params") + 1]
    assert "master-display=" + static.master_display in params
    assert "max-cll=" + static.max_cll in params
    assert cmd[-1] == str(paths.film1_hdr10_hevc)


def test_step_inject_dovi_uses_film2_p8_when_converted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Quand le router a converti P7→P8.1, _step_inject_dovi doit s'exécuter
    sur la chaîne d'inject normale (film2_rpu déjà extrait depuis film2_p8)."""
    film1 = tmp_path / "film1.mkv"
    film1.write_bytes(b"film1")
    paths = _paths(tmp_path, film1)
    paths.film1_hevc.write_bytes(b"hevc")  # film1 extrait
    paths.film2_rpu.write_bytes(b"rpu")
    flags = HDRFlags(has_dovi=True, has_hdr10plus=False)

    wf = MergeDoviWorkflow(dovi_tool_bin="dovi_tool")
    calls: list[list[str]] = []

    def _fake_run_cmd(cmd: list[str], step: WorkflowStep) -> str:
        calls.append(cmd)
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"x")
        return ""

    cast(Any, wf)._run_cmd = _fake_run_cmd

    wf._step_inject_dovi(paths, flags, DoviProfile.P8_1)

    inject_cmd = calls[0]
    assert "inject-rpu" in inject_cmd
    assert inject_cmd[inject_cmd.index("-m") + 1] == "2"


def test_inject_static_hdr_skips_when_film1_complete(tmp_path: Path) -> None:
    """Si Film 1 a déjà ses SEI 137/144, l'étape ne fait rien."""
    film1 = tmp_path / "film1.mkv"
    film1.write_bytes(b"film1")
    paths = _paths(tmp_path, film1)
    flags = HDRFlags(has_dovi=False, has_hdr10plus=True)
    static1 = StaticHdrMetadata(
        master_display="G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(10000000,50)",
        max_cll="1000,400",
    )
    static2 = StaticHdrMetadata()

    wf = MergeDoviWorkflow()
    applied = wf._step_inject_static_hdr(paths, flags, static1, static2)

    assert applied is False
    assert not paths.film1_with_static_hdr.exists()


def test_inject_static_hdr_uses_film2_when_film1_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Si Film 1 n'a pas les SEI mais Film 2 oui, on injecte depuis Film 2."""
    film1 = tmp_path / "film1.mkv"
    film1.write_bytes(b"film1")
    paths = _paths(tmp_path, film1)
    paths.film1_final.write_bytes(b"hevc-final")
    flags = HDRFlags(has_dovi=True, has_hdr10plus=True)
    static1 = StaticHdrMetadata()
    static2 = StaticHdrMetadata(
        master_display="G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(10000000,50)",
        max_cll="1000,400",
    )

    captured: dict = {}

    def _fake_inject(src, dst, *, master_display, max_cll):
        captured["src"] = src
        captured["dst"] = dst
        captured["master_display"] = master_display
        captured["max_cll"] = max_cll
        from core.workflows.hevc_static_hdr_metadata import StaticHdrSeiInjectionResult
        dst.write_bytes(b"patched")
        return StaticHdrSeiInjectionResult(
            access_units=10, targeted_access_units=2,
            injected_access_units=2, preserved_access_units=0,
        )

    monkeypatch.setattr(
        "core.workflows.merge_dovi.inject_static_hdr_sei_file", _fake_inject,
    )

    wf = MergeDoviWorkflow()
    applied = wf._step_inject_static_hdr(paths, flags, static1, static2)

    assert applied is True
    assert captured["master_display"] == static2.master_display
    assert captured["max_cll"] == static2.max_cll
    assert captured["src"] == paths.film1_final
    assert captured["dst"] == paths.film1_with_static_hdr


def test_format_master_display_from_mediainfo_bt2020() -> None:
    track = {
        "MasteringDisplay_ColorPrimaries": "BT.2020",
        "MasteringDisplay_Luminance": "min: 0.0050 cd/m^2, max: 1000 cd/m^2",
    }
    expected = "G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(10000000,50)"
    assert _format_master_display_from_mediainfo(track) == expected


def test_format_master_display_from_mediainfo_returns_empty_on_unknown_primaries() -> None:
    track = {
        "MasteringDisplay_ColorPrimaries": "Unknown",
        "MasteringDisplay_Luminance": "min: 0.0050 cd/m^2, max: 1000 cd/m^2",
    }
    assert _format_master_display_from_mediainfo(track) == ""


def test_format_max_cll_from_mediainfo() -> None:
    track = {"MaxCLL": "1000 cd/m2", "MaxFALL": "400 cd/m2"}
    assert _format_max_cll_from_mediainfo(track) == "1000,400"


def test_cleanup_removes_wrapped_video(tmp_path: Path) -> None:
    film1 = tmp_path / "film1.mkv"
    film1.write_bytes(b"film1")
    paths = _paths(tmp_path, film1)

    intermediates = [
        paths.film1_hevc,
        paths.film1_hdr10_hevc,
        paths.film2_hevc,
        paths.film1_miniature,
        paths.film1_canonical,
        paths.film2_rpu,
        paths.film2_hdr10plus,
        paths.film1_with_dovi,
        paths.film1_final,
        paths.film1_with_static_hdr,
        paths.film1_wrapped_video,
    ]
    for p in intermediates:
        p.write_bytes(b"x")

    wf = MergeDoviWorkflow()
    wf._step_cleanup(paths)

    for p in intermediates:
        assert not p.exists()


class TestDoviRpuFallback:
    """mediainfo ne voit pas le RPU d'un HEVC brut : repli dovi_tool."""

    @staticmethod
    def _run(rpu_bytes: bytes):
        def fake_run(cmd, **kwargs):
            Path(cmd[cmd.index("-o") + 1]).write_bytes(rpu_bytes)
            assert cmd[1:2] == ["extract-rpu"] and "-l" in cmd
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return fake_run

    @pytest.mark.parametrize("rpu,expected", [(b"\x7c\x01rpu", True), (b"", False)])
    def test_raw_hevc_rpu_probe(self, tmp_path, rpu, expected):
        wf = MergeDoviWorkflow()
        with patch.object(wf, "_run_probe", side_effect=self._run(rpu)):
            assert wf._has_dovi_rpu(tmp_path / "film2.hevc") is expected

    def test_unsupported_container_is_not_probed(self, tmp_path):
        wf = MergeDoviWorkflow()
        with patch.object(wf, "_run_probe") as run:
            assert wf._has_dovi_rpu(tmp_path / "film2.mp4") is False
        run.assert_not_called()


# ---------------------------------------------------------------------------
# HDR10+ seul sur une source déjà Dolby Vision : le DV de Film 1 est conservé
# ---------------------------------------------------------------------------

_DV_HDR10 = "Dolby Vision, Version 1.0, dvhe.08.06, BL+RPU, HDR10 compatible / SMPTE ST 2086"
_DV_HDR10PLUS = (
    "Dolby Vision, Version 1.0, dvhe.08.06, BL+RPU, HDR10+ Profile B compatible / "
    "SMPTE ST 2094 App 4, Version 1, HDR10+ Profile B compatible"
)


def _validate_dv_film1(tmp_path: Path, profile: DoviProfile) -> tuple[ValidationContext, list[str]]:
    film1 = tmp_path / "film1_dv.mkv"
    film2 = tmp_path / "film2_dv_hdr10plus.mkv"
    film1.write_bytes(b"film1")
    film2.write_bytes(b"film2")
    wf = MergeDoviWorkflow()

    def _mediainfo(path: Path, query: str) -> str:
        if query == "Video;%Format%":
            return "HEVC"
        if query == "Video;%HDR_Format%":
            return _DV_HDR10PLUS if path == film2 else _DV_HDR10
        if query == "Video;%transfer_characteristics%":
            return "PQ"
        return ""

    messages: list[str] = []
    wf.step_progress.connect(lambda _step, msg: messages.append(msg))
    cast(Any, wf)._mediainfo = _mediainfo
    cast(Any, wf)._has_dovi_rpu = lambda _path: True
    cast(Any, wf)._read_static_hdr_metadata = lambda _path: StaticHdrMetadata(
        master_display="G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(10000000,50)",
        max_cll="1000,400",
    )
    with patch("core.workflows.merge_dovi.shutil.which", lambda _cmd: "/bin/tool"):
        return wf._step_validate(film1, film2, profile), messages


def test_validate_disabled_profile_keeps_film1_dovi(tmp_path: Path) -> None:
    result, messages = _validate_dv_film1(tmp_path, DoviProfile.DISABLED)

    assert result.flags.has_dovi is False
    assert result.flags.has_hdr10plus is True
    assert result.film1_has_dovi is True
    assert "Film 1 — Dolby Vision existant conservé." in messages


def test_validate_dovi_injection_warns_film1_rpu_replaced(tmp_path: Path) -> None:
    result, messages = _validate_dv_film1(tmp_path, DoviProfile.P8_1)

    assert result.flags.has_dovi is True
    assert result.film1_has_dovi is True
    assert any("son RPU sera remplacé" in m for m in messages)


def test_validate_detects_film1_rpu_without_container_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MKV dont le RPU est in-band sans dvcC : mediainfo ne voit rien, repli dovi_tool."""
    film1 = tmp_path / "film1.mkv"
    film2 = tmp_path / "film2.mkv"
    film1.write_bytes(b"film1")
    film2.write_bytes(b"film2")
    monkeypatch.setattr("core.workflows.merge_dovi.shutil.which", lambda _cmd: "/bin/tool")
    wf = MergeDoviWorkflow()

    def _mediainfo(path: Path, query: str) -> str:
        if query == "Video;%Format%":
            return "HEVC"
        if query == "Video;%HDR_Format%":
            return "SMPTE ST 2094 App 4" if path == film2 else "SMPTE ST 2086"
        if query == "Video;%transfer_characteristics%":
            return "PQ"
        return ""

    cast(Any, wf)._mediainfo = _mediainfo
    cast(Any, wf)._has_dovi_rpu = lambda path: path == film1
    cast(Any, wf)._read_static_hdr_metadata = lambda _path: StaticHdrMetadata()

    result = wf._step_validate(film1, film2, DoviProfile.P8_1)

    assert result.flags.has_dovi is False
    assert result.film1_has_dovi is True


def _remux_with_preserved_film1_dovi(tmp_path: Path, wf: MergeDoviWorkflow) -> list[object]:
    film1 = tmp_path / "film1.mkv"
    film1.write_bytes(b"film1")
    paths = _paths(tmp_path, film1)
    paths.film1_final.write_bytes(b"hevc")
    records: list[object] = []

    def _mux(_fh, _f1, p, _vp, d_rec, _c, **_kw):
        records.append(d_rec)
        p.film1_wrapped_video.write_bytes(b"wrapped")

    def _assemble(p, d_rec, **_kw):
        records.append(d_rec)
        p.output.write_bytes(b"out")

    cast(Any, wf)._mux_native_video = _mux
    cast(Any, wf)._assemble_final_mkv = _assemble
    cast(Any, wf)._read_video_track_props = lambda _f: {"pixel_width": 3840, "pixel_height": 2160}

    class _FakeReader:
        def __init__(self, _p): pass
        def tracks(self): return []
        def raw_top_level(self, _id): return []
        def attachment_headers(self): return []
        def segment_title(self): return ""

    with patch("core.workflows.merge_dovi.MatroskaReader", _FakeReader):
        wf._step_remux(
            film1, paths, HDRFlags(has_dovi=False, has_hdr10plus=True),
            preserve_film1_dovi=True,
        )
    return records


def test_step_remux_keeps_film1_dovi_record_from_container(tmp_path: Path) -> None:
    ffprobe_json = (
        '{"streams": [{"side_data_list": [{"side_data_type": "DOVI configuration record", '
        '"dv_profile": 8, "dv_level": 6, "rpu_present_flag": 1, "el_present_flag": 0, '
        '"bl_present_flag": 1, "dv_bl_signal_compatibility_id": 1}]}]}'
    )
    wf = MergeDoviWorkflow()
    with patch.object(
        wf, "_run_probe",
        return_value=subprocess.CompletedProcess([], 0, ffprobe_json, ""),
    ):
        records = _remux_with_preserved_film1_dovi(tmp_path, wf)

    assert len(records) == 2 and records[0] is records[1]
    record = cast(Any, records[0])
    assert (record.profile, record.level, record.bl_signal_compat_id) == (8, 6, 1)
    assert record.el_present is False


def test_step_remux_film1_dovi_falls_back_to_injected_stream_rpu(tmp_path: Path) -> None:
    from core.matroska.editors.dovi import DolbyVisionConfigRecord

    wf = MergeDoviWorkflow()
    sentinel = DolbyVisionConfigRecord(
        profile=8, level=6, rpu_present=True, el_present=False,
        bl_present=True, bl_signal_compat_id=1,
    )
    probed: list[Path] = []
    cast(Any, wf)._probe_dovi_config_record = lambda _path: None

    def _extract_first_rpu(path: Path, rpu: Path) -> bool:
        probed.append(path)
        rpu.write_bytes(b"rpu")
        return True

    cast(Any, wf)._extract_first_rpu = _extract_first_rpu
    cast(Any, wf)._build_dovi_record_from_rpu = lambda _rpu, **_kw: sentinel

    records = _remux_with_preserved_film1_dovi(tmp_path, wf)

    assert records == [sentinel, sentinel]
    assert probed and probed[0].name == "film1_final.hevc"


def test_run_requests_film1_dovi_preservation_without_dovi_injection(tmp_path: Path) -> None:
    film1 = tmp_path / "film1.mkv"
    film2 = tmp_path / "film2.mkv"
    paths = _paths(tmp_path, film1)
    wf = MergeDoviWorkflow()
    remux_kwargs: list[dict] = []

    cast(Any, wf)._step_validate = lambda *_args: ValidationContext(
        flags=HDRFlags(has_dovi=False, has_hdr10plus=True),
        static_film1=StaticHdrMetadata(),
        static_film2=StaticHdrMetadata(),
        film1_has_dovi=True,
    )
    cast(Any, wf)._step_detect_dovi = lambda *_args: None
    cast(Any, wf)._step_framecount = lambda *_args, **_kwargs: FrameCountResult(10, 10, 0)
    cast(Any, wf)._step_check_storage = lambda *_args, **_kwargs: None
    cast(Any, wf)._step_check_metadata = lambda _counts, _paths, flags, *_a, **_k: flags
    for name in (
        "_step_extract_hevc", "_step_extract_metadata", "_step_inject_hdr10plus",
        "_step_cleanup",
    ):
        setattr(wf, name, lambda *_args, **_kwargs: None)
    cast(Any, wf)._step_inject_static_hdr = lambda *_args: False
    cast(Any, wf)._step_verify = lambda *_args, **_kwargs: None
    cast(Any, wf)._step_remux = lambda *_args, **kwargs: remux_kwargs.append(kwargs)

    wf._run(film1, film2, paths, DoviProfile.DISABLED)

    assert remux_kwargs and remux_kwargs[0]["preserve_film1_dovi"] is True


@pytest.mark.parametrize("accepted", [True, False])
def test_verify_override_relaxes_native_mux_frame_count(tmp_path: Path, accepted: bool) -> None:
    """« Oui » explicite au rejet VERIFY : le muxer natif tolère l'écart de comptage."""
    film1 = tmp_path / "film1.mkv"
    film2 = tmp_path / "film2.mkv"
    paths = _paths(tmp_path, film1)
    wf = MergeDoviWorkflow()
    remux_kwargs: list[dict] = []
    flags = HDRFlags(has_dovi=False, has_hdr10plus=True)

    cast(Any, wf)._step_validate = lambda *_args: ValidationContext(
        flags=flags, static_film1=StaticHdrMetadata(), static_film2=StaticHdrMetadata(),
    )
    cast(Any, wf)._step_detect_dovi = lambda *_args: None
    cast(Any, wf)._step_framecount = lambda *_args, **_kwargs: FrameCountResult(48, 48, 0)
    cast(Any, wf)._step_check_storage = lambda *_args, **_kwargs: None
    cast(Any, wf)._step_check_metadata = lambda _counts, _paths, flags, *_a, **_k: flags
    for name in ("_step_extract_hevc", "_step_extract_metadata", "_step_inject_hdr10plus", "_step_cleanup"):
        setattr(wf, name, lambda *_args, **_kwargs: None)
    cast(Any, wf)._step_inject_static_hdr = lambda *_args: False
    final = paths.injection_chain_final(flags, static_hdr_applied=False)
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_bytes(b"hevc")

    def _verify(*_args, **_kwargs):
        raise WorkflowError(WorkflowStep.VERIFY, "Flux final : 46 trames contre 48 pour Film 1")

    cast(Any, wf)._step_verify = _verify
    cast(Any, wf)._step_remux = lambda *_args, **kwargs: remux_kwargs.append(kwargs)
    wf.set_validation_override(lambda *_args: accepted)

    wf._run(film1, film2, paths, DoviProfile.DISABLED)

    if accepted:
        assert remux_kwargs and remux_kwargs[0]["allow_frame_count_mismatch"] is True
    else:
        assert remux_kwargs == []


@pytest.mark.parametrize("hdr_format,transfer,label", [
    (_DV_HDR10, "PQ", "Dolby Vision + HDR10"),
    (_DV_HDR10PLUS, "PQ", "Dolby Vision + HDR10+"),
    ("SMPTE ST 2094 App 4, Version 1", "PQ", "HDR10+"),
    ("", "HLG", "HLG"),
    ("", "BT.709", "SDR"),
    ("", "", "?"),
])
def test_hdr_state_label(hdr_format: str, transfer: str, label: str) -> None:
    assert HdrState.from_mediainfo(hdr_format, transfer).label == label


def test_start_refuses_reserved_destination_before_workspace(tmp_path, monkeypatch):
    from core.output_commit import OutputReservation
    import core.workflows.merge_dovi as merge_mod

    wf = MergeDoviWorkflow()
    film1 = tmp_path / "film1.mkv"
    film1.write_bytes(b"x")
    output = wf.output_path_for(film1, tmp_path / "out", None)
    failures: list[tuple[object, str]] = []
    wf.workflow_failed.connect(lambda step, message: failures.append((step, message)))
    monkeypatch.setattr(merge_mod, "create_process_work_dir", lambda *_a, **_k: pytest.fail("workspace créé"))
    holder = OutputReservation.acquire(output)
    try:
        wf.start(film1, tmp_path / "film2.mkv", tmp_path / "work", tmp_path / "out")
    finally:
        holder.release()
    assert failures and failures[0][0] == WorkflowStep.VALIDATION
    assert "déjà en cours d'écriture" in failures[0][1]


# --- Image de base du RPU de Film 2 face à celle de Film 1 -----------------------------------------------


@pytest.mark.parametrize(("transfer", "sdr", "film1_dovi", "expected"), [
    ("PQ", False, "UNKNOWN", "pq"), ("SMPTE ST 2084", False, "P8_1", "pq"), ("HLG", False, "P8_4", "hlg"),
    ("arib-std-b67", False, "UNKNOWN", "hlg"), ("BT.709", True, "UNKNOWN", "pq"), ("", False, "UNKNOWN", ""),
    ("PQ", False, "P5", "ipt"), ("", False, "P8_4", "hlg"), ("", False, "P7_MEL", "pq"), ("", False, "P8_0", ""),
])
def test_output_base_transfer(transfer: str, sdr: bool, film1_dovi: str, expected: str) -> None:
    from core.dovi_profile_detector import DoviSubProfile
    from core.workflows.merge_dovi import HDRFlags, StaticHdrMetadata, ValidationContext

    context = ValidationContext(HDRFlags(has_dovi=True), StaticHdrMetadata(), StaticHdrMetadata(),
                                film1_needs_sdr_to_hdr10=sdr, film1_transfer=transfer,
                                film1_dovi_profile=getattr(DoviSubProfile, film1_dovi))
    assert context.output_base_transfer == expected


def test_p5_film1_refused_with_encode_conversion_hint(french_messages) -> None:
    from core.dovi_profile_detector import DoviSubProfile
    from core.workflows.merge_dovi import WorkflowError, _check_dovi_base

    for film2_profile in (DoviSubProfile.P8_1, DoviSubProfile.P8_0, DoviSubProfile.UNKNOWN, DoviSubProfile.P5):
        with pytest.raises(WorkflowError, match="Convertissez d'abord Film 1 en HDR10 dans le panneau Encodage"):
            _check_dovi_base(film2_profile, "ipt")


@pytest.mark.parametrize(("sub_profile", "base", "refused"), [
    ("P8_4", "pq", True), ("P8_2", "pq", True), ("P8_1", "hlg", True), ("P7_MEL", "hlg", True),
    ("P5", "hlg", True), ("P8_4", "hlg", False), ("P8_1", "pq", False), ("P7_FEL", "pq", False),
    ("P8_0", "hlg", False), ("UNKNOWN", "pq", False), ("P8_4", "", False),
])
def test_dovi_base_must_match_film1(sub_profile: str, base: str, refused: bool, french_messages) -> None:
    from core.dovi_profile_detector import DoviSubProfile
    from core.workflows.merge_dovi import WorkflowError, WorkflowStep, _check_dovi_base

    profile = getattr(DoviSubProfile, sub_profile)
    if not refused:
        _check_dovi_base(profile, base)
        return
    with pytest.raises(WorkflowError) as error:
        _check_dovi_base(profile, base)
    assert error.value.step is WorkflowStep.DETECT_DOVI
    assert "« Désactivé »" in str(error.value) and profile.label in str(error.value)


def test_record_compat_follows_the_rpu_profile() -> None:
    from core.dovi_profile_detector import DoviSubProfile
    from core.workflows.encode.runtime.dovi_p7_router import P7RoutingDecision
    from core.workflows.merge_dovi import DoviProfile, _record_compat_id

    def routing(sub_profile: DoviSubProfile) -> P7RoutingDecision:
        return P7RoutingDecision(False, sub_profile, None, "")

    assert _record_compat_id(DoviProfile.P8_1, routing(DoviSubProfile.P8_4)) == 4
    assert _record_compat_id(DoviProfile.P8_1, routing(DoviSubProfile.P7_MEL)) == 1
    assert _record_compat_id(DoviProfile.P8_1, None) == 1
    assert _record_compat_id(DoviProfile.P8_0, routing(DoviSubProfile.P8_4)) is None


def test_colour_element_signals_the_written_base_transfer() -> None:
    from core.matroska.ebml import uint_element
    from core.matroska.ids import TRANSFER_CHARACTERISTICS_ID
    from core.workflows.merge_dovi import StaticHdrMetadata, _build_colour_element_from_static_hdr

    from core.matroska.ids import MATRIX_COEFFICIENTS_ID, PRIMARIES_ID
    from core.workflows.merge_dovi import ColourSignal

    static = StaticHdrMetadata(max_cll="1000,400")
    hlg = _build_colour_element_from_static_hdr(static, signal=ColourSignal.for_base("hlg"))
    assert uint_element(TRANSFER_CHARACTERISTICS_ID, 18) in hlg
    assert uint_element(TRANSFER_CHARACTERISTICS_ID, 16) in _build_colour_element_from_static_hdr(static)
    # VUI du flux écrit prioritaire, complété par la base déduite ; SDR BT.709 signalé comme tel.
    vui = ColourSignal.from_ffprobe({"pix_fmt": "yuv420p10le", "color_transfer": "bt709", "color_primaries": "bt709",
                                     "color_space": "bt709", "color_range": "tv"})
    sdr = _build_colour_element_from_static_hdr(static, signal=vui.completed(ColourSignal.for_base("pq")))
    assert uint_element(TRANSFER_CHARACTERISTICS_ID, 1) in sdr and uint_element(PRIMARIES_ID, 1) in sdr
    assert uint_element(MATRIX_COEFFICIENTS_ID, 1) in sdr
    partial = ColourSignal.from_ffprobe({"pix_fmt": "yuv420p10le", "color_transfer": "arib-std-b67,"})
    assert partial.completed(ColourSignal.for_base("pq")) == ColourSignal(9, 9, 18, 1, 10)
    assert ColourSignal.from_ffprobe({}).completed(ColourSignal.for_base("sdr")) == ColourSignal(1, 1, 1, 1, 10)


@pytest.mark.parametrize(("rpu_found", "expected"), [(True, "P5"), (False, "UNKNOWN")])
def test_unsignalled_film1_dovi_profile_read_from_first_frames(tmp_path: Path, rpu_found: bool,
                                                                expected: str) -> None:
    """Film 1 dont MediaInfo ne signale pas le Dolby Vision : profil lu sur le premier RPU des 8 premières
    images (lecture bornée), jamais sur le fichier entier."""
    from core.dovi_profile_detector import DoviSubProfile

    wf = MergeDoviWorkflow()
    calls: list[list[str]] = []

    def probe(cmd, **_kwargs):
        calls.append([str(c) for c in cmd])
        if "-frames:v" in cmd:
            Path(cmd[-1]).write_bytes(b"\x00\x00\x00\x01head")
        elif "extract-rpu" in cmd and rpu_found:
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"rpu")
        return subprocess.CompletedProcess(cmd, 0, "Summary:\n  Frames: 1\n  Profile: 5\n", "")

    cast(Any, wf)._run_probe = probe
    film1 = tmp_path / "film1.mkv"
    film1.write_bytes(b"")
    assert wf._film1_dovi_profile(film1, signalled=False) == getattr(DoviSubProfile, expected)
    assert all(str(film1) not in call or "-frames:v" in call for call in calls)
