"""Miniature d'une piste HEVC : même fichier final qu'une réécriture depuis le flux complet, refus stricts."""
from __future__ import annotations

import random
from collections.abc import Callable
from pathlib import Path

import pytest

from core.matroska.ebml import ascii_element, binary_element, uint_element
from core.matroska.editors.dovi import DolbyVisionConfigRecord
from core.matroska.hevc.access_units import HevcStreamCancelled
from core.matroska.hevc.miniature import InjectedReader, MiniatureError, write_injected, write_miniature
from core.matroska.hevc.payload_rewriter import HevcPayloadAlignmentError, MatroskaHevcPayloadRewriter
from core.matroska.ids import CODEC_ID_ID, CODEC_PRIVATE_ID, TRACK_NUMBER_ID, TRACK_TYPE_ID, TRACK_UID_ID
from core.matroska.mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack
from core.matroska.reader import MatroskaBlock, MatroskaReader, MatroskaTrack
from core.matroska.writer import MatroskaWriteCancelled, MatroskaWriter

_HVCC = bytes([1]) + bytes(20) + bytes([0x03]) + bytes([0])  # préfixes de longueur sur 4 octets
_RECORD = DolbyVisionConfigRecord(profile=8, level=6, rpu_present=True, el_present=False, bl_present=True,
                                  bl_signal_compat_id=1)
Picture = list[bytes]


def _nal(kind: int, body: bytes) -> bytes:
    return bytes([kind << 1, 0x01]) + body


def _slice(kind: int, size: int, seed: int, *, first: bool = True, zeros: int = 0) -> bytes:
    body = bytes(random.Random(seed).choices(range(4, 256), k=size))
    return _nal(kind, bytes([0x80 if first else 0x10]) + body + bytes(zeros))


def _pictures(count: int = 6, **kwargs) -> list[Picture]:
    """Images à deux tranches, la seconde minuscule une fois sur deux ; jeux de paramètres en tête."""
    result = []
    for index in range(count):
        kind = 19 if index == 0 else 1
        sets = [_nal(32, b"\x0c" * 8), _nal(33, b"\x21" * 8), _nal(34, b"\x33" * 8)] if index == 0 else []
        result.append([_nal(35, b"\x50"), *sets, _slice(kind, 5000 + index, index, **kwargs),
                       _slice(kind, 3000 if index % 2 else 5, 100 + index, first=False)])
    return result


def _track(number: int = 1, kind: int = 1, private: bytes = _HVCC) -> MatroskaTrack:
    codec = "V_MPEGH/ISO/HEVC" if kind == 1 else "A_AAC"
    entry = b"".join((uint_element(TRACK_NUMBER_ID, number), uint_element(TRACK_UID_ID, number),
                      uint_element(TRACK_TYPE_ID, kind), ascii_element(CODEC_ID_ID, codec),
                      binary_element(CODEC_PRIVATE_ID, private) if private else b""))
    return MatroskaTrack(number=number, uid=number, track_type=kind, codec_id=codec, codec_private=private,
                         language_bcp47="", language="und", name="", raw_entry=entry)


def _payload(picture: Picture) -> bytes:
    return b"".join(len(nal).to_bytes(4, "big") + nal for nal in picture)


def _block(index: int, payload: bytes) -> MatroskaBlock:
    """Une image sur deux en BlockGroup (durée, référence), horodatages non monotones."""
    time = (index ^ 1) * 40
    if index % 2 == 0:
        return MatroskaBlock(track_number=1, timestamp_ms=time, flags=0x80, payload=payload)
    return MatroskaBlock(track_number=1, timestamp_ms=time, flags=0, payload=payload, duration_ms=40,
                         references=(-40,), is_keyframe=False)


def _write(path: Path, pictures: list[Picture], *, tracks: tuple[MatroskaTrack, ...] = (_track(),)) -> Path:
    MatroskaWriter().write(MatroskaMuxPlan(
        output=path,
        tracks=tuple(MatroskaMuxTrack(source=path, source_track=track, output_number=track.number,
                                      output_uid=track.uid) for track in tracks),
        packets=tuple(MatroskaMuxPacket(track.number, _block(i, _payload(p)), i)
                      for i, p in enumerate(pictures) for track in tracks)))
    return path


def _read(mkv: Path) -> list[Picture]:
    pictures = []
    for block in MatroskaReader(mkv).blocks():
        nals, cursor = [], 0
        while cursor < len(block.payload):
            size = int.from_bytes(block.payload[cursor:cursor + 4], "big")
            nals.append(block.payload[cursor + 4:cursor + 4 + size])
            cursor += 4 + size
        pictures.append(nals)
    return pictures


def _tool(mkv: Path, output: Path, edit: Callable[[list[Picture]], list[Picture]] = lambda p: p) -> Path:
    """Outils de métadonnées simulés : Annex B, un SEI avant la première tranche, un RPU en fin d'image."""
    stream = b""
    for index, picture in enumerate(edit(_read(mkv))):
        first = next(i for i, nal in enumerate(picture) if nal[0] >> 1 < 32)
        sei, rpu = _nal(39, bytes([4, 2, 0x11, index + 1, 0x80])), _nal(62, bytes([0x19, index + 1]) * 40)
        stream += b"".join(b"\0\0\0\1" + nal for nal in (*picture[:first], sei, *picture[first:], rpu))
    output.write_bytes(stream)
    return output


def _both(tmp_path: Path, pictures: list[Picture], edit=lambda p: p) -> tuple[bytes, bytes, InjectedReader]:
    """Fichier réécrit depuis le flux complet, fichier obtenu par la miniature, lecteur utilisé."""
    encoded = _write(tmp_path / "encoded.mkv", pictures)
    MatroskaHevcPayloadRewriter().rewrite(
        encoded_mkv=encoded, injected_hevc=_tool(encoded, tmp_path / "full.hevc", edit), output=tmp_path / "full.mkv",
        dovi_record=_RECORD, light_levels=(900, 120))
    assert write_miniature(encoded, tmp_path / "mini.mkv").frames == len(pictures)
    reader = InjectedReader(encoded, _tool(tmp_path / "mini.mkv", tmp_path / "mini.hevc", edit), dovi_record=_RECORD,
                            light_levels=(900, 120))
    write_injected(reader, tmp_path / "out.mkv")
    return (tmp_path / "full.mkv").read_bytes(), (tmp_path / "out.mkv").read_bytes(), reader


def test_output_is_byte_identical_to_a_rewrite_of_the_whole_stream(tmp_path):
    full, small, reader = _both(tmp_path, _pictures())
    assert small == full
    assert reader.frames == 6 and reader.discarded == 0
    assert "6 image(s)" in reader.summary()[0] and reader.summary()[1] is None
    assert (tmp_path / "mini.mkv").stat().st_size < (tmp_path / "encoded.mkv").stat().st_size / 8


@pytest.mark.parametrize("zeros", [1, 3, 15, 16, 200])
def test_trailing_zeros_of_a_slice_end_as_with_the_whole_stream(tmp_path, zeros):
    full, small, _reader = _both(tmp_path, _pictures(zeros=zeros))
    assert small == full


def test_enhancement_layer_is_kept_or_removed_as_the_tool_decides(tmp_path):
    pictures = _pictures()
    for index, picture in enumerate(pictures):
        picture.append(_nal(63, _slice(1, 900, 300 + index)))
    (tmp_path / "kept").mkdir()
    full, small, _reader = _both(tmp_path / "kept", pictures)
    assert small == full
    full, small, _reader = _both(tmp_path, pictures, lambda ps: [[n for n in p if n[0] >> 1 != 63] for p in ps])
    assert small == full and len(small) < sum(len(_payload(p)) for p in pictures)


def test_enhancement_layer_size_is_reported(tmp_path):
    pictures = _pictures()
    layer = _nal(63, _slice(1, 900, 7))
    encoded = _write(tmp_path / "encoded.mkv", [[*picture, layer] for picture in pictures])
    assert write_miniature(encoded, tmp_path / "mini.mkv").enhancement_bytes == len(pictures) * (4 + len(layer))


def test_invalid_nal_is_left_out_and_reported(tmp_path):
    """NAL à bit interdit (rip DVDFab) ou ``temporal_id`` nul devant une image : retirée comme par la réécriture."""
    pictures = _pictures()
    pictures[0].insert(0, bytes([0x80 | (31 << 1), 0x42]) + b"\x11" * 300)
    pictures[2].insert(1, bytes([1 << 1, 0x00]) + b"\x80" + b"\x11" * 300)
    full, small, reader = _both(tmp_path, pictures)
    assert small == full
    assert reader.discarded == 2 and reader.summary()[1] is not None


def test_miniature_keeps_track_and_block_timing(tmp_path):
    encoded = _write(tmp_path / "encoded.mkv", _pictures())
    write_miniature(encoded, tmp_path / "mini.mkv")

    def timing(path):
        return [(b.timestamp_ns, b.duration_ns, b.references_ns, b.is_keyframe) for b in MatroskaReader(path).blocks()]

    assert timing(tmp_path / "mini.mkv") == timing(encoded)
    assert MatroskaReader(tmp_path / "mini.mkv").tracks()[0].codec_private == _HVCC


@pytest.mark.parametrize("change", ["permuted", "missing", "extra", "lost_slice", "added_slice"])
def test_a_stream_that_no_longer_matches_is_refused(tmp_path, change):
    def edit(pictures: list[Picture]) -> list[Picture]:
        if change == "permuted":
            pictures[2], pictures[3] = pictures[3], pictures[2]
        elif change == "missing":
            pictures.pop()
        elif change == "extra":
            pictures.append(pictures[-1])
        elif change == "lost_slice":
            pictures[3].pop()
        else:
            pictures[3].append(pictures[3][-1])
        return pictures

    encoded = _write(tmp_path / "encoded.mkv", _pictures())
    write_miniature(encoded, tmp_path / "mini.mkv")
    reader = InjectedReader(encoded, _tool(tmp_path / "mini.mkv", tmp_path / "mini.hevc", edit))
    with pytest.raises((MiniatureError, HevcPayloadAlignmentError), match="[Ii]mage"):
        write_injected(reader, tmp_path / "out.mkv")
    assert not (tmp_path / "out.mkv").exists() and not list(tmp_path.glob("*.partial"))


def test_tracks_without_a_miniature_are_refused(tmp_path):
    two = _write(tmp_path / "two.mkv", _pictures(2), tracks=(_track(), _track(2, 2, b"")))
    with pytest.raises(MiniatureError, match="mono-piste"):
        write_miniature(two, tmp_path / "mini.mkv")
    bare = _write(tmp_path / "bare.mkv", _pictures(2), tracks=(_track(private=b""),))
    with pytest.raises(MiniatureError, match="hvcC"):
        write_miniature(bare, tmp_path / "mini.mkv")
    # Taille de NAL au-delà du bloc.
    broken = tmp_path / "broken.mkv"
    data = _write(broken, [[_slice(19, 400, 1)]]).read_bytes()
    broken.write_bytes(data.replace((403).to_bytes(4, "big") + bytes([19 << 1]), (999).to_bytes(4, "big") + bytes([38])))
    with pytest.raises(MiniatureError, match="taille invalide"):
        write_miniature(broken, tmp_path / "mini.mkv")
    assert not (tmp_path / "mini.mkv").exists() and not list(tmp_path.glob("*.partial"))


def test_cancellation_leaves_nothing_behind(tmp_path):
    encoded = _write(tmp_path / "encoded.mkv", _pictures())
    with pytest.raises(MatroskaWriteCancelled):
        write_miniature(encoded, tmp_path / "mini.mkv", cancel_cb=lambda: True)
    write_miniature(encoded, tmp_path / "mini.mkv")
    reader = InjectedReader(encoded, _tool(tmp_path / "mini.mkv", tmp_path / "mini.hevc"), cancel_cb=lambda: True)
    with pytest.raises((HevcStreamCancelled, MatroskaWriteCancelled)):
        write_injected(reader, tmp_path / "out.mkv")
    assert not (tmp_path / "out.mkv").exists() and not list(tmp_path.glob("*.partial"))
