"""HDR de chaque piste d'un fichier à plusieurs vidéos, lu par les vraies sondes."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from core.inspector import FileInspector, HDRType
from core.workflows.encode.planning.track_settings import extract_hdr_meta_fields

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe", "mediainfo")), reason="outils média absents")

_PQ = ":colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:hdr-opt=1:repeat-headers=1:master-display={}:max-cll={}"
_MASTER = "G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L({},50)"


def _clip(path, params: str = "") -> None:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=0.5", "-pix_fmt",
         "yuv420p10le", "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", f"log-level=none{params}", str(path)], check=True, stdin=subprocess.DEVNULL)


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0)])
@pytest.mark.parametrize("suffix", [".mkv", ".mp4", ".ts"])
def test_each_track_keeps_its_own_hdr_and_static_values(tmp_path, order, suffix):
    clips = [tmp_path / f"{name}.mkv" for name in ("sdr", "sombre", "clair")]
    _clip(clips[0])
    _clip(clips[1], _PQ.format(_MASTER.format(10000000), "600,100"))
    _clip(clips[2], _PQ.format(_MASTER.format(40000000), "3000,400"))
    source = tmp_path / f"source{suffix}"
    subprocess.run(["ffmpeg", "-v", "error", "-y", *(a for i in order for a in ("-i", str(clips[i]))),
                    *(a for i in range(3) for a in ("-map", f"{i}:v:0")), "-c", "copy", str(source)],
                   check=True, stdin=subprocess.DEVNULL)

    info = FileInspector().inspect(source)

    assert [t.hdr_type for t in info.video_tracks] == [(HDRType.NONE, HDRType.HDR10, HDRType.HDR10)[i] for i in order]
    streams = [t.raw for t in info.video_tracks]
    values = [extract_hdr_meta_fields(raw, mediainfo_json=info.mediainfo_json, streams=streams) for raw in streams]
    expected = [("", ""), (_MASTER.format(10000000), "600,100"), (_MASTER.format(40000000), "3000,400")]
    assert values == [expected[i] for i in order]
