"""Assemblage P7 depuis ``playlist.mkv`` (multi-pistes) et ``enhancement.mkv`` : contrôles au rang, réécriture.

Une seule lecture des deux MKV (déjà nécessaire à l'écriture confirmée) produit les flux annexe B de la BL et de
l'EL et l'attente de chaque rang de la piste P7 (instant, drapeaux, NAL de la BL puis de l'EL et du RPU) ;
``dovi_tool mux`` combine les couches ; la BL est remplacée dans ``playlist.mkv`` → ``p7.mkv`` avec le record P7 ;
enfin ``p7.mkv`` relu : piste P7 confrontée rang par rang à cette attente (indépendante des blocs fournis au
réécrivain), ``hvcC`` reconstruit à l'identique, autres pistes identiques bloc pour bloc (comparateur strict),
métadonnées conservées hors liste explicite, invariant de chronologie.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from fractions import Fraction
import hashlib
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

from core.bluray_dovi import _hvcc_parameter_sets, _length_size
from core.bluray_p7.confirm import PassCheckError, WrittenTrack
from core.matroska.reader import MatroskaBlock, MatroskaReader

_AUD = 35
_RPU = 62
_EL = 63
_PARAMETER_SETS = (32, 33, 34)
_IRAP = range(16, 24)
#: Tags statistiques régénérés par le réécrivain (seule exception aux tags conservés).
STATISTICS_TAGS = frozenset({"BPS", "DURATION", "NUMBER_OF_FRAMES", "NUMBER_OF_BYTES", "_STATISTICS_WRITING_APP",
                             "_STATISTICS_WRITING_DATE_UTC", "_STATISTICS_TAGS"})
#: Champs de la piste vidéo réécrits (seuls admis à changer) : CodecPrivate, BlockAdditionMapping et
#: MaxBlockAdditionID qui l'accompagne.
_REWRITTEN_VIDEO_FIELDS = (b"\x63\xa2", b"\x41\xe4", b"\x55\xee")


def _block_ns(block: MatroskaBlock) -> int:
    return block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000


@contextmanager
def _closed(blocks: Iterator[MatroskaBlock]) -> Iterator[Iterator[MatroskaBlock]]:
    """Itérateur de blocs fermé à la sortie (générateur : fichier relâché même après une erreur)."""
    try:
        yield blocks
    finally:
        close = getattr(blocks, "close", None)
        if close is not None:
            close()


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


def written_sequence(base: list[bytes], enhancement: list[bytes]) -> list[bytes]:
    """NAL attendues d'une image P7 écrite, d'après les couches du même rang.

    ``dovi_tool mux`` : NAL de la BL telles quelles, puis chaque NAL de l'EL (AUD et jeux de paramètres compris)
    enveloppée dans une NAL 63 (en-tête ``7E 01``), puis le RPU (62). Le réécrivain retire ensuite les doublons
    exacts de jeux de paramètres et de SEI préfixes et trie les NAL dans l'ordre H.265 (tri stable). Zéros de fin
    retirés (frontière du code de début suivant).
    """
    from core.matroska.hevc.payload_rewriter import _DEDUPLICATED_TYPES, _canonical_nal_rank

    composed = [*base, *(b"\x7e\x01" + nal for nal in enhancement if _nal_type(nal) != _RPU),
                *(nal for nal in enhancement if _nal_type(nal) == _RPU)]
    seen: set[bytes] = set()
    kept: list[bytes] = []
    for nal in composed:
        nal = nal.rstrip(b"\0")
        if _nal_type(nal) in _DEDUPLICATED_TYPES:
            if nal in seen:
                continue
            seen.add(nal)
        kept.append(nal)
    return sorted(kept, key=lambda nal: _canonical_nal_rank(_nal_type(nal)))


def _rank_digest(nals: list[bytes]) -> bytes:
    digest = hashlib.blake2b(digest_size=16)
    for nal in nals:
        digest.update(len(nal).to_bytes(4, "big"))
        digest.update(nal)
    return digest.digest()


def _frame_key(block: MatroskaBlock) -> bytes:
    """Propriétés d'un bloc hors charge (instant, durée, drapeaux, références, annexes) : identiques entre la BL de
    ``playlist.mkv`` et l'image P7 du même rang."""
    digest = hashlib.blake2b(digest_size=16)
    for value in (_block_ns(block), -1 if block.duration_ns is None else block.duration_ns, block.flags & 0xFF,
                  int(bool(block.is_keyframe)), block.discard_padding_ns, block.lace_count, block.lacing_mode,
                  int(block.unrepresented_group_elements), len(block.references_ns), *block.references_ns):
        digest.update(int(value).to_bytes(9, "big", signed=True))
    for data in (block.codec_state, block.block_additions):
        digest.update(len(data).to_bytes(4, "big") + data)
    return digest.digest()


@dataclass
class RankExpectation:
    """Attente de chaque rang de la piste P7, tirée de ``playlist.mkv`` et ``enhancement.mkv`` : propriétés du bloc
    BL (instant, durée, drapeaux, références, annexes) et suite exacte des NAL écrites, 32 octets par rang."""

    frames: bytearray = field(default_factory=bytearray)
    nals: bytearray = field(default_factory=bytearray)

    def __len__(self) -> int:
        return len(self.frames) // 16


def _annexb_access_unit(handle: BinaryIO, nals: list[bytes], parameter_sets: list[bytes]) -> list[bytes]:
    """Écrit une unité d'accès annexe B ; image IRAP sans jeux de paramètres en bande : ceux du ``hvcC`` en tête
    (comme ``hevc_mp4toannexb``). Rend les NAL écrites."""
    types = {_nal_type(nal) for nal in nals}
    if types & set(_IRAP) and 33 not in types:
        if not parameter_sets:
            raise PassCheckError("image clé HEVC sans jeux de paramètres, ni en bande ni dans le hvcC")
        nals = [*parameter_sets, *nals]
    for nal in nals:
        handle.write(b"\x00\x00\x00\x01" + nal)
    return nals


def scan_layers(
    playlist: Path, enhancement: Path, *, base_track: int, written: dict[int, WrittenTrack],
    enhancement_written: WrittenTrack, cancelled: Callable[[], bool] | None, name: str,
    base_out: Path, enhancement_out: Path, observers: dict[int, Callable[[MatroskaBlock], None]] | None = None,
) -> RankExpectation:
    """Lecture unique des deux MKV : couches au rang (même instant, RPU présent), flux annexe B écrits, attente
    de chaque rang de la piste P7, écriture confirmée de chaque piste (blocs passés à ``written``).

    Les Clusters étant entrelacés, ne lire que la BL lirait tout autant le fichier : les autres pistes sont
    confirmées au passage, sans lecture supplémentaire ; la réécriture relit ensuite ``playlist.mkv`` une fois."""
    from core.runner import TaskCancelledError

    reader = MatroskaReader(playlist)
    for opened in (reader, MatroskaReader(enhancement)):
        if opened.timestamp_scale_ns() != 1_000_000:
            raise PassCheckError(f"Échelle de temps de {opened.path.name} différente de 1 ms ({name}).")
    tracks = reader.tracks()
    base_number = tracks[base_track].number
    base_private = tracks[base_track].codec_private
    base_length = _length_size(base_private)
    base_sets = [nal for nal in _hvcc_parameter_sets(base_private) if _nal_type(nal) in _PARAMETER_SETS]
    enhancement_reader = MatroskaReader(enhancement)
    enhancement_tracks = enhancement_reader.tracks()
    if len(enhancement_tracks) != 1:
        raise PassCheckError(f"Couche d'amélioration Dolby Vision vide ou multiple ({name}).")
    enhancement_private = enhancement_tracks[0].codec_private
    enhancement_length = _length_size(enhancement_private)
    enhancement_sets = [nal for nal in _hvcc_parameter_sets(enhancement_private) if _nal_type(nal) in _PARAMETER_SETS]
    enhancement_written.length_size = enhancement_length
    for number, track in written.items():
        if track.video:
            track.length_size = _length_size(next(t for t in tracks if t.number == number).codec_private)
    expectation = RankExpectation()
    rank = 0
    # Itérateurs fermés explicitement (fichiers relâchés même après une erreur : dossier supprimable sous Windows).
    with base_out.open("wb") as base_handle, enhancement_out.open("wb") as enhancement_handle, \
            _closed(reader.blocks()) as source_blocks, _closed(enhancement_reader.blocks()) as enhancement_blocks:
        for count, block in enumerate(source_blocks):
            if cancelled is not None and count % 1024 == 0 and cancelled():
                raise TaskCancelledError()
            if block.lace_count > 1 or block.lacing_mode:
                raise PassCheckError(f"Bloc lacé dans {playlist.name} : non pris en charge ({name}).")
            target = written.get(block.track_number)
            if target is not None:
                target.add(_block_ns(block), block.duration_ns, block.payload)
            observer = (observers or {}).get(block.track_number)
            if observer is not None:
                observer(block)
            if block.track_number != base_number:
                continue
            rank += 1
            enhancement_block = next(enhancement_blocks, None)
            if enhancement_block is None or _block_ns(enhancement_block) != _block_ns(block):
                raise PassCheckError(f"BL et EL Dolby Vision désalignées à l'image {rank} ({name}).")
            enhancement_written.add(_block_ns(enhancement_block), enhancement_block.duration_ns,
                                    enhancement_block.payload)
            base_nals = _annexb_access_unit(base_handle, length_prefixed_nals(block.payload, base_length), base_sets)
            el_nals = _annexb_access_unit(enhancement_handle,
                                          length_prefixed_nals(enhancement_block.payload, enhancement_length),
                                          enhancement_sets)
            if sum(_nal_type(nal) == _RPU for nal in el_nals) != 1:
                raise PassCheckError(f"Couche d'amélioration sans RPU Dolby Vision unique à l'image {rank} ({name}).")
            expectation.frames += _frame_key(block)
            expectation.nals += _rank_digest(written_sequence(base_nals, el_nals))
        if next(enhancement_blocks, None) is not None:
            raise PassCheckError(f"Couche d'amélioration plus longue que la couche de base ({name}).")
    return expectation


def _block_key(block: MatroskaBlock) -> bytes:
    """Représentation stricte d'un bloc : instant exact, durée, drapeaux (clé, invisible, jetable, laçage),
    références, annexes, charge."""
    digest = hashlib.blake2b(digest_size=20)
    for value in (block.track_number, _block_ns(block), -1 if block.duration_ns is None else block.duration_ns,
                  int(bool(block.is_keyframe)), block.flags & 0xFF, block.discard_padding_ns, block.lace_count,
                  block.lacing_mode, int(block.unrepresented_group_elements), len(block.references_ns),
                  *block.references_ns):
        digest.update(int(value).to_bytes(9, "big", signed=True))
    digest.update(len(block.codec_state).to_bytes(4, "big") + block.codec_state)
    digest.update(len(block.block_additions).to_bytes(4, "big") + block.block_additions)
    digest.update(block.payload)
    return digest.digest()


@dataclass
class StrictTrace:
    """Suite attendue des blocs non vidéo de ``p7.mkv`` : clé stricte de chaque bloc, dans l'ordre du fichier."""

    keys: "hashlib.blake2b" = field(default_factory=lambda: hashlib.blake2b(digest_size=32))
    count: int = 0

    def add(self, block: MatroskaBlock) -> None:
        self.keys.update(_block_key(block))
        self.count += 1


def assemble_p7(
    work_dir: Path, *, playlist: Path, enhancement: Path, width: int, height: int, frame_rate: str,
    dovi_tool: str, run: Callable[[list[str], str], object], cancelled: Callable[[], bool] | None,
    name: str, written: dict[int, WrittenTrack], enhancement_written: WrittenTrack,
    transform: Callable[[MatroskaBlock], list[MatroskaBlock]] | None = None,
    keep_enhancement: bool = False, require_space: Callable[[int, str], None] | None = None,
    collect: dict[int, list[MatroskaBlock]] | None = None,
    observers: dict[int, Callable[[MatroskaBlock], None]] | None = None,
) -> Path:
    """``work_dir/p7.mkv`` : BL de ``playlist.mkv`` (piste 0) remplacée par la P7, autres pistes recopiées.

    ``written`` / ``enhancement_written`` reçoivent les blocs lus (écriture confirmée, sans lecture de plus).
    ``transform`` : transformations PGS aux bornes (seules admises, contrôlées par l'oracle PGS). ``collect`` :
    numéros de piste dont les blocs de ``p7.mkv`` sont gardés pendant sa relecture (oracle PGS, sans autre lecture).
    """
    from core.matroska.editors.dovi import DolbyVisionConfigRecord, minimum_dovi_level
    from core.matroska.hevc.payload_rewriter import rewrite_file_video_payloads

    base = work_dir / "base.hevc"
    enhanced = work_dir / "enhancement.hevc"
    combined = work_dir / "combined.hevc"
    output = work_dir / "p7.mkv"
    if require_space is not None:
        require_space(playlist.stat().st_size + enhancement.stat().st_size, "flux annexe B")
    expectation = scan_layers(
        playlist, enhancement, base_track=0, written=written, enhancement_written=enhancement_written,
        cancelled=cancelled, name=name, base_out=base, enhancement_out=enhanced, observers=observers)
    if not keep_enhancement:
        enhancement.unlink()
    if require_space is not None:
        require_space(base.stat().st_size + enhanced.stat().st_size + 8 * 1024**2, "flux P7")
    run([dovi_tool, "mux", "--bl", str(base), "--el", str(enhanced), "-o", str(combined)], "Blu-ray Dolby Vision P7")
    base.unlink()
    enhanced.unlink()
    if require_space is not None:
        size = combined.stat().st_size + playlist.stat().st_size
        require_space(size + max(size // 100, 8 * 1024**2), "p7.mkv")
    record = DolbyVisionConfigRecord(
        profile=7, level=minimum_dovi_level(width, height, float(Fraction(frame_rate))),
        rpu_present=True, el_present=True, bl_present=True, bl_signal_compat_id=6,
    )
    trace = StrictTrace()
    base_number = MatroskaReader(playlist).tracks()[0].number

    def observe(source: MatroskaBlock, rewritten: MatroskaBlock | None) -> None:
        if source.track_number != base_number and transform is None:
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
    verify_p7(output, playlist, trace, expectation, cancelled=cancelled, name=name, expected_record=record.to_bytes(),
              collect=collect)
    return output


def _expected_hvcc(original: bytes, parameter_sets: list[bytes]) -> bytes:
    """``hvcC`` attendu : en-tête d'origine (22 octets) puis tableaux VPS, SPS, PPS des jeux en bande, dans l'ordre."""
    out = bytearray(original[:22])
    out.append(3)
    for kind in _PARAMETER_SETS:
        nals = [nal for nal in parameter_sets if _nal_type(nal) == kind]
        out.append(0x80 | kind)
        out += len(nals).to_bytes(2, "big")
        for nal in nals:
            out += len(nal).to_bytes(2, "big") + nal
    return bytes(out)


def _video_entry_fields(raw_entry: bytes) -> list[tuple[bytes, bytes]]:
    from core.matroska.reader import payload_children

    return [(element, payload) for element, payload in payload_children(raw_entry)
            if element not in _REWRITTEN_VIDEO_FIELDS]


def _normalized_tags(raw_tags: tuple[bytes, ...]) -> list[bytes]:
    """Tags hors statistiques régénérées (liste explicite), dans l'ordre ; Tag sans SimpleTag restant retiré."""
    from core.matroska.ids import SIMPLE_TAG_ID, TAG_ID
    from core.matroska.writer import _element_payload, _raw_children, _simple_tag_name

    kept: list[bytes] = []
    for raw in raw_tags:
        for child_id, child_raw in _raw_children(_element_payload(raw)):
            if child_id != TAG_ID:
                kept.append(child_raw)
                continue
            parts = [(part_id, part) for part_id, part in _raw_children(_element_payload(child_raw))
                     if part_id != SIMPLE_TAG_ID or _simple_tag_name(part).upper() not in STATISTICS_TAGS]
            if any(part_id == SIMPLE_TAG_ID for part_id, _part in parts):
                kept.append(b"".join(part for _part_id, part in parts))
    return kept


def _check_metadata(output: Path, playlist: Path, name: str) -> None:
    """Métadonnées conservées : titre, échelle de temps, chapitres, pièces jointes, tags (hors statistiques)."""
    from core.matroska.ids import ATTACHMENTS_ID, CHAPTERS_ID, TAGS_ID

    written, source = MatroskaReader(output), MatroskaReader(playlist)
    for label, left, right in (
        ("titre", written.segment_title(), source.segment_title()),
        ("échelle de temps", written.timestamp_scale_ns(), source.timestamp_scale_ns()),
        ("chapitres", written.raw_top_level(CHAPTERS_ID), source.raw_top_level(CHAPTERS_ID)),
        ("pièces jointes", written.raw_top_level(ATTACHMENTS_ID), source.raw_top_level(ATTACHMENTS_ID)),
        ("tags", _normalized_tags(written.raw_top_level(TAGS_ID)), _normalized_tags(source.raw_top_level(TAGS_ID))),
    ):
        if left != right:
            raise PassCheckError(f"p7.mkv : {label} modifiés par la réécriture ({name}).")


def verify_p7(output: Path, playlist: Path, trace: StrictTrace, expectation: RankExpectation, *,
              cancelled: Callable[[], bool] | None, name: str, expected_record: bytes,
              collect: dict[int, list[MatroskaBlock]] | None = None) -> None:
    """``p7.mkv`` relu : piste P7 confrontée rang par rang à l'attente tirée des couches (instant, durée, drapeaux,
    NAL de la BL puis EL et RPU), ``hvcC`` identique à sa reconstruction depuis les jeux en bande de la première
    image, record P7, blocs non vidéo identiques à la suite attendue, pistes et métadonnées inchangées, invariant de
    chronologie."""

    reader = MatroskaReader(output)
    tracks = reader.tracks()
    source_tracks = MatroskaReader(playlist).tracks()
    if len(tracks) != len(source_tracks):
        raise PassCheckError(f"p7.mkv : {len(tracks)} pistes pour {len(source_tracks)} attendues ({name}).")
    for track, source in zip(tracks[1:], source_tracks[1:]):
        if track.raw_entry != source.raw_entry:
            raise PassCheckError(f"p7.mkv : piste {track.number} modifiée par la réécriture ({name}).")
    video = tracks[0]
    if _video_entry_fields(video.raw_entry) != _video_entry_fields(source_tracks[0].raw_entry):
        raise PassCheckError(f"p7.mkv : piste vidéo modifiée hors CodecPrivate et record Dolby Vision ({name}).")
    if dovi_record_of(video.raw_entry) != expected_record:
        raise PassCheckError(f"p7.mkv : record Dolby Vision P7 absent ou différent sur la piste vidéo ({name}).")
    _check_metadata(output, playlist, name)
    length_size = _length_size(video.codec_private)
    found = StrictTrace()
    state: dict = {"rank": 0, "minimum": None}
    with _closed(reader.blocks()) as written_blocks:
        _verify_blocks(written_blocks, video, length_size, expectation, source_tracks, found, collect, cancelled, name,
                       state)
    rank, minimum = state["rank"], state["minimum"]
    if rank != len(expectation):
        raise PassCheckError(f"p7.mkv : {rank} images P7 pour {len(expectation)} attendues ({name}).")
    if found.count != trace.count or found.keys.digest() != trace.keys.digest():
        raise PassCheckError(f"p7.mkv : blocs écrits différents de ceux attendus ({name}).")
    if minimum is None or minimum != 0:
        raise PassCheckError(f"p7.mkv : plus petit horodatage {minimum} ns au lieu de 0 ({name}).")


def _verify_blocks(blocks, video, length_size: int, expectation: RankExpectation, source_tracks, found: StrictTrace,
                   collect: dict[int, list[MatroskaBlock]] | None, cancelled: Callable[[], bool] | None, name: str,
                   state: dict) -> None:
    """Parcours de ``p7.mkv`` : blocs non vidéo dans la trace stricte, images P7 confrontées au rang."""
    from core.runner import TaskCancelledError

    rank = 0
    minimum: int | None = None
    for count, block in enumerate(blocks):
        if cancelled is not None and count % 1024 == 0 and cancelled():
            raise TaskCancelledError()
        stamp = _block_ns(block)
        minimum = stamp if minimum is None else min(minimum, stamp)
        if block.track_number != video.number:
            found.add(block)
            if collect is not None and block.track_number in collect:
                collect[block.track_number].append(replace(block, payload=bytes(block.payload)))
            continue
        if rank >= len(expectation):
            raise PassCheckError(f"p7.mkv : plus d'images P7 que de rangs lus ({name}).")
        nals = length_prefixed_nals(block.payload, length_size)
        layers = [nal for nal in nals if _nal_type(nal) not in (_EL, _RPU)]
        if (_frame_key(block) != bytes(expectation.frames[16 * rank:16 * rank + 16])
                or _rank_digest([nal.rstrip(b"\0") for nal in nals])
                != bytes(expectation.nals[16 * rank:16 * rank + 16])):
            raise PassCheckError(f"p7.mkv : image P7 {rank + 1} différente des couches du même rang ({name}).")
        if rank == 0:
            in_band: list[bytes] = []
            for nal in layers:
                if _nal_type(nal) in _PARAMETER_SETS and nal not in in_band:
                    in_band.append(nal)
            if video.codec_private != _expected_hvcc(source_tracks[0].codec_private, in_band):
                raise PassCheckError(f"p7.mkv : hvcC différent de sa reconstruction depuis le flux ({name}).")
        rank += 1
    state["rank"], state["minimum"] = rank, minimum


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


@dataclass(frozen=True)
class PgsEdit:
    """Transformations PGS aux bornes d'une piste, indexées sur ses blocs **d'origine** (rangs de ``playlist.mkv``).

    ``drop`` : groupes orphelins d'un jeu dont libbluray a neutralisé le PCS ; ``end`` : (rang du dernier bloc
    actif, fin ``OUT`` en ns dans le repère de ``p7.mkv``) ; ``insert`` : (instant en ns, charge) du jeu autonome
    hérité d'avant ``IN``, réinséré au point de réinsertion.
    """

    track_number: int
    drop: frozenset[int] = frozenset()
    end: tuple[int, int] | None = None
    insert: tuple[int, bytes] | None = None


def pgs_transform(edits: list[PgsEdit]) -> Callable[[MatroskaBlock], list[MatroskaBlock]]:
    """Transformation unique des blocs non vidéo : rangs comptés sur les seuls blocs d'origine de chaque piste
    (un bloc réinséré ne décale aucun rang) ; jeu hérité placé avant le premier bloc non vidéo qui ne le précède
    pas (entrelacement conservé)."""
    by_track = {edit.track_number: edit for edit in edits}
    ranks = {edit.track_number: -1 for edit in edits}
    pending = {edit.track_number: edit.insert for edit in edits if edit.insert is not None}
    previous: dict[int, int] = {}  # dernier bloc écrit de chaque piste (référence d'un jeu non clé)

    def apply(block: MatroskaBlock) -> list[MatroskaBlock]:
        out: list[MatroskaBlock] = []
        stamp = _block_ns(block)
        for track_number, (at_ns, payload) in list(pending.items()):
            if stamp >= at_ns:
                out.append(MatroskaBlock(track_number=track_number, timestamp_ms=at_ns // 1_000_000, flags=0x80,
                                         payload=payload, timestamp_ns=at_ns, is_keyframe=True))
                previous[track_number] = at_ns
                del pending[track_number]
        edit = by_track.get(block.track_number)
        if edit is None:
            return [*out, block]
        ranks[block.track_number] += 1
        rank = ranks[block.track_number]
        if rank in edit.drop:
            return out
        if edit.end is not None and rank == edit.end[0]:
            duration = edit.end[1] - stamp
            if duration <= 0:
                raise PassCheckError("dernier sous-titre PGS actif après OUT")
            # Bloc à durée = BlockGroup : pas de bit « clé » ; un jeu non clé le reste par sa référence au précédent.
            key = bool(block.flags & 0x80) if block.is_keyframe is None else block.is_keyframe
            earlier = previous.get(block.track_number)
            if not key and earlier is None:
                raise PassCheckError("dernier sous-titre PGS dépendant d'un jeu absent")
            references = () if key or earlier is None else (earlier - stamp,)
            block = replace(block, flags=block.flags & 0x0E, is_keyframe=key, duration_ns=duration,
                            duration_ms=duration // 1_000_000, references_ns=references,
                            references=tuple(value // 1_000_000 for value in references))
        previous[block.track_number] = stamp
        return [*out, block]

    return apply
