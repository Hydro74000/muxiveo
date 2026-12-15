"""ContentEncodings Matroska (RFC 9559, § 5.1.4.1.31) : décodage des blocs et de la CodecPrivate d'une piste.

Pris en charge : compression zlib (``ContentCompAlgo`` 0) et suppression d'en-tête (3, ``ContentCompSettings``
préfixé à chaque frame), empilées dans l'ordre de ``ContentEncodingOrder`` (décodage de la plus grande valeur à la
plus petite), portées 1 (frames) et 2 (CodecPrivate). Refusés avec leur motif : chiffrement, bzlib, LZO, portée 4
(« encodage suivant ») ou bits inconnus, type inconnu, ordres dupliqués. Chaque étape décodée, comme la CodecPrivate,
est bornée à :data:`MAX_DECODED_BYTES` (bombe zlib refusée sans allouer au-delà). Une piste copiée sans réécriture
garde ses octets d'origine (TrackEntry et blocs) : seul un lecteur ou un artefact réécrit décode.
"""
from __future__ import annotations

import zlib
from dataclasses import dataclass
from io import BytesIO

from .ebml import element
from .ids import CONTENT_COMPRESSION_ID, CONTENT_ENCODING_ID, CONTENT_ENCODINGS_ID, CONTENT_ENCRYPTION_ID
from .reader import MatroskaTrack, _read_exact, read_element

#: Taille maximale d'une frame ou d'une CodecPrivate après chaque étape de décodage.
MAX_DECODED_BYTES = 16 * 1024 * 1024

_ORDER_ID = bytes.fromhex("5031")
_SCOPE_ID = bytes.fromhex("5032")
_TYPE_ID = bytes.fromhex("5033")
_ALGO_ID = bytes.fromhex("4254")
_SETTINGS_ID = bytes.fromhex("4255")
_CODEC_PRIVATE_ID = bytes.fromhex("63a2")
_CRC32_ID = bytes.fromhex("bf")

SCOPE_FRAMES = 1
SCOPE_PRIVATE = 2
_SCOPE_NEXT = 4
ALGO_ZLIB = 0
ALGO_HEADER_STRIPPING = 3
_ALGO_NAMES = {1: "bzlib", 2: "LZO"}


class ContentEncodingError(ValueError):
    """Encodage de piste illisible ou non pris en charge ; le message en donne le motif."""


class UnsupportedContentEncoding(ContentEncodingError):
    """Encodage valide que Muxiveo ne décode pas (chiffrement, bzlib, LZO…) : un lecteur peut se replier sur FFmpeg,
    une réécriture refuse la piste."""


@dataclass(frozen=True)
class ContentEncoding:
    """Une étape ``ContentEncoding`` (valeurs implicites de la RFC 9559 appliquées)."""

    order: int
    scope: int
    algorithm: int
    settings: bytes = b""


@dataclass(frozen=True)
class TrackEncodings:
    """Étapes d'une piste, dans l'ordre de décodage (``ContentEncodingOrder`` décroissant)."""

    steps: tuple[ContentEncoding, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.steps)

    def decode_frame(self, payload: bytes) -> bytes:
        """Frame telle que l'écrirait un muxeur sans encodage (portée 1)."""
        return self._decode(payload, SCOPE_FRAMES, "frame")

    def decode_private(self, private: bytes) -> bytes:
        """CodecPrivate décodée (portée 2) ; une CodecPrivate absente reste vide."""
        return self._decode(private, SCOPE_PRIVATE, "CodecPrivate") if private else private

    def _decode(self, data: bytes, scope: int, what: str) -> bytes:
        for step in self.steps:
            if not step.scope & scope:
                continue
            if step.algorithm == ALGO_HEADER_STRIPPING:
                if len(step.settings) + len(data) > MAX_DECODED_BYTES:
                    raise ContentEncodingError(f"{what} décodée au-delà de {MAX_DECODED_BYTES} octets")
                data = step.settings + data
            else:
                data = _inflate(data, what)
        return data


def _inflate(data: bytes, what: str) -> bytes:
    inflater = zlib.decompressobj()
    try:
        out = inflater.decompress(data, MAX_DECODED_BYTES + 1)
    except zlib.error as exc:
        raise ContentEncodingError(f"{what} zlib illisible ({exc})") from exc
    if len(out) > MAX_DECODED_BYTES:
        raise ContentEncodingError(f"{what} décodée au-delà de {MAX_DECODED_BYTES} octets")
    if not inflater.eof:
        raise ContentEncodingError(f"{what} zlib tronquée")
    return out


def _children(payload: bytes) -> list[tuple[bytes, bytes, bytes]]:
    """(identifiant, charge, élément brut) des enfants d'un master EBML."""
    out: list[tuple[bytes, bytes, bytes]] = []
    stream = BytesIO(payload)
    while stream.tell() < len(payload):
        child = read_element(stream, limit=len(payload))
        if child is None or child.size is None or child.end is None:
            raise ContentEncodingError("ContentEncodings EBML invalide")
        stream.seek(child.offset)
        raw = _read_exact(stream, child.header_size + child.size)
        out.append((child.element_id, raw[child.header_size:], raw))
        stream.seek(child.end)
    return out


def _uint(raw: bytes, name: str) -> int:
    if len(raw) > 8:
        raise ContentEncodingError(f"{name} invalide")
    return int.from_bytes(raw, "big")


def _step(payload: bytes) -> ContentEncoding:
    fields = {element_id: value for element_id, value, _raw in _children(payload)}
    order = _uint(fields.get(_ORDER_ID, b""), "ContentEncodingOrder")
    scope = _uint(fields.get(_SCOPE_ID, b"\x01"), "ContentEncodingScope")
    kind = _uint(fields.get(_TYPE_ID, b""), "ContentEncodingType")
    if scope & _SCOPE_NEXT:
        raise UnsupportedContentEncoding("ContentEncodingScope 4 (encodage de l'encodage suivant) non pris en charge")
    if scope & ~(SCOPE_FRAMES | SCOPE_PRIVATE):
        raise UnsupportedContentEncoding(f"ContentEncodingScope {scope} : bits inconnus")
    if kind == 1 or CONTENT_ENCRYPTION_ID in fields:
        raise UnsupportedContentEncoding("piste chiffrée")
    if kind != 0:
        raise UnsupportedContentEncoding(f"ContentEncodingType {kind} inconnu")
    compression = {element_id: value for element_id, value, _raw
                   in _children(fields.get(CONTENT_COMPRESSION_ID, b""))}
    algorithm = _uint(compression.get(_ALGO_ID, b""), "ContentCompAlgo")
    if algorithm in _ALGO_NAMES:
        raise UnsupportedContentEncoding(f"compression {_ALGO_NAMES[algorithm]} non prise en charge")
    if algorithm not in (ALGO_ZLIB, ALGO_HEADER_STRIPPING):
        raise UnsupportedContentEncoding(f"ContentCompAlgo {algorithm} inconnu")
    settings = compression.get(_SETTINGS_ID, b"") if algorithm == ALGO_HEADER_STRIPPING else b""
    return ContentEncoding(order, scope, algorithm, settings)


def parse_track_encodings(raw_entry: bytes) -> TrackEncodings:
    """Étapes déclarées par un TrackEntry (charge brute) ; :class:`ContentEncodingError` si une étape est invalide
    ou non prise en charge."""
    steps: list[ContentEncoding] = []
    for element_id, value, _raw in _children(raw_entry):
        if element_id != CONTENT_ENCODINGS_ID:
            continue
        steps.extend(_step(inner) for inner_id, inner, _inner_raw in _children(value)
                     if inner_id == CONTENT_ENCODING_ID)
    orders = [step.order for step in steps]
    if len(set(orders)) != len(orders):
        raise ContentEncodingError("ContentEncodingOrder dupliqué")
    return TrackEncodings(tuple(sorted(steps, key=lambda step: step.order, reverse=True)))


def track_encodings(track: MatroskaTrack) -> TrackEncodings:
    """Étapes d'une piste lue par :class:`~core.matroska.reader.MatroskaReader`."""
    return parse_track_encodings(track.raw_entry)


def decoded_track_entry(track: MatroskaTrack) -> bytes:
    """Charge du TrackEntry d'une piste dont les frames ont été décodées : ContentEncodings retirés, CodecPrivate
    décodée (piste sans bloc comprise) ; CRC-32 écarté (la charge change). Inchangée sans encodage."""
    encodings = track_encodings(track)
    if not encodings:
        return track.raw_entry
    parts: list[bytes] = []
    for element_id, value, raw in _children(track.raw_entry):
        if element_id in (CONTENT_ENCODINGS_ID, _CRC32_ID):
            continue
        parts.append(element(_CODEC_PRIVATE_ID, encodings.decode_private(value))
                     if element_id == _CODEC_PRIVATE_ID else raw)
    return b"".join(parts)


__all__ = [
    "ALGO_HEADER_STRIPPING", "ALGO_ZLIB", "ContentEncoding", "ContentEncodingError", "MAX_DECODED_BYTES",
    "SCOPE_FRAMES", "SCOPE_PRIVATE", "TrackEncodings", "UnsupportedContentEncoding", "decoded_track_entry",
    "parse_track_encodings", "track_encodings",
]
