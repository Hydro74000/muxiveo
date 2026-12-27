"""HDR10 statique d'un flux HEVC (SEI MDCV / CLL) et son report dans l'élément Colour Matroska.

Le conteneur annonce ce que le flux porte. Un encodage dont les images arrivent sans
métadonnées (pipe y4m du moteur MVO, images dont la side data a été retirée) écrit les
SEI MDCV / CLL sans MasteringMetadata ni MaxCLL / MaxFALL dans Colour : MediaInfo
n'annonce plus « SMPTE ST 2086 », et les lecteurs qui lisent le conteneur ne voient plus
le HDR10 statique. Les valeurs sont lues dans la première image de la piste, complétées
par les SEI du hvcC.
"""

from __future__ import annotations

import struct
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from ..ebml import element, float_element, uint_element
from ..ids import (
    COLOUR_ID,
    LUMINANCE_MAX_ID,
    LUMINANCE_MIN_ID,
    MASTERING_METADATA_ID,
    MAX_CLL_ID,
    MAX_FALL_ID,
    PRIMARY_B_CHROMATICITY_X_ID,
    PRIMARY_B_CHROMATICITY_Y_ID,
    PRIMARY_G_CHROMATICITY_X_ID,
    PRIMARY_G_CHROMATICITY_Y_ID,
    PRIMARY_R_CHROMATICITY_X_ID,
    PRIMARY_R_CHROMATICITY_Y_ID,
    VIDEO_ID,
    WHITE_POINT_CHROMATICITY_X_ID,
    WHITE_POINT_CHROMATICITY_Y_ID,
)
from ..reader import MatroskaReader, payload_children
from .access_units import _iter_nal_units

#: MasteringMetadata : chromaticités R, G, B, point blanc (x, y) puis luminances max. et min. (nits).
MasteringColour = tuple[float, float, float, float, float, float, float, float, float, float]
_MASTERING_IDS = (PRIMARY_R_CHROMATICITY_X_ID, PRIMARY_R_CHROMATICITY_Y_ID, PRIMARY_G_CHROMATICITY_X_ID,
                  PRIMARY_G_CHROMATICITY_Y_ID, PRIMARY_B_CHROMATICITY_X_ID, PRIMARY_B_CHROMATICITY_Y_ID,
                  WHITE_POINT_CHROMATICITY_X_ID, WHITE_POINT_CHROMATICITY_Y_ID, LUMINANCE_MAX_ID, LUMINANCE_MIN_ID)

_HEVC_CODEC_ID = "V_MPEGH/ISO/HEVC"
_TRACK_TYPE_VIDEO = 1
_PREFIX_SEI_NAL_TYPE = 39
_MASTERING_DISPLAY_PAYLOAD_TYPE = 137
_CONTENT_LIGHT_LEVEL_PAYLOAD_TYPE = 144


@dataclass(frozen=True)
class StaticHdrColour:
    """HDR10 statique d'un flux : écran de mastering et MaxCLL / MaxFALL (``None`` : absent du flux)."""

    mastering: MasteringColour | None = None
    light_levels: tuple[int, int] | None = None

    @property
    def empty(self) -> bool:
        return self.mastering is None and self.light_levels is None

    def completed_by(self, other: StaticHdrColour) -> StaticHdrColour:
        """Champs absents repris de ``other``."""
        return StaticHdrColour(self.mastering or other.mastering, self.light_levels or other.light_levels)


def with_colour_static_hdr(video_payload: bytes, light_levels: tuple[int, int] | None,
                           mastering: MasteringColour | None = None) -> bytes:
    """Video → Colour : MaxCLL/MaxFALL et MasteringMetadata remplacés (ou ajoutés), autres éléments inchangés."""
    replaced: set[bytes] = set()
    added = b""
    if light_levels is not None:
        replaced |= {MAX_CLL_ID, MAX_FALL_ID}
        added += uint_element(MAX_CLL_ID, light_levels[0]) + uint_element(MAX_FALL_ID, light_levels[1])
    if mastering is not None:
        replaced.add(MASTERING_METADATA_ID)
        added += element(MASTERING_METADATA_ID, b"".join(
            float_element(element_id, float(value)) for element_id, value in zip(_MASTERING_IDS, mastering)))
    children: list[bytes] = []
    found = False
    for element_id, payload in payload_children(video_payload):
        if element_id == COLOUR_ID:
            colour = b"".join(element(child_id, child) for child_id, child in payload_children(payload)
                              if child_id not in replaced)
            children.append(element(COLOUR_ID, colour + added))
            found = True
            continue
        children.append(element(element_id, payload))
    if not found:
        children.append(element(COLOUR_ID, added))
    return b"".join(children)


def with_track_static_hdr(raw_entry: bytes, static_hdr: StaticHdrColour) -> bytes:
    """Payload TrackEntry dont l'élément Colour porte le HDR10 statique ``static_hdr`` (inchangé si vide)."""
    if static_hdr.empty:
        return raw_entry
    return b"".join(
        element(element_id, with_colour_static_hdr(payload, static_hdr.light_levels, static_hdr.mastering)
                if element_id == VIDEO_ID else payload)
        for element_id, payload in payload_children(raw_entry)
    )


def _unescape(ebsp: bytes) -> bytes:
    """RBSP : octets d'émulation (00 00 03) retirés."""
    out = bytearray()
    zeros = 0
    for byte in ebsp:
        if zeros >= 2 and byte == 0x03:
            zeros = 0
            continue
        out.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(out)


def _sei_messages(nal: bytes) -> Iterable[tuple[int, bytes]]:
    """Messages (type, contenu) d'un NAL SEI ; s'arrête au premier message tronqué."""
    rbsp = _unescape(nal[2:])
    offset = 0
    while offset < len(rbsp) and not (offset == len(rbsp) - 1 and rbsp[offset] == 0x80):
        values = []
        for _ in range(2):  # type puis taille, codés par octets 0xFF cumulés
            value = 0
            while offset < len(rbsp) and rbsp[offset] == 0xFF:
                value += 0xFF
                offset += 1
            if offset >= len(rbsp):
                return
            values.append(value + rbsp[offset])
            offset += 1
        payload_type, size = values
        if offset + size > len(rbsp):
            return
        yield payload_type, rbsp[offset:offset + size]
        offset += size


def _mastering(payload: bytes) -> MasteringColour | None:
    """SEI MDCV (H.265 D.2.28, primaires G, B, R comme FFmpeg) → chromaticités CIE et luminances en nits."""
    if len(payload) < 24:
        return None
    gx, gy, bx, by, rx, ry, wx, wy, lmax, lmin = struct.unpack(">HHHHHHHHII", payload[:24])
    if not lmax or not any((gx, gy, bx, by, rx, ry, wx, wy)):
        return None
    chroma = tuple(value * 0.00002 for value in (rx, ry, gx, gy, bx, by, wx, wy))
    return (*chroma, lmax * 0.0001, lmin * 0.0001)


def static_hdr_from_nals(nals: Iterable[bytes]) -> StaticHdrColour:
    """HDR10 statique des SEI préfixes (MDCV, CLL) d'une suite de NAL HEVC (premier message de chaque type)."""
    mastering: MasteringColour | None = None
    light_levels: tuple[int, int] | None = None
    for nal in nals:
        if len(nal) <= 2 or (nal[0] >> 1) & 0x3F != _PREFIX_SEI_NAL_TYPE:
            continue
        for payload_type, payload in _sei_messages(nal):
            if payload_type == _MASTERING_DISPLAY_PAYLOAD_TYPE and mastering is None:
                mastering = _mastering(payload)
            elif payload_type == _CONTENT_LIGHT_LEVEL_PAYLOAD_TYPE and light_levels is None and len(payload) >= 4:
                max_cll, max_fall = struct.unpack(">HH", payload[:4])
                if max_cll or max_fall:
                    light_levels = (max_cll, max_fall)
    return StaticHdrColour(mastering, light_levels)


def _length_prefixed_nals(payload: bytes, length_size: int) -> list[bytes]:
    nals: list[bytes] = []
    offset = 0
    while offset + length_size <= len(payload):
        size = int.from_bytes(payload[offset:offset + length_size], "big")
        offset += length_size
        if size <= 0 or offset + size > len(payload):
            break
        nals.append(payload[offset:offset + size])
        offset += size
    return nals


def _hvcc_nals(codec_private: bytes) -> list[bytes]:
    """NAL des arrays du hvcC (ISO/IEC 14496-15 § 8.3.3.1)."""
    if len(codec_private) < 23 or codec_private[0] != 1:
        return []
    nals: list[bytes] = []
    offset = 23
    for _ in range(codec_private[22]):
        if offset + 3 > len(codec_private):
            break
        count = int.from_bytes(codec_private[offset + 1:offset + 3], "big")
        offset += 3
        for _ in range(count):
            size = int.from_bytes(codec_private[offset:offset + 2], "big")
            offset += 2
            if offset + size > len(codec_private):
                return nals
            nals.append(codec_private[offset:offset + size])
            offset += size
    return nals


def track_static_hdr(path: Path, track_index: int, *, reader: MatroskaReader | None = None) -> StaticHdrColour:
    """HDR10 statique écrit dans la première image de la piste ``track_index`` (rang dans Tracks), complété
    par les SEI du hvcC ; vide pour une piste non HEVC. ``reader`` : lecteur de ``path`` à utiliser."""
    reader = reader or MatroskaReader(path)
    tracks = reader.tracks()
    if not 0 <= track_index < len(tracks):
        return StaticHdrColour()
    track = tracks[track_index]
    if track.track_type != _TRACK_TYPE_VIDEO or not track.codec_id.startswith(_HEVC_CODEC_ID):
        return StaticHdrColour()
    hvcc = track.codec_private if len(track.codec_private) >= 23 and track.codec_private[0] == 1 else b""
    blocks = reader.blocks(track_numbers={track.number})
    try:
        block = next(blocks, None)
    finally:
        close = getattr(blocks, "close", None)
        if close is not None:
            close()  # fenêtre de lecture du fichier libérée
    first: list[bytes] = []
    if block is not None:
        first = (_length_prefixed_nals(block.payload, (hvcc[21] & 0x03) + 1) if hvcc
                 else [nal.payload for nal in _iter_nal_units(block.payload)])
    return static_hdr_from_nals(first).completed_by(static_hdr_from_nals(_hvcc_nals(hvcc)))


__all__ = [
    "MasteringColour",
    "StaticHdrColour",
    "static_hdr_from_nals",
    "track_static_hdr",
    "with_colour_static_hdr",
    "with_track_static_hdr",
]
