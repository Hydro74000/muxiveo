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


def _bluray_hdr_info(tmp_path):
    from core.inspector import HDRType, VideoTrack

    path = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    pair = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    track = VideoTrack(
        index=0, codec="hevc", codec_long="hevc", width=3840, height=2160, frame_rate="24000/1001", bit_depth=10,
        color_space="yuv420p10le", color_primaries="bt2020", color_transfer="smpte2084", color_matrix="bt2020nc",
        hdr_type=HDRType.DOLBY_VISION, dovi_profile=7, raw={},
    )
    info = FileInfo(path, "mpegts", 10.0, 1, None, video_tracks=[track], hdr_type=HDRType.DOLBY_VISION,
                    bluray_dolby_vision=pair)
    return info, pair


def test_hdr_inspection_reads_the_rpu_on_the_enhancement_stream(tmp_path):
    from core.hdr_inspection.inspector import DynamicInspector
    from core.hdr_inspection.snapshot import build_snapshot, separate_layers

    info, pair = _bluray_hdr_info(tmp_path)
    snapshot = build_snapshot(info, 0)
    assert snapshot.dovi is not None and snapshot.dovi.el and separate_layers(snapshot)
    inspector = DynamicInspector(ffmpeg_bin="ffmpeg", dovi_tool_bin="dovi_tool", hdr10plus_bin="hdr10plus_tool",
                                 run_cmd=lambda *_a, **_k: None, work_dir=tmp_path)
    streams = []

    def dovi(_path, stream_index, _start, _span):
        streams.append(stream_index)
        raise RuntimeError("arrêt du test")

    inspector._dovi = dovi  # type: ignore[method-assign]
    inspector.analyze(info, 0)
    assert streams == [pair.enhancement_index]


def test_fel_analyzer_refuses_separate_bluray_layers(tmp_path):
    from cli.logging import Logger
    from core.hdr_inspection.snapshot import SEPARATE_LAYERS_FEL, build_snapshot
    from core.jobs.errors import JobError
    from core.service.ops import hdr

    info, _pair = _bluray_hdr_info(tmp_path)
    report = SimpleNamespace(snapshot=build_snapshot(info, 0), dovi=SimpleNamespace(el_type="FEL"))
    from core.i18n import translate_text

    with pytest.raises(JobError) as raised:
        hdr.fel_analysis(AppConfig(), report, interval_s=60, survival=None, ffmpeg="ffmpeg", threads=1,  # type: ignore[arg-type]
                         logger=Logger())
    assert str(raised.value) == translate_text(SEPARATE_LAYERS_FEL)


@pytest.mark.parametrize("container", [False, True])
def test_logical_bluray_video_is_extracted_as_rebuilt_p7(tmp_path, monkeypatch, container):
    from core import bluray_dovi
    from core.jobs import extract

    path = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    pair = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    info = FileInfo(path, "mpegts", 1, None, None, bluray_dolby_vision=pair)
    info.video_tracks = [SimpleNamespace(index=0, codec="hevc", dovi_profile=7, language=None)]
    plan = extract.plan_track(info, 0, container=container)
    assert plan.bluray_layers == pair and "P7" in plan.label
    with pytest.raises(extract.JobError, match="introuvable"):
        extract.required_tools([plan], extract.ExtractTools("sh", "missing-dovi-tool-test", ffprobe="sh"))
    work_root = tmp_path / "work"
    prepared = []

    def prepare(source, layers, work_dir, **kwargs):
        prepared.append((source, layers, work_dir.parent.parent == work_root))
        work_dir.mkdir()
        (work_dir / "p7.mkv").write_bytes(b"p7")
        return work_dir / "p7.mkv"

    monkeypatch.setattr(bluray_dovi, "prepare_bluray_dolby_vision", prepare)
    commands = []

    def run(command, label):
        commands.append((command, label))
        Path(command[-1]).write_bytes(Path(command[command.index("-i") + 1]).read_bytes())

    output = tmp_path / ("video.mkv" if container else "video.hevc")
    extract.extract(info, plan, output, tools=extract.ExtractTools("ffmpeg", "dovi_tool"), run=run,
                    work_root=work_root)
    assert output.read_bytes() == b"p7"
    assert prepared == [(path, pair, True)]
    assert [label for _command, label in commands] == ([] if container else ["extract-p7"])
    assert not [entry for entry in work_root.iterdir() if entry.is_dir()]  # dossier process supprimé
    assert extract.plan_track(info, 0, layer="bl").bluray_layers is None


def test_cross_volume_p7_move_stops_when_cancelled(tmp_path, monkeypatch):
    from core.jobs import extract
    from core.runner import TaskCancelledError

    source, target = tmp_path / "p7.mkv", tmp_path / "out.mkv.partial"
    source.write_bytes(b"p7" * 1024)

    def other_volume(self, _target):
        raise OSError(18, "Invalid cross-device link")

    monkeypatch.setattr(Path, "replace", other_volume)
    with pytest.raises(TaskCancelledError):
        extract._move_cancellable(source, target, lambda: True)
    assert source.exists()
    extract._move_cancellable(source, target, lambda: False)
    assert target.read_bytes() == b"p7" * 1024 and not source.exists()


@pytest.mark.parametrize("note", ["", "Dolby Vision Blu-ray : playlist de plusieurs segments, reconstitution P7 non "
                                      "prise en charge ; BL et EL laissées en pistes séparées."])
def test_exact_job_asking_for_p7_is_refused_when_the_pair_is_unavailable(tmp_path, monkeypatch, note):
    from core.jobs.errors import JobError

    path = tmp_path / "00800.mpls"
    info = FileInfo(path, "mpegts", 1, None, None, bluray_dolby_vision_note=note)
    base = TrackEntry(0, "video", "HEVC", "", "", "", file_id="src0")
    el = TrackEntry(4, "video", "HEVC", "", "", "", file_id="src0")
    source = SourceInput(path, 0, [base, el])
    monkeypatch.setattr("core.jobs.remux_config.inspect_sources", lambda *a, **k: ([source], [info], [base, el]))
    job = {"kind": "exact-job", "sources": [{"path": str(path)}], "output": str(tmp_path / "out.mkv"),
           "track_order": [{"selector": {"source": 0, "type": "video", "id": 0}}],
           "tracks": [{"selector": {"source": 0, "type": "video", "id": 0}, "bluray_base_only": False}]}
    with pytest.raises(JobError, match="P7 demandée mais indisponible") as raised:
        build_remux_config(job, AppConfig(), CommonOptions(), Logger())
    assert (note or "aucune couche") in str(raised.value)
    # Vidéo non écrite (job audio seul) : aucune exigence sur sa couche d'amélioration.
    audio = TrackEntry(2, "audio", "DTS", "", "", "", file_id="src0")
    source = SourceInput(path, 0, [base, el, audio])
    monkeypatch.setattr("core.jobs.remux_config.inspect_sources",
                        lambda *a, **k: ([source], [info], [base, el, audio]))
    job["track_order"] = [{"selector": {"source": 0, "type": "audio", "id": 2}}]
    config = build_remux_config(job, AppConfig(), CommonOptions(), Logger())
    assert [stream for _, stream, _ in config.track_order] == [2]
