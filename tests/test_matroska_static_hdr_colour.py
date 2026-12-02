"""HDR10 statique du flux HEVC (SEI MDCV / CLL) reporté dans l'élément Colour du conteneur.

Cas réel : encodage interpolé (pipe y4m du moteur MVO) dont x265 écrit les SEI MDCV / CLL sans que
le conteneur annonce MasteringMetadata ni MaxCLL / MaxFALL (MediaInfo sans « SMPTE ST 2086 »).
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from core.matroska.assembly import (
    MatroskaAssemblyPlan,
    MatroskaAssemblyTrack,
    assembly_output_contract,
    compile_assembly_plan,
)
from core.matroska.ebml import ascii_element, binary_element, element, uint_element
from core.matroska.hevc.payload_rewriter import MatroskaHevcPayloadRewriter
from core.matroska.hevc.static_hdr import (
    StaticHdrColour,
    static_hdr_from_nals,
    track_static_hdr,
    with_track_static_hdr,
)
from core.matroska.ids import (
    CODEC_ID_ID,
    CODEC_PRIVATE_ID,
    COLOUR_ID,
    TRACK_NUMBER_ID,
    TRACK_TYPE_ID,
    TRACK_UID_ID,
    TRANSFER_CHARACTERISTICS_ID,
    VIDEO_ID,
)
from core.matroska.mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack
from core.matroska.reader import MatroskaBlock, MatroskaReader, MatroskaTrack, payload_children
from core.matroska.writer import MatroskaWriter
from core.workflows.encode.models import EncodeConfig, VideoEncodeSettings
from core.workflows.encode.runtime.native_mux import NativeVideoArtifactRef, build_encode_assembly_plan
from core.workflows.hevc_static_hdr_metadata import _build_static_hdr_sei_nal

# Écran du film signalé : P3-D65 1000 / 0,0001 nits, MaxCLL 452, MaxFALL 312.
_MASTER_DISPLAY = "G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(10000000,1)"
_MAX_CLL = "452,312"
_START = b"\x00\x00\x00\x01"


def _sei(master_display: str = _MASTER_DISPLAY, max_cll: str = _MAX_CLL) -> bytes:
    nal, _types = _build_static_hdr_sei_nal(master_display=master_display, max_cll=max_cll)
    return nal


def _idr(size: int = 24) -> bytes:
    return bytes([19 << 1, 0x01, 0x80]) + bytes(size)


def _aud() -> bytes:
    return bytes([35 << 1, 0x01, 0x50])


def _hvcc(length_size: int = 4) -> bytes:
    """hvcC minimal (en-tête de 23 octets, aucun array) : préfixes de longueur de ``length_size`` octets."""
    header = bytearray(23)
    header[0] = 1
    header[21] = 0xFC | (length_size - 1)
    return bytes(header)


def _length_prefixed(nals: list[bytes]) -> bytes:
    return b"".join(len(nal).to_bytes(4, "big") + nal for nal in nals)


def _video_entry(*, codec_private: bytes = b"", colour: bytes = b"") -> bytes:
    return b"".join((
        uint_element(TRACK_NUMBER_ID, 1),
        uint_element(TRACK_UID_ID, 1),
        uint_element(TRACK_TYPE_ID, 1),
        ascii_element(CODEC_ID_ID, "V_MPEGH/ISO/HEVC"),
        binary_element(CODEC_PRIVATE_ID, codec_private) if codec_private else b"",
        element(VIDEO_ID, uint_element(bytes.fromhex("b0"), 64) + uint_element(bytes.fromhex("ba"), 32) + colour),
    ))


def _write_mkv(path: Path, payloads: list[bytes], *, codec_private: bytes = b"", colour: bytes = b"") -> Path:
    raw_entry = _video_entry(codec_private=codec_private, colour=colour)
    track = MatroskaTrack(
        number=1, uid=1, track_type=1, codec_id="V_MPEGH/ISO/HEVC", codec_private=codec_private,
        language_bcp47="", language="und", name="", raw_entry=raw_entry,
    )
    blocks = [
        MatroskaBlock(track_number=1, timestamp_ms=index * 40, flags=0x80 if index == 0 else 0x00, payload=payload,
                      is_keyframe=index == 0)
        for index, payload in enumerate(payloads)
    ]
    MatroskaWriter().write(MatroskaMuxPlan(
        output=path,
        tracks=(MatroskaMuxTrack(source=path, source_track=track, output_number=1, output_uid=1),),
        packets=tuple(MatroskaMuxPacket(1, block, index) for index, block in enumerate(blocks)),
    ))
    return path


def _assert_film_colour(video: dict) -> None:
    assert video["max_cll"] == 452 and video["max_fall"] == 312
    assert video["primary_r_x"] == pytest.approx(0.708) and video["primary_r_y"] == pytest.approx(0.292)
    assert video["primary_g_x"] == pytest.approx(0.17) and video["primary_g_y"] == pytest.approx(0.797)
    assert video["primary_b_x"] == pytest.approx(0.131) and video["primary_b_y"] == pytest.approx(0.046)
    assert video["white_point_x"] == pytest.approx(0.3127) and video["white_point_y"] == pytest.approx(0.329)
    assert video["luminance_max"] == pytest.approx(1000.0) and video["luminance_min"] == pytest.approx(0.0001)


def test_sei_values_are_read_in_cie_and_nits() -> None:
    static_hdr = static_hdr_from_nals([_aud(), _sei(), _idr()])

    assert static_hdr.light_levels == (452, 312)
    assert static_hdr.mastering == pytest.approx((0.708, 0.292, 0.17, 0.797, 0.131, 0.046, 0.3127, 0.329,
                                                  1000.0, 0.0001))


def test_missing_or_null_sei_gives_nothing() -> None:
    assert static_hdr_from_nals([_aud(), _idr()]).empty
    assert static_hdr_from_nals([_sei(max_cll="0,0")]).light_levels is None
    # Suffixe SEI (type 40) : jamais lu comme préfixe.
    suffix = bytes([40 << 1]) + _sei()[1:]
    assert static_hdr_from_nals([suffix]).empty


def test_track_entry_colour_keeps_signal_and_replaces_static_hdr() -> None:
    colour = element(COLOUR_ID, uint_element(TRANSFER_CHARACTERISTICS_ID, 16) + uint_element(bytes.fromhex("55bc"), 1))
    patched = with_track_static_hdr(_video_entry(colour=colour), static_hdr_from_nals([_sei()]))

    video = dict(payload_children(patched))[VIDEO_ID]
    colour_children = dict(payload_children(dict(payload_children(video))[COLOUR_ID]))
    assert int.from_bytes(colour_children[TRANSFER_CHARACTERISTICS_ID], "big") == 16
    assert int.from_bytes(colour_children[bytes.fromhex("55bc")], "big") == 452
    assert with_track_static_hdr(patched, StaticHdrColour()) == patched


@pytest.mark.parametrize("framing", ["hvcc", "annexb"])
def test_track_static_hdr_reads_first_image(tmp_path: Path, framing: str) -> None:
    nals = [_aud(), _sei(), _idr()]
    if framing == "hvcc":
        path = _write_mkv(tmp_path / "v.mkv", [_length_prefixed(nals), _length_prefixed([_aud(), _idr()])],
                          codec_private=_hvcc())
    else:
        path = _write_mkv(tmp_path / "v.mkv", [b"".join(_START + nal for nal in nals)])

    static_hdr = track_static_hdr(path, 0)

    assert static_hdr.light_levels == (452, 312)
    assert static_hdr.mastering is not None and static_hdr.mastering[8] == pytest.approx(1000.0)


def test_payload_rewriter_writes_colour_from_injected_sei(tmp_path: Path) -> None:
    """Chemin du film signalé : MKV encodé sans Colour statique, flux injecté porteur des SEI."""
    injected = tmp_path / "injected.hevc"
    injected.write_bytes(b"".join(_START + nal for nal in [_aud(), _sei(), _idr(), _aud(), _idr()]))
    encoded = _write_mkv(tmp_path / "enc.mkv", [_aud() + _idr(), _aud() + _idr()])
    assert "max_cll" not in MatroskaReader(encoded).tracks()[0].video

    output = tmp_path / "out.mkv"
    MatroskaHevcPayloadRewriter(chunk_size=64 * 1024).rewrite(encoded_mkv=encoded, injected_hevc=injected,
                                                              output=output)

    _assert_film_colour(MatroskaReader(output).tracks()[0].video)


def test_payload_rewriter_keeps_measured_light_levels(tmp_path: Path) -> None:
    """MaxCLL/MaxFALL mesurés pendant l'encodage (FEL, MVO-R2) prioritaires sur le SEI."""
    injected = tmp_path / "injected.hevc"
    injected.write_bytes(b"".join(_START + nal for nal in [_aud(), _sei(), _idr()]))
    encoded = _write_mkv(tmp_path / "enc.mkv", [_aud() + _idr()])
    output = tmp_path / "out.mkv"

    MatroskaHevcPayloadRewriter(chunk_size=64 * 1024).rewrite(encoded_mkv=encoded, injected_hevc=injected,
                                                              output=output, light_levels=(1648, 77))

    video = MatroskaReader(output).tracks()[0].video
    assert (video["max_cll"], video["max_fall"]) == (1648, 77)
    assert video["luminance_max"] == pytest.approx(1000.0)


def test_native_assembly_writes_static_hdr_colour(tmp_path: Path) -> None:
    artifact = _write_mkv(tmp_path / "video.mkv", [_length_prefixed([_aud(), _sei(), _idr()])],
                          codec_private=_hvcc())
    output = tmp_path / "out.mkv"
    plan = MatroskaAssemblyPlan(output=output, ordered_tracks=(MatroskaAssemblyTrack(
        artifact=artifact, artifact_track_index=0, source_identity="video",
        static_hdr=track_static_hdr(artifact, 0),
    ),))
    plan = replace(plan, expected_output_contract=assembly_output_contract(plan))

    MatroskaWriter().write(compile_assembly_plan(plan))

    video = MatroskaReader(output).tracks()[0].video
    _assert_film_colour(video)
    assert (video["pixel_width"], video["pixel_height"]) == (64, 32)


def test_encode_plan_reads_static_hdr_of_reencoded_video_only(tmp_path: Path) -> None:
    artifact = _write_mkv(tmp_path / "video.mkv", [_length_prefixed([_aud(), _sei(), _idr()])],
                          codec_private=_hvcc())
    config = EncodeConfig(
        source=artifact, output=tmp_path / "out.mkv",
        video=VideoEncodeSettings(source_path=artifact, stream_index=0, codec="libx265"),
        audio_tracks=[], copy_subtitles=False, subtitle_tracks=[],
    )

    def _plan(ref: NativeVideoArtifactRef):
        return build_encode_assembly_plan(config, video_artifacts=[ref], materialized_audio={},
                                          resolved_subtitles=[])

    encoded = _plan(NativeVideoArtifactRef(artifact, reencoded=True)).ordered_tracks[0].static_hdr
    copied = _plan(NativeVideoArtifactRef(artifact)).ordered_tracks[0].static_hdr

    assert encoded is not None and encoded.light_levels == (452, 312)
    assert copied is None
