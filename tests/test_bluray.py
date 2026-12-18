from __future__ import annotations

import json
import os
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
    data[12:16] = len(data).to_bytes(4, "big")  # PlayListMark : section vide mais entière (libbluray l'exige)
    data.extend((2).to_bytes(4, "big") + b"\0\0")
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


def _add_long_title(root: Path) -> None:
    """Titre de plus de 180 s : FFmpeg n'ouvre un disque par ``bluray:`` que s'il en porte au moins un."""
    _write_playlist(root, playlist_id=900, items=[("00001", 3600.0)])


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


def test_playlist_stream_language_reads_the_stn_table_by_pid(tmp_path: Path) -> None:
    """Flux FFprobe d'une playlist (aucune balise de langue) : langue de la table STN par PID ; balise d'abord, « und »
    hors playlist ou PID inconnu (lecteurs de sous-titres : ``stream_language``)."""
    from core.bluray import playlist_stream_language
    from core.subtitles.cues import stream_language

    _root, playlist = _make_bluray_tree(tmp_path, playlist_id=4, streams=[
        ("video", 0x1011, "", 0x24), ("subtitle", 0x12A0, "eng", 0x90), ("subtitle", 0x12A1, "fra", 0x90)])
    assert playlist_stream_language(playlist, {"id": "0x12a1"}) == "fra"
    assert playlist_stream_language(playlist, {"id": "0x1300"}) == ""
    assert playlist_stream_language(playlist, {}) == ""
    assert playlist_stream_language(tmp_path / "film.mkv", {"id": "0x12a1"}) == ""
    assert stream_language(playlist, {"index": 2, "id": "0x12a1"}) == "fra"
    assert stream_language(playlist, {"index": 2, "id": "0x12a1", "tags": {"language": "deu"}}) == "deu"
    assert stream_language(tmp_path / "film.mkv", {"index": 2, "id": "0x12a1"}) == "und"


def test_an_empty_stn_language_is_no_language(tmp_path: Path) -> None:
    """Langue STN faite d'octets nuls (ou autre que trois lettres) : aucune langue (jamais « \\0\\0\\0 », qui
    passerait pour une langue connue), ni pour l'inspecteur ni pour les lecteurs."""
    from core.bluray import playlist_stream_language

    _root, playlist = _make_bluray_tree(tmp_path, playlist_id=5, streams=[
        ("video", 0x1011, "", 0x24), ("subtitle", 0x12A0, "", 0x90), ("subtitle", 0x12A1, "e1g", 0x90)])
    title = title_for_playlist(playlist)
    assert title is not None
    assert [stream.language for stream in title.streams if stream.kind == "subtitle"] == ["", ""]
    assert playlist_stream_language(playlist, {"id": "0x12a0"}) == ""



def test_the_stn_language_is_read_in_the_playlist_libbluray_opens(tmp_path: Path) -> None:
    """Requête par la copie BACKUP (langues inversées) : libbluray ouvre la principale, sa table STN fait foi ;
    principale illisible : la copie. Inspecteur et lecteurs donnent la même langue."""
    import os
    from core.bluray import playlist_stream_language

    root, main = _make_bluray_tree(tmp_path, playlist_id=12, streams=[
        ("video", 0x1011, "", 0x24), ("subtitle", 0x12A0, "eng", 0x90), ("subtitle", 0x12A1, "fra", 0x90)])
    backup = root / "BDMV" / "BACKUP" / "PLAYLIST" / "00012.mpls"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(_mpls_bytes([("00001", 10.0), ("00002", 5.5)], streams=[
        ("video", 0x1011, "", 0x24), ("subtitle", 0x12A0, "fra", 0x90), ("subtitle", 0x12A1, "eng", 0x90)]))
    assert playlist_stream_language(backup, {"id": "0x12a0"}) == "eng"
    assert playlist_stream_language(main, {"id": "0x12a0"}) == "eng"
    state = main.stat()
    main.write_bytes(b"MPLS0200")  # principale illisible : libbluray se replie sur la copie
    os.utime(main, ns=(state.st_atime_ns, state.st_mtime_ns))
    assert playlist_stream_language(main, {"id": "0x12a0"}) == "fra"


def test_a_replaced_playlist_is_read_again_despite_the_same_size_and_date(tmp_path: Path) -> None:
    """MPLS remplacée à taille et date de modification égales (langues inversées) : relue (inode, ctime)."""
    import os
    from core.bluray import playlist_stream_language

    _root, playlist = _make_bluray_tree(tmp_path, playlist_id=4, streams=[
        ("video", 0x1011, "", 0x24), ("subtitle", 0x12A0, "eng", 0x90), ("subtitle", 0x12A1, "fra", 0x90)])
    assert playlist_stream_language(playlist, {"id": "0x12a0"}) == "eng"
    state = playlist.stat()
    swapped = playlist.with_suffix(".tmp")
    swapped.write_bytes(_mpls_bytes([("00001", 10.0), ("00002", 5.5)], streams=[
        ("video", 0x1011, "", 0x24), ("subtitle", 0x12A0, "fra", 0x90), ("subtitle", 0x12A1, "eng", 0x90)]))
    os.utime(swapped, ns=(state.st_atime_ns, state.st_mtime_ns))
    os.replace(swapped, playlist)
    assert (playlist.stat().st_size, playlist.stat().st_mtime_ns) == (state.st_size, state.st_mtime_ns)
    assert playlist_stream_language(playlist, {"id": "0x12a0"}) == "fra"


def test_an_unreadable_playlist_is_read_like_an_invalid_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """MPLS illisible à sa lecture (erreur d'E/S après la validation) : titre vide et aucune langue, jamais d'erreur
    remontée aux lecteurs ; l'échec n'est pas mémorisé."""
    import core.bluray as bluray

    _root, playlist = _make_bluray_tree(tmp_path, playlist_id=6, streams=[
        ("video", 0x1011, "", 0x24), ("subtitle", 0x12A0, "eng", 0x90)])

    def unreadable(*_args):
        raise OSError(5, "Input/output error")

    readable = bluray._parse_mpls_playitems
    monkeypatch.setattr(bluray, "_parse_mpls_playitems", unreadable)
    title = title_for_playlist(playlist)
    assert title is not None and title.segments == () and title.streams == ()
    assert bluray.playlist_stream_language(playlist, {"id": "0x12a0"}) == ""
    monkeypatch.setattr(bluray, "_parse_mpls_playitems", readable)  # lecture rétablie : l'échec n'est pas mémorisé
    assert bluray.playlist_stream_language(playlist, {"id": "0x12a0"}) == "eng"
    _root2, other = _make_bluray_tree(tmp_path / "other", playlist_id=7, streams=[
        ("video", 0x1011, "", 0x24), ("subtitle", 0x12A0, "fra", 0x90)])
    resolve = bluray.find_disc_root
    calls: list[Path] = []

    def lost_once(path):  # erreur d'E/S passagère sur les métadonnées : racine introuvable (Python ≥ 3.14), puis
        calls.append(Path(path))  # OSError levée par is_file() (Python ≤ 3.13), puis rétablie
        if len(calls) == 1:
            return None
        if len(calls) == 2:
            raise OSError(5, "Input/output error")
        return resolve(path)

    monkeypatch.setattr(bluray, "find_disc_root", lost_once)
    monkeypatch.setattr(bluray, "effective_playlist", lambda path: Path(path))
    assert bluray.playlist_stream_language(other, {"id": "0x12a0"}) == ""
    assert bluray.playlist_stream_language(other, {"id": "0x12a0"}) == ""
    assert bluray.playlist_stream_language(other, {"id": "0x12a0"}) == "fra"


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="droits de fichier sans effet")
def test_the_inspector_reads_the_backup_playlist_when_the_main_one_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Principale illisible (droits), copie BACKUP valide : libbluray ouvre la copie ; l'inspection aboutit avec ses
    clips et ses langues."""
    root, main = _make_bluray_tree(tmp_path, playlist_id=8, items=[("00012", 12.0)], streams=[
        ("audio", 0x1100, "eng", 0x86), ("subtitle", 0x12A0, "eng", 0x90)])
    backup = root / "BDMV" / "BACKUP" / "PLAYLIST" / "00008.mpls"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(_mpls_bytes([("00012", 12.0)], streams=[
        ("audio", 0x1100, "fra", 0x86), ("subtitle", 0x12A0, "fra", 0x90)]))

    def fake_run(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        if Path(str(cmd[0])).name == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, stderr="", stdout=json.dumps({
                "format": {"format_name": "mpegts", "duration": "3.0"}, "chapters": [], "streams": [
                    {"index": 0, "id": "0x1011", "codec_type": "video", "codec_name": "hevc"},
                    {"index": 1, "id": "0x1100", "codec_type": "audio", "codec_name": "dts"},
                    {"index": 2, "id": "0x12a0", "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"}]}))
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"media": {"track": []}}), stderr="")

    monkeypatch.setattr("core.inspector.run_probe", fake_run)
    main.chmod(0)
    try:
        info = FileInspector(ffprobe_bin="ffprobe", mediainfo_bin="mediainfo").inspect(main)
    finally:
        main.chmod(0o644)
    assert info.bluray_segments == ["00012.m2ts"]
    assert info.audio_tracks[0].language == "fr-FR" and info.subtitle_tracks[0].language == "fr-FR"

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


def test_analysis_inputs_open_a_single_playitem_playlist_through_libbluray(tmp_path: Path) -> None:
    from core.bluray import (
        UNSUPPORTED_ANALYSIS_PLAYLIST, analysis_input_args, analysis_probe_args, analysis_title, playlist_disc_files,
    )

    root, single = _make_bluray_tree(tmp_path, playlist_id=12, items=[("00001", 10.0)])
    _add_long_title(root)
    expected = ["-playlist", "12", "-i", f"bluray:{root}"]
    assert analysis_title(single).duration_s == pytest.approx(10.0)
    assert analysis_input_args(single) == expected and analysis_probe_args(single) == expected
    assert root / "BDMV" / "STREAM" / "00001.m2ts" in playlist_disc_files(single)
    multi = _write_playlist(root, playlist_id=13, items=[("00001", 10.0), ("00001", 5.0)])
    with pytest.raises(ValueError, match=UNSUPPORTED_ANALYSIS_PLAYLIST[:30]):
        analysis_input_args(multi)
    ordinary = tmp_path / "film.mkv"
    assert analysis_title(ordinary) is None
    assert analysis_input_args(ordinary) == ["-i", str(ordinary)] and analysis_probe_args(ordinary) == [str(ordinary)]
    assert playlist_disc_files(ordinary) == []


def test_sync_analyses_open_the_playlist_through_libbluray(tmp_path: Path, monkeypatch) -> None:
    """Analyse audio, forme d'onde, répliques et détection : la playlist par ``bluray:``, jamais en chemin brut ;
    durée lue dans la MPLS (``bluray:`` n'en donne pas)."""
    import numpy as np

    from core.service.ops import sync as sync_ops
    from core.workflows import sync_waveform
    from core.workflows.audio_sync import AudioSyncTrack
    from core.workflows.audio_sync_scan import AudioSyncScanner
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner

    root, playlist = _make_bluray_tree(tmp_path, playlist_id=12, items=[("00001", 4199.5)])
    expected = ["-playlist", "12", "-i", f"bluray:{root}"]
    commands: list[list[str]] = []

    def fake_run(command, **_kwargs):
        commands.append(list(command))
        if command[0] == "ffprobe":
            payload = {"streams": [{"codec_name": "ac3", "channels": 2, "channel_layout": "stereo",
                                    "sample_rate": "48000", "start_time": "0.500000"}],
                       "packets": [{"pts_time": "0.5"}], "format": {"start_time": "0"}}
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        if "blackdetect=d=0.08:pix_th=0.1" in command:
            return subprocess.CompletedProcess(command, 0, "", "")
        return subprocess.CompletedProcess(command, 0, np.zeros(4, dtype="<f4").tobytes(), b"")

    from core.workflows import audio_sync_scan

    scanner = AudioSyncScanner("ffmpeg", "ffprobe")
    monkeypatch.setattr(scanner, "_run", fake_run)
    opened: list[Path] = []
    monkeypatch.setattr(audio_sync_scan, "require_bluray_opens", lambda _ffprobe, path, **_kw: opened.append(path))
    track = AudioSyncTrack(playlist, 1)
    assert scanner.duration(track) == pytest.approx(4199.5)  # MPLS, sans sonde de durée
    assert opened == [playlist]  # ouverture tranchée par libbluray (FFprobe)
    assert scanner.channel_layout(track) == (2, "stereo")
    scanner.samples(track, 3000.0, 2.0)
    scanner.envelope(track)
    scanner.envelope_mixes(track, None, (None, None))
    scanner.pitch_samples(track, 3000.0, 2.0)
    scanner.black_transitions(track, 3000.0, 2.0)

    subtitles = SubtitleSyncScanner("ffmpeg")
    monkeypatch.setattr(subtitles, "_run", lambda command, **_kw: (
        commands.append(list(command))
        or subprocess.CompletedProcess(command, 0, b"1\n00:00:01,000 --> 00:00:02,000\nBonjour\n", b"")))
    assert subtitles.extract_cues(playlist, 3)

    def fake_capture(command, **_kwargs):
        commands.append(list(command))
        if command[0] == "ffprobe":
            payload = {"streams": [{"start_time": "4199.500000"}], "format": {"start_time": "4199.000000"}}
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload).encode(), stderr=b"")
        return SimpleNamespace(returncode=0, stdout=np.zeros(80, dtype="<f4").tobytes(), stderr=b"")

    monkeypatch.setattr(sync_waveform, "run_cancellable_capture", fake_capture)
    sync_waveform.track_peaks("ffmpeg", playlist, 1, start_s=0.2, duration_s=1.0)

    def fake_probe(command, **_kwargs):
        commands.append(list(command))
        return SimpleNamespace(stdout=json.dumps({"streams": [{"codec_type": "subtitle"}]}))

    monkeypatch.setattr(sync_ops, "run_probe", fake_probe)
    assert sync_ops.detect_stream_kind("ffprobe", playlist, "0:11", default="audio") == "subtitle"
    assert commands[-1][commands[-1].index("-select_streams") + 1] == "11"

    # Piste à 0,5 s du départ de la playlist : décodée seule, FFmpeg la recalerait à 0 ; ``-itsoffset`` rend
    # l'origine de la playlist (sans recherche ou recherche plus tôt que la piste), rien au-delà.
    shifts = [command[command.index("-itsoffset") + 1] if "-itsoffset" in command else None
              for command in commands if command[0] == "ffmpeg"]
    assert shifts == [None, "0.500000", "0.500000", None, None, None, "0.300000"]
    assert len(commands) == 10
    for command in commands:
        assert str(playlist) not in command, command
        position = command.index("-playlist")
        assert command[position:position + 4] == expected, command


def test_sync_analyses_refuse_a_multi_segment_playlist_explicitly(tmp_path: Path) -> None:
    from core.bluray import UNSUPPORTED_ANALYSIS_PLAYLIST
    from core.service.ops.sync import detect_stream_kind
    from core.workflows.audio_sync import AudioSyncError, AudioSyncTrack
    from core.workflows.audio_sync_scan import AudioSyncScanner
    from core.workflows.subtitle_sync_scan import SubtitleSyncError, SubtitleSyncScanner
    from core.workflows.sync_waveform import WaveformError, track_peaks

    root, playlist = _make_bluray_tree(tmp_path, playlist_id=12)  # deux PlayItems
    _add_long_title(root)
    message = UNSUPPORTED_ANALYSIS_PLAYLIST[:30]
    with pytest.raises(AudioSyncError, match=message):
        AudioSyncScanner().duration(AudioSyncTrack(playlist, 1))
    with pytest.raises(AudioSyncError, match=message):
        AudioSyncScanner().samples(AudioSyncTrack(playlist, 1), 10.0, 2.0)
    with pytest.raises(WaveformError, match=message):
        track_peaks("ffmpeg", playlist, 1, start_s=0.0, duration_s=1.0)
    with pytest.raises(SubtitleSyncError, match=message):
        SubtitleSyncScanner().extract_cues(playlist, 3)
    with pytest.raises(ValueError, match=message):
        detect_stream_kind("ffprobe", playlist, "0:a:0", default="audio")  # avant le raccourci de type


def test_detect_stream_kind_keeps_the_selector_case_and_only_shortcuts_type_prefixes(tmp_path, monkeypatch) -> None:
    from core.service.ops import sync as sync_ops

    seen: list[list[str]] = []

    def fake_probe(command, **_kwargs):
        seen.append(list(command))
        return SimpleNamespace(stdout=json.dumps({"streams": [{"codec_type": "audio"}]}))

    monkeypatch.setattr(sync_ops, "run_probe", fake_probe)
    movie = tmp_path / "film.mkv"
    assert sync_ops.detect_stream_kind("ffprobe", movie, "0:m:title:Stereo", default="video") == "audio"
    assert seen[-1][seen[-1].index("-select_streams") + 1] == "m:title:Stereo"
    assert sync_ops.detect_stream_kind("ffprobe", movie, "0:s:1", default="audio") == "subtitle"
    assert sync_ops.detect_stream_kind("ffprobe", movie, "V:0", default="audio") == "video"
    assert len(seen) == 1


def test_playlist_disc_files_cover_everything_libbluray_reads(tmp_path: Path) -> None:
    from core.bluray import playlist_disc_files

    root, playlist = _make_bluray_tree(tmp_path, playlist_id=12, items=[("00001", 10.0)])
    bdmv = root / "BDMV"
    files = set(playlist_disc_files(playlist))
    for expected in (playlist, bdmv / "index.bdmv", bdmv / "MovieObject.bdmv", bdmv / "CLIPINF" / "00001.clpi",
                     bdmv / "STREAM" / "00001.m2ts", bdmv / "BACKUP" / "PLAYLIST" / "00012.mpls",
                     bdmv / "BACKUP" / "CLIPINF" / "00001.clpi", bdmv / "BACKUP" / "index.bdmv"):
        assert expected in files, expected
    backup = bdmv / "BACKUP" / "PLAYLIST" / "00012.mpls"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(playlist.read_bytes())
    assert playlist in set(playlist_disc_files(backup))  # requête par la copie BACKUP : la MPLS principale aussi


def test_analysis_title_counts_the_declared_playitems(tmp_path: Path) -> None:
    from core.bluray import UNSUPPORTED_ANALYSIS_PLAYLIST, analysis_title

    root, playlist = _make_bluray_tree(tmp_path, playlist_id=12, items=[("00001", 10.0)])
    _add_long_title(root)
    data = bytearray(playlist.read_bytes())
    start = int.from_bytes(data[8:12], "big")
    data[start + 6:start + 8] = (2).to_bytes(2, "big")  # deux PlayItems déclarés, un seul présent
    playlist.write_bytes(bytes(data))
    with pytest.raises(ValueError, match="Playlist Blu-ray illisible"):  # libbluray la rejetterait aussi
        analysis_title(playlist)
    assert UNSUPPORTED_ANALYSIS_PLAYLIST


def test_subtitle_scan_against_reference_audio_passes_its_cancel_token(tmp_path: Path, monkeypatch) -> None:
    import threading

    from core.workflows import audio_sync_scan
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner

    seen: dict = {}

    class _Scanner:
        def __init__(self, *_args, **kwargs):
            seen.update(kwargs)
            raise RuntimeError("arrêt après construction")

    monkeypatch.setattr(audio_sync_scan, "AudioSyncScanner", _Scanner)
    token = threading.Event()
    srt = tmp_path / "t.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nBonjour\n", encoding="utf-8")
    scanner = SubtitleSyncScanner(cancel_event=token)
    with pytest.raises(RuntimeError, match="arrêt après construction"):
        scanner.scan(tmp_path / "ref.mkv", 1, srt, 0, is_ref_sub=False)
    assert seen.get("cancel_event") is token


def test_effective_playlist_follows_libbluray_and_the_disc_tree_is_never_written(tmp_path: Path) -> None:
    from core.bluray import UNSUPPORTED_ANALYSIS_PLAYLIST, analysis_title, disc_tree_of, effective_playlist

    root, main = _make_bluray_tree(tmp_path, playlist_id=12)  # principale : deux PlayItems
    _add_long_title(root)
    backup = root / "BDMV" / "BACKUP" / "PLAYLIST" / "00012.mpls"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(_mpls_bytes([("00001", 10.0)]))  # copie divergente d'un seul PlayItem
    assert effective_playlist(backup) == main
    with pytest.raises(ValueError, match=UNSUPPORTED_ANALYSIS_PLAYLIST[:30]):
        analysis_title(backup)  # validée sur la playlist que libbluray ouvre
    main.write_bytes(b"MPLS0200")  # principale illisible : libbluray se replie sur la copie
    assert effective_playlist(main) == backup and analysis_title(main).playlist_path == backup
    assert disc_tree_of(main) == [root / "BDMV", root / "CERTIFICATE"]
    # Principale lisible par le parseur mais marques tronquées : libbluray passe à la copie (deux PlayItems).
    data = bytearray(_mpls_bytes([("00001", 10.0)]))
    data[12:16] = (len(data) + 100).to_bytes(4, "big")
    main.write_bytes(bytes(data))
    backup.write_bytes(_mpls_bytes([("00001", 10.0), ("00001", 5.0)]))
    assert effective_playlist(main) == backup
    with pytest.raises(ValueError, match=UNSUPPORTED_ANALYSIS_PLAYLIST[:30]):
        analysis_title(main)
    assert disc_tree_of(tmp_path / "film.mkv") == []


def test_image_subtitles_give_an_explicit_cue_refusal(tmp_path: Path, monkeypatch) -> None:
    from core.workflows.subtitle_sync_scan import IMAGE_SUBTITLES_UNSUPPORTED, SubtitleSyncError, SubtitleSyncScanner

    scanner = SubtitleSyncScanner("ffmpeg")
    stderr = b"[sost#0:0/srt] Subtitle encoding currently only possible from text to text or bitmap to bitmap\n"
    monkeypatch.setattr(scanner, "_run", lambda command, **_kw: subprocess.CompletedProcess(command, 1, b"", stderr))
    movie = tmp_path / "film.mkv"
    movie.write_bytes(b"")
    with pytest.raises(SubtitleSyncError, match="Sous-titres image"):
        scanner.extract_cues(movie, 3)
    assert IMAGE_SUBTITLES_UNSUPPORTED.startswith("Sous-titres image")


def test_bluray_opening_is_decided_by_ffprobe_and_cached_on_the_playlists_state(tmp_path: Path, monkeypatch) -> None:
    import core.subprocess_utils as subprocess_utils
    from core.bluray import SHORT_TITLES_DISC, require_bluray_opens

    _root, playlist = _make_bluray_tree(tmp_path, playlist_id=12, items=[("00001", 62.9)])
    calls: list[list[str]] = []
    verdict = {"code": 1, "stderr": "[bluray @ 0x1] 0 usable playlists:\nbluray:/d: Input/output error\n"}

    def fake_probe(command, **_kwargs):
        calls.append(list(command))
        return subprocess.CompletedProcess(command, verdict["code"], "{}", verdict["stderr"])

    monkeypatch.setattr(subprocess_utils, "run_probe", fake_probe)
    with pytest.raises(ValueError, match="sans aucun titre"):
        require_bluray_opens("ffprobe", playlist)  # FFmpeg annonce « 0 usable playlists »
    assert calls[-1][calls[-1].index("-playlist"):calls[-1].index("-playlist") + 2] == ["-playlist", "12"]
    with pytest.raises(ValueError, match="sans aucun titre"):
        require_bluray_opens("ffprobe", playlist)
    assert len(calls) == 1  # mémorisé
    verdict.update(code=0, stderr="")
    _write_playlist(playlist.parents[2], playlist_id=900, items=[("00001", 3600.0)])  # état des MPLS changé
    require_bluray_opens("ffprobe", playlist)
    assert len(calls) == 2
    require_bluray_opens("ffprobe", tmp_path / "film.mkv")  # fichier ordinaire : aucune sonde
    assert len(calls) == 2 and SHORT_TITLES_DISC


def test_mpls_structure_checks_follow_libbluray(tmp_path: Path) -> None:
    from core.bluray import _mpls_parses_like_libbluray

    root, playlist = _make_bluray_tree(tmp_path, playlist_id=12, items=[("00001", 10.0)])
    data = bytearray(playlist.read_bytes())
    data[4:8] = b"0240"  # version acceptée par libbluray
    playlist.write_bytes(bytes(data))
    assert _mpls_parses_like_libbluray(playlist)
    # SubPath déclaré dont le SubPlayItem dépasse : libbluray rejette la MPLS.
    start = int.from_bytes(data[8:12], "big")
    data[start + 8:start + 10] = (1).to_bytes(2, "big")
    section_end = start + 4 + int.from_bytes(data[start:start + 4], "big")
    subpath = (12).to_bytes(4, "big") + bytes([0, 2, 0, 0, 0, 1]) + (40).to_bytes(2, "big") + bytes(4)
    data[section_end:section_end] = subpath
    data[start:start + 4] = (int.from_bytes(data[start:start + 4], "big") + len(subpath)).to_bytes(4, "big")
    data[12:16] = (int.from_bytes(data[12:16], "big") + len(subpath)).to_bytes(4, "big")
    playlist.write_bytes(bytes(data))
    assert not _mpls_parses_like_libbluray(playlist)


def test_disc_files_cover_the_effective_playlist_clips(tmp_path: Path) -> None:
    from core.bluray import playlist_disc_files

    root, main = _make_bluray_tree(tmp_path, playlist_id=12, items=[("00001", 10.0)])
    backup = root / "BDMV" / "BACKUP" / "PLAYLIST" / "00012.mpls"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(_mpls_bytes([("00007", 10.0)]))
    main.write_bytes(b"MPLS0200")  # principale illisible : libbluray lit la copie, qui vise un autre clip
    files = set(playlist_disc_files(main))
    assert root / "BDMV" / "STREAM" / "00007.m2ts" in files


def test_disc_tree_follows_nested_links_without_looping(tmp_path: Path) -> None:
    from core.bluray import disc_tree_of, disc_write_conflict

    root, playlist = _make_bluray_tree(tmp_path, playlist_id=12, items=[("00001", 10.0)])
    first, second = tmp_path / "ext1", tmp_path / "ext2"
    second.mkdir()
    (first / "PLAYLIST").parent.mkdir()
    (first / "PLAYLIST").symlink_to(second, target_is_directory=True)  # lien dans un dossier lié
    (first / "boucle").symlink_to(root / "BDMV", target_is_directory=True)  # cycle
    (root / "BDMV" / "BACKUP").symlink_to(first, target_is_directory=True)
    places = disc_tree_of(playlist)
    assert first.resolve() in places and second.resolve() in places
    assert disc_write_conflict(second / "00099.mpls", [playlist]) is not None
    assert disc_write_conflict(tmp_path / "calibration.json", [playlist]) is None


def test_bluray_opening_failure_other_than_short_titles_is_retried(tmp_path: Path, monkeypatch) -> None:
    import core.subprocess_utils as subprocess_utils
    from core.bluray import require_bluray_opens

    _root, playlist = _make_bluray_tree(tmp_path, playlist_id=12, items=[("00001", 600.0)])
    answers = [(1, "bluray: clip 00001.m2ts manquant\n"), (0, "")]
    calls: list[int] = []

    def fake_probe(command, **_kwargs):
        code, stderr = answers[len(calls)]
        calls.append(code)
        return subprocess.CompletedProcess(command, code, "{}", stderr)

    monkeypatch.setattr(subprocess_utils, "run_probe", fake_probe)
    with pytest.raises(ValueError, match="manquant"):
        require_bluray_opens("ffprobe", playlist)
    require_bluray_opens("ffprobe", playlist)  # clip remis en place : sondé de nouveau, jamais un refus mémorisé
    assert calls == [1, 0]


def test_unreadable_main_playlist_falls_back_to_its_backup(tmp_path: Path) -> None:
    import os

    from core.bluray import effective_playlist, playlist_disc_files

    root, main = _make_bluray_tree(tmp_path, playlist_id=12, items=[("00001", 10.0)])
    backup = root / "BDMV" / "BACKUP" / "PLAYLIST" / "00012.mpls"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(_mpls_bytes([("00007", 10.0)]))
    main.chmod(0)
    try:
        if os.access(main, os.R_OK):
            pytest.skip("droits ignorés (exécution en administrateur)")
        assert effective_playlist(main) == backup
        assert root / "BDMV" / "STREAM" / "00007.m2ts" in set(playlist_disc_files(main))
    finally:
        main.chmod(0o644)


def test_remux_never_writes_into_the_disc_tree_even_when_forced(tmp_path: Path) -> None:
    """Sortie dans ``BDMV/STREAM`` d'une playlist lue : refus à la validation et à l'exécution (``force`` compris),
    rien n'est écrit."""
    from core.output_commit import ExistingPolicy
    from core.workflows.remux import RemuxWorkflow
    from core.workflows.remux_models import RemuxConfig, RemuxError, SourceInput

    root, playlist = _make_bluray_tree(tmp_path, items=[("00001", 10.0)])
    output = root / "BDMV" / "STREAM" / "remux.mkv"
    track = _track(0)
    config = RemuxConfig([SourceInput(playlist, 0, [track])], output, [(0, 0, track.entry_id)])
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe")
    assert any("désigne un fichier du disque Blu-ray" in error for error in workflow.validate(config))
    with pytest.raises(RemuxError, match="disque Blu-ray"):
        workflow.run(config, existing=ExistingPolicy("allow"))
    assert not output.exists()


def test_remux_work_dir_inside_the_disc_tree_is_refused_before_creation(tmp_path: Path) -> None:
    """Dossier de travail sous ``BDMV`` (intermédiaires, passe P7) : refus à la validation et à l'exécution, rien n'y
    est créé ; sortie hors du disque."""
    from core.output_commit import ExistingPolicy
    from core.workflows.remux import RemuxWorkflow
    from core.workflows.remux_models import RemuxConfig, RemuxError, SourceInput

    root, playlist = _make_bluray_tree(tmp_path, items=[("00001", 10.0)])
    work = root / "BDMV" / "STREAM" / "travail"
    track = _track(0)
    config = RemuxConfig([SourceInput(playlist, 0, [track])], tmp_path / "remux.mkv", [(0, 0, track.entry_id)],
                         work_dir=work)
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe")
    assert any(error.startswith("Dossier de travail") for error in workflow.validate(config))
    with pytest.raises(RemuxError, match="Dossier de travail"):
        workflow.run(config, existing=ExistingPolicy("allow"))
    assert not work.exists()


def test_remux_disc_guards_keep_output_and_work_dir_results_apart(tmp_path: Path, monkeypatch) -> None:
    """Sortie dans ``BDMV`` et dossier de travail hors du disque : aucune sonde d'écriture dans ``BDMV`` ; dossier de
    travail par défaut (dossier temporaire du système) sous ``BDMV`` : refusé lui aussi."""
    import tempfile

    from core.workflows.remux import RemuxWorkflow
    from core.workflows.remux_models import RemuxConfig, SourceInput

    root, playlist = _make_bluray_tree(tmp_path, items=[("00001", 10.0)])
    track = _track(0)
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe")
    probed: list[Path] = []
    monkeypatch.setattr(workflow, "_is_dir_writable", lambda path: probed.append(Path(path)) or True)
    inside = RemuxConfig([SourceInput(playlist, 0, [track])], root / "BDMV" / "STREAM" / "remux.mkv",
                         [(0, 0, track.entry_id)], work_dir=tmp_path / "travail")
    assert any("désigne un fichier du disque" in error for error in workflow.validate(inside))
    assert not [path for path in probed if "BDMV" in path.parts]
    # Premier appel de ``gettempdir`` (cache vide) : il écrirait une sonde dans ses candidats ; ``TMPDIR`` sous
    # ``BDMV`` est refusé avant, rien n'y est écrit.
    stream = root / "BDMV" / "STREAM"
    before = sorted(stream.iterdir())
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setenv("TMPDIR", str(stream))
    default = RemuxConfig([SourceInput(playlist, 0, [track])], tmp_path / "remux.mkv", [(0, 0, track.entry_id)])
    assert any(error.startswith("Dossier de travail") for error in workflow.validate(default))
    assert sorted(stream.iterdir()) == before
    assert tempfile.tempdir is None
    # Dossier temporaire déjà retenu par le processus : contrôlé tel quel.
    monkeypatch.setattr(tempfile, "tempdir", str(stream))
    assert any(error.startswith("Dossier de travail") for error in workflow.validate(default))


def test_disc_guard_refuses_aliases_of_the_files_read_by_the_playlist(tmp_path: Path) -> None:
    """Fichiers lus par la playlist protégés hors de l'arborescence : lien physique, copie vue par un autre montage
    (même taille, mêmes extrémités), structure de disque par un autre chemin ; un fichier sans rapport passe."""
    import os

    from core.bluray import disc_write_conflict

    root, playlist = _make_bluray_tree(tmp_path, items=[("00001", 10.0)])
    clip = root / "BDMV" / "STREAM" / "00001.m2ts"
    clip.write_bytes(bytes(range(256)) * 600)
    outside = tmp_path / "out"
    outside.mkdir()
    hard = outside / "lien.mkv"
    os.link(clip, hard)
    assert "lu sur le disque" in (disc_write_conflict(hard, [playlist]) or "")
    copy = outside / "copie.mkv"
    copy.write_bytes(clip.read_bytes())
    assert "peut-être identique" in (disc_write_conflict(copy, [playlist]) or "")
    mounted = tmp_path / "smb" / "Disque" / "BDMV" / "STREAM" / "film.mkv"
    assert "structure Blu-ray" in (disc_write_conflict(mounted, [playlist]) or "")
    other = outside / "autre.mkv"
    other.write_bytes(bytes(len(clip.read_bytes())))
    assert disc_write_conflict(other, [playlist]) is None
    assert disc_write_conflict(outside / "neuf.mkv", [playlist]) is None
    assert disc_write_conflict(mounted, [tmp_path / "film.mkv"]) is None  # aucune playlist : garde sans objet


def test_disc_guard_follows_directory_aliases(tmp_path: Path) -> None:
    """Dossier ``BDMV/STREAM`` vu par un lien de répertoire sous un nom ordinaire : refusé pour un fichier neuf."""
    from core.bluray import disc_write_conflict

    root, playlist = _make_bluray_tree(tmp_path, items=[("00001", 10.0)])
    alias = tmp_path / "alias"
    alias.symlink_to(root / "BDMV" / "STREAM", target_is_directory=True)
    assert "Blu-ray" in (disc_write_conflict(alias / "film.mkv", [playlist]) or "")


def test_disc_guard_resolves_parent_segments_and_preview_knows_object_audio(tmp_path: Path) -> None:
    """``BDMV/STREAM/../../x.json`` désigne la racine du disque (acceptée) ; aperçu natif : un TrueHD Atmos avancé
    n'est pas annoncé réécrit (décalage simple, comme l'exécution)."""
    from core.bluray import disc_write_conflict
    from core.workflows.common.sync_rewrite import planned_rewrite_codec

    root, playlist = _make_bluray_tree(tmp_path, items=[("00001", 10.0)])
    assert disc_write_conflict(root / "BDMV" / "STREAM" / ".." / ".." / "test.json", [playlist]) is None
    assert planned_rewrite_codec("TRUEHD", "TRUEHD", preserve_source=True, advanced_audio=True, offset_ms=-200,
                                 native=True, source="film.mkv", object_audio=True) is None


def test_disc_guard_survives_a_symlink_loop_and_preview_knows_eac3_atmos(tmp_path: Path) -> None:
    """Lien en boucle dans ``BDMV`` : garde rendue sans erreur ; E-AC-3 Atmos avancé en natif : aucune réécriture
    annoncée (décalage simple, comme l'exécution)."""
    import os

    from core.bluray import disc_write_conflict
    from core.workflows.common.sync_rewrite import planned_rewrite_codec

    root, playlist = _make_bluray_tree(tmp_path, items=[("00001", 10.0)])
    os.symlink("boucle", root / "BDMV" / "boucle")
    assert disc_write_conflict(tmp_path / "sortie.mkv", [playlist]) is None
    assert planned_rewrite_codec("EAC3", "AAC", preserve_source=False, advanced_audio=True, offset_ms=-200,
                                 native=True, source="film.mkv", object_audio=True) is None


def test_disc_guard_survives_a_looping_disc_root_folder(tmp_path: Path) -> None:
    """``CERTIFICATE`` lien vers lui-même : la garde d'une sortie extérieure au disque répond sans erreur."""
    import os

    from core.bluray import disc_write_conflict

    root, playlist = _make_bluray_tree(tmp_path, items=[("00001", 10.0)])
    os.symlink("CERTIFICATE", root / "CERTIFICATE")
    assert disc_write_conflict(tmp_path / "sortie.mkv", [playlist]) is None


def test_batch_never_creates_a_generated_output_folder_inside_the_disc_tree(tmp_path: Path, monkeypatch) -> None:
    """Lot dont la sortie générée tombe sous ``BDMV`` : aucun dossier créé avant le refus du remux."""
    import json
    from types import SimpleNamespace

    import cli.batch as cli_batch

    root, playlist = _make_bluray_tree(tmp_path, items=[("00001", 10.0)])
    target = root / "BDMV" / "STREAM" / "sorties"
    seen: list[Path] = []
    monkeypatch.setattr(cli_batch, "build_remux_config", lambda job, config, options, logger: SimpleNamespace(
        output=Path(job["output"]), sources=[SimpleNamespace(path=playlist)], allow_missing_output_dir=False))

    def run(config, options, logger, remux_config, **kwargs):  # remux refusé : dossier jamais créé avant
        seen.append(remux_config.output)
        assert not target.exists()
        return 4

    monkeypatch.setattr(cli_batch, "run_remux_config", run)
    template = tmp_path / "t.json"
    template.write_text(json.dumps({"version": 1}), encoding="utf-8")
    batch = tmp_path / "b.json"
    batch.write_text(json.dumps({"jobs": [{"sources": [str(playlist)]}]}), encoding="utf-8")
    cli_batch.run_batch(template_path=str(template), batch_path=str(batch), cli_inputs=None, input_dirs=None,
                        recursive=False, include_patterns=None, exclude_patterns=None, output_dir=str(target),
                        dry_run=False, force=False, continue_on_error=False, summary_path=None, config=None,
                        options=None, logger=SimpleNamespace(emit=lambda *a, **k: None))
    assert seen and seen[0].parent == target and not target.exists()
