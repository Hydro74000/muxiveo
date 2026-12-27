"""Miniature d'une piste HEVC encodée : en-têtes complets, tranches réduites à leur début.

Les outils de métadonnées (HDR10+, RPU, SEI) travaillent sur elle ; :class:`InjectedReader` relit ensuite la piste
encodée avec leurs métadonnées et ses vraies tranches, sans copie intermédiaire de la vidéo.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import BinaryIO

from ..editors.dovi import DolbyVisionConfigRecord
from ..mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack
from ..reader import MatroskaBlock, MatroskaReader, MatroskaTrack
from ..writer import MatroskaWriter
from .access_units import HevcAccessUnit, HevcNalUnit, iter_hevc_access_units
from .payload_rewriter import (
    HevcPayloadAlignmentError,
    _au_to_block_payload,
    _closed,
    _first_access_unit,
    _hvcc_length_size,
    discarded_nal_message,
    rewritten_video_track,
)

#: Octets gardés d'une tranche : bien au-delà des champs lus par les outils (ordre d'affichage compris).
_KEPT = 64
#: Fin d'une NAL réduite : jamais nulle (un zéro final serait pris pour du remplissage Annex B).
_END = b"\x80"
#: Fin de NAL examinée d'abord ; une NAL plus courte que ``_KEPT + _TAIL`` reste entière.
_TAIL = 16
_FIRST_UNIT_CHUNK = 4 << 20
_EL_NAL_TYPE = 63  # couche d'amélioration Dolby Vision


class MiniatureError(RuntimeError):
    """Piste sans miniature possible, ou miniature et piste encodée désaccordées."""


def _nal_type(nal: bytes) -> int:
    return (nal[0] >> 1) & 0x3F


def _reducible(nal_type: int) -> bool:
    return nal_type < 32 or nal_type == _EL_NAL_TYPE


def _trailing_zeros(fh: BinaryIO, end: int, available: int) -> bytes:
    """Zéros finaux d'une NAL (hors norme, vus sur disque) : portés par la miniature, les outils en décident."""
    size = min(_TAIL, available)
    while True:
        fh.seek(end - size)
        zeros = size - len(fh.read(size).rstrip(b"\0"))
        if zeros < size or size == available:
            return bytes(zeros)
        size = min(size * 16, available)


class _ShrinkingReader(MatroskaReader):
    """Blocs lus par sauts : en-têtes de NAL et petites NAL seulement."""

    length_size = 4

    def _decode_block_header_only_stream(  # type: ignore[override]
        self, fh: BinaryIO, payload_offset: int, elem_size: int, cluster_timestamp: int, *, header: bytes,
        track_no: int, vint_len: int, **kwargs,
    ) -> tuple[MatroskaBlock, ...]:
        blocks = super()._decode_block_header_only_stream(
            fh, payload_offset, elem_size, cluster_timestamp, header=header, track_no=track_no, vint_len=vint_len,
            **kwargs)
        if len(blocks) != 1 or blocks[0].lacing_mode:
            raise MiniatureError("Bloc vidéo lacé non pris en charge.")
        size, cursor, end = self.length_size, payload_offset + vint_len + 3, payload_offset + elem_size
        parts: list[bytes] = []
        while cursor < end:
            fh.seek(cursor)
            head = fh.read(min(size + _KEPT, end - cursor))
            length = int.from_bytes(head[:size], "big")
            start, cursor = cursor + size, cursor + size + length
            if length < 2 or cursor > end:
                raise MiniatureError("NAL de taille invalide dans la piste encodée.")
            if length > _KEPT + _TAIL and _reducible(_nal_type(head[size:])):
                nal = head[size:] + _END + _trailing_zeros(fh, cursor, length - _KEPT)
            else:
                fh.seek(start)
                nal = fh.read(length)
            parts += (len(nal).to_bytes(size, "big"), nal)
        payload = b"".join(parts)
        return (dataclasses.replace(blocks[0], payload=payload, encoded_frames_payload=payload,
                                    payload_bytes=len(payload)),)


def _video(reader: MatroskaReader, track_index: int | None = None) -> tuple[MatroskaTrack, int]:
    """Piste vidéo de rang ``track_index`` (défaut : MKV mono-piste) et taille de ses préfixes de longueur."""
    reader.segment()
    tracks = reader.tracks()
    if track_index is None and len(tracks) != 1:
        raise MiniatureError("MKV encodé mono-piste vidéo attendu.")
    index = track_index or 0
    if not 0 <= index < len(tracks) or tracks[index].track_type != 1:
        raise MiniatureError(f"Piste vidéo #{index} absente.")
    if tracks[index].codec_id != "V_MPEGH/ISO/HEVC":
        raise MiniatureError("Piste vidéo non HEVC.")
    size = _hvcc_length_size(tracks[index].codec_private)
    if size is None:
        raise MiniatureError("Piste HEVC sans hvcC.")
    if track_index is not None and any(reader.content_encodings_by_track()[index]):
        raise MiniatureError("Piste vidéo compressée ou chiffrée par le conteneur.")
    return tracks[index], size


def _write_track(
    reader: MatroskaReader, video: MatroskaTrack, blocks: Iterator[MatroskaBlock], output: Path, *, app: str,
    number: int, cancel_cb: Callable[[], bool] | None,
) -> None:
    MatroskaWriter().write(MatroskaMuxPlan(
        output=output,
        tracks=(MatroskaMuxTrack(source=reader.path, source_track=video, output_number=number,
                                 output_uid=video.uid or 1, patch_language=False, patch_name=False,
                                 patch_flags=False),),
        packets=(MatroskaMuxPacket(number, block, index) for index, block in enumerate(blocks)),
        timestamp_scale_ns=reader.timestamp_scale_ns(), muxing_app=app, writing_app="Muxiveo"), cancel_cb=cancel_cb)


def write_miniature(
    encoded_mkv: Path, output: Path, *, track_index: int | None = None, cancel_cb: Callable[[], bool] | None = None,
    progress_cb: Callable[[float], None] | None = None,
) -> int:
    """MKV mono-piste de mêmes TrackEntry et horodatages, tranches réduites ; rend le nombre exact d'images.

    ``track_index`` : rang de la piste vidéo dans un fichier quelconque (défaut : ``encoded_mkv`` mono-piste).
    ``progress_cb`` : part lue (0–1), d'après les horodatages.
    """
    reader = _ShrinkingReader(encoded_mkv)
    video, reader.length_size = _video(reader, track_index)
    duration_ms = (reader.segment_duration_ns() or 0) / 1e6
    count = 0

    def blocks() -> Iterator[MatroskaBlock]:
        nonlocal count
        for block in reader.blocks(track_numbers={video.number}, read_payload=False):
            count += 1
            if progress_cb is not None and duration_ms and not count % 500:
                progress_cb(max(0.0, min(1.0, block.timestamp_ms / duration_ms)))
            yield block

    _write_track(reader, video, blocks(), output, app="Muxiveo miniature", number=video.number, cancel_cb=cancel_cb)
    return count


def _reducible_nals(payload: bytes, size: int) -> Iterator[bytes]:
    """Tranches et couche d'amélioration d'un bloc ; NAL à en-tête invalide passées, comme au découpage en images."""
    cursor = 0
    while cursor < len(payload):
        length = int.from_bytes(payload[cursor:cursor + size], "big")
        cursor += size
        valid = not payload[cursor] & 0x80 and payload[cursor + 1] & 0x07
        if valid and _reducible(_nal_type(payload[cursor:cursor + 1])):
            yield payload[cursor:cursor + length]
        cursor += length


def restored_unit(unit: HevcAccessUnit, payload: bytes, size: int, index: int) -> HevcAccessUnit:
    """Image de la miniature, tranches réduites remplacées par celles du bloc encodé, contrôlées une à une."""
    originals = _reducible_nals(payload, size)
    nals: list[HevcNalUnit] = []
    for nal in unit.nal_units:
        if _reducible(nal.nal_type):
            original = next(originals, None)
            while original is not None and nal.nal_type != _EL_NAL_TYPE and _nal_type(original) == _EL_NAL_TYPE:
                original = next(originals, None)  # couche d'amélioration retirée par l'outil
            if original is None:
                raise MiniatureError(f"Image {index + 1} : tranche en trop dans le flux injecté.")
            whole = len(original) <= _KEPT + _TAIL
            body, written = original.rstrip(b"\0"), nal.payload.rstrip(b"\0")
            if written != (body if whole else original[:_KEPT] + _END):
                raise MiniatureError(f"Image {index + 1} : tranche différente de la piste encodée.")
            if not whole:
                nal = dataclasses.replace(nal, payload=body + bytes(len(nal.payload) - len(written)))
        nals.append(nal)
    if any(_nal_type(left) != _EL_NAL_TYPE for left in originals):
        raise MiniatureError(f"Image {index + 1} : tranche perdue par le flux injecté.")
    return dataclasses.replace(unit, nal_units=nals, payload=b"")


class InjectedReader(MatroskaReader):
    """Piste encodée ``encoded_mkv`` lue avec les métadonnées de ``injected_hevc`` (sa miniature en Annex B, passée
    par les outils) : TrackEntry et blocs composés à la lecture, un pour un, mêmes horodatages.

    ``light_levels`` : MaxCLL/MaxFALL mesurés, prioritaires sur le SEI du flux. Les deux fichiers doivent rester en
    place jusqu'à la fin de la lecture ; ``frames`` et ``discarded`` décrivent la dernière.
    """

    def __init__(
        self, encoded_mkv: Path, injected_hevc: Path, *, dovi_record: DolbyVisionConfigRecord | None = None,
        light_levels: tuple[int, int] | None = None, cancel_cb: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__(encoded_mkv)
        self.injected_hevc = injected_hevc
        self.cancel_cb = cancel_cb
        self.frames = self.discarded = 0
        self._entry: MatroskaTrack | None = None
        video, self._length_size = _video(self)
        first = _first_access_unit(injected_hevc, _FIRST_UNIT_CHUNK)
        if first is None:
            raise HevcPayloadAlignmentError(f"Aucune image HEVC dans le flux injecté {injected_hevc.name}.")
        self._entry = rewritten_video_track(video, first, dovi_record=dovi_record, light_levels=light_levels)

    def tracks(self) -> list[MatroskaTrack]:
        return super().tracks() if self._entry is None else [self._entry]

    def blocks(self, **kwargs) -> Iterator[MatroskaBlock]:
        self.frames = self.discarded = 0
        with _closed(iter_hevc_access_units(self.injected_hevc, cancel_cb=self.cancel_cb)) as units:
            for block in super().blocks(**kwargs):
                unit = next(units, None)
                if unit is None:
                    raise HevcPayloadAlignmentError(
                        f"Désalignement strict : plus d'images encodées qu'injectées (image {self.frames + 1}).")
                self.discarded += unit.discarded_nal_units
                payload = _au_to_block_payload(
                    restored_unit(unit, block.payload, self._length_size, self.frames), self._length_size)
                if not payload:
                    raise HevcPayloadAlignmentError(f"Image injectée sans contenu (image {self.frames + 1}).")
                self.frames += 1
                yield dataclasses.replace(block, payload=payload, encoded_frames_payload=payload,
                                          payload_bytes=len(payload))
            if next(units, None) is not None:
                raise HevcPayloadAlignmentError(
                    f"Désalignement strict : plus d'images injectées qu'encodées ({self.frames}).")

    def summary(self) -> tuple[str, str | None]:
        """Après lecture : message de journal, avertissement si des NAL invalides ont été retirées."""
        return (f"Métadonnées insérées dans {self.frames} image(s), horodatages de l'encodeur conservés.",
                discarded_nal_message(self.discarded) if self.discarded else None)


def write_injected(reader: InjectedReader, output: Path) -> None:
    """Piste injectée écrite en MKV mono-piste (assemblage final par FFmpeg, qui ne lit que des fichiers)."""
    _write_track(reader, reader.tracks()[0], reader.blocks(), output, app="Muxiveo payload rewriter", number=1,
                 cancel_cb=reader.cancel_cb)


__all__ = ["InjectedReader", "MiniatureError", "restored_unit", "write_injected", "write_miniature"]
