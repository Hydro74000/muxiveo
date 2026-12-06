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

from core.bluray_p7.relay import close_process, start_process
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
_RATES = {1: 48000, 4: 96000, 5: 192000}
#: Taille de bloc FLAC par code (0 et 6 / 7 : lus ailleurs).
_FLAC_BLOCK = {1: 192, **{code: 576 << (code - 2) for code in range(2, 6)}, **{code: 256 << (code - 8)
                                                                               for code in range(8, 16)}}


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
    """Décodage indépendant des PES ``pcm_bluray`` (charges sans en-tête PES) ; ``bounds`` (``IN``, ``OUT``) : seuls
    les PES commencés dans la playlist sont retenus, comme dans la passe (:func:`lpcm_select`)."""

    layout: int | None = None
    bits: int = 0
    rate: int = 0
    #: PTS du premier PES retenu.
    first_90k: int | None = None

    def __init__(self, *, bounds: tuple[int, int] | None = None) -> None:
        super().__init__()
        self._bounds = bounds

    def feed_pes(self, payload: bytes, pts: int = 0) -> None:
        if len(payload) < 4:
            raise LpcmCheckError("PES LPCM trop court")
        layout, rate_code, bits_code = payload[2] >> 4, payload[2] & 0x0F, payload[3] >> 6
        if layout not in _LAYOUTS or bits_code not in _BITS or rate_code not in _RATES:
            raise LpcmCheckError("en-tête LPCM non pris en charge")
        if self.layout is None:
            self.layout, self.bits, self.rate = layout, _BITS[bits_code], _RATES[rate_code]
        elif (layout, _BITS[bits_code], _RATES[rate_code]) != (self.layout, self.bits, self.rate):
            raise LpcmCheckError("format LPCM (disposition, profondeur ou fréquence) variable en cours de piste")
        if self._bounds is not None and not self._bounds[0] <= pts < self._bounds[1]:
            return
        if self.first_90k is None:
            self.first_90k = pts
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


def stream_bits(raw: dict) -> int:
    """Profondeur utile d'un flux audio d'après FFprobe : ``bits_per_raw_sample``, sinon le format d'échantillon
    (LPCM Blu-ray 16 bits : champ absent, format ``s16``)."""
    value = str(raw.get("bits_per_raw_sample") or "")
    if value.isdigit() and int(value):
        return int(value)
    return {"s16": 16, "s16p": 16, "s32": 32, "s32p": 32}.get(str(raw.get("sample_fmt") or ""), 0)


def flac_streaminfo(codec_private: bytes) -> tuple[int, int, int]:
    """(fréquence, canaux, profondeur) du bloc STREAMINFO d'un CodecPrivate FLAC (``fLaC`` + métadonnées)."""
    if codec_private[:4] != b"fLaC" or len(codec_private) < 8 + 34 or codec_private[4] & 0x7F != 0:
        raise LpcmCheckError("en-tête FLAC (STREAMINFO) absent de la piste convertie")
    info = codec_private[8:8 + 34]
    packed = int.from_bytes(info[10:13], "big") << 8 | info[13]
    return packed >> 12, ((packed >> 9) & 0x07) + 1, ((packed >> 4) & 0x1F) + 1


def flac_block_samples(frame: bytes) -> int:
    """Échantillons d'une trame FLAC (code de taille de bloc de son en-tête)."""
    if len(frame) < 6 or frame[0] != 0xFF or frame[1] & 0xFE != 0xF8:
        raise LpcmCheckError("trame FLAC sans synchronisation")
    code, rate_code = frame[2] >> 4, frame[2] & 0x0F
    position = 4
    first = frame[position]
    length = 1 if first < 0x80 else next((k for k in range(2, 8) if first >> (7 - k) == (0xFF >> (7 - k)) - 1), 0)
    if not length:
        raise LpcmCheckError("numéro de trame FLAC invalide")
    position += length
    if code == 6:
        return frame[position] + 1
    if code == 7:
        return int.from_bytes(frame[position:position + 2], "big") + 1
    if code not in _FLAC_BLOCK:
        raise LpcmCheckError("taille de bloc FLAC réservée")
    del rate_code
    return _FLAC_BLOCK[code]


def _rescale(value: int, numerator: int, denominator: int) -> int:
    """``av_rescale_rnd(value, numerator, denominator, AV_ROUND_NEAR_INF)`` (arrondi au plus proche, milieu
    éloigné de zéro)."""
    product = value * numerator
    half = denominator // 2
    return (product + half) // denominator if product >= 0 else -((-product + half) // denominator)


#: Durée d'un PES LPCM Blu-ray (1/200 s) à 90 kHz.
_PES_90K = 450


def lpcm_select(rate: int, first_90k: int, start_90k: int, end_90k: int) -> str:
    """Filtre FFmpeg : trames LPCM (une par PES) commencées dans la playlist, avant tout regroupement en blocs FLAC.

    Les PES se suivent tous les 1/200 s depuis ``first_90k`` ; le choix est fait ici à 90 kHz, et le seuil placé à
    mi-chemin du PES précédent : l'arrondi de FFmpeg à la fréquence audio ne peut pas le faire basculer. Instants dans
    le repère de la passe."""
    def threshold(bound: int) -> int:
        rank = -((first_90k - bound) // _PES_90K)  # premier PES commencé à ``bound`` ou après
        return _rescale(first_90k + rank * _PES_90K - _PES_90K // 2, rate, 90000)

    return f"aselect='gte(pts,{threshold(start_90k)})*lt(pts,{threshold(end_90k)})'"


class FlacVerifier:
    """Décode les blocs FLAC d'une piste par FFmpeg (``-f flac`` sur l'entrée standard) et en prend l'empreinte ;
    vérifie l'en-tête natif (fréquence, canaux, profondeur) et la position exacte de chaque bloc écrit.

    Position attendue d'un bloc : instant de la première trame LPCM (90 kHz, repère de la passe) ramené à la
    base 1/fréquence de l'encodeur, plus les échantillons qui le précèdent, ramené à la milliseconde du Matroska —
    les deux arrondis au plus proche de FFmpeg. ``cancelled`` : interrogé par un fil qui arrête le décodeur."""

    def __init__(self, ffmpeg: str, codec_private: bytes, *, channels: int, rate: int, bits: int,
                 first_90k: int, label: str = "", cancelled: Callable[[], bool] | None = None,
                 default_ns: int | None = None) -> None:
        found = flac_streaminfo(codec_private)
        if found != (rate, channels, bits):
            raise LpcmCheckError(f"{label} : FLAC {found[0]} Hz, {found[1]} canaux, {found[2]} bits pour un LPCM "
                                 f"{rate} Hz, {channels} canaux, {bits} bits")
        self.result = ChannelDigest()
        self._channels = channels
        self._rate = rate
        self._start = _rescale(first_90k, rate, 90000)
        self._samples = 0
        self._label = label
        self._cancelled = cancelled
        self._default_ns = default_ns
        self._last_samples: int | None = None
        self.position_error: str | None = None
        self._stderr: list[bytes] = []
        self._failure: list[BaseException] = []
        self._done = threading.Event()
        self._proc = start_process(
            [ffmpeg, "-nostdin", "-v", "error", "-f", "flac", "-i", "pipe:0", "-f", "s32le", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self._threads = [threading.Thread(target=self._read, daemon=True),
                         threading.Thread(target=self._drain, daemon=True),
                         threading.Thread(target=self._watch, daemon=True)]
        for thread in self._threads:
            thread.start()
        try:
            self._write(codec_private)
        except BaseException:
            self.abort()
            raise

    def _watch(self) -> None:
        while not self._done.wait(0.1):
            if (self._cancelled is not None and self._cancelled()) or self._failure:
                kill_process_tree(self._proc, timeout=0.2)
                return

    def _write(self, data: bytes) -> None:
        from core.runner import TaskCancelledError

        assert self._proc.stdin is not None
        try:
            self._proc.stdin.write(data)
        except (BrokenPipeError, OSError) as exc:
            if self._cancelled is not None and self._cancelled():
                raise TaskCancelledError() from exc
            if self._failure:
                raise self._failure[0] from exc
            raise LpcmCheckError(f"{self._label} : décodeur FLAC arrêté ({exc})") from exc

    def _drain(self) -> None:
        assert self._proc.stderr is not None
        for line in iter(self._proc.stderr.readline, b""):
            if sum(len(part) for part in self._stderr) < 65536:
                self._stderr.append(line)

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

    def feed(self, payload: bytes, timestamp_ns: int | None = None) -> None:
        """Bloc FLAC écrit : décodé, et sa position confrontée exactement au compte d'échantillons."""
        if timestamp_ns is not None and self.position_error is None:
            try:
                expected_ms = _rescale(self._start + self._samples, 1000, self._rate)
                if timestamp_ns != expected_ms * 1_000_000:
                    self.position_error = (f"{self._label} : bloc FLAC à {timestamp_ns / 1e6:.3f} ms, attendu à "
                                           f"{expected_ms} ms d'après les échantillons qui le précèdent")
                # Durée implicite (DefaultDuration) : celle de chaque bloc, le dernier (reste) excepté.
                if self._default_ns is not None and self._last_samples is not None \
                        and abs(self._last_samples * 1e9 / self._rate - self._default_ns) > 1:
                    self.position_error = (f"{self._label} : durée de bloc FLAC annoncée {self._default_ns / 1e6:g} ms "
                                           f"pour {self._last_samples} échantillons")
                self._last_samples = flac_block_samples(payload)
                self._samples += self._last_samples
            except LpcmCheckError as exc:
                self.position_error = f"{self._label} : {exc}"
        self._write(payload)

    def abort(self) -> None:
        self._done.set()
        kill_process_tree(self._proc)
        self._proc.wait()
        for thread in self._threads:
            thread.join()
        close_process(self._proc)

    def finish(self) -> ChannelDigest:
        from core.runner import TaskCancelledError

        assert self._proc.stdin is not None
        try:
            self._proc.stdin.close()
        except OSError:
            pass
        code = self._proc.wait()
        self._done.set()
        for thread in self._threads:
            thread.join()
        close_process(self._proc)
        if self._cancelled is not None and self._cancelled():
            raise TaskCancelledError()
        stderr = b"".join(self._stderr).decode("utf-8", "replace").strip()
        if code or stderr:
            raise LpcmCheckError(f"décodage FLAC en échec : {stderr[-200:] or code}")
        if self._failure:
            raise self._failure[0]
        if self.position_error is not None:
            raise LpcmCheckError(self.position_error)
        return self.result


def compare(reference: ChannelDigest, decoded: ChannelDigest, *, label: str) -> None:
    if reference.summary() != decoded.summary():
        raise LpcmCheckError(
            f"{label} : FLAC différent du LPCM source ({decoded.samples} échantillons × {decoded.channels} canaux "
            f"pour {reference.samples} × {reference.channels})")


