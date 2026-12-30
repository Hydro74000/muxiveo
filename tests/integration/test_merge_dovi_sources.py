"""Merge DoVi selon les sources : Film 1 HEVC brut, fichiers à deux pistes vidéo HEVC, Film 1 SDR réencodé."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from core.inspector import FileInspector
from core.matroska.hevc.access_units import iter_hevc_access_units
from core.matroska.hevc.poc import iter_pictures
from core.matroska.hevc.raw_stream import display_ranks
from core.workflows.encode.runtime.frame_count_guard import MetadataAdjustment
from tests.integration import test_merge_dovi_e2e as e2e

FRAMES = e2e._FRAMES
pytestmark = e2e.pytestmark


def _packets(path: Path, stream: str = "v:0") -> list[int]:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries", "packet=pts_time",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True).stdout
    return [round(float(line.strip(",")) * 1000) for line in out.splitlines() if line.strip(",")]


def _pictures(path: Path, stream: str = "v:0") -> list[str]:
    """Images décodées, dans l'ordre des horodatages du conteneur."""
    out = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:{stream}", "-f", "framemd5", "-"],
                         capture_output=True, text=True, check=True).stdout
    return [line.split(",")[-1].strip() for line in out.splitlines() if not line.startswith("#")]


def _raw(path: Path) -> Path:
    raw = path.with_suffix(".hevc")
    e2e._run(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-map", "0:v:0", "-c", "copy", "-f", "hevc", str(raw)])
    return raw


def _two_videos(path: Path, first: Path, second: Path) -> Path:
    e2e._run(["ffmpeg", "-v", "error", "-y", "-i", str(first), "-i", str(second), "-map", "0:v:0", "-map", "1:v:0",
              "-map", "0:a?", "-c", "copy", str(path)])
    return path


def _merge(qt_app, root: Path, film1: Path, film2: Path) -> Path:
    result = e2e._run_workflow(qt_app, root, film1, film2, MetadataAdjustment.EXACT)
    assert result.get("status") == "finished", result
    return Path(result["out"])


def test_raw_film1_keeps_its_rate_and_its_picture_order(qt_app, tmp_path: Path) -> None:
    film1 = e2e._film1(tmp_path)
    output = _merge(qt_app, tmp_path, _raw(film1), e2e._film2_dovi(tmp_path, FRAMES))
    times = _packets(output)
    assert times != sorted(times), "source sans images B : le test ne prouve rien"
    assert sorted(times) == pytest.approx([rank * 1001 / 24 for rank in range(FRAMES)], abs=1)
    assert _pictures(output) == _pictures(film1)
    video = FileInspector().inspect(output).video_tracks[0]
    assert (video.dovi_profile, video.dovi_compat_id, video.frame_rate) == (8, 1, "24000/1001")


@pytest.mark.parametrize("which", ["film1", "film2"])
def test_first_of_two_hevc_tracks_is_used(qt_app, tmp_path: Path, which: str) -> None:
    """MediaInfo colle les valeurs des deux pistes (« HEVCHEVC ») : le fichier était refusé."""
    film1, film2 = e2e._film1(tmp_path), tmp_path / "film2.mkv"
    e2e._run(["ffmpeg", "-v", "error", "-y", "-r", "24000/1001", "-i", str(e2e._film2_dovi(tmp_path, FRAMES)), "-c", "copy",
              "-bsf:v", "setts=ts=N*DURATION", str(film2)])
    other = tmp_path / "autre.mkv"
    e2e._run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "mandelbrot=s=640x360:r=25", "-frames:v", "30",
              *e2e._encoder(), str(other)])
    expected = _pictures(film1)
    if which == "film1":
        film1 = _two_videos(tmp_path / "film1_deux.mkv", film1, other)
    else:
        film2 = _two_videos(tmp_path / "film2_deux.mkv", film2, other)
    output = _merge(qt_app, tmp_path, film1, film2)
    assert _pictures(output) == expected
    info = FileInspector().inspect(output)
    assert (info.video_tracks[0].width, info.video_tracks[0].height) == (320, 180)
    assert e2e._rpu_frames(output, tmp_path) == FRAMES


def test_reencoded_sdr_film1_keeps_its_picture_order(qt_app, tmp_path: Path) -> None:
    """Film 1 SDR sans images B, converti avec images B : les dates suivaient l'ordre de décodage de l'original."""
    film1 = tmp_path / "sdr.mkv"
    e2e._run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24000/1001", "-frames:v",
              str(FRAMES), "-vf", "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709,format=yuv420p",
              "-c:v", "libx265", "-x265-params", "log-level=none:bframes=0:colorprim=bt709:transfer=bt709:colormatrix=bt709",
              str(film1)])
    film2 = tmp_path / "hdr.mkv"
    e2e._run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24000/1001", "-frames:v",
              str(FRAMES), "-pix_fmt", "yuv420p10le", "-c:v", "libx265", "-x265-params",
              "log-level=none:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:"
              "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50):max-cll=1000,400",
              str(film2)])
    output = _merge(qt_app, tmp_path, film1, film2)
    times = _packets(output)
    assert times != sorted(times), "conversion sans images B : le test ne prouve rien"
    assert sorted(times) == sorted(_packets(film1))
    shown = [rank for _time, rank in sorted((time, rank) for rank, time in enumerate(times))]
    assert [_display_ranks(output)[index] for index in shown] == list(range(FRAMES))


def _display_ranks(path: Path) -> list[int]:
    return display_ranks(key for key, _kinds in iter_pictures(_raw(path)))


def _x265(path: Path, rate: str, frames: int, *, hdr: bool, params: str = "") -> Path:
    colour = ("colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:"
              "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50):max-cll=1000,400"
              if hdr else "colorprim=bt709:transfer=bt709:colormatrix=bt709")
    e2e._run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=320x180:r={rate}", "-frames:v",
              str(frames), "-pix_fmt", "yuv420p10le", "-c:v", "libx265", "-x265-params",
              f"log-level=none:repeat-headers=1:{colour}{params}", str(path)])
    return path


def test_raw_film1_cut_on_an_open_gop(qt_app, tmp_path: Path) -> None:
    """Images de tête jamais affichées (RASL) : ni datées, ni écrites, ni comptées."""
    whole = _x265(tmp_path / "entier.hevc", "24", 72, hdr=True, params=":keyint=24:min-keyint=24:open-gop=1:bframes=3")
    units = list(iter_hevc_access_units(whole))
    cut = next(index for index, unit in enumerate(units) if any(nal.nal_type == 21 for nal in unit.nal_units))
    film1 = tmp_path / "coupe.hevc"
    film1.write_bytes(b"".join(unit.payload for unit in units[cut:]))
    shown = _pictures(film1)
    assert 0 < len(shown) < len(units) - cut, "aucune image de tête : le test ne prouve rien"
    output = _merge(qt_app, tmp_path, film1, e2e._film2_dovi(tmp_path, len(shown)))
    assert _pictures(output) == shown
    assert sorted(_packets(output)) == pytest.approx([rank * 1000 / 24 for rank in range(len(shown))], abs=1)
    assert e2e._rpu_frames(output, tmp_path) == len(shown)


def test_reencoded_raw_sdr_film1_keeps_each_rate(qt_app, tmp_path: Path) -> None:
    """24 puis 30 i/s : la conversion dupliquait des images pour rendre la cadence constante."""
    parts = [_x265(tmp_path / f"{rate}.hevc", rate, count, hdr=False) for rate, count in (("24", 48), ("30", 60))]
    film1 = tmp_path / "sdr.hevc"
    film1.write_bytes(b"".join(part.read_bytes() for part in parts))
    output = _merge(qt_app, tmp_path, film1, _x265(tmp_path / "hdr.mkv", "24", 24, hdr=True))
    times = _packets(output)
    assert sorted(times) == pytest.approx([rank * 1000 / 24 for rank in range(48)]
                                          + [2000 + rank * 1000 / 30 for rank in range(60)], abs=1)
    ranks = _display_ranks(output)
    assert [ranks[index] for _time, index in sorted((time, index) for index, time in enumerate(times))] == list(range(108))
