"""Lecture des premiers paquets vidéo compressés, sans décodage : sous-titres embarqués et HDR10+ Advanced.

Le HDR10+ Advanced (WEB-DL Prime Video) accompagne le HDR10+ dans un second message T.35, à chaque image ;
ni FFprobe ni MediaInfo ne le signalent, d'où cette lecture native."""
from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.closed_captions import CaptionFilter, caption_codec
from core.h26x_sei import iter_sei_messages, remove_emulation_prevention_bytes
from core.subprocess_utils import ProbeCancelledError, run_probe

#: En-tête T.35 : pays 0xB5, fournisseur 0x003C, code 0x0010 (0x0001 pour le HDR10+), application 4. Aucune
#: séquence 00 00 : pas d'octet d'émulation possible à l'intérieur.
HDR10PLUS_ADVANCED_T35 = b"\xb5\x00\x3c\x00\x10\x04"
_AV1_OBU_METADATA = 5
_AV1_METADATA_T35 = 4

#: Images lues par piste, et durée lue au plus pour tout le fichier.
_MAX_PACKETS = 120
_MAX_SPAN_MS = 10_000
_FFPROBE_PACKETS = 32


@dataclass(frozen=True)
class StreamSei:
    """Index des pistes (ordre du fichier) où chaque élément a été trouvé."""
    captions: frozenset[int] = frozenset()
    hdr10plus_advanced: frozenset[int] = frozenset()
    #: Erreur ayant arrêté la lecture (fichier tronqué, bloc illisible) : relevé acquis, à compléter.
    interrupted: str = ""

    def merged(self, other: StreamSei) -> StreamSei:
        return StreamSei(self.captions | other.captions, self.hdr10plus_advanced | other.hdr10plus_advanced)


def _is_av1(codec: str) -> bool:
    return codec.upper() in {"AV1", "V_AV1"}


def probed_codec(codec: str) -> bool:
    """Codec dont les paquets peuvent porter un des éléments cherchés."""
    return bool(caption_codec(codec)) or _is_av1(codec)


def _leb128(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 56, 7):
        if pos >= len(data):
            raise ValueError("leb128 tronqué")
        byte = data[pos]
        pos += 1
        value |= (byte & 127) << shift
        if not byte & 128:
            return value, pos
    raise ValueError("leb128 trop long")


def _av1_has_advanced(data: bytes) -> bool:
    """OBU de métadonnées T.35 du HDR10+ Advanced dans une unité temporelle AV1 (OBU avec ou sans taille)."""
    if HDR10PLUS_ADVANCED_T35 not in data:
        return False
    pos = 0
    while pos < len(data):
        header = data[pos]
        pos += 2 if header & 4 else 1
        size, pos = _leb128(data, pos) if header & 2 else (len(data) - pos, pos)
        if pos + size > len(data):
            raise ValueError("OBU tronqué")
        if (header >> 3) & 15 == _AV1_OBU_METADATA:
            kind, start = _leb128(data[:pos + size], pos)
            if kind == _AV1_METADATA_T35 and data.startswith(HDR10PLUS_ADVANCED_T35, start, pos + size):
                return True
        pos += size
    return False


class _SeiProbe(CaptionFilter):
    """Relève les messages au passage ; paquets jamais modifiés, paquet illisible ignoré (relevés gardés).

    Paquet illisible avant tout sous-titre : sous-titres non annoncés, leur retrait échouerait sur ce paquet."""

    def __init__(self, codec: str, codec_private: bytes = b"") -> None:
        super().__init__(codec, codec_private)
        self.captions = False
        self.advanced = False
        self._unreadable = False
        self._av1 = _is_av1(codec)
        self.packets = 0
        try:
            self.private(codec_private)
        except ValueError:
            pass

    @property
    def settled(self) -> bool:
        """Plus rien à chercher dans cette piste."""
        return (self.captions or self._unreadable or not self.codec) and (self.advanced or not (self._av1 or self.codec == "hevc"))

    def nal(self, data: bytes) -> bytes:
        if not self.captions and not self._unreadable:
            try:
                self.captions = super().nal(data) != data
            except ValueError:
                self._unreadable = True
        if (self.codec == "hevc" and not self.advanced and data and (data[0] >> 1) & 63 in (39, 40)
                and HDR10PLUS_ADVANCED_T35 in data):
            rbsp = remove_emulation_prevention_bytes(data[2:]).rstrip(b"\x00")
            self.advanced = any(kind == 4 and payload.startswith(HDR10PLUS_ADVANCED_T35)
                                for kind, payload in iter_sei_messages(rbsp))
        return data

    def packet(self, data: bytes) -> bytes:
        try:
            if self._av1:
                self.advanced = self.advanced or _av1_has_advanced(data)
            else:
                super().packet(data)
        except ValueError:
            self._unreadable = True
        return data


def _found(probes: dict[int, _SeiProbe], interrupted: str = "") -> StreamSei:
    return StreamSei(frozenset(index for index, probe in probes.items() if probe.captions),
                     frozenset(index for index, probe in probes.items() if probe.advanced), interrupted)


def probe_matroska_sei(path: Path, *, cancel_cb: Callable[[], bool] | None = None,
                       first_video_only: bool = False) -> StreamSei:
    """Premières secondes de chaque piste vidéo d'un Matroska (lecture native bornée).

    En-tête illisible ou compression non prise en charge : exception ; bloc illisible : relevé acquis, ``interrupted`` renseigné."""
    from core.matroska.content_encoding import track_encodings
    from core.matroska.reader import MatroskaReader

    def check() -> None:
        if cancel_cb is not None and cancel_cb():
            raise ProbeCancelledError("Lecture des premiers paquets annulée")

    check()
    reader = MatroskaReader(path)
    videos = [(index, track) for index, track in enumerate(reader.tracks()) if track.track_type == 1]
    selected = [(index, track, track_encodings(track))
                for index, track in (videos[:1] if first_video_only else videos) if probed_codec(track.codec_id)]
    probes = {index: _SeiProbe(track.codec_id, encodings.decode_private(track.codec_private))
              for index, track, encodings in selected}
    if not probes:
        return StreamSei()
    numbers = {track.number: (index, encodings) for index, track, encodings in selected}
    start: int | None = None
    check()
    interrupted = ""
    blocks = reader.blocks(track_numbers=set(numbers), on_cluster=check)
    try:
        for block in blocks:
            check()
            start = block.timestamp_ms if start is None else start
            if block.timestamp_ms - start > _MAX_SPAN_MS:
                break
            index, encodings = numbers[block.track_number]
            probe = probes[index]
            if probe.packets < _MAX_PACKETS:
                probe.packets += 1
                probe.packet(encodings.decode_frame(block.payload))
            if all(probe.settled or probe.packets >= _MAX_PACKETS for probe in probes.values()):
                break
    except (OSError, ValueError) as exc:
        interrupted = str(exc) or type(exc).__name__
    finally:
        close = getattr(blocks, "close", None)
        if close is not None:
            close()
    return _found(probes, interrupted)


def ffprobe_hex_bytes(value: str) -> bytes:
    """Décode un champ -show_data (colonne hexadécimale, sans la colonne ASCII)."""
    return bytes.fromhex("".join(
        line.split(":", 1)[1].strip().split("  ", 1)[0].replace(" ", "")
        for line in value.splitlines() if ":" in line
    ))


def packets_command(ffprobe: str, input_args: list[str], *, stream: str) -> list[str]:
    """Commande FFprobe des premiers paquets d'une piste (autres conteneurs et flux bruts)."""
    return [ffprobe, "-v", "error", "-select_streams", stream,
            "-read_intervals", f"%+#{_FFPROBE_PACKETS}",
            "-show_packets", "-show_streams", "-show_data", "-show_entries",
            "packet=stream_index,data:stream=index,codec_name,extradata", "-of", "json", *input_args]


def probe_packets_sei(payload: dict) -> StreamSei:
    """Même relevé sur la réponse JSON de :func:`packets_command`."""
    probes = {stream["index"]: _SeiProbe(stream.get("codec_name", ""), ffprobe_hex_bytes(stream.get("extradata", "")))
              for stream in payload.get("streams", [])}
    for packet in payload.get("packets", []):
        probe = probes.get(packet.get("stream_index"))
        if probe is not None:
            probe.packet(ffprobe_hex_bytes(packet.get("data", "")))
    return _found(probes)


def has_hdr10plus_advanced(path: Path, ffprobe: str = "ffprobe", *, run: Callable[..., Any] = run_probe,
                           cancel_cb: Callable[[], bool] | None = None) -> bool:
    """La première piste vidéo du fichier porte du HDR10+ Advanced ; fichier illisible : False.

    ``run`` : lanceur de FFprobe (annulable). Annulation : ``ProbeCancelledError``, ou l'erreur de ``run``."""
    path = Path(path)
    if path.suffix.lower() in {".mkv", ".mk3d", ".webm"}:
        try:
            found = probe_matroska_sei(path, cancel_cb=cancel_cb, first_video_only=True)
            if found.hdr10plus_advanced or not found.interrupted:
                return bool(found.hdr10plus_advanced)
        except (OSError, ValueError):
            pass  # fichier tronqué : FFprobe lit quand même le début
    try:
        result = run(packets_command(ffprobe, [str(path)], stream="v:0"), timeout=60)
        return bool(probe_packets_sei(json.loads(result.stdout or "{}")).hdr10plus_advanced)
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return False
