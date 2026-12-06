"""D8 : LPCM Blu-ray converti en FLAC pendant la passe, vérifié contre une référence décodée indépendante.

Référence : PES ``pcm_bluray`` du relevé décodés ici (en-tête de 4 octets, échantillons big-endian 16 / 24 bits,
nombre de canaux pair à la source, ordre HDMV ramené à celui de la disposition FFmpeg), empreinte par canal en
pleine échelle 32 bits. Sortie : blocs FLAC de ``playlist.mkv`` décodés par FFmpeg pendant la lecture au rang déjà
faite, même empreinte par canal et même compte d'échantillons, sinon refus.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import subprocess
import threading
from typing import Callable

import numpy as np

from core.bluray_p7.relay import start_process
from core.subprocess_utils import kill_process_tree

#: Disposition HDMV (4 bits) → (canaux utiles, ordre FFmpeg de chaque canal source ; None = bourrage).
_LAYOUTS: dict[int, tuple[int, tuple[int | None, ...]]] = {
    1: (1, (0, None)),
    3: (2, (0, 1)),
    4: (3, (0, 1, 2, None)),
    5: (3, (0, 1, 2, None)),
    6: (4, (0, 1, 2, 3)),
    7: (4, (0, 1, 2, 3)),
    8: (5, (0, 1, 2, 3, 4, None)),
    9: (6, (0, 1, 2, 4, 5, 3)),
    10: (7, (0, 1, 2, 5, 3, 4, 6, None)),
    11: (8, (0, 1, 2, 6, 4, 5, 7, 3)),
}
_BITS = {1: 16, 3: 24}


class LpcmCheckError(RuntimeError):
    """Conversion LPCM → FLAC non conforme à la référence décodée."""


@dataclass
class ChannelDigest:
    """Empreinte par canal (pleine échelle 32 bits little-endian) et compte d'échantillons."""

    channels: int = 0
    samples: int = 0
    digests: list = field(default_factory=list)

    def feed(self, interleaved: np.ndarray) -> None:
        """``interleaved`` : tableau (échantillons, canaux) int32 dans l'ordre FFmpeg."""
        if not self.digests:
            self.channels = interleaved.shape[1]
            self.digests = [hashlib.blake2b(digest_size=20) for _ in range(self.channels)]
        if interleaved.shape[1] != self.channels:
            raise LpcmCheckError("nombre de canaux variable")
        for channel, digest in enumerate(self.digests):
            digest.update(np.ascontiguousarray(interleaved[:, channel]).astype("<i4").tobytes())
        self.samples += interleaved.shape[0]

    def summary(self) -> tuple[int, int, tuple[bytes, ...]]:
        return self.channels, self.samples, tuple(digest.digest() for digest in self.digests)


class LpcmReference(ChannelDigest):
    """Décodage indépendant des PES ``pcm_bluray`` (charges sans en-tête PES)."""

    layout: int | None = None
    bits: int = 0

    def feed_pes(self, payload: bytes) -> None:
        if len(payload) < 4:
            raise LpcmCheckError("PES LPCM trop court")
        layout, rate_code, bits_code = payload[2] >> 4, payload[2] & 0x0F, payload[3] >> 6
        if layout not in _LAYOUTS or bits_code not in _BITS or rate_code not in (1, 4, 5):
            raise LpcmCheckError("en-tête LPCM non pris en charge")
        if self.layout is None:
            self.layout, self.bits = layout, _BITS[bits_code]
        elif (layout, _BITS[bits_code]) != (self.layout, self.bits):
            raise LpcmCheckError("format LPCM variable en cours de piste")
        useful, order = _LAYOUTS[layout]
        width = 2 if self.bits == 16 else 3
        raw = np.frombuffer(payload, dtype=np.uint8, offset=4)
        frame = width * len(order)
        count = len(raw) // frame
        if len(raw) != count * frame:
            raise LpcmCheckError("PES LPCM de taille incohérente")
        data = raw.reshape(count, len(order), width).astype(np.int32)
        if width == 2:
            values = ((data[..., 0] << 24) | (data[..., 1] << 16))
        else:
            values = ((data[..., 0] << 24) | (data[..., 1] << 16) | (data[..., 2] << 8))
        out = np.zeros((count, useful), dtype=np.int32)
        for source, target in enumerate(order):
            if target is not None:
                out[:, target] = values[:, source]
        self.feed(out)


class FlacVerifier:
    """Décode les blocs FLAC d'une piste par FFmpeg (``-f flac`` sur l'entrée standard) et en prend l'empreinte."""

    def __init__(self, ffmpeg: str, codec_private: bytes, channels: int) -> None:
        if codec_private[:4] != b"fLaC":
            raise LpcmCheckError("en-tête FLAC absent de la piste convertie")
        self.result = ChannelDigest()
        self._channels = channels
        self._proc = start_process(
            [ffmpeg, "-nostdin", "-v", "error", "-f", "flac", "-i", "pipe:0", "-f", "s32le", "-ac", str(channels),
             "pipe:1"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert self._proc.stdin is not None
        self._failure: list[BaseException] = []
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        self._proc.stdin.write(codec_private)

    def _read(self) -> None:
        assert self._proc.stdout is not None
        pending = b""
        frame = 4 * self._channels
        try:
            while chunk := self._proc.stdout.read(1 << 20):
                pending += chunk
                usable = len(pending) - len(pending) % frame
                if usable:
                    self.result.feed(np.frombuffer(pending[:usable], dtype="<i4").reshape(-1, self._channels))
                    pending = pending[usable:]
            if pending:
                raise LpcmCheckError("sortie FLAC décodée tronquée")
        except BaseException as exc:  # noqa: BLE001 — remonté par finish()
            self._failure.append(exc)

    def feed(self, payload: bytes) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write(payload)

    def abort(self) -> None:
        kill_process_tree(self._proc)
        self._proc.wait()
        self._reader.join()

    def finish(self) -> ChannelDigest:
        assert self._proc.stdin is not None
        self._proc.stdin.close()
        code = self._proc.wait()
        self._reader.join()
        stderr = self._proc.stderr.read().decode("utf-8", "replace") if self._proc.stderr is not None else ""
        if code or stderr.strip():
            raise LpcmCheckError(f"décodage FLAC en échec : {stderr.strip()[-200:] or code}")
        if self._failure:
            raise self._failure[0]
        return self.result


def compare(reference: ChannelDigest, decoded: ChannelDigest, *, label: str) -> None:
    if reference.summary() != decoded.summary():
        raise LpcmCheckError(
            f"{label} : FLAC différent du LPCM source ({decoded.samples} échantillons × {decoded.channels} canaux "
            f"pour {reference.samples} × {reference.channels})")


def flac_observer(verifier: FlacVerifier) -> Callable[[bytes], None]:
    return verifier.feed
