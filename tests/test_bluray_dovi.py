from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import bluray_dovi
from core.bluray_dovi import BluRayDolbyVision
from core.dovi_profile_detector import DoviProfileDetector
from core.workflows import remux_bluray_dovi
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry


PAIR = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")


def _video(index, pid, *, width=3840, height=2160):
    return {
        "index": index, "id": hex(pid), "codec_type": "video", "codec_name": "hevc",
        "width": width, "height": height, "color_transfer": "smpte2084",
        "time_base": "1/90000", "start_pts": 378000, "r_frame_rate": "24000/1001",
    }


@pytest.mark.parametrize("secondary_declared,group,expected", [
    (False, [], True),
    (True, [], False),
    (True, [(PAIR.base_pid, PAIR.enhancement_pid)], True),
])
def test_identifies_blu_ray_pair_with_rpu_and_stream_evidence(monkeypatch, secondary_declared, group, expected):
    declared = [SimpleNamespace(kind="video", pid=PAIR.base_pid)]
    if secondary_declared:
        declared.append(SimpleNamespace(kind="secondary_video", pid=PAIR.enhancement_pid))
    monkeypatch.setattr(bluray_dovi, "title_for_playlist", lambda _path: SimpleNamespace(streams=declared))
    monkeypatch.setattr(bluray_dovi, "_dolby_vision_groups", lambda *_args: group)
    detector = Mock(spec=DoviProfileDetector)
    detector.detect_from_dovi_tool.return_value = SimpleNamespace(profile=7, el_type="FEL")
    streams = [_video(0, PAIR.base_pid), _video(4, PAIR.enhancement_pid, width=1920, height=1080)]
    result = bluray_dovi.detect_bluray_dolby_vision(Path("00800.mpls"), streams, detector)
    assert result == (PAIR if expected else None)
    assert detector.detect_from_dovi_tool.call_count == int(expected)
    if expected:
        assert detector.detect_from_dovi_tool.call_args.kwargs["stream_index"] == 4


def test_remux_routes_a_shared_p7_artifact_only_for_selected_logical_video(tmp_path, monkeypatch):
    source = tmp_path / "00800.mpls"
    source.touch()
    base = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    alternate = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    audio = TrackEntry(2, "audio", "DTS", "", "", "")
    config = RemuxConfig(
        [SourceInput(source, 0, [base, alternate, audio])], tmp_path / "output.mkv",
        [(0, 0, base.entry_id), (0, 2, audio.entry_id), (0, 0, alternate.entry_id)],
    )
    artifact = tmp_path / "p7.mkv"
    prepare = Mock(return_value=artifact)
    monkeypatch.setattr(remux_bluray_dovi, "prepare_bluray_dolby_vision", prepare)
    kwargs = {"ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "dovi_tool": "dovi_tool",
              "run": Mock(), "cancelled": lambda: False, "native": True}
    assert remux_bluray_dovi.bluray_dovi_video_positions(config) == (0, 1)
    result = remux_bluray_dovi.prepare_remux_bluray_dovi(config, tmp_path, **kwargs)
    assert result.track_order == [(1, 0, base.entry_id), (0, 2, audio.entry_id), (2, 0, alternate.entry_id)]
    assert result.sources[0].path == source
    assert result.sources[1].path == result.sources[2].path == artifact
    prepare.assert_called_once()
    base.bluray_base_only = alternate.bluray_base_only = True
    assert remux_bluray_dovi.bluray_dovi_video_positions(config) == ()


@pytest.mark.parametrize("has_stream_group", [False, True])
def test_unsignalled_pair_needs_an_rpu_read_in_the_el(monkeypatch, has_stream_group):
    declared = [SimpleNamespace(kind="video", pid=PAIR.base_pid)]
    monkeypatch.setattr(bluray_dovi, "title_for_playlist", lambda _path: SimpleNamespace(streams=declared))
    monkeypatch.setattr(bluray_dovi, "_dolby_vision_groups",
                        lambda *_args: [(PAIR.base_pid, PAIR.enhancement_pid)] if has_stream_group else [])
    detector = Mock(spec=DoviProfileDetector)
    detector.detect_from_dovi_tool.return_value = SimpleNamespace(profile=None, el_type=None, raw_source="none")
    pair = bluray_dovi.detect_bluray_dolby_vision(
        Path("00800.mpls"), [_video(0, PAIR.base_pid), _video(4, PAIR.enhancement_pid)], detector,
    )
    assert pair == (replace(PAIR, el_type=None) if has_stream_group else None)


@pytest.mark.parametrize("source_timestamps", [False, True])
def test_layers_keep_their_place_on_the_playlist_timeline(tmp_path, monkeypatch, source_timestamps):
    from core.workflows import remux_sync_rewrite
    from core.workflows.common import audio_timestamps

    source = tmp_path / "00800.mpls"
    monkeypatch.setattr(bluray_dovi, "title_for_playlist", lambda _path: SimpleNamespace(segments=()))
    monkeypatch.setattr(audio_timestamps, "probe_timestamp_payload",
                        lambda *_args, **_kwargs: {"format": {"start_time": "4199"}})
    monkeypatch.setattr(remux_sync_rewrite, "probe_origin_payload", lambda *_a, **_k: {
        "format": {"start_time": "4199", "format_name": "mpegts"},
        "streams": [{"index": 0, "start_time": "4200.5"}, {"index": 4, "start_time": "4200.5"},
                    {"index": 2, "start_time": "4199"}],
    })

    class StopAfterCommand(Exception):
        pass

    def run(command, label):
        offset = command[command.index("-itsoffset") + 1]
        if source_timestamps:
            # Producteurs du muxage natif : horodatages bruts rebasés sur l'origine de la playlist.
            assert offset == "-4199.000000000"
            assert command.index("-copyts") < command.index("-i") < command.index("-map")
        else:
            # Chronologie de FFmpeg (sauts de jonction corrigés) : départ des couches rétabli.
            assert offset == "1.500000000"
            assert "-copyts" not in command
        raise StopAfterCommand

    with pytest.raises(StopAfterCommand):
        bluray_dovi.prepare_bluray_dolby_vision(
            source, PAIR, tmp_path / "work", ffmpeg="ffmpeg", dovi_tool="dovi_tool", run=run, cancelled=None,
            source_timestamps=source_timestamps,
        )


def _m2ts(path, pids):
    packets = bytearray()
    for pid in pids:
        packet = bytearray(192)
        packet[4], packet[5], packet[6] = 0x47, (pid >> 8) & 0x1F, pid & 0xFF
        packets += packet
    path.write_bytes(bytes(packets))
    return path


def _clpi(path, duration_s):
    sequence = bytes(4) + bytes([0, 1]) + bytes(4) + bytes([1, 0]) + bytes(6) + bytes(4) + \
        round(duration_s * 45000).to_bytes(4, "big")
    path.write_bytes(b"HDMV0300" + (40).to_bytes(4, "big") + bytes(28) + sequence)
    return path


def _segment(clip, start, end):
    return SimpleNamespace(path=clip, clip_id=clip.stem, in_time_s=start, out_time_s=end)


def test_clip_duration_is_read_from_its_clpi(tmp_path):
    assert bluray_dovi.clip_duration_s(_clpi(tmp_path / "00001.clpi", 7863.856)) == pytest.approx(7863.856)
    assert bluray_dovi.clip_duration_s(tmp_path / "missing.clpi") is None


def test_layer_size_counts_every_played_segment(tmp_path):
    (tmp_path / "STREAM").mkdir()
    (tmp_path / "CLIPINF").mkdir()
    clip = _m2ts(tmp_path / "STREAM" / "00001.m2ts", [PAIR.base_pid, PAIR.enhancement_pid, 0x1100, 0x1200] * 64)
    pids = {PAIR.base_pid, PAIR.enhancement_pid}
    size = clip.stat().st_size
    # Clip rejoué : réécrit à chaque passage (sans CLPI : clip entier par segment).
    title = SimpleNamespace(segments=(_segment(clip, 0, 46), _segment(clip, 0, 46)))
    assert bluray_dovi.estimated_layer_bytes(title, pids) == size
    # Part jouée d'après la durée du clip lue dans son CLPI.
    _clpi(tmp_path / "CLIPINF" / "00001.clpi", 40)
    title = SimpleNamespace(segments=(_segment(clip, 4199, 4209),))
    assert bluray_dovi.estimated_layer_bytes(title, pids) == size // 8


def test_insufficient_space_stops_before_demuxing_the_layers(tmp_path, monkeypatch):
    clip = _m2ts(tmp_path / "00001.m2ts", [PAIR.base_pid] * 32)
    monkeypatch.setattr(bluray_dovi, "title_for_playlist",
                        lambda _path: SimpleNamespace(segments=(_segment(clip, 0, 10),)))
    monkeypatch.setattr(bluray_dovi, "disk_usage", lambda _path: SimpleNamespace(free=clip.stat().st_size - 1))
    run = Mock()
    with pytest.raises(RuntimeError, match="Espace de travail insuffisant"):
        bluray_dovi.prepare_bluray_dolby_vision(
            tmp_path / "00800.mpls", PAIR, tmp_path / "work", ffmpeg="ffmpeg", dovi_tool="dovi_tool",
            run=run, cancelled=None,
        )
    run.assert_not_called()


def _nals(*types):
    return b"".join((2).to_bytes(4, "big") + bytes([nal_type << 1, 1]) for nal_type in types)


_SPS = b"\x42\x01\xaa"
_HVCC = bytes([1]) + bytes(20) + bytes([0x03, 1, 33]) + (1).to_bytes(2, "big") + (3).to_bytes(2, "big") + _SPS


@pytest.mark.parametrize("base_ms,enhancement_types,message,parameter_sets", [
    # Images clés de l'EL ailleurs que celles de la BL (POC différents) : seuls instant et RPU comptent.
    ((0, 42), [(19, 32, 33, 34, 62), (1, 62)], None, False),
    ((0, 42), [(1, 62), (1, 62)], None, True),   # extrait en milieu de GOP de l'EL
    ((0, 42), [(19, 62), (1,)], "sans RPU Dolby Vision à l'image 2", False),
    ((0, 41), [(19, 62), (1, 62)], "désalignées à l'image 2", False),
])
def test_layers_are_paired_by_instant_and_rpu(tmp_path, monkeypatch, base_ms, enhancement_types, message,
                                              parameter_sets):
    from core.matroska import reader
    from core.matroska.hevc import payload_rewriter

    timed, timed_enhancement = tmp_path / "base.mkv", tmp_path / "enhancement.mkv"
    timed.write_bytes(b"bl")
    timed_enhancement.write_bytes(b"el")

    def block(ms, payload=b""):
        return SimpleNamespace(timestamp_ns=None, timestamp_ms=ms, payload=payload)

    blocks = {
        timed: [block(ms) for ms in base_ms],
        timed_enhancement: [block(ms, _nals(*types)) for ms, types in zip((0, 42), enhancement_types)],
    }
    monkeypatch.setattr(reader, "MatroskaReader", lambda path: SimpleNamespace(
        tracks=lambda: [SimpleNamespace(codec_private=_HVCC)],
        blocks=lambda **_k: iter(blocks[path]),
    ))
    rewrite = Mock(side_effect=lambda **kw: kw["output"].write_bytes(b"p7"))
    monkeypatch.setattr(payload_rewriter.MatroskaHevcPayloadRewriter, "rewrite", lambda _self, **kw: rewrite(**kw))
    commands, muxed_enhancement = [], []

    def run(command, _label):
        commands.append(command)
        if command[:2] == ["dovi_tool", "mux"]:
            muxed_enhancement.append(Path(command[command.index("--el") + 1]).read_bytes())
        for output in (Path(arg) for arg in command if arg.endswith(".hevc")):
            if output.parent == tmp_path and not output.exists():
                output.write_bytes(b"x")

    kwargs = {"ffmpeg": "ffmpeg", "dovi_tool": "dovi_tool", "run": run, "cancelled": None, "name": "00800.mpls"}
    if message:
        with pytest.raises(RuntimeError, match=message):
            bluray_dovi.combine_dolby_vision_layers(timed, timed_enhancement, PAIR, tmp_path, **kwargs)
        assert not commands
        return
    output = bluray_dovi.combine_dolby_vision_layers(timed, timed_enhancement, PAIR, tmp_path, **kwargs)
    assert output.read_bytes() == b"p7"
    assert commands[-1][:2] == ["dovi_tool", "mux"]
    assert muxed_enhancement == [b"\x00\x00\x00\x01" + _SPS + b"x" if parameter_sets else b"x"]
    record = rewrite.call_args.kwargs["dovi_record"]
    assert (record.profile, record.el_present, record.bl_signal_compat_id) == (7, True, 6)
    assert not timed.exists() and not timed_enhancement.exists()


def test_p7_remux_requires_dovi_tool_but_not_a_known_layer_type(tmp_path):
    from core.workflows.remux import RemuxWorkflow

    source = tmp_path / "00800.mpls"
    source.touch()
    base = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=replace(PAIR, el_type=None))
    audio = TrackEntry(2, "audio", "DTS", "", "", "")
    config = RemuxConfig([SourceInput(source, 0, [base, audio])], tmp_path / "out.mkv",
                         [(0, 0, base.entry_id), (0, 2, audio.entry_id)])
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", dovi_tool_bin="missing-dovi-tool-test")
    plan = workflow.compile_plan(config)
    assert "dovi_tool" in plan.required_tools
    errors = workflow.validate(config, plan=plan)
    assert "Outil requis indisponible : dovi_tool (missing-dovi-tool-test)" in errors
    assert not any("FEL/MEL" in error for error in errors)
    base.bluray_base_only = True
    assert "dovi_tool" not in workflow.compile_plan(config).required_tools


def test_ffmpeg_preview_reads_the_planned_p7_instead_of_the_base_layer(tmp_path):
    from core.workflows.remux import RemuxWorkflow

    source = tmp_path / "00800.mpls"
    source.touch()
    base = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    audio = TrackEntry(2, "audio", "DTS", "", "", "")
    config = RemuxConfig([SourceInput(source, 0, [base, audio])], tmp_path / "out.mkv",
                         [(0, 0, base.entry_id), (0, 2, audio.entry_id)])
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe")
    command = workflow.planned_command(config)
    planned = str(remux_bluray_dovi.PLANNED_WORK_DIR / "bluray-dovi-0" / "p7.mkv")
    assert planned in command
    assert command[command.index("-map") + 1] == "1:0"  # vidéo lue dans la P7 préparée, audio dans la playlist
    assert "dovi_tool mux" in workflow.preview_command(config)
    assert workflow.execution_preview(config).get("command", command) == command
    base.bluray_base_only = True
    assert workflow.planned_command(config) == workflow.build_command(config)
