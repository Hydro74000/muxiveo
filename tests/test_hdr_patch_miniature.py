"""HDR Studio, écriture du fichier corrigé : outils lancés sur la miniature de la piste, sortie identique au passage du
flux complet, repli quand la piste n'admet pas de miniature, piste compressée par le conteneur réécrite en clair."""
from __future__ import annotations

import dataclasses
import zlib
from pathlib import Path

import pytest

import core.hdr_inspection.patch as patch_module
from core.hdr_inspection.patch import Hdr10PlusEdit, MetadataPatcher, PatchCancelled, PatchError, PatchPlan, StaticEdit
from core.matroska.ebml import element, uint_element
from core.matroska.hevc import miniature
from core.matroska.mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack
from core.matroska.reader import MatroskaReader
from core.matroska.writer import MatroskaWriter
from core.workflows.encode.runtime.dovi_rpu_gaps import scan_rpu_gaps
from core.workflows.merge_dovi_align.presence import has_rpu, scan_matroska_presence
from tests.test_matroska_miniature import _HVCC, _nal, _payload, _pictures, _slice, _track, _write

_ZLIB = element(b"\x6d\x80", element(b"\x62\x40", element(b"\x50\x34", uint_element(b"\x42\x54", 0))))


def _annexb(mkv: Path, track_index: int) -> bytes:
    reader = MatroskaReader(mkv)
    track = reader.tracks()[track_index]
    stream = b""
    for block in reader.blocks(track_numbers={track.number}):
        cursor = 0
        if not track.codec_private:
            stream += block.payload
            continue
        while cursor < len(block.payload):
            size = int.from_bytes(block.payload[cursor:cursor + 4], "big")
            stream += b"\0\0\0\1" + block.payload[cursor + 4:cursor + 4 + size]
            cursor += 4 + size
    return stream


class _Tools:
    """FFmpeg (copie Annex B) et hdr10plus_tool remove (un SEI ajouté à chaque image) simulés."""

    def __init__(self, edit=lambda pictures: pictures) -> None:
        self.edit, self.read, self.extracted = edit, 0, []

    def __call__(self, cmd):
        if cmd[0] == "ffmpeg":
            source, index = Path(cmd[cmd.index("-i") + 1]), int(cmd[cmd.index("-map") + 1].split(":")[1])
            stream = _annexb(source, index)
            self.extracted.append(source.name)
            Path(cmd[-1]).write_bytes(stream)
            return ""
        stream = Path(cmd[cmd.index("-i") + 1]).read_bytes()
        self.read += len(stream)
        start = b"\0\0\0\1" + _nal(35, b"")
        pictures = self.edit([start + part for part in stream.split(start)[1:]])
        sei = b"\0\0\0\1" + _nal(39, bytes([4, 2, 0x11, 0x22, 0x80]))
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"".join(
            picture.replace(b"\0\0\0\1\x02\x01\x80", sei + b"\0\0\0\1\x02\x01\x80", 1)
            .replace(b"\0\0\0\1\x26\x01\x80", sei + b"\0\0\0\1\x26\x01\x80", 1) for picture in pictures))
        return ""


def _patch(tmp_path: Path, source: Path, tools: _Tools, *, index: int = 0, name: str = "out.mkv", **kwargs) -> Path:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    patcher = MetadataPatcher(ffmpeg_bin="ffmpeg", dovi_tool_bin="dovi_tool", hdr10plus_bin="hdr10plus_tool",
                              run_cmd=tools, work_dir=work, **kwargs)
    try:
        return patcher.run(PatchPlan(source, index, tmp_path / name, hdr10plus=Hdr10PlusEdit(remove=True),
                                     static=StaticEdit(640, 120)))
    finally:
        assert not list(work.iterdir()) and not list(tmp_path.glob("*.partial"))


def _no_miniature(*_args, **_kwargs):
    raise miniature.MiniatureError("sans miniature")


@pytest.fixture(autouse=True)
def _fixed_dates(monkeypatch):
    """Date des statistiques Matroska figée : comparaisons à l'octet."""
    import core.matroska.writer as writer

    real = writer.datetime

    class _Clock(real):
        @classmethod
        def now(cls, tz=None):
            return real(2026, 1, 1, tzinfo=tz)

    monkeypatch.setattr(writer, "datetime", _Clock)


@pytest.mark.parametrize("index", [0, 1])
def test_output_identical_to_the_whole_stream_in_a_file_with_other_tracks(tmp_path, monkeypatch, index):
    """Piste vidéo de rang quelconque : seules quelques centaines d'octets par image passent par les outils."""
    video, audio = _track(1 + index), _track(2 - index, kind=2, private=b"\x11\x90")
    source = _write(tmp_path / "film.mkv", _pictures(8), tracks=(audio, video) if index else (video, audio))
    tools = _Tools()
    small = _patch(tmp_path, source, tools, index=index, name="petit.mkv").read_bytes()
    assert tools.extracted == ["miniature.mkv"] and tools.read < source.stat().st_size / 8
    monkeypatch.setattr(miniature, "write_miniature", _no_miniature)
    whole = _Tools()
    assert _patch(tmp_path, source, whole, index=index, name="grand.mkv").read_bytes() == small
    assert whole.extracted == ["film.mkv"]


def test_track_without_hvcc_uses_the_whole_stream(tmp_path):
    pictures = _pictures(3)
    source = tmp_path / "film.mkv"
    track = _track(private=b"")
    MatroskaWriter().write(MatroskaMuxPlan(
        output=source, tracks=(MatroskaMuxTrack(source=source, source_track=track, output_number=1, output_uid=1),),
        packets=tuple(MatroskaMuxPacket(1, _block, i) for i, _block in enumerate(_annexb_blocks(pictures)))))
    tools = _Tools()
    _patch(tmp_path, source, tools)
    assert tools.extracted == ["film.mkv"]


def _annexb_blocks(pictures):
    from core.matroska.reader import MatroskaBlock

    for index, picture in enumerate(pictures):
        yield MatroskaBlock(track_number=1, timestamp_ms=index * 40, flags=0x80,
                            payload=b"".join(b"\0\0\0\1" + nal for nal in picture))


@pytest.mark.parametrize("edit", [
    pytest.param(lambda p: p[:-1], id="image perdue"),
    pytest.param(lambda p: [p[0], p[2], p[1], *p[3:]], id="images permutées"),
    pytest.param(lambda p: [*p, p[-1]], id="image en trop"),
])
def test_altered_stream_is_refused_and_nothing_is_published(tmp_path, edit):
    source = _write(tmp_path / "film.mkv", _pictures(5))
    with pytest.raises(PatchError):
        _patch(tmp_path, source, _Tools(edit))
    assert not (tmp_path / "out.mkv").exists()


def test_space_needed_is_the_output_alone(tmp_path, monkeypatch):
    """MKV : une copie du fichier ; piste sans miniature : le flux entier est de nouveau compté."""
    source = _write(tmp_path / "film.mkv", _pictures(8))
    monkeypatch.setattr(patch_module, "_MINIATURE_MARGIN", 0)
    monkeypatch.setattr(patch_module, "_free_bytes", lambda _path: int(1.1 * source.stat().st_size))
    _patch(tmp_path, source, _Tools())
    monkeypatch.setattr(miniature, "write_miniature", _no_miniature)
    tools = _Tools()
    with pytest.raises(PatchError, match="Espace insuffisant|space"):
        _patch(tmp_path, source, tools, name="autre.mkv")
    assert not tools.extracted


@pytest.mark.parametrize("checks", range(1, 18))
def test_cancelled_at_any_moment(tmp_path, checks):
    """Annulation vue au n-ième contrôle (miniature, outils, écriture) : toujours PatchCancelled, rien de publié."""
    source = _write(tmp_path / "film.mkv", _pictures(8))
    calls = iter([False] * checks)
    with pytest.raises(PatchCancelled):
        _patch(tmp_path, source, _Tools(), cancelled=lambda: next(calls, True))
    assert not (tmp_path / "out.mkv").exists()


def test_track_compressed_by_the_container_is_rewritten_in_clear(tmp_path):
    """Avant : images écrites en clair sous une piste annoncée compressée, donc illisibles, et RPU jugés absents."""
    pictures = [[*picture, _nal(62, b"\x19" * 30)] for picture in _pictures(4)]
    plain = _write(tmp_path / "clair.mkv", pictures)
    track = _track(private=_HVCC)
    packed = dataclasses.replace(track, raw_entry=track.raw_entry + _ZLIB)
    source = tmp_path / "film.mkv"
    MatroskaWriter().write(MatroskaMuxPlan(
        output=source, tracks=(MatroskaMuxTrack(source=source, source_track=packed, output_number=1, output_uid=1),),
        packets=tuple(MatroskaMuxPacket(1, dataclasses.replace(block, payload=zlib.compress(block.payload)), i)
                      for i, block in enumerate(MatroskaReader(plain).blocks()))))
    assert scan_rpu_gaps(source, 0).missing == () == scan_matroska_presence(source, 0, has_rpu).missing

    class _Unpacking(_Tools):
        def __call__(self, cmd):  # FFmpeg décompresse la piste
            if cmd[0] == "ffmpeg":
                assert Path(cmd[cmd.index("-i") + 1]) == source
                cmd = [str(plain) if part == str(source) else part for part in cmd]
            return super().__call__(cmd)

    output = _patch(tmp_path, source, _Unpacking())
    assert MatroskaReader(output).content_encodings_by_track() == [(False, False)]
    kept = [slices for slices in (_payload([n for n in p if n[0] >> 1 < 32]) for p in pictures)]
    for block, slices in zip(MatroskaReader(output).blocks(), kept, strict=True):
        assert slices in block.payload


def test_slice_helper_keeps_the_marker_used_by_the_simulated_tool():
    assert _slice(1, 10, 0).startswith(b"\x02\x01\x80") and _slice(19, 10, 0).startswith(b"\x26\x01\x80")
