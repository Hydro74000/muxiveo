"""Intégration : HEVC brut remuxé par les deux backends (cadence du flux, images B, Dolby Vision, annulation)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from core.inspector import FileInspector
from core.matroska.hevc.access_units import iter_hevc_access_units
from core.workflows import remux_raw_video
from core.workflows.remux import RemuxWorkflow
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
from tests.integration._synth import wait_task

FRAMES = 60
_X265 = "log-level=none:repeat-headers=1:keyint=24"

pytestmark = pytest.mark.skipif(not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe", "mediainfo")),
                                reason="FFmpeg et MediaInfo requis")


@pytest.fixture(autouse=True)
def _qt_app(qt_app):
    return qt_app


def _run(*cmd: object) -> str:
    return subprocess.run([str(part) for part in cmd], check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL).stdout


def _x265(path: Path, params: str, *pre: str) -> Path:
    _run("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24000/1001", "-frames:v", FRAMES,
         "-pix_fmt", "yuv420p10le", "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", f"{_X265}:{params}", *pre,
         path)
    return path


@pytest.fixture(scope="module")
def media(tmp_path_factory) -> dict[str, Path]:
    work = tmp_path_factory.mktemp("brut")
    sound = work / "son.mkv"
    _run("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=d=2.5", "-c:a", "aac", sound)
    return {"sans_b": _x265(work / "sans_b.hevc", "bframes=0"),
            "images_b": _x265(work / "images_b.hevc", "bframes=3:open-gop=1"),
            "sans_cadence": _x265(work / "sans_cadence.hevc", "bframes=3:vui-timing-info=0"), "son": sound}


def _remux(tmp_path: Path, backend: str, paths: list[Path], *, refused: tuple[str, ...] = (), cancel: bool = False,
           ) -> tuple[Path, dict, list[str]]:
    sources, order = [], []
    for index, path in enumerate(paths):
        info = FileInspector().inspect(path)
        tracks = [TrackEntry(track.index, kind, track.codec, "", "und", "")
                  for kind, listed in (("video", info.video_tracks), ("audio", info.audio_tracks)) for track in listed]
        sources.append(SourceInput(path=path, file_index=index, tracks=tracks))
        order.extend((index, track.mkv_tid, track.entry_id) for track in tracks if track.track_type not in refused)
    output = tmp_path / f"{backend}.mkv"
    config = RemuxConfig(sources=sources, output=output, track_order=order, keep_chapters=True, mux_backend=backend,
                         work_dir=tmp_path / "work")
    workflow, messages = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe"), []
    workflow.log_message.connect(lambda level, text: messages.append(f"{level} {text}"))
    signals = workflow.run(config)
    if cancel:
        signals.cancel()
    return output, wait_task(signals, timeout=120.0), messages


def _packets(path: Path, stream: str) -> list[int]:
    out = _run("ffprobe", "-v", "error", "-select_streams", stream, "-show_entries", "packet=pts_time", "-of", "csv=p=0",
               path)
    return [round(float(line.strip(",")) * 1000) for line in out.splitlines() if line.strip(",")]


def _pictures(path: Path) -> list[str]:
    return [line.split(",")[-1].strip() for line in _run(
        "ffmpeg", "-v", "error", "-i", path, "-map", "0:v:0", "-f", "framemd5", "-").splitlines()
        if not line.startswith("#")]


@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
@pytest.mark.parametrize("name", ["sans_b", "images_b"])
def test_raw_hevc_keeps_its_rate_and_its_pictures(tmp_path: Path, media, backend: str, name: str) -> None:
    """23,976 i/s annoncés par le flux : FFmpeg en faisait 25 sans images B et refusait les images B."""
    output, state, _messages = _remux(tmp_path, backend, [media[name], media["son"]])
    assert state["failed"] is None, state["failed"]
    times = _packets(output, "v:0")
    assert sorted(times) == pytest.approx([rank * 1001 / 24 for rank in range(FRAMES)], abs=1)
    assert (times != sorted(times)) == (name == "images_b")          # images B écrites dans l'ordre de décodage
    assert _pictures(output) == _pictures(media[name])               # même contenu, même ordre d'affichage
    sound, expected = _packets(output, "a:0")[:3], _packets(media["son"], "a:0")[:3]
    # FFmpeg 6 ramène lui-même à zéro une amorce audio négative ; l'assembleur natif la garde partout.
    if backend == "ffmpeg" and re.match(r"ffmpeg version n?6\.", _run("ffmpeg", "-version")):
        expected = [time - expected[0] for time in expected]
    assert sound == expected
    stream = json.loads(_run("ffprobe", "-v", "error", "-show_streams", "-of", "json", output))["streams"][0]
    assert stream["avg_frame_rate"] == "24000/1001"
    assert not list((tmp_path / "work").rglob("raw_*"))


def test_undeclared_rate_is_reported(tmp_path: Path, media) -> None:
    output, state, messages = _remux(tmp_path, "native", [media["sans_cadence"]])
    assert state["failed"] is None, state["failed"]
    assert sorted(_packets(output, "v:0")) == [40 * rank for rank in range(FRAMES)]
    assert any(text.startswith("WARN") and "sans_cadence.hevc" in text for text in messages)


def test_stream_cut_on_an_open_gop_starts_at_its_first_shown_picture(tmp_path: Path, media) -> None:
    """Coupe sur une CRA : ses RASL, sans références, ne sont affichées par aucun lecteur ; les dater retardait
    toute la vidéo."""
    units = list(iter_hevc_access_units(media["images_b"]))
    cut = next(index for index, unit in enumerate(units) if any(nal.nal_type == 21 for nal in unit.nal_units))
    source = tmp_path / "coupe.hevc"
    source.write_bytes(b"".join(unit.payload for unit in units[cut:]))
    output, state, _messages = _remux(tmp_path, "native", [source])
    assert state["failed"] is None, state["failed"]
    pictures = _pictures(output)
    assert pictures == _pictures(source) and len(pictures) < len(units) - cut
    assert sorted(_packets(output, "v:0")) == pytest.approx([rank * 1001 / 24 for rank in range(len(pictures))], abs=1)


def test_joined_streams_keep_their_own_rates(tmp_path: Path, media) -> None:
    second = tmp_path / "30.hevc"
    _run("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30", "-frames:v", FRAMES, "-pix_fmt",
         "yuv420p10le", "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", f"{_X265}:bframes=3", second)
    source = tmp_path / "deux.hevc"
    source.write_bytes(media["images_b"].read_bytes() + second.read_bytes())
    output, state, _messages = _remux(tmp_path, "native", [source])
    assert state["failed"] is None, state["failed"]
    joint = FRAMES * 1001 / 24
    assert sorted(_packets(output, "v:0")) == pytest.approx(
        [rank * 1001 / 24 for rank in range(FRAMES)] + [joint + rank * 1000 / 30 for rank in range(FRAMES)], abs=1)


def test_space_is_counted_for_all_prepared_streams(tmp_path: Path, media, monkeypatch) -> None:
    sources = [media["sans_b"], media["images_b"]]
    needed = 2 * sum(remux_raw_video._with_margin(path.stat().st_size) for path in sources)
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(remux_raw_video.shutil, "disk_usage", lambda _path: usage._replace(free=needed - 1))
    monkeypatch.setattr(remux_raw_video, "write_dated_mkv", lambda *_a, **_k: pytest.fail("écriture commencée"))
    _output, state, _messages = _remux(tmp_path, "native", sources)
    assert "sans_b.hevc, images_b.hevc" in str(state["failed"])


@pytest.mark.usefixtures("french_messages")
def test_space_is_checked_on_the_output_volume(tmp_path: Path, media, monkeypatch) -> None:
    sources = [media["sans_b"], media["images_b"]]
    needed = sum(remux_raw_video._with_margin(path.stat().st_size) for path in sources)
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(remux_raw_video, "_same_volume", lambda *_a: False)
    monkeypatch.setattr(remux_raw_video.shutil, "disk_usage",
                        lambda path: usage._replace(free=needed - (Path(path) == tmp_path)))
    monkeypatch.setattr(remux_raw_video, "write_dated_mkv", lambda *_a, **_k: pytest.fail("écriture commencée"))
    _output, state, _messages = _remux(tmp_path, "native", sources)
    assert "à côté de la sortie" in str(state["failed"])


@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_unselected_raw_video_is_not_read(tmp_path: Path, media, backend: str, monkeypatch) -> None:
    """Vidéo brute décochée, première source : rien à y prendre, les autres pistes sortent seules."""
    monkeypatch.setattr(remux_raw_video, "raw_frame_rate", lambda *_a, **_k: pytest.fail("source lue"))
    output, state, _messages = _remux(tmp_path, backend, [media["images_b"], media["son"]], refused=("video",))
    assert state["failed"] is None, state["failed"]
    assert _packets(output, "a:0") and not _packets(output, "v:0")


@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_cancelled_preparation_leaves_nothing(tmp_path: Path, media, backend: str) -> None:
    output, state, _messages = _remux(tmp_path, backend, [media["images_b"]], cancel=True)
    assert state["cancelled"], state
    assert not output.exists() and not list(tmp_path.rglob("raw_*"))


@pytest.mark.usefixtures("french_messages")
@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_preview_reads_the_dated_video(tmp_path: Path, media, backend: str) -> None:
    track = TrackEntry(0, "video", "hevc", "", "und", "")
    config = RemuxConfig(sources=[SourceInput(path=media["images_b"], file_index=0, tracks=[track])],
                         output=tmp_path / "o.mkv", track_order=[(0, 0, track.entry_id)], mux_backend=backend)
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe")
    text = workflow.preview_command(config)
    assert "raw_0.mkv" in text and "# images_b.hevc, flux sans horodatage" in text
    assert str(media["images_b"]) not in text
    assert workflow.execution_preview(config)["preparation_commands"] == []


@pytest.mark.usefixtures("french_messages")
@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_raw_h264_with_reordered_pictures_says_why(tmp_path: Path, backend: str) -> None:
    source = tmp_path / "b.h264"
    _run("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=1", "-pix_fmt", "yuv420p",
         "-c:v", "libx264", "-bf", "3", source)
    _output, state, _messages = _remux(tmp_path, backend, [source])
    assert state["failed"] and "b.h264 est un flux H.264 brut à images B" in state["failed"][0]


@pytest.mark.skipif(not shutil.which("dovi_tool"), reason="dovi_tool requis")
@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
@pytest.mark.parametrize(("transfer", "compat"), [("smpte2084", 1), ("arib-std-b67", 4)])
def test_raw_dolby_vision_is_signalled(tmp_path: Path, backend: str, transfer: str, compat: int) -> None:
    base = _x265(tmp_path / "base.hevc", f"bframes=3:colorprim=bt2020:colormatrix=bt2020nc:transfer={transfer}")
    (tmp_path / "p8.json").write_text(json.dumps({"cm_version": "V40", "profile": "8.1", "length": FRAMES}))
    _run("dovi_tool", "generate", "-j", tmp_path / "p8.json", "-o", tmp_path / "p8.bin")
    source = tmp_path / "p8.hevc"
    _run("dovi_tool", "inject-rpu", "-i", base, "-r", tmp_path / "p8.bin", "-o", source)
    output, state, _messages = _remux(tmp_path, backend, [source])
    assert state["failed"] is None, state["failed"]
    video = FileInspector().inspect(output).video_tracks[0]
    assert (video.dovi_profile, video.dovi_compat_id) == (8, compat)
    _run("dovi_tool", "extract-rpu", "-i", output, "-o", tmp_path / "relu.bin")
    assert (tmp_path / "relu.bin").read_bytes() == (tmp_path / "p8.bin").read_bytes()
