from __future__ import annotations

import json
import subprocess
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from cli.batch import discover_direct_batch_jobs
from cli.constants import EXIT_VALIDATION
from cli.errors import CliError
from cli.inspection import inspect_sources
from cli.logging import Logger
from cli.options import CommonOptions
from cli.schema import build_cli_json_schema
from core.bluray import (
    BluRayStreamInfo,
    append_ffmpeg_input_args,
    discover_titles,
    ffmpeg_input_args,
    ffprobe_input_args,
    find_disc_root,
    is_bluray_playlist,
    playlist_id_from_path,
    playlist_path_for,
    title_for_playlist,
    validate_bluray_source,
)
from core.inspector import FileInspector
from core.workflows.common.chapters import probe_media_duration_seconds
from core.workflows.encode.backends.models import BackendContext
from core.workflows.encode.backends.nvencc_backend import NvenccEncodeBackend
from core.workflows.encode.domain import EncodeCodecDomainCallbacks
from core.workflows.encode.models import EncodeConfig, VideoEncodeSettings
from core.workflows.encode.runtime.video_preparation import (
    VideoOnlyCommandBuilder,
    VideoOnlyCommandBuilderCallbacks,
)
from core.workflows.remux_command import build_remux_command
from core.workflows.remux_mapping import OffsetInputSpec, append_offset_inputs
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry


def _stn_entry(pid: int) -> bytes:
    return bytes([9, 1, (pid >> 8) & 0xFF, pid & 0xFF, 0, 0, 0, 0, 0, 0])


def _stn_attr(kind: str, language: str, coding_type: int) -> bytes:
    language_bytes = language.encode("ascii")[:3].ljust(3, b"\0")
    if kind == "audio":
        return bytes([5, coding_type, 0x61, *language_bytes])
    if kind == "subtitle":
        return bytes([5, coding_type, *language_bytes, 0])
    return bytes([5, coding_type, 0x81, 0x12, 0, 0])


def _stn_table(streams: list[tuple[str, int, str, int]]) -> bytes:
    kinds = ("video", "audio", "subtitle")
    ordered = [stream for kind in kinds for stream in streams if stream[0] == kind]
    counts = [sum(1 for stream in streams if stream[0] == kind) for kind in kinds]
    payload = bytearray()
    payload.extend(b"\0\0")  # length placeholder
    payload.extend(b"\0\0")
    payload.extend(bytes([counts[0], counts[1], counts[2], 0, 0, 0, 0]))
    payload.extend(b"\0\0\0\0\0")
    for kind, pid, language, coding_type in ordered:
        payload.extend(_stn_entry(pid))
        payload.extend(_stn_attr(kind, language, coding_type))
    payload[:2] = (len(payload) - 4).to_bytes(2, "big")
    return bytes(payload)


def _mpls_bytes(
    items: list[tuple[str, float]],
    *,
    streams: list[tuple[str, int, str, int]] | None = None,
) -> bytes:
    playlist_start = 58
    data = bytearray(playlist_start)
    data[:4] = b"MPLS"
    data[4:8] = b"0200"
    data[8:12] = playlist_start.to_bytes(4, "big")

    section = bytearray()
    section.extend(b"\0\0\0\0")  # playlist section length, unused by parser
    section.extend(b"\0\0")
    section.extend(len(items).to_bytes(2, "big"))
    section.extend(b"\0\0")  # subpath count

    for clip_id, duration_s in items:
        item = bytearray(34 if streams else 22)
        item[2:7] = clip_id.encode("ascii")
        item[7:11] = b"M2TS"
        item[14:18] = (0).to_bytes(4, "big")
        item[18:22] = int(duration_s * 45_000).to_bytes(4, "big")
        if streams:
            item.extend(_stn_table(streams))
        item[0:2] = (len(item) - 2).to_bytes(2, "big")
        section.extend(item)

    section[:4] = (len(section) - 4).to_bytes(4, "big")
    data.extend(section)
    return bytes(data)


def _write_playlist(
    root: Path,
    *,
    playlist_id: int,
    items: list[tuple[str, float]],
    streams: list[tuple[str, int, str, int]] | None = None,
) -> Path:
    playlist = root / "BDMV" / "PLAYLIST" / f"{playlist_id:05d}.mpls"
    playlist.write_bytes(_mpls_bytes(items, streams=streams))
    return playlist


def _make_bluray_tree(
    tmp_path: Path,
    *,
    playlist_id: int = 1,
    items: list[tuple[str, float]] | None = None,
    streams: list[tuple[str, int, str, int]] | None = None,
) -> tuple[Path, Path]:
    root = tmp_path / "disc"
    playlist_dir = root / "BDMV" / "PLAYLIST"
    stream_dir = root / "BDMV" / "STREAM"
    playlist_dir.mkdir(parents=True)
    stream_dir.mkdir(parents=True)
    (root / "BDMV" / "index.bdmv").write_bytes(b"index")
    items = items or [("00001", 10.0), ("00002", 5.5)]
    for index, (clip_id, _duration) in enumerate(items, start=1):
        (stream_dir / f"{clip_id}.m2ts").write_bytes(bytes(index * 7))
    playlist = _write_playlist(root, playlist_id=playlist_id, items=items, streams=streams)
    return root, playlist


def _track(tid: int, track_type: str = "video") -> TrackEntry:
    return TrackEntry(
        mkv_tid=tid,
        track_type=track_type,
        codec="HEVC" if track_type == "video" else "COPY",
        display_info="",
        language="",
        title="",
        file_id="src0",
    )


def test_bluray_path_detection_disc_root_and_playlist_resolution(tmp_path: Path) -> None:
    root, playlist = _make_bluray_tree(tmp_path, playlist_id=12)
    bdmv = root / "BDMV"

    assert playlist_id_from_path(playlist) == 12
    assert playlist_id_from_path(tmp_path / "abc.mpls") is None
    assert is_bluray_playlist(playlist)
    assert not is_bluray_playlist(root / "00012.mpls")
    assert find_disc_root(root) == root
    assert find_disc_root(bdmv) == root
    assert find_disc_root(playlist) == root
    assert playlist_path_for(root, 12) == playlist
    assert playlist_path_for(bdmv, 12) == playlist
    assert playlist_path_for(playlist) == playlist
    assert playlist_path_for(root, 99) is None


def test_bluray_title_parser_segments_size_streams_and_ffmpeg_args(tmp_path: Path) -> None:
    root, playlist = _make_bluray_tree(tmp_path, playlist_id=12)

    title = title_for_playlist(playlist)

    assert title is not None
    assert title.playlist_id == 12
    assert title.duration_s == pytest.approx(15.5)
    assert [segment.path.name for segment in title.segments] == ["00001.m2ts", "00002.m2ts"]
    assert title.size_bytes == 21
    assert discover_titles(root)[0].playlist_path == playlist
    assert ffmpeg_input_args(playlist) == ["-playlist", "12", "-i", f"bluray:{root}"]
    assert ffprobe_input_args(playlist) == ["-playlist", "12", "-i", f"bluray:{root}"]

    normal = tmp_path / "normal.mkv"
    normal.touch()
    assert ffprobe_input_args(normal) == [str(normal)]

    cmd = ["ffmpeg"]
    append_ffmpeg_input_args(cmd, playlist)
    assert cmd == ["ffmpeg", "-playlist", "12", "-i", f"bluray:{root}"]


def test_bluray_title_parser_ignores_invalid_mpls_payload(tmp_path: Path) -> None:
    root, playlist = _make_bluray_tree(tmp_path, playlist_id=2)
    playlist.write_bytes(b"not a real playlist")

    title = title_for_playlist(playlist)

    assert title is not None
    assert title.duration_s == 0
    assert title.segments == ()
    assert title.streams == ()
    assert discover_titles(root) == []


def test_bluray_title_parser_extracts_stn_languages(tmp_path: Path) -> None:
    _root, playlist = _make_bluray_tree(
        tmp_path,
        playlist_id=4,
        streams=[
            ("video", 0x1011, "", 0x24),
            ("audio", 0x1100, "eng", 0x86),
            ("audio", 0x1101, "fra", 0x81),
            ("subtitle", 0x12A0, "eng", 0x90),
            ("subtitle", 0x12A1, "deu", 0x90),
        ],
    )

    title = title_for_playlist(playlist)

    assert title is not None
    by_pid = title.stream_by_pid
    assert by_pid[0x1100].language == "eng"
    assert by_pid[0x1101].language == "fra"
    assert by_pid[0x12A0].kind == "subtitle"
    assert by_pid[0x12A0].language == "eng"
    assert by_pid[0x12A0].ordinal == 0
    assert by_pid[0x12A0].coding_type == 0x90
    assert isinstance(by_pid[0x12A0], BluRayStreamInfo)


def test_bluray_discovery_sorts_by_duration_size_and_filters_titles(tmp_path: Path) -> None:
    root, _playlist = _make_bluray_tree(
        tmp_path,
        playlist_id=1,
        items=[("00001", 10.0)],
    )
    _write_playlist(root, playlist_id=2, items=[("00001", 10.0), ("00002", 5.0)])
    _write_playlist(root, playlist_id=3, items=[("00001", 15.0)])
    (root / "BDMV" / "PLAYLIST" / "bad.mpls").write_bytes(b"ignored")

    all_titles = discover_titles(root)
    filtered_titles = discover_titles(root, min_duration_s=12.0)

    assert [title.playlist_id for title in all_titles] == [2, 3, 1]
    assert [title.playlist_id for title in filtered_titles] == [2, 3]


def test_bluray_validation_reports_missing_segments(tmp_path: Path) -> None:
    _root, playlist = _make_bluray_tree(tmp_path, playlist_id=6, items=[("00031", 10.0)])
    segment = playlist.parents[1] / "STREAM" / "00031.m2ts"
    segment.unlink()

    errors = validate_bluray_source(playlist)

    assert errors == [f"Segments Blu-ray introuvables pour {playlist.name} : 00031.m2ts"]
    assert validate_bluray_source(tmp_path / "normal.mkv") == []


def test_remux_command_reads_bluray_playlist_via_libbluray(tmp_path: Path) -> None:
    root, playlist = _make_bluray_tree(tmp_path, playlist_id=1)
    cfg = RemuxConfig(
        sources=[SourceInput(path=playlist, file_index=0, tracks=[_track(0)])],
        output=tmp_path / "out.mkv",
        track_order=[(0, 0)],
        keep_chapters=False,
    )

    cmd = build_remux_command(
        cfg,
        ffmpeg_bin="ffmpeg",
        ffmpeg_progress_args=[],
        ffmpeg_thread_args=[],
        cli_path=lambda value: str(value),
    )

    assert cmd[cmd.index("-playlist") + 1] == "1"
    assert cmd[cmd.index("-i") + 1] == f"bluray:{root}"
    assert "-map" in cmd
    assert "0:0" in [cmd[index + 1] for index, part in enumerate(cmd[:-1]) if part == "-map"]


def test_remux_offset_inputs_read_bluray_playlist_via_libbluray(tmp_path: Path) -> None:
    root, playlist = _make_bluray_tree(tmp_path, playlist_id=5)
    cmd: list[str] = []

    next_index, remap = append_offset_inputs(
        cmd,
        [
            OffsetInputSpec(
                map_key=(0, 1, "audio", 0),
                input_path=playlist,
                input_stream_index=1,
                offset_ms=250,
            ),
            OffsetInputSpec(
                map_key=(0, 2, "subtitle", 0),
                input_path=playlist,
                input_stream_index=2,
                offset_ms=-80,
            ),
        ],
        start_input_index=1,
        cli_path=lambda value: str(value),
    )

    assert next_index == 3
    assert remap == {
        (0, 1, "audio", 0): (1, 1),
        (0, 2, "subtitle", 0): (2, 2),
    }
    assert cmd == [
        "-itsoffset", "0.250", "-playlist", "5", "-i", f"bluray:{root}",
        "-ss", "0.080", "-playlist", "5", "-i", f"bluray:{root}",
        "-avoid_negative_ts", "disabled",
    ]


def test_chapter_duration_probe_prefers_mpls_duration_without_ffprobe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _root, playlist = _make_bluray_tree(tmp_path, playlist_id=2, items=[("00041", 10.0), ("00042", 5.0)])

    def fail_run(*_args, **_kwargs):
        raise AssertionError("ffprobe should not be called for a valid Blu-ray playlist duration")

    monkeypatch.setattr("core.workflows.common.chapters.run_cancellable_capture", fail_run)

    assert probe_media_duration_seconds("ffprobe", playlist) == pytest.approx(15.0)


def test_inspector_uses_bluray_duration_segments_and_probe_args(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, playlist = _make_bluray_tree(tmp_path, playlist_id=7, items=[("00011", 12.0)])
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        commands.append([str(part) for part in cmd])
        executable = Path(str(cmd[0])).name
        if executable == "ffprobe":
            if "-show_frames" in cmd:
                stdout = json.dumps({"frames": []})
            else:
                stdout = json.dumps(
                    {
                        "format": {
                            "format_name": "mpegts",
                            "duration": "3.0",
                            "size": "3",
                            "bit_rate": "1000",
                        },
                        "streams": [
                            {
                                "index": 0,
                                "codec_type": "video",
                                "codec_name": "hevc",
                                "codec_long_name": "H.265 / HEVC",
                                "width": 3840,
                                "height": 2160,
                                "pix_fmt": "yuv420p10le",
                                "r_frame_rate": "24000/1001",
                                "avg_frame_rate": "24000/1001",
                            }
                        ],
                        "chapters": [],
                    }
                )
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        if executable == "mediainfo":
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"media": {"track": []}}), stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected command")

    monkeypatch.setattr("core.inspector.run_probe", fake_run)

    info = FileInspector(ffprobe_bin="ffprobe", mediainfo_bin="mediainfo").inspect(playlist)

    assert info.source_kind == "bluray"
    assert info.source_label == "00007.mpls"
    assert info.bluray_playlist_id == 7
    assert info.bluray_segments == ["00011.m2ts"]
    assert info.duration_s == pytest.approx(12.0)
    assert info.size_bytes == 7
    assert any(
        ["-playlist", "7", "-i", f"bluray:{root}"] == command[-4:]
        for command in commands
        if command and command[0] == "ffprobe"
    )
    assert any(command[-1].endswith("00011.m2ts") for command in commands if command and command[0] == "mediainfo")


def test_inspector_enriches_bluray_track_languages_from_mpls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _root, playlist = _make_bluray_tree(
        tmp_path,
        playlist_id=8,
        items=[("00012", 12.0)],
        streams=[
            ("audio", 0x1100, "eng", 0x86),
            ("audio", 0x1101, "fra", 0x81),
            ("subtitle", 0x12A0, "eng", 0x90),
        ],
    )

    def fake_run(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        executable = Path(str(cmd[0])).name
        if executable == "ffprobe":
            stdout = json.dumps(
                {
                    "format": {"format_name": "mpegts", "duration": "3.0"},
                    "streams": [
                        {
                            "index": 0,
                            "id": "0x1011",
                            "codec_type": "video",
                            "codec_name": "hevc",
                            "codec_long_name": "H.265 / HEVC",
                        },
                        {
                            "index": 1,
                            "id": "0x1100",
                            "codec_type": "audio",
                            "codec_name": "dts",
                            "codec_long_name": "DTS-HD MA",
                        },
                        {
                            "index": 2,
                            "id": "0x1101",
                            "codec_type": "audio",
                            "codec_name": "ac3",
                            "codec_long_name": "AC-3",
                        },
                        {
                            "index": 3,
                            "id": "0x12a0",
                            "codec_type": "subtitle",
                            "codec_name": "hdmv_pgs_subtitle",
                        },
                        {
                            "index": 4,
                            "id": "0x12a1",
                            "codec_type": "subtitle",
                            "codec_name": "hdmv_pgs_subtitle",
                        },
                    ],
                    "chapters": [],
                }
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        if executable == "mediainfo":
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"media": {"track": []}}), stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected command")

    monkeypatch.setattr("core.inspector.run_probe", fake_run)

    info = FileInspector(ffprobe_bin="ffprobe", mediainfo_bin="mediainfo").inspect(playlist)

    assert [track.language for track in info.audio_tracks] == ["en-US", "fr-FR"]
    assert info.subtitle_tracks[0].language == "en-US"
    assert info.subtitle_tracks[1].language is None


def test_inspector_preserves_existing_ffprobe_language_over_mpls_language(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _root, playlist = _make_bluray_tree(
        tmp_path,
        playlist_id=9,
        items=[("00013", 12.0)],
        streams=[("audio", 0x1100, "eng", 0x86)],
    )

    def fake_run(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        executable = Path(str(cmd[0])).name
        if executable == "ffprobe":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "format": {"format_name": "mpegts"},
                        "streams": [
                            {
                                "index": 1,
                                "id": "0x1100",
                                "codec_type": "audio",
                                "codec_name": "dts",
                                "codec_long_name": "DTS-HD MA",
                                "tags": {"language": "fra"},
                            }
                        ],
                        "chapters": [],
                    }
                ),
                stderr="",
            )
        if executable == "mediainfo":
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"media": {"track": []}}), stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected command")

    monkeypatch.setattr("core.inspector.run_probe", fake_run)

    info = FileInspector(ffprobe_bin="ffprobe", mediainfo_bin="mediainfo").inspect(playlist)

    assert [track.language for track in info.audio_tracks] == ["fr-FR"]


def test_cli_inspection_accepts_explicit_bluray_playlist_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, playlist = _make_bluray_tree(tmp_path, playlist_id=14)
    inspected: list[Path] = []

    class FakeInspector:
        def __init__(self, **_kwargs) -> None:
            pass

        def inspect(self, path: Path):
            inspected.append(path)
            return SimpleNamespace(
                path=path,
                attachments=[],
                chapters=None,
                video_tracks=[],
                audio_tracks=[],
                subtitle_tracks=[],
            )

    monkeypatch.setattr("core.jobs.inspection.FileInspector", FakeInspector)

    sources, infos, tracks = inspect_sources(
        {"sources": [{"path": str(root), "playlist": 14}]},
        cast(Any, SimpleNamespace(tool_ffprobe="ffprobe", tool_mediainfo="mediainfo")),
        CommonOptions(),
        Logger(stream=StringIO()),
    )

    assert inspected == [playlist]
    assert sources[0].path == playlist
    assert infos[0].path == playlist
    assert tracks == []


def test_cli_inspection_auto_selects_longest_bluray_title_for_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _playlist = _make_bluray_tree(tmp_path, playlist_id=1, items=[("00001", 10.0)])
    long_playlist = _write_playlist(root, playlist_id=2, items=[("00001", 120.0)])
    inspected: list[Path] = []

    class FakeInspector:
        def __init__(self, **_kwargs) -> None:
            pass

        def inspect(self, path: Path):
            inspected.append(path)
            return SimpleNamespace(
                path=path,
                attachments=[],
                chapters=None,
                video_tracks=[],
                audio_tracks=[],
                subtitle_tracks=[],
            )

    monkeypatch.setattr("core.jobs.inspection.FileInspector", FakeInspector)

    sources, _infos, _tracks = inspect_sources(
        {"sources": [str(root)]},
        cast(Any, SimpleNamespace(tool_ffprobe="ffprobe", tool_mediainfo="mediainfo")),
        CommonOptions(),
        Logger(stream=StringIO()),
    )

    assert inspected == [long_playlist]
    assert sources[0].path == long_playlist


def test_cli_inspection_rejects_missing_bluray_playlist_id(tmp_path: Path) -> None:
    root, _playlist = _make_bluray_tree(tmp_path, playlist_id=1)

    with pytest.raises(CliError) as exc:
        inspect_sources(
            {"sources": [{"path": str(root), "playlist": 99}]},
            cast(Any, SimpleNamespace(tool_ffprobe="ffprobe", tool_mediainfo="mediainfo")),
            CommonOptions(),
            Logger(stream=StringIO()),
        )

    assert exc.value.exit_code == EXIT_VALIDATION
    assert "00099.mpls" in str(exc.value)


def test_cli_batch_discovers_bluray_root_as_single_job(tmp_path: Path) -> None:
    root, playlist = _make_bluray_tree(tmp_path, playlist_id=3, items=[("00021", 120.0)])
    output_dir = tmp_path / "out"

    discovery = discover_direct_batch_jobs(input_dirs=[str(root)], output_dir=str(output_dir))

    assert discovery.selected == 1
    assert discovery.jobs[0]["sources"] == [{"path": str(playlist)}]
    assert discovery.jobs[0]["output"] == str(output_dir / f"{root.name}.mkv")


def test_cli_batch_skips_raw_m2ts_inside_bluray_root(tmp_path: Path) -> None:
    root, playlist = _make_bluray_tree(tmp_path, playlist_id=3, items=[("00021", 120.0)])
    extra_mkv = root / "extra.mkv"
    extra_mkv.touch()

    discovery = discover_direct_batch_jobs(input_dirs=[str(root.parent)], recursive=True)

    discovered_sources = [job["sources"][0]["path"] for job in discovery.jobs]
    assert str(playlist) in discovered_sources
    assert str(extra_mkv) in discovered_sources
    assert not any(path.endswith(".m2ts") for path in discovered_sources)


def test_cli_schema_allows_source_playlist_property() -> None:
    schema = build_cli_json_schema()

    source_properties = schema["$defs"]["source"]["oneOf"][1]["properties"]
    assert source_properties["playlist"] == {"type": "integer"}


def test_encode_video_preparation_uses_libbluray_input_args(tmp_path: Path) -> None:
    root, playlist = _make_bluray_tree(tmp_path, playlist_id=16)
    callbacks = VideoOnlyCommandBuilderCallbacks(
        ffmpeg_bin="ffmpeg",
        ffmpeg_progress_args=lambda: [],
        ffmpeg_thread_args=lambda _threads: [],
        offset_input_args=lambda _offset: [],
        codec_domain_callbacks=lambda: EncodeCodecDomainCallbacks(platform="linux"),
        primary_video_settings=lambda config: config.video or VideoEncodeSettings(),
        video_source_path=lambda config: config.source,
        video_stream_from_settings=lambda video: int(video.stream_index),
        size_to_bitrate_kbps=lambda _config: 1000,
        size_to_bitrate_kbps_for_video=lambda _config, _video: 1000,
    )

    cmd = VideoOnlyCommandBuilder(callbacks).build_video_track_base_cmd(
        video=VideoEncodeSettings(codec="libx265"),
        source=playlist,
        stream_index=0,
    )

    assert cmd[:5] == ["ffmpeg", "-hide_banner", "-y", "-playlist", "16"]
    assert cmd[cmd.index("-i") + 1] == f"bluray:{root}"


def test_nvencc_backend_rejects_dynamic_hdr_copy_from_bluray_playlist(tmp_path: Path) -> None:
    _root, playlist = _make_bluray_tree(tmp_path, playlist_id=17)
    video = VideoEncodeSettings(codec="nvencc_hevc", copy_hdr10plus=True)
    config = EncodeConfig(source=playlist, output=tmp_path / "out.mkv", video=video)

    class FakeWorkflow:
        _nvencc_bin = "nvencc"

        def _video_tracks(self, _config):
            return [video]

        def _resolve_nvencc_input_routing(self, _config):
            return object()

    errors = NvenccEncodeBackend().validate(
        config,
        plan=None,
        ctx=BackendContext(workflow=cast(Any, FakeWorkflow())),
    )

    assert any("playlist Blu-ray" in error for error in errors)


def test_main_window_global_drop_collects_bluray_playlist_not_raw_segments(tmp_path: Path) -> None:
    root, playlist = _make_bluray_tree(tmp_path, playlist_id=18, items=[("00071", 120.0)])

    from ui.main_window import MainWindow

    sources = MainWindow._collect_drop_source_paths([root])

    assert sources == [playlist]


def _pes_packet(pid: int, pts: int | None, *, ats: int = 0) -> bytes:
    """Paquet M2TS de début de PES (PTS 90 kHz, charge de bourrage)."""
    header = bytearray(b"\0\0\1\xe0\0\0\x80")
    if pts is None:
        header += b"\0\0"
    else:
        header += b"\x80\x05" + bytes([0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, 0x01 | ((pts >> 14) & 0xFE),
                                         (pts >> 7) & 0xFF, 0x01 | ((pts << 1) & 0xFE)])
    ts = bytes([0x47, 0x40 | (pid >> 8), pid & 0xFF, 0x10]) + bytes(header)
    return ats.to_bytes(4, "big") + ts + b"\xff" * (188 - len(ts))


def _covering_disc(tmp_path: Path, *, angle: bool = False, ref_stc: int = 0, stc_count: int = 1,
                   out_shift: int = 0, extra_bytes: int = 0, items: int = 1, truncate_clpi: bool = False,
                   packets: list[tuple[int, int | None]] | None = None) -> Path:
    """Playlist d'un PlayItem couvrant son clip (CLPI : une STC, taille = paquets × 192), variantes à refuser.

    STN : une vidéo (0x1011), un audio (0x1100), un PG (0x1200) ; ``packets`` : débuts de PES (PID, PTS) du clip.
    """
    root = tmp_path / "disc"
    for sub in ("PLAYLIST", "CLIPINF", "STREAM"):
        (root / "BDMV" / sub).mkdir(parents=True, exist_ok=True)
    (root / "BDMV" / "index.bdmv").write_bytes(b"INDX0200")
    in45, out45 = 90_000, 540_000
    content = b"".join(_pes_packet(pid, pts) for pid, pts in (packets if packets is not None else
                                                                [(0x1011, 2 * in45), (0x1100, 2 * in45)]))
    count = max(64, len(content) // 192)
    content += bytes(count * 192 - len(content))
    (root / "BDMV" / "STREAM" / "00001.m2ts").write_bytes(content + bytes(extra_bytes))
    clpi = bytearray(240)
    clpi[:8] = b"HDMV0200"
    clpi[8:12], clpi[12:16], clpi[16:20] = (100).to_bytes(4, "big"), (200).to_bytes(4, "big"), (220).to_bytes(4, "big")
    clpi[56:60] = count.to_bytes(4, "big")
    sequence = bytearray(b"\0\0\0\0\0\1") + (0).to_bytes(4, "big") + bytes([stc_count, 0])
    for _ in range(stc_count):
        sequence += (0x1001).to_bytes(2, "big") + (0).to_bytes(4, "big") + in45.to_bytes(4, "big") + out45.to_bytes(4, "big")
    sequence[0:4] = (len(sequence) - 4).to_bytes(4, "big")
    clpi[100:100 + len(sequence)] = sequence
    (root / "BDMV" / "CLIPINF" / "00001.clpi").write_bytes(bytes(clpi[:110] if truncate_clpi else clpi))
    header = bytearray(58)
    header[:8], header[8:12] = b"MPLS0200", (58).to_bytes(4, "big")
    section = bytearray(b"\0\0\0\0\0\0" + items.to_bytes(2, "big") + b"\0\0")
    for _ in range(items):
        item = bytearray(34)
        item[2:7], item[7:11] = b"00001", b"M2TS"
        item[12], item[13] = 0x10 if angle else 0x01, ref_stc
        item[14:18], item[18:22] = in45.to_bytes(4, "big"), (out45 + out_shift).to_bytes(4, "big")
        item += _stn_table([("video", 0x1011, "", 36), ("audio", 0x1100, "fra", 134), ("subtitle", 0x1200, "fra", 144)])
        item[0:2] = (len(item) - 2).to_bytes(2, "big")
        section += item
    playlist = root / "BDMV" / "PLAYLIST" / "00001.mpls"
    playlist.write_bytes(bytes(header + section))
    return playlist


@pytest.mark.parametrize("variant", [
    {}, {"angle": True}, {"ref_stc": 1}, {"stc_count": 2}, {"out_shift": -1}, {"extra_bytes": 192}, {"items": 2},
    {"truncate_clpi": True},
])
def test_whole_clip_of_playlist_requires_a_playitem_covering_its_clip(tmp_path: Path, variant: dict) -> None:
    from core.bluray import UNSUPPORTED_ANALYSIS_PLAYLIST, analysis_source, whole_clip_of_playlist

    playlist = _covering_disc(tmp_path, **variant)
    clip = playlist.parents[1] / "STREAM" / "00001.m2ts"
    if not variant:
        assert whole_clip_of_playlist(playlist) == clip
        assert analysis_source(playlist) == clip
    else:
        assert whole_clip_of_playlist(playlist) is None
        with pytest.raises(ValueError, match=UNSUPPORTED_ANALYSIS_PLAYLIST[:30]):
            analysis_source(playlist)
    ordinary = tmp_path / "film.mkv"
    assert analysis_source(ordinary) == ordinary


def test_sync_analyses_read_the_clip_of_a_covering_playlist(tmp_path: Path, monkeypatch) -> None:
    """Analyse audio, forme d'onde, répliques, détection et écoute : le clip est lu, jamais la playlist brute."""
    import numpy as np

    from core.service.ops import sync as sync_ops
    from core.workflows import sync_waveform
    from core.workflows.audio_sync import AudioSyncTrack
    from core.workflows.audio_sync_scan import AudioSyncScanner
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner

    playlist = _covering_disc(tmp_path)
    clip = str(playlist.parents[1] / "STREAM" / "00001.m2ts")
    commands: list[list[str]] = []

    def fake_run(command, **_kwargs):
        commands.append(list(command))
        if "format=duration" in command:
            return subprocess.CompletedProcess(command, 0, json.dumps({"format": {"duration": "10"}}), "")
        if command[0] == "ffprobe":
            payload = {"streams": [{"codec_name": "ac3", "channels": 2, "channel_layout": "stereo",
                                    "sample_rate": "48000"}],
                       "packets": [{"pts_time": "0.5"}], "format": {"start_time": "0"}}
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        if "blackdetect=d=0.08:pix_th=0.1" in command:
            return subprocess.CompletedProcess(command, 0, "", "")
        return subprocess.CompletedProcess(command, 0, np.zeros(4, dtype="<f4").tobytes(), b"")

    scanner = AudioSyncScanner("ffmpeg", "ffprobe")
    monkeypatch.setattr(scanner, "_run", fake_run)
    track = AudioSyncTrack(playlist, 1)
    assert scanner.duration(track) == 10.0
    assert scanner.channel_layout(track) == (2, "stereo")
    scanner.samples(track, 8.0, 2.0)
    scanner.envelope(track)
    scanner.envelope_mixes(track, None, (None, None))
    scanner.pitch_samples(track, 8.0, 2.0)
    scanner.black_transitions(track, 8.0, 2.0)

    subtitles = SubtitleSyncScanner("ffmpeg")
    monkeypatch.setattr(subtitles, "_run", lambda command, **_kw: (
        commands.append(list(command))
        or subprocess.CompletedProcess(command, 0, b"1\n00:00:01,000 --> 00:00:02,000\nBonjour\n", b"")))
    assert subtitles.extract_cues(playlist, 3)

    def fake_capture(command, **_kwargs):
        commands.append(list(command))
        return SimpleNamespace(returncode=0, stdout=np.zeros(80, dtype="<f4").tobytes(), stderr=b"")

    monkeypatch.setattr(sync_waveform, "run_cancellable_capture", fake_capture)
    sync_waveform.track_peaks("ffmpeg", playlist, 1, start_s=1.0, duration_s=1.0)

    def fake_probe(command, **_kwargs):
        commands.append(list(command))
        return SimpleNamespace(stdout=json.dumps({"streams": [{"codec_type": "subtitle"}]}))

    monkeypatch.setattr(sync_ops, "run_probe", fake_probe)
    assert sync_ops.detect_stream_kind("ffprobe", playlist, "0:11", default="audio") == "subtitle"
    assert commands[-1][commands[-1].index("-select_streams") + 1] == "11"

    assert len(commands) == 10
    for command in commands:
        assert str(playlist) not in command and not any("bluray:" in part for part in command), command
        assert clip in command, command


@pytest.mark.parametrize(("packets", "eligible"), [
    ([(0x1011, 180_000), (0x1100, 180_000), (0x1200, 500_000), (0x1100, 1_079_000)], True),
    ([(0x1100, 179_000), (0x1011, 180_000)], False),           # préambule audio avant IN : écarté par libbluray
    ([(0x1011, 180_000), (0x1100, 180_000), (0x1100, 1_081_000)], False),  # audio après OUT
    ([(0x1011, 180_000), (0x1100, 180_000), (0x1200, 1_080_000)], False),  # PG à OUT (écarté par libbluray)
    ([(0x1011, 180_000), (0x1100, 180_000), (0x1100, 1_080_000)], True),   # audio à OUT : livré
    ([(0x1011, 180_000), (0x1100, 180_000), (0x1015, 1_200_000)], True),   # EL : hors filtre de libbluray
])
def test_whole_clip_requires_every_filtered_pes_within_in_out(tmp_path: Path, packets, eligible) -> None:
    from core.bluray import whole_clip_of_playlist

    playlist = _covering_disc(tmp_path, packets=packets)
    assert (whole_clip_of_playlist(playlist) is not None) is eligible


def test_detect_stream_kind_keeps_the_selector_case_and_reports_an_unsupported_playlist(tmp_path, monkeypatch):
    from core.bluray import UNSUPPORTED_ANALYSIS_PLAYLIST
    from core.service.ops import sync as sync_ops

    seen: list[list[str]] = []

    def fake_probe(command, **_kwargs):
        seen.append(list(command))
        return SimpleNamespace(stdout=json.dumps({"streams": [{"codec_type": "video"}]}))

    monkeypatch.setattr(sync_ops, "run_probe", fake_probe)
    movie = tmp_path / "film.mkv"
    assert sync_ops.detect_stream_kind("ffprobe", movie, "m:title:ReferenceTrack", default="audio") == "video"
    assert seen[-1][seen[-1].index("-select_streams") + 1] == "m:title:ReferenceTrack"
    partial = _covering_disc(tmp_path, out_shift=-1)
    with pytest.raises(ValueError, match=UNSUPPORTED_ANALYSIS_PLAYLIST[:30]):
        sync_ops.detect_stream_kind("ffprobe", partial, "0:1", default="audio")
