"""Assemblage P7 depuis ``playlist.mkv`` (multi-pistes) et ``enhancement.mkv`` : contrôles au rang, réécriture.

Comme le chemin historique (``combine_dolby_vision_layers``), sur la **seule piste BL** : rang par rang, même
instant BL / EL et RPU présent ; extraction annexe B ; ``dovi_tool mux`` ; chaque unité d'accès combinée contient
les NAL de la BL (hors AUD) puis celles de l'EL (63) et le RPU (62) du même rang ; BL remplacée dans
``playlist.mkv`` → ``p7.mkv`` avec le record P7 ; enfin ``p7.mkv`` relu : piste P7 au rang, ``hvcC``, autres pistes
identiques bloc pour bloc (comparateur strict), invariant de chronologie.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from fractions import Fraction
import hashlib
from pathlib import Path
from typing import Callable

from core.bluray_dovi import _hvcc_parameter_sets, _length_size, _prepend_parameter_sets
from core.bluray_p7.confirm import PassCheckError, WrittenTrack
from core.matroska.reader import MatroskaBlock, MatroskaReader

_AUD = 35
_RPU = 62
_EL = 63
_PARAMETER_SETS = (32, 33, 34)


def _block_ns(block: MatroskaBlock) -> int:
    return block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000


def length_prefixed_nals(payload: bytes, length_size: int) -> list[bytes]:
    nals: list[bytes] = []
    offset = 0
    while offset + length_size <= len(payload):
        size = int.from_bytes(payload[offset:offset + length_size], "big")
        offset += length_size
        if size <= 0 or offset + size > len(payload):
            raise PassCheckError("cadrage des NAL d'un bloc vidéo incohérent")
        nals.append(payload[offset:offset + size])
        offset += size
    if offset != len(payload):
        raise PassCheckError("cadrage des NAL d'un bloc vidéo incohérent")
    return nals


def _nal_type(nal: bytes) -> int:
    return (nal[0] >> 1) & 0x3F


def _deduplicated(nals: list[bytes]) -> list[bytes]:
    """NAL normalisées (zéros de fin retirés), doublons exacts de jeux de paramètres et SEI préfixes retirés : la
    conversion annexe B recopie le ``hvcC`` devant chaque image clé qui porte déjà ses en-têtes (un ``hvcC``
    différent du flux laisse des NAL en plus et reste détecté)."""
    seen: set[bytes] = set()
    kept: list[bytes] = []
    for nal in nals:
        nal = nal.rstrip(b"\0")
        if _nal_type(nal) in (32, 33, 34, 39):
            if nal in seen:
                continue
            seen.add(nal)
        kept.append(nal)
    return kept


def _rank_digest(nals: list[bytes]) -> bytes:
    digest = hashlib.blake2b(digest_size=16)
    for nal in nals:
        digest.update(len(nal).to_bytes(4, "big"))
        digest.update(nal.rstrip(b"\0"))
    return digest.digest()


@dataclass
class RankFingerprints:
    """Empreintes par rang des NAL BL (hors AUD) et EL (hors AUD, RPU compris) lues dans les MKV."""

    base: list[bytes] = field(default_factory=list)
    enhancement: list[bytes] = field(default_factory=list)


def scan_layers(
    playlist: Path, enhancement: Path, *, base_track: int, written: dict[int, WrittenTrack],
    enhancement_written: WrittenTrack, cancelled: Callable[[], bool] | None, name: str,
    observers: dict[int, Callable[[bytes], None]] | None = None,
) -> tuple[RankFingerprints, bytes, list[int]]:
    """Lecture unique des deux MKV : couches au rang (même instant, RPU présent), empreintes de rang, écriture
    confirmée de chaque piste. Rend les empreintes, le ``hvcC`` de l'EL et les types NAL de sa première image."""
    from core.runner import TaskCancelledError

    reader = MatroskaReader(playlist)
    tracks = reader.tracks()
    base_number = tracks[base_track].number
    base_length = _length_size(tracks[base_track].codec_private)
    enhancement_reader = MatroskaReader(enhancement)
    enhancement_tracks = enhancement_reader.tracks()
    if len(enhancement_tracks) != 1:
        raise PassCheckError(f"Couche d'amélioration Dolby Vision vide ou multiple ({name}).")
    codec_private = enhancement_tracks[0].codec_private
    enhancement_length = _length_size(codec_private)
    enhancement_written.length_size = enhancement_length
    for number, track in written.items():
        if track.video:
            track.length_size = _length_size(next(t for t in tracks if t.number == number).codec_private)
    fingerprints = RankFingerprints()
    enhancement_blocks = enhancement_reader.blocks()
    first_types: list[int] = []
    rank = 0
    for block in reader.blocks():
        if cancelled is not None and rank % 256 == 0 and cancelled():
            raise TaskCancelledError()
        if block.lace_count > 1 or block.lacing_mode:
            raise PassCheckError(f"Bloc lacé dans {playlist.name} : non pris en charge ({name}).")
        target = written.get(block.track_number)
        if target is not None:
            target.add(_block_ns(block), block.duration_ns, block.payload)
        observer = (observers or {}).get(block.track_number)
        if observer is not None:
            observer(block.payload)
        if block.track_number != base_number:
            continue
        rank += 1
        enhancement_block = next(enhancement_blocks, None)
        if enhancement_block is None or _block_ns(enhancement_block) != _block_ns(block):
            raise PassCheckError(f"BL et EL Dolby Vision désalignées à l'image {rank} ({name}).")
        enhancement_written.add(_block_ns(enhancement_block), enhancement_block.duration_ns,
                                enhancement_block.payload)
        base_nals = [nal for nal in length_prefixed_nals(block.payload, base_length) if _nal_type(nal) != _AUD]
        el_nals = [nal for nal in length_prefixed_nals(enhancement_block.payload, enhancement_length)
                   if _nal_type(nal) != _AUD]
        types = [_nal_type(nal) for nal in el_nals]
        if _RPU not in types:
            raise PassCheckError(f"Couche d'amélioration sans RPU Dolby Vision à l'image {rank} ({name}).")
        if not first_types:
            first_types = types
        fingerprints.base.append(_rank_digest(_deduplicated(base_nals)))
        fingerprints.enhancement.append(_rank_digest(_deduplicated(el_nals)))
    if next(enhancement_blocks, None) is not None:
        raise PassCheckError(f"Couche d'amélioration plus longue que la couche de base ({name}).")
    return fingerprints, codec_private, first_types


def check_combined(combined: Path, fingerprints: RankFingerprints, *, cancelled: Callable[[], bool] | None,
                   name: str) -> None:
    """Chaque unité d'accès combinée = NAL de la BL (hors AUD) puis EL (63, dépliées) et RPU (62) du même rang."""
    from core.matroska.hevc.access_units import iter_hevc_access_units

    rank = 0
    for access_unit in iter_hevc_access_units(combined, 8 * 1024 * 1024, cancel_cb=cancelled):
        nals = [nal.payload for nal in access_unit.nal_units if nal.nal_type != _AUD]
        split = next((index for index, nal in enumerate(nals) if _nal_type(nal) in (_EL, _RPU)), len(nals))
        base, rest = nals[:split], nals[split:]
        if any(_nal_type(nal) not in (_EL, _RPU) for nal in rest):
            raise PassCheckError(f"Unité d'accès P7 {rank + 1} : NAL de la BL après celles de l'EL ({name}).")
        enhancement = [nal[2:] if _nal_type(nal) == _EL else nal for nal in rest]
        enhancement = [nal for nal in enhancement if _nal_type(nal) != _AUD]
        if rank >= len(fingerprints.base):
            raise PassCheckError(f"Flux P7 plus long que les couches lues ({name}).")
        if (_rank_digest(_deduplicated(base)) != fingerprints.base[rank]
                or _rank_digest(_deduplicated(enhancement)) != fingerprints.enhancement[rank]):
            raise PassCheckError(f"Unité d'accès P7 {rank + 1} différente des couches du même rang ({name}).")
        rank += 1
    if rank != len(fingerprints.base):
        raise PassCheckError(f"Flux P7 de {rank} images pour {len(fingerprints.base)} lues ({name}).")


def _block_key(block: MatroskaBlock) -> bytes:
    """Représentation stricte d'un bloc : instant exact, durée, drapeaux, références, annexes, charge."""
    digest = hashlib.blake2b(digest_size=20)
    for value in (block.track_number, _block_ns(block), -1 if block.duration_ns is None else block.duration_ns,
                  int(bool(block.is_keyframe)), block.discard_padding_ns, block.lace_count, block.lacing_mode,
                  int(block.unrepresented_group_elements)):
        digest.update(int(value).to_bytes(9, "big", signed=True))
    for reference in block.references_ns:
        digest.update(int(reference).to_bytes(9, "big", signed=True))
    digest.update(len(block.codec_state).to_bytes(4, "big") + block.codec_state)
    digest.update(len(block.block_additions).to_bytes(4, "big") + block.block_additions)
    digest.update(block.payload)
    return digest.digest()


@dataclass
class StrictTrace:
    """Suite attendue des blocs de ``p7.mkv`` : clé stricte de chaque bloc, dans l'ordre du fichier."""

    keys: "hashlib.blake2b" = field(default_factory=lambda: hashlib.blake2b(digest_size=32))
    count: int = 0
    video_ranks: int = 0

    def add(self, block: MatroskaBlock) -> None:
        self.keys.update(_block_key(block))
        self.count += 1


def assemble_p7(
    work_dir: Path, *, playlist: Path, enhancement: Path, width: int, height: int, frame_rate: str,
    ffmpeg: str, dovi_tool: str, run: Callable[[list[str], str], object], cancelled: Callable[[], bool] | None,
    name: str, written: dict[int, WrittenTrack], enhancement_written: WrittenTrack,
    transform: Callable[[MatroskaBlock], list[MatroskaBlock]] | None = None,
    keep_enhancement: bool = False, require_space: Callable[[int, str], None] | None = None,
    collect: dict[int, list[MatroskaBlock]] | None = None,
    observers: dict[int, Callable[[bytes], None]] | None = None,
) -> Path:
    """``work_dir/p7.mkv`` : BL de ``playlist.mkv`` (piste 0) remplacée par la P7, autres pistes recopiées.

    ``written`` / ``enhancement_written`` reçoivent les blocs lus (écriture confirmée, sans lecture de plus).
    ``transform`` : transformations PGS aux bornes (seules admises, contrôlées par l'oracle PGS). ``collect`` :
    numéros de piste dont les blocs de ``p7.mkv`` sont gardés pendant sa relecture (oracle PGS, sans autre lecture).
    """
    from core.matroska.editors.dovi import DolbyVisionConfigRecord, minimum_dovi_level
    from core.matroska.hevc.payload_rewriter import rewrite_file_video_payloads

    fingerprints, codec_private, first_types = scan_layers(
        playlist, enhancement, base_track=0, written=written, enhancement_written=enhancement_written,
        cancelled=cancelled, name=name, observers=observers)
    base = work_dir / "base.hevc"
    enhanced = work_dir / "enhancement.hevc"
    combined = work_dir / "combined.hevc"
    output = work_dir / "p7.mkv"
    if require_space is not None:
        require_space(playlist.stat().st_size + enhancement.stat().st_size, "flux annexe B")
    run([
        ffmpeg, "-nostdin", "-v", "error", "-i", str(playlist), "-i", str(enhancement),
        "-map", "0:0", "-c:v", "copy", "-copyinkf", "-f", "hevc", str(base),
        "-map", "1:0", "-c:v", "copy", "-copyinkf", "-f", "hevc", str(enhanced),
    ], "Blu-ray BL / EL")
    if not keep_enhancement:
        enhancement.unlink()
    if first_types and 33 not in first_types:
        _prepend_parameter_sets(enhanced, codec_private, work_dir, name)
    if require_space is not None:
        require_space(base.stat().st_size + enhanced.stat().st_size + 8 * 1024**2, "flux P7")
    run([dovi_tool, "mux", "--bl", str(base), "--el", str(enhanced), "-o", str(combined)], "Blu-ray Dolby Vision P7")
    base.unlink()
    enhanced.unlink()
    check_combined(combined, fingerprints, cancelled=cancelled, name=name)
    if require_space is not None:
        size = combined.stat().st_size + playlist.stat().st_size
        require_space(size + max(size // 100, 8 * 1024**2), "p7.mkv")
    record = DolbyVisionConfigRecord(
        profile=7, level=minimum_dovi_level(width, height, float(Fraction(frame_rate))),
        rpu_present=True, el_present=True, bl_present=True, bl_signal_compat_id=6,
    )
    trace = StrictTrace()
    reader = MatroskaReader(playlist)
    base_number = reader.tracks()[0].number

    def observe(source: MatroskaBlock, rewritten: MatroskaBlock | None) -> None:
        if source.track_number == base_number:
            trace.video_ranks += 1
            if rewritten is not None:
                trace.add(rewritten)
        elif transform is None:
            trace.add(source)

    def transformed(block: MatroskaBlock) -> list[MatroskaBlock]:
        blocks = transform(block) if transform is not None else [block]
        for item in blocks:
            trace.add(item)
        return blocks

    rewrite_file_video_payloads(
        source=playlist, track_index=0, injected_hevc=combined, output=output, cancel_cb=cancelled,
        dovi_record=record, transform=transformed if transform is not None else None, observe=observe,
    )
    combined.unlink()
    verify_p7(output, playlist, trace, cancelled=cancelled, name=name, expected_record=record.to_bytes(),
              collect=collect)
    return output


def verify_p7(output: Path, playlist: Path, trace: StrictTrace, *, cancelled: Callable[[], bool] | None,
              name: str, expected_record: bytes, collect: dict[int, list[MatroskaBlock]] | None = None) -> None:
    """``p7.mkv`` relu : blocs identiques à la suite attendue (comparateur strict), piste P7 au rang (NAL de la BL
    puis EL et RPU, cadrage), ``hvcC`` reconstruit cohérent avec le flux, record P7, invariant de chronologie,
    pistes autres que la vidéo inchangées (TrackEntry octet pour octet)."""
    from core.runner import TaskCancelledError

    reader = MatroskaReader(output)
    tracks = reader.tracks()
    source_tracks = MatroskaReader(playlist).tracks()
    if len(tracks) != len(source_tracks):
        raise PassCheckError(f"p7.mkv : {len(tracks)} pistes pour {len(source_tracks)} attendues ({name}).")
    for track, source in zip(tracks[1:], source_tracks[1:]):
        if track.raw_entry != source.raw_entry:
            raise PassCheckError(f"p7.mkv : piste {track.number} modifiée par la réécriture ({name}).")
    video = tracks[0]
    length_size = _length_size(video.codec_private)
    parameter_sets = {(_nal_type(nal), nal) for nal in _hvcc_parameter_sets(video.codec_private)
                      if _nal_type(nal) in _PARAMETER_SETS}
    if {kind for kind, _nal in parameter_sets} != set(_PARAMETER_SETS):
        raise PassCheckError(f"p7.mkv : hvcC sans VPS, SPS et PPS ({name}).")
    found = StrictTrace()
    first = True
    minimum: int | None = None
    for count, block in enumerate(reader.blocks()):
        if cancelled is not None and count % 1024 == 0 and cancelled():
            raise TaskCancelledError()
        stamp = _block_ns(block)
        minimum = stamp if minimum is None else min(minimum, stamp)
        found.add(block)
        if collect is not None and block.track_number in collect:
            collect[block.track_number].append(replace(block, payload=bytes(block.payload)))
        if block.track_number != video.number:
            continue
        nals = length_prefixed_nals(block.payload, length_size)
        types = [_nal_type(nal) for nal in nals]
        if _RPU not in types or _EL not in types:
            raise PassCheckError(f"p7.mkv : image {found.video_ranks + 1} sans EL ou sans RPU ({name}).")
        if first:
            in_band = {(_nal_type(nal), nal) for nal in nals if _nal_type(nal) in _PARAMETER_SETS}
            if not parameter_sets <= in_band:
                raise PassCheckError(f"p7.mkv : hvcC différent des jeux de paramètres du flux ({name}).")
            first = False
        found.video_ranks += 1
    if found.count != trace.count or found.keys.digest() != trace.keys.digest():
        raise PassCheckError(f"p7.mkv : blocs écrits différents de ceux attendus ({name}).")
    if found.video_ranks != trace.video_ranks:
        raise PassCheckError(f"p7.mkv : {found.video_ranks} images P7 pour {trace.video_ranks} attendues ({name}).")
    if minimum is None or minimum != 0:
        raise PassCheckError(f"p7.mkv : plus petit horodatage {minimum} ns au lieu de 0 ({name}).")
    if dovi_record_of(video.raw_entry) != expected_record:
        raise PassCheckError(f"p7.mkv : record Dolby Vision P7 absent ou différent sur la piste vidéo ({name}).")


def dovi_record_of(raw_entry: bytes) -> bytes | None:
    """Données du record ``dvcC`` / ``dvvC`` de la BlockAdditionMapping d'un TrackEntry, ``None`` sans record."""
    from core.matroska.reader import payload_children

    for element_id, payload in payload_children(raw_entry):
        if element_id != b"\x41\xe4":
            continue
        children = dict(payload_children(payload))
        if int.from_bytes(children.get(b"\x41\xe7", b""), "big") in (0x64766343, 0x64767643):
            return children.get(b"\x41\xed")
    return None


def pgs_end_transform(track_number: int, *, last_rank: int, out_relative_90k: int
                      ) -> Callable[[MatroskaBlock], list[MatroskaBlock]]:
    """Transformation PGS aux bornes : durée posée sur le dernier bloc actif à ``OUT``.

    ``out_relative_90k`` : ``OUT`` ramené au repère de ``p7.mkv`` (90 kHz) ; fin quantifiée à la ms comme tout
    horodatage du fichier, durée = différence des deux extrémités quantifiées.
    """
    from core.bluray_p7.confirm import quantized_ms
    import numpy as np

    end_ns = int(quantized_ms(np.array([out_relative_90k]))[0]) * 1_000_000
    state = {"rank": -1}

    def apply(block: MatroskaBlock) -> list[MatroskaBlock]:
        if block.track_number != track_number:
            return [block]
        state["rank"] += 1
        if state["rank"] != last_rank:
            return [block]
        duration = end_ns - _block_ns(block)
        if duration <= 0:
            raise PassCheckError("dernier sous-titre PGS actif après OUT")
        return [replace(block, duration_ns=duration, duration_ms=duration // 1_000_000)]

    return apply


def pgs_drop_transform(track_number: int, ranks: set[int]) -> Callable[[MatroskaBlock], list[MatroskaBlock]]:
    """Transformation PGS aux bornes : blocs d'un jeu incomplet (segments sans PCS) retirés, par rang de bloc."""
    state = {"rank": -1}

    def apply(block: MatroskaBlock) -> list[MatroskaBlock]:
        if block.track_number != track_number:
            return [block]
        state["rank"] += 1
        return [] if state["rank"] in ranks else [block]

    return apply


def pgs_insert_transform(track_number: int, *, at_relative_90k: int, segments: list[bytes]
                         ) -> Callable[[MatroskaBlock], list[MatroskaBlock]]:
    """Transformation PGS aux bornes : jeu autonome hérité d'avant ``IN`` réinséré à ``IN`` (octets d'origine), avant
    le premier bloc non vidéo qui ne le précède pas (entrelacement conservé)."""
    from core.bluray_p7.confirm import quantized_ms
    import numpy as np

    stamp_ns = int(quantized_ms(np.array([at_relative_90k]))[0]) * 1_000_000
    inserted = MatroskaBlock(track_number=track_number, timestamp_ms=stamp_ns // 1_000_000, flags=0x80,
                             payload=b"".join(segments), timestamp_ns=stamp_ns, is_keyframe=True)
    state = {"done": False}

    def apply(block: MatroskaBlock) -> list[MatroskaBlock]:
        if state["done"] or _block_ns(block) < stamp_ns:
            return [block]
        state["done"] = True
        return [inserted, block]

    return apply
