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
    monkeypatch.setattr(remux_bluray_dovi, "layers_timeline", lambda *_a, **_k: (0.0, 0.0))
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


@pytest.mark.parametrize("starts,retained,expected", [
    ((4200.5, 4199.0), [2], (1.5, 0.0)),    # audio retenu le plus ancien : son origine, vidéo à 1,5 s
    ((4199.0, 4199.6), [2], (0.0, 0.6)),    # vidéo la plus ancienne : elle part de zéro, audio retardé
    ((4199.0, 4199.6), [], (0.0, 0.0)),     # vidéo seule de la playlist
    ((4200.5, 4199.0), None, (1.5, 0.0)),   # encodage : origine du conteneur
])
def test_layers_timeline_shares_the_origin_of_the_retained_streams(monkeypatch, starts, retained, expected):
    from core.workflows import remux_sync_rewrite

    video, audio = starts
    monkeypatch.setattr(remux_sync_rewrite, "probe_origin_payload", lambda *_a, **_k: {
        "format": {"start_time": str(min(video, audio)), "format_name": "mpegts"},
        "streams": [{"index": 0, "start_time": str(video)}, {"index": 4, "start_time": str(video)},
                    {"index": 2, "start_time": str(audio)}],
    })
    timeline = bluray_dovi.layers_timeline(Path("00800.mpls"), PAIR, "ffprobe", retained_streams=retained,
                                           cancelled=None)
    assert timeline == pytest.approx(expected)


def test_layers_are_demuxed_on_the_ffmpeg_timeline_at_their_start(tmp_path, monkeypatch):
    monkeypatch.setattr(bluray_dovi, "title_for_playlist", lambda _path: SimpleNamespace(segments=()))

    class StopAfterCommand(Exception):
        pass

    def run(command, label):
        # Sans -copyts : sauts de jonction des clips corrigés par FFmpeg, comme pour les autres pistes.
        assert "-copyts" not in command
        assert command[command.index("-itsoffset") + 1] == "1.500000000"
        assert command.index("-itsoffset") < command.index("-i") < command.index("-map")
        raise StopAfterCommand

    with pytest.raises(StopAfterCommand):
        bluray_dovi.prepare_bluray_dolby_vision(
            tmp_path / "00800.mpls", PAIR, tmp_path / "work", ffmpeg="ffmpeg", dovi_tool="dovi_tool", run=run,
            cancelled=None, start_s=1.5,
        )


@pytest.mark.parametrize("native", [False, True])
def test_remux_delays_playlist_tracks_when_the_p7_video_starts_first(tmp_path, monkeypatch, native):
    source = tmp_path / "00800.mpls"
    source.touch()
    base = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    audio = TrackEntry(2, "audio", "DTS", "", "", "")
    config = RemuxConfig([SourceInput(source, 0, [base, audio])], tmp_path / "out.mkv",
                         [(0, 0, base.entry_id), (0, 2, audio.entry_id)])
    artifact = tmp_path / "p7.mkv"
    retained = []

    def timeline(_source, _pair, _ffprobe, *, retained_streams, cancelled):
        retained.append(retained_streams)
        return 0.0, 0.6

    monkeypatch.setattr(remux_bluray_dovi, "layers_timeline", timeline)
    prepare = Mock(return_value=artifact)
    monkeypatch.setattr(remux_bluray_dovi, "prepare_bluray_dolby_vision", prepare)
    result = remux_bluray_dovi.prepare_remux_bluray_dovi(
        config, tmp_path, ffmpeg="ffmpeg", ffprobe="ffprobe", dovi_tool="dovi_tool", run=Mock(),
        cancelled=lambda: False, native=native,
    )
    assert retained == [[2]]  # origine prise sur les seules pistes lues avec la P7
    assert prepare.call_args.kwargs["start_s"] == 0.0
    if native:
        assert result.canonical_input_offsets == {source: 0.6} and result.input_timestamp_offsets == {}
    else:
        assert result.input_timestamp_offsets == {source: 0.6, artifact: 0.0}
        assert result.canonical_input_offsets == {}


def _m2ts(path, pids):
    packets = bytearray()
    for pid in pids:
        packet = bytearray(192)
        packet[4], packet[5], packet[6] = 0x47, (pid >> 8) & 0x1F, pid & 0xFF
        packets += packet
    path.write_bytes(bytes(packets))
    return path


def _clpi(path, pid, points):
    """CLPI réduit à son EP_map : (rang k → instant k × 2²⁰ / 90 kHz, numéro de paquet)."""
    coarse = bytearray()
    fine = bytearray()
    for rank, (k, spn) in enumerate(points):
        pts = k * 2**20
        coarse += ((rank << 14) | ((pts >> 19) & 0x3FFF)).to_bytes(4, "big") + (spn & ~0x1FFFF).to_bytes(4, "big")
        fine += ((((pts >> 9) & 0x7FF) << 17) | (spn & 0x1FFFF)).to_bytes(4, "big")
    table = (4 + len(coarse)).to_bytes(4, "big") + coarse + fine
    ep_map = bytes([0, 1]) + pid.to_bytes(2, "big") + ((len(points) << 18) | len(points)).to_bytes(6, "big") + \
        (14).to_bytes(4, "big") + table
    cpi = (len(ep_map) + 2).to_bytes(4, "big") + bytes([0, 1]) + ep_map
    path.write_bytes(b"HDMV0300" + bytes(8) + (40).to_bytes(4, "big") + bytes(20) + cpi)
    return path


def _segment(clip, start, end):
    return SimpleNamespace(path=clip, clip_id=clip.stem, in_time_s=start, out_time_s=end)


def test_layer_size_counts_every_played_segment_from_the_ep_map(tmp_path):
    (tmp_path / "STREAM").mkdir()
    (tmp_path / "CLIPINF").mkdir()
    # Sans EP_map : clip entier par segment, chaque passage d'un clip rejoué compté.
    mixed = _m2ts(tmp_path / "STREAM" / "00001.m2ts", [PAIR.base_pid, 0x1100] * 4096)
    title = SimpleNamespace(segments=(_segment(mixed, 0, 10), _segment(mixed, 0, 10)))
    assert bluray_dovi.estimated_layer_bytes(title, PAIR) == mixed.stat().st_size
    # Débit variable : première moitié du clip faite des couches. EP_map : instants 0, 11,65 et 23,3 s aux
    # paquets 0, 4096 et 8192 ; segment sur la première moitié, toute en BL.
    clip = _m2ts(tmp_path / "STREAM" / "00002.m2ts", [PAIR.base_pid] * 4096 + [0x1100] * 4096)
    clpi = _clpi(tmp_path / "CLIPINF" / "00002.clpi", PAIR.base_pid, [(0, 0), (1, 4096), (2, 8192)])
    assert bluray_dovi.clip_entry_points(clpi, PAIR.base_pid) == [
        (0.0, 0), pytest.approx((2**20 / 90000, 4096)), pytest.approx((2**21 / 90000, 8192))]
    title = SimpleNamespace(segments=(_segment(clip, 0, 2**20 / 90000),))
    assert bluray_dovi.estimated_layer_bytes(title, PAIR) == clip.stat().st_size // 2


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
    assert commands[0].count("-copyinkf") == 2  # aucune image d'une couche découpée perdue à la conversion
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


def test_native_preview_canonicalizes_the_playlist_without_the_base_layer(tmp_path):
    from core.workflows.remux import RemuxWorkflow

    source = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    source.parent.mkdir(parents=True)
    source.touch()
    base = TrackEntry(0, "video", "HEVC", "", "", "", bluray_dolby_vision=PAIR)
    audio = TrackEntry(2, "audio", "DTS", "", "", "")
    config = RemuxConfig([SourceInput(source, 0, [base, audio])], tmp_path / "out.mkv",
                         [(0, 0, base.entry_id), (0, 2, audio.entry_id)], mux_backend="auto")
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe")
    execution = workflow.execution_preview(config)
    assert execution["selected_backend"] == "native"
    (canonicalization,) = execution["preparation_commands"]
    maps = [canonicalization[index + 1] for index, arg in enumerate(canonicalization) if arg == "-map"]
    assert maps == ["0:2"]  # BL lue dans la P7 préparée, jamais recopiée de la playlist
    assert execution["bluray_dovi_video_positions"] == [0]
