"""Fichiers PNG 8 bits RGB ou RGBA, sans dépendance d'imagerie (zlib)."""
from __future__ import annotations

import struct
import zlib

import numpy as np


def png_bytes(image: np.ndarray) -> bytes:
    """Image 8 bits H × W × 3 (RGB) ou H × W × 4 (RGBA, non prémultipliée) → fichier PNG."""
    if image.ndim != 3 or image.shape[2] not in (3, 4):
        raise ValueError(f"image H × W × 3 ou 4 attendue, reçu {image.shape}")
    height, width, channels = image.shape
    pixels = np.ascontiguousarray(image, dtype=np.uint8).reshape(height, width * channels)
    raw = np.hstack((np.zeros((height, 1), dtype=np.uint8), pixels)).tobytes()  # filtre 0 par ligne

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    color_type = 2 if channels == 3 else 6
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


__all__ = ["png_bytes"]
