"""ContentEncodings Matroska (lot B1) : étapes empilées, CodecPrivate, refus, bombe zlib, TrackEntry décodé et copie
sans réécriture intacte."""
from __future__ import annotations

import zlib
from dataclasses import replace
from pathlib import Path

import pytest

from core.matroska.assembly import (
    MatroskaAssemblyPlan,
    MatroskaAssemblyTrack,
    assembly_output_contract,
    compile_assembly_plan,
)
from core.matroska.content_encoding import (
    MAX_DECODED_BYTES,
    ContentEncodingError,
    UnsupportedContentEncoding,
    decoded_track_entry,
    parse_track_encodings,
    track_encodings,
)
from core.matroska.reader import MatroskaReader, MatroskaTrack, payload_children, read_element
from core.matroska.writer import MatroskaWriter
from tests.test_subtitle_cues import _block, _el, _mkv, _uint

_PREFIX = b"Dialogue: "


def _encoding(*, order: int | None = None, scope: int | None = None, kind: int | None = None,
              algo: int | None = None, settings: bytes | None = None, compression: bool = True,
              encryption: bool = False, empty_scope: bool = False) -> bytes:
    body = b""
    if order is not None:
        body += _uint(0x5031, order)
    if scope is not None:
        body += _uint(0x5032, scope)
    if empty_scope:
        body += _el(0x5032, b"")
    if kind is not None:
        body += _uint(0x5033, kind)
    if compression:
        inner = (_uint(0x4254, algo) if algo is not None else b"") + (_el(0x4255, settings) if settings else b"")
        body += _el(0x5034, inner)
    if encryption:
        body += _el(0x5035, _uint(0x47E1, 5))
    return _el(0x6240, body)


def _entry(*encodings: bytes, private: bytes = b"", crc: bool = False, number: int = 1, codec: bytes = b"S_TEXT/ASS",
           empty_encodings: bool = False) -> bytes:
    body = (_el(0xBF, b"\0\0\0\0") if crc else b"") + _uint(0xD7, number) + _uint(0x73C5, number) + _uint(0x83, 0x11)
    body += _el(0x86, codec) + _el(0x4EAD, b"inconnu")  # enfant inconnu : recopié tel quel
    if private:
        body += _el(0x63A2, private)
    if encodings or empty_encodings:
        body += _el(0x6D80, b"".join(encodings))
    return body


def _raw_children(payload: bytes) -> list[bytes]:
    """Enfants EBML bruts (en-tête et taille d'origine compris)."""
    from io import BytesIO

    out, stream = [], BytesIO(payload)
    while stream.tell() < len(payload):
        child = read_element(stream, limit=len(payload))
        assert child is not None and child.end is not None
        out.append(payload[child.offset:child.end])
        stream.seek(child.end)
    return out


def _track(raw_entry: bytes) -> MatroskaTrack:
    private = dict(payload_children(raw_entry)).get(bytes.fromhex("63a2"), b"")
    return MatroskaTrack(number=1, uid=7, track_type=0x11, codec_id="S_TEXT/ASS", codec_private=private,
                         language_bcp47="", language="und", name="", raw_entry=raw_entry)


def test_stacked_encodings_are_decoded_from_the_highest_order_down() -> None:
    frame = b"Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Bonjour"
    # Muxeur : ordre 0 (suppression d'en-tête) puis ordre 1 (zlib) ; décodage : 1 puis 0.
    stored = zlib.compress(frame[len(_PREFIX):])
    encodings = parse_track_encodings(_entry(_encoding(order=0, algo=3, settings=_PREFIX),
                                             _encoding(order=1, algo=0)))
    assert [step.order for step in encodings.steps] == [1, 0]
    assert encodings.decode_frame(stored) == frame
    # Ordres inversés : l'en-tête est préfixé avant l'inflation, qui échoue.
    reversed_order = parse_track_encodings(_entry(_encoding(order=1, algo=3, settings=_PREFIX),
                                                  _encoding(order=0, algo=0)))
    with pytest.raises(ContentEncodingError):
        reversed_order.decode_frame(stored)


def test_implicit_values_mean_zlib_on_frames_only() -> None:
    encodings = parse_track_encodings(_entry(_encoding()))
    assert [(step.order, step.scope, step.algorithm) for step in encodings.steps] == [(0, 1, 0)]
    assert encodings.decode_frame(zlib.compress(b"texte")) == b"texte"
    assert encodings.decode_private(b"[Script Info]") == b"[Script Info]"
    assert not parse_track_encodings(_entry())  # sans ContentEncodings : rien à décoder


def test_codec_private_is_decoded_and_the_track_entry_rebuilt_without_encodings() -> None:
    header = b"[Script Info]\nPlayResY: 1080\n"
    raw = _entry(_encoding(scope=3, algo=0), private=zlib.compress(header), crc=True)
    track = _track(raw)
    encodings = track_encodings(track)
    assert encodings.decode_private(track.codec_private) == header
    assert encodings.decode_frame(zlib.compress(b"x")) == b"x"
    decoded = decoded_track_entry(track)
    children = list(payload_children(decoded))
    ids = [element_id for element_id, _value in children]
    assert bytes.fromhex("6d80") not in ids and bytes.fromhex("bf") not in ids  # encodages et CRC-32 retirés
    assert dict(children)[bytes.fromhex("63a2")] == header
    assert not parse_track_encodings(decoded)
    # Autres enfants recopiés à l'octet (tailles EBML non minimales, enfant inconnu), dans leur ordre.
    dropped = (bytes.fromhex("6d80"), bytes.fromhex("bf"), bytes.fromhex("63a2"))
    kept = [raw_child for raw_child in _raw_children(raw) if not raw_child.startswith(dropped)]
    assert [raw_child for raw_child in _raw_children(decoded) if not raw_child.startswith(b"\x63\xa2")] == kept


def test_private_only_scope_leaves_frames_and_empty_private_alone() -> None:
    encodings = parse_track_encodings(_entry(_encoding(scope=2, algo=3, settings=b"[Script")))
    assert encodings.decode_frame(b"brut") == b"brut"
    assert encodings.decode_private(b" Info]") == b"[Script Info]"
    assert encodings.decode_private(b"") == b""
    plain = _track(_entry())
    assert decoded_track_entry(plain) is plain.raw_entry  # aucun encodage : TrackEntry inchangé


@pytest.mark.parametrize(("encoding", "unsupported", "reason"), [
    (_encoding(kind=1, compression=False, encryption=True), True, "chiffrée"),
    (_encoding(algo=1), True, "bzlib"),
    (_encoding(algo=2), True, "LZO"),
    (_encoding(algo=9), True, "ContentCompAlgo 9"),
    (_encoding(scope=4), True, "Scope 4"),
    (_encoding(scope=5), True, "Scope 4"),
    (_encoding(scope=9), True, "bits inconnus"),
    (_encoding(kind=2), True, "Type 2"),
    (_encoding(scope=0), False, "Scope 0"),
    (_encoding(compression=False), False, "ContentCompression absent"),
    (_el(0x6240, _el(0x5034, b"\x42\x54" + bytes([0x80 | 10]) + b"\x00")), False, "EBML invalide"),
])
def test_unsupported_encodings_are_refused_with_their_reason(encoding, unsupported, reason) -> None:
    with pytest.raises(ContentEncodingError, match=reason) as caught:
        parse_track_encodings(_entry(encoding))
    assert isinstance(caught.value, UnsupportedContentEncoding) is unsupported


def test_rfc_implicit_values_and_ignored_encryption_settings() -> None:
    # Portée vide = valeur implicite 1 ; ContentCompression vide = zlib ; ContentEncryption ignoré hors type 1.
    for encoding in (_encoding(empty_scope=True), _encoding(encryption=True)):
        encodings = parse_track_encodings(_entry(encoding))
        assert [(step.scope, step.algorithm) for step in encodings.steps] == [(1, 0)]
        assert encodings.decode_frame(zlib.compress(b"ok")) == b"ok"
    with pytest.raises(ContentEncodingError, match="sans ContentEncoding"):
        parse_track_encodings(_entry(empty_encodings=True))


def test_duplicate_orders_and_broken_streams_are_refused() -> None:
    with pytest.raises(ContentEncodingError, match="dupliqué") as caught:
        parse_track_encodings(_entry(_encoding(order=1), _encoding(order=1, algo=3, settings=b"x")))
    assert not isinstance(caught.value, UnsupportedContentEncoding)
    encodings = parse_track_encodings(_entry(_encoding()))
    with pytest.raises(ContentEncodingError, match="illisible"):
        encodings.decode_frame(b"pas du zlib")
    with pytest.raises(ContentEncodingError, match="tronquée"):
        encodings.decode_frame(zlib.compress(b"x" * 1000)[:-6])


def test_zlib_bomb_is_refused_at_the_limit() -> None:
    compressor = zlib.compressobj(9)
    chunk = bytes(1 << 20)
    bomb = b"".join(compressor.compress(chunk) for _ in range(MAX_DECODED_BYTES // len(chunk) + 1))
    bomb += compressor.flush()
    assert len(bomb) < 64 * 1024
    encodings = parse_track_encodings(_entry(_encoding(scope=3)))
    with pytest.raises(ContentEncodingError, match="au-delà"):
        encodings.decode_frame(bomb)
    with pytest.raises(ContentEncodingError, match="au-delà"):
        encodings.decode_private(bomb)
    stripping = parse_track_encodings(_entry(_encoding(algo=3, settings=b"ab")))
    with pytest.raises(ContentEncodingError, match="au-delà"):
        stripping.decode_frame(bytes(MAX_DECODED_BYTES - 1))
    assert len(stripping.decode_frame(bytes(MAX_DECODED_BYTES - 2))) == MAX_DECODED_BYTES
    with pytest.raises(ContentEncodingError, match="CodecPrivate au-delà"):  # même sans transformation
        stripping.decode_private(bytes(MAX_DECODED_BYTES + 1))


def test_copied_tracks_keep_their_bytes_with_or_without_blocks(tmp_path: Path) -> None:
    source = tmp_path / "src.mkv"
    private = zlib.compress(b"[Script Info]\nPlayResY: 1080\n")
    entries = [_entry(_encoding(scope=3, algo=0), private=private, number=1),
               _entry(_encoding(algo=3, settings=b"Dia"), number=2)]  # piste 2 : aucun bloc
    payloads = [zlib.compress(b"0,0,Default,,0,0,0,,Bonjour"), zlib.compress(b"1,0,Default,,0,0,0,,Au revoir")]
    _mkv(source, [_el(0xAE, entry) for entry in entries],
         [(0, [(_block(1, 0, 0, payloads[0]), 900), (_block(1, 1000, 0, payloads[1]), 900)])], cues=False)
    output = tmp_path / "out.mkv"
    assembly = MatroskaAssemblyPlan(output=output, ordered_tracks=tuple(
        MatroskaAssemblyTrack(artifact=source, artifact_track_index=index, source_identity="src") for index in (0, 1)))
    MatroskaWriter().write(compile_assembly_plan(replace(assembly,
                                                         expected_output_contract=assembly_output_contract(assembly))))
    patched = (b"\xd7", b"\x73\xc5")  # TrackNumber et TrackUID réécrits par l'assembleur
    for copied, entry in zip(MatroskaReader(output).tracks(), entries, strict=True):
        assert [raw for raw in _raw_children(copied.raw_entry) if not raw.startswith(patched)] == \
            [raw for raw in _raw_children(entry) if not raw.startswith(patched)]
    blocks = [block.payload for block in MatroskaReader(output).blocks()]
    assert blocks == payloads
    first = MatroskaReader(output).tracks()[0]
    assert [track_encodings(first).decode_frame(payload) for payload in blocks] == [
        b"0,0,Default,,0,0,0,,Bonjour", b"1,0,Default,,0,0,0,,Au revoir"]
    assert track_encodings(first).decode_private(first.codec_private).startswith(b"[Script Info]")
