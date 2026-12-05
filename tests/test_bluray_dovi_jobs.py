from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.logging import Logger
from core.bluray_dovi import BluRayDolbyVision
from core.config import AppConfig
from core.inspector import FileInfo
from core.jobs.options import CommonOptions
from core.jobs.remux_config import build_remux_config
from core.workflows.remux_bluray_dovi import bluray_dovi_video_positions
from core.workflows.remux_models import SourceInput, TrackEntry


@pytest.mark.parametrize(
    "order,edit,expected,p7",
    [
        ([0, 4], {"time_shift_ms": 250, "title": "Original EL"}, [0, 4], ()),
        ([4], {"time_shift_ms": 250}, [4], ()),
        ([0], {}, [0], ()),
        ([0], {"bluray_base_only": False}, [0], (0,)),
        (None, {}, [0], (0,)),
        (None, {"title": "Original EL"}, [0], (0,)),
        (None, {"time_shift_ms": 250}, [0, 4], ()),
        (None, {"enabled": False, "time_shift_ms": 250}, [0], (0,)),
    ],
)
def test_bluray_remux_job_preserves_physical_el(tmp_path, monkeypatch, order, edit, expected, p7):
    path = tmp_path / "00800.mpls"
    pair = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    info = FileInfo(path, "mpegts", 1, None, None, bluray_dolby_vision=pair)
    base = TrackEntry(0, "video", "HEVC", "", "", "", file_id="src0", bluray_dolby_vision=pair)
    el = TrackEntry(4, "video", "HEVC", "", "", "", file_id="src0", enabled=False)
    tracks = [base, el]
    source = SourceInput(path, 0, tracks)
    monkeypatch.setattr("core.jobs.remux_config.inspect_sources", lambda *a, **k: ([source], [info], tracks[:]))

    def selector(index):
        return {"source": 0, "type": "video", "id": index}

    job = {"kind": "exact-job", "sources": [{"path": str(path)}], "output": str(tmp_path / "out.mkv")}
    if order is not None:
        job["track_order"] = [{"selector": selector(index)} for index in order]
    if edit:
        target = 0 if "bluray_base_only" in edit else 4
        job["tracks"] = [{"selector": selector(target), **edit}]

    config = build_remux_config(job, AppConfig(), CommonOptions(), Logger())
    assert [index for _, index, _ in config.track_order] == expected
    assert bluray_dovi_video_positions(config) == p7
    if 4 in expected:
        resolved_el = next(t for t in config.sources[0].tracks if t.mkv_tid == 4)
        assert resolved_el.time_shift_ms == edit.get("time_shift_ms", 0)
        assert resolved_el.title == edit.get("title", "")


@pytest.mark.parametrize("layer,index", [("bl", 0), ("el", 4), ("rpu", 4)])
def test_split_bluray_extraction_uses_physical_stream(tmp_path, monkeypatch, layer, index):
    from core.jobs import extract
    from core.pipeline_command import command_stages

    path = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    monkeypatch.setattr("core.bluray.title_for_playlist",
                        lambda _: SimpleNamespace(playlist_id=800, disc_root=tmp_path))
    pair = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    info = FileInfo(path, "mpegts", 1, None, None, bluray_dolby_vision=pair)
    info.video_tracks = [SimpleNamespace(index=0, codec="hevc", dovi_profile=None)]
    plan = extract.plan_track(info, 0, layer=layer)
    assert plan.stream_index == 0
    assert plan.physical_layer_index == index
    tools = extract.ExtractTools("ffmpeg", "dovi_tool")
    if layer != "rpu":
        extract.required_tools([plan], extract.ExtractTools("sh", "missing-dovi-tool-test"))
    output = tmp_path / plan.default_name

    def run(command, label):
        stages = command_stages(command)
        decode = stages[0]
        assert decode[decode.index("-map") + 1] == f"0:{index}"
        assert decode[decode.index("-playlist") + 1] == "800"
        assert label == f"extract-{layer}"
        if layer == "rpu":
            assert decode[-1] == "-"
            assert stages[1][1:4] == ["extract-rpu", "-", "-o"]
        else:
            assert len(stages) == 1
        Path(stages[-1][-1]).write_bytes(b"extracted layer")

    extract.extract(info, plan, output, tools=tools, run=run)
    assert output.read_bytes() == b"extracted layer"


@pytest.mark.parametrize("layer", ["el", "rpu"])
def test_remux_panel_extracts_from_logical_bluray_track(qt_app, tmp_path, monkeypatch, layer):
    from PySide6.QtWidgets import QFileDialog

    from core.output_commit import ExistingPolicy
    from ui.panels.remux_panel import panel as panel_module
    from ui.panels.remux_panel.panel import RemuxPanel

    path = tmp_path / "00800.mpls"
    pair = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    info = FileInfo(path, "mpegts", 1, None, None, bluray_dolby_vision=pair)
    info.video_tracks = [SimpleNamespace(index=0, codec="hevc", dovi_profile=7, dovi_el_type="FEL")]
    entry = SimpleNamespace(file_id="src0", mkv_tid=0)
    output = tmp_path / f"output.{layer}"
    targets = []
    panel = SimpleNamespace(
        _find_source=lambda _: SimpleNamespace(path=path, info=info),
        _can_start_auxiliary_operation=lambda: True,
        _start_extraction=lambda *args: targets.append(args),
    )
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(output), ""))
    monkeypatch.setattr(panel_module, "confirm_output", lambda *a: ExistingPolicy.from_force(False))

    assert layer in dict(RemuxPanel._extract_layers_for(panel, entry))
    RemuxPanel._on_extract_track(panel, entry, layer)
    (source, plan, actual_output, _, _), = targets
    assert source.info is info
    assert plan.layer == layer
    assert plan.physical_layer_index == pair.enhancement_index
    assert actual_output == output
