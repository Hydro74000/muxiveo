"""Unités audio d'un PES Blu-ray, relevées indépendamment de FFmpeg : frontières, échantillons, fréquence.

Le muxeur reçoit des paquets découpés par les parseurs FFmpeg : un PES TrueHD en unités d'accès (1/1200 s), un PES
AC-3 qui porte deux trames en deux paquets ; DTS-HD rassemble le cœur et son extension (deux PES au même PTS) en un
paquet. La couverture n'admet un découpage qu'aux frontières relevées ici, daté d'après leurs échantillons.

``split_units(codec, payload, state)`` rend la liste (taille, échantillons) des unités du PES et la fréquence, ou
``None`` si la structure n'est pas reconnue (aucun découpage ne sera alors admis pour ce PES).
"""
from __future__ import annotations

from dataclasses import dataclass

#: Tailles de trame AC-3 (mots de 16 bits) par ``frmsizecod`` // 2 et ``fscod`` (48 / 44,1 / 32 kHz).
_AC3_WORDS = (
    (64, 69, 96), (80, 87, 120), (96, 104, 144), (112, 121, 168), (128, 139, 192), (160, 174, 240),
    (192, 208, 288), (224, 243, 336), (256, 278, 384), (320, 348, 480), (384, 417, 576), (448, 487, 672),
    (512, 557, 768), (640, 696, 960), (768, 835, 1152), (896, 975, 1344), (1024, 1114, 1536),
    (1152, 1253, 1728), (1280, 1393, 1920),
)
_AC3_RATES = (48000, 44100, 32000)
_EAC3_REDUCED_RATES = (24000, 22050, 16000)
_EAC3_BLOCKS = (1, 2, 3, 6)
_DTS_RATES = (0, 8000, 16000, 32000, 0, 0, 11025, 22050, 44100, 0, 0, 12000, 24000, 48000, 0, 0)
_TRUEHD_SYNC = b"\xf8\x72\x6f\xba"
_DTS_CORE_SYNC = b"\x7f\xfe\x80\x01"
_DTS_SUBSTREAM_SYNC = b"\x64\x58\x20\x25"


@dataclass
class SplitState:
    """État d'un flux entre ses PES : fréquence TrueHD lue sur la dernière synchronisation majeure."""

    rate: int = 0
    samples: int = 0


def _ac3(payload: bytes) -> tuple[list[tuple[int, int]], int] | None:
    """Trames AC-3 / E-AC-3 ; une trame indépendante E-AC-3 et ses trames dépendantes forment une unité."""
    units: list[tuple[int, int]] = []
    rate = 0
    offset = 0
    while offset < len(payload):
        frame = payload[offset:offset + 6]
        if len(frame) < 6 or frame[:2] != b"\x0b\x77":
            return None
        bsid = frame[5] >> 3
        if bsid <= 10:
            fscod, code = frame[4] >> 6, frame[4] & 0x3F
            if fscod == 3 or code >= 38:
                return None
            size = _AC3_WORDS[code >> 1][fscod] * 2 + (2 if fscod == 1 and code & 1 else 0)
            samples, frame_rate, dependent = 1536, _AC3_RATES[fscod], False
        elif bsid <= 16:
            size = ((((frame[2] & 0x07) << 8) | frame[3]) + 1) * 2
            fscod = frame[4] >> 6
            if fscod == 3:
                frame_rate, samples = _EAC3_REDUCED_RATES[(frame[4] >> 4) & 3], 1536
            else:
                frame_rate, samples = _AC3_RATES[fscod], 256 * _EAC3_BLOCKS[(frame[4] >> 4) & 3]
            dependent = (frame[2] >> 6) == 1
        else:
            return None
        if offset + size > len(payload):
            return None
        if dependent:
            if not units:
                return None
            units[-1] = (units[-1][0] + size, units[-1][1])
        else:
            if rate and frame_rate != rate:
                return None
            rate = frame_rate
            units.append((size, samples))
        offset += size
    return (units, rate) if units else None


def _truehd(payload: bytes, state: SplitState) -> tuple[list[tuple[int, int]], int] | None:
    """Unités d'accès TrueHD (longueur sur 12 bits, en mots) ; 40 échantillons à 48 / 44,1 kHz, doublés par palier."""
    units: list[tuple[int, int]] = []
    offset = 0
    while offset < len(payload):
        if offset + 4 > len(payload):
            return None
        size = (int.from_bytes(payload[offset:offset + 2], "big") & 0x0FFF) * 2
        if size < 4 or offset + size > len(payload):
            return None
        if payload[offset + 4:offset + 8] == _TRUEHD_SYNC:
            if offset + 9 > len(payload):
                return None
            code = payload[offset + 8] >> 4
            if code not in (0, 1, 2, 8, 9, 10):
                return None
            state.rate = (48000 if code < 8 else 44100) << (code & 7)
            state.samples = 40 << (code & 7)
        if not state.rate:
            return None
        units.append((size, state.samples))
        offset += size
    return (units, state.rate) if units else None


def _dts(payload: bytes) -> tuple[list[tuple[int, int]], int] | None:
    """Trames DTS : cœur (taille et blocs dans son en-tête) suivi de ses sous-flux d'extension ; PES d'extension
    seul (DTS-HD au même PTS que le cœur) : une unité sans échantillons propres."""
    units: list[tuple[int, int]] = []
    rate = 0
    offset = 0
    while offset < len(payload):
        head = payload[offset:offset + 11]
        if head[:4] == _DTS_CORE_SYNC and len(head) >= 11:
            size = (((head[5] & 0x03) << 12) | (head[6] << 4) | (head[7] >> 4)) + 1
            blocks = (((head[4] & 0x01) << 6) | (head[5] >> 2)) + 1
            frame_rate = _DTS_RATES[(head[8] >> 2) & 0x0F]
            if size < 96 or not frame_rate or offset + size > len(payload) or (rate and frame_rate != rate):
                return None
            rate = frame_rate
            units.append((size, blocks * 32))
        elif head[:4] == _DTS_SUBSTREAM_SYNC and len(head) >= 9:
            found = _dts_substream_size(payload, offset)
            if found is None or offset + found > len(payload):
                return None
            size = found
            if units:
                units[-1] = (units[-1][0] + size, units[-1][1])
            else:
                units.append((size, 0))
        else:
            return None
        offset += size
    return (units, rate) if units else None


def _dts_substream_size(payload: bytes, offset: int) -> int | None:
    """Taille d'un sous-flux d'extension DTS-HD (``nuExtSSFsize`` + 1), synchronisation comprise."""
    if offset + 10 > len(payload):
        return None
    # 48 bits après la synchronisation : UserDefinedBits (8), nExtSSIndex (2), bHeaderSizeType (1), puis
    # nuExtSSHeaderSize / nuExtSSFsize sur 8 / 16 bits (type 0) ou 12 / 20 bits (type 1).
    bits = int.from_bytes(payload[offset + 4:offset + 10], "big")
    if (bits >> 37) & 1:
        return ((bits >> 5) & 0xFFFFF) + 1
    return ((bits >> 13) & 0xFFFF) + 1


def split_units(codec: str, payload: bytes, state: SplitState) -> tuple[list[tuple[int, int]], int] | None:
    """Unités (taille, échantillons) d'un PES et fréquence ; ``None`` : structure non reconnue."""
    if not payload:
        return None
    if codec in ("ac3", "eac3"):
        return _ac3(payload)
    if codec in ("truehd", "mlp"):
        return _truehd(payload, state)
    if codec == "dts":
        return _dts(payload)
    return None


def rescale(samples: int, rate: int) -> int:
    """Durée en ticks 90 kHz d'un nombre d'échantillons, arrondie au plus proche (``av_rescale``)."""
    return (samples * 90000 + rate // 2) // rate


__all__ = ["SplitState", "rescale", "split_units"]
