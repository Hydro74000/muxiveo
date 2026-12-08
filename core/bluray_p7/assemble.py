"""Assemblage P7 depuis ``playlist.mkv`` (multi-pistes) et ``enhancement.mkv`` : une lecture, une écriture.

Chaque image P7 est composée en mémoire depuis la BL et l'EL du même rang (même instant, RPU unique), dans l'ordre
qu'écrirait ``dovi_tool mux`` suivi du réécrivain (:func:`written_sequence`, confronté à l'outil par les tests
d'intégration) ; la BL est remplacée dans ``playlist.mkv`` → ``p7.mkv`` avec le record P7, les autres pistes
recopiées (transformations de la playlist seules). Écriture confirmée sur les blocs lus ; en-tête de ``p7.mkv``
contrôlé ensuite (pistes, ``hvcC``, record, métadonnées hors liste explicite). Mode léger : flux annexe B de la BL et
de l'EL seuls.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from typing import BinaryIO, Callable, Iterator, Sequence

from core.bluray_dovi import _hvcc_parameter_sets, _length_size
from core.bluray_p7.confirm import PassCheckError, WrittenTrack
from core.matroska.hevc.access_units import HevcAccessUnit, HevcNalUnit
from core.matroska.reader import MatroskaBlock, MatroskaReader

_AUD = 35
_RPU = 62
_EL = 63
_PARAMETER_SETS = (32, 33, 34)
_IRAP = range(16, 24)
#: NAL qui ouvrent une unité d'accès (VPS, SPS, PPS, AUD, SEI préfixe) : frontière quand elles suivent un slice,
#: pour le découpeur qui relisait la P7 (BL nue). L'EL, enveloppée, était découpée par ``dovi_tool`` selon H.265
#: (§ 7.4.2.4.4 : types réservés 41–44 et 48–55 aussi).
_UNIT_PREFIXES = (32, 33, 34, 35, 39)
_EL_UNIT_PREFIXES = (*_UNIT_PREFIXES, *range(41, 45), *range(48, 56))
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


def mux_command(dovi_tool: str, base: Path, enhancement: Path, output: Path) -> list[str]:
    """Combinaison des couches ; ``--no-add-aud`` : délimiteurs d'unité d'accès de la BL gardés tels quels (absents
    s'ils le sont), au lieu d'être régénérés."""
    return [dovi_tool, "mux", "--no-add-aud", "--bl", str(base), "--el", str(enhancement), "-o", str(output)]


def written_sequence(base: list[bytes], enhancement: list[bytes]) -> list[bytes]:
    """NAL attendues d'une image P7 écrite, d'après les couches du même rang.

    ``dovi_tool mux`` : NAL de la BL telles quelles, puis celles de l'EL dans leur ordre, chacune (AUD et jeux de
    paramètres compris) enveloppée dans une NAL 63 (en-tête ``7E 01``) sauf le RPU (62), laissé nu à sa place : la
    dernière image d'un film porte encore un marqueur de fin de séquence (36) après lui. Le réécrivain retire ensuite les doublons
    exacts de jeux de paramètres et de SEI préfixes et trie les NAL dans l'ordre H.265 (tri stable). Zéros de fin
    retirés (frontière du code de début suivant).
    """
    from core.matroska.hevc.payload_rewriter import _DEDUPLICATED_TYPES, _canonical_nal_rank

    composed = [*base, *(nal if _nal_type(nal) == _RPU else b"\x7e\x01" + nal for nal in enhancement)]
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


def _annexb_access_unit(handle: BinaryIO | None, nals: list[bytes], parameter_sets: list[bytes]) -> list[bytes]:
    """Unité d'accès annexe B (écrite dans ``handle`` s'il est fourni) ; image IRAP sans jeux de paramètres en bande :
    ceux du ``hvcC`` en tête (comme ``hevc_mp4toannexb``). Rend ses NAL."""
    types = {_nal_type(nal) for nal in nals}
    if types & set(_IRAP) and 33 not in types:
        if not parameter_sets:
            raise PassCheckError("image clé HEVC sans jeux de paramètres, ni en bande ni dans le hvcC")
        nals = [*parameter_sets, *nals]
    if handle is not None:
        for nal in nals:
            handle.write(b"\x00\x00\x00\x01" + nal)
    return nals


def scan_layers(
    playlist: Path, enhancement: Path, *, base_track: int, written: dict[int, WrittenTrack],
    enhancement_written: WrittenTrack, cancelled: Callable[[], bool] | None, name: str,
    base_out: Path, enhancement_out: Path, observers: dict[int, Callable[[MatroskaBlock], None]] | None = None,
    shift_ms: int = 0, progress: Callable[[float | None], None] | None = None,
) -> None:
    """Mode léger : lecture unique des deux MKV, couches au rang (même instant, RPU unique), flux annexe B de la BL
    et de l'EL écrits, écriture confirmée de chaque piste (blocs passés à ``written``, instants de la passe)."""
    from core.runner import TaskCancelledError

    layers = _open_layers(playlist, enhancement, base_track=base_track, written=written,
                          enhancement_written=enhancement_written, name=name)
    rank = 0
    duration_ns = layers.reader.segment_duration_ns() or 0
    # Itérateurs fermés explicitement (fichiers relâchés même après une erreur : dossier supprimable sous Windows).
    with base_out.open("wb") as base_handle, enhancement_out.open("wb") as enhancement_handle, \
            _closed(layers.reader.blocks()) as source_blocks, \
            _closed(layers.enhancement_reader.blocks()) as enhancement_blocks:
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
            if block.track_number != layers.base_number:
                continue
            rank += 1
            if progress is not None and duration_ns and rank % 256 == 0:
                progress(min(1.0, _block_ns(block) / duration_ns))
            enhancement_block = next(enhancement_blocks, None)
            if enhancement_block is None or _block_ns(enhancement_block) != _block_ns(block):
                raise PassCheckError(f"BL et EL Dolby Vision désalignées à l'image {rank} ({name}).")
            enhancement_written.add(_block_ns(enhancement_block), enhancement_block.duration_ns,
                                    enhancement_block.payload)
            _annexb_access_unit(base_handle, length_prefixed_nals(block.payload, layers.base_length),
                                layers.base_sets)
            el_nals = _annexb_access_unit(enhancement_handle,
                                          length_prefixed_nals(enhancement_block.payload, layers.enhancement_length),
                                          layers.enhancement_sets)
            if sum(_nal_type(nal) == _RPU for nal in el_nals) != 1:
                raise PassCheckError(f"Couche d'amélioration sans RPU Dolby Vision unique à l'image {rank} ({name}).")
        if next(enhancement_blocks, None) is not None:
            raise PassCheckError(f"Couche d'amélioration plus longue que la couche de base ({name}).")


def assemble_p7(
    work_dir: Path, *, playlist: Path, enhancement: Path, width: int, height: int, frame_rate: str,
    cancelled: Callable[[], bool] | None, name: str, written: dict[int, WrittenTrack],
    enhancement_written: WrittenTrack,
    transform: Callable[[MatroskaBlock], list[MatroskaBlock]] | None = None,
    leading: Sequence[MatroskaBlock] = (), shift_ms: int = 0, layer_bytes: int = 0,
    keep_enhancement: bool = False, require_space: Callable[[int, str], None] | None = None,
    collect: dict[int, Callable[[MatroskaBlock], None]] | None = None,
    observers: dict[int, Callable[[MatroskaBlock], None]] | None = None,
    layers_only: bool = False, keep_enhancement_hevc: bool = False,
    progress: Callable[[float | None], None] | None = None,
) -> Path:
    """``work_dir/p7.mkv`` : BL de ``playlist.mkv`` (piste 0) remplacée par la P7, autres pistes recopiées, en une
    seule lecture des deux MKV et une seule écriture.

    Chaque image P7 est composée en mémoire depuis la BL et l'EL du même rang (:func:`written_sequence`, ordre de
    ``dovi_tool mux`` confronté à l'outil par les tests d'intégration) : ni flux annexe B, ni ``combined.hevc``, ni
    relecture de ``p7.mkv``. Les blocs lus alimentent l'écriture confirmée (``written`` / ``enhancement_written``,
    instants de la passe) et ``observers`` ; les blocs écrits, ``collect`` (oracle PGS) dans l'ordre du fichier. En-tête
    de ``p7.mkv`` contrôlé ensuite (pistes, record P7, ``hvcC``, métadonnées).

    ``shift_ms`` : avance de la passe retirée à tous les blocs ; ``transform`` / ``leading`` : contenu hors de la
    playlist retiré, fins à ``OUT``, jeux PGS repris d'avant ``IN`` (seules transformations admises).
    ``layers_only`` : flux annexe B confirmés de la BL et de l'EL seuls (``base.hevc``, ``enhancement.hevc``) ;
    ``keep_enhancement_hevc`` : EL annexe B écrite aussi en mode complet. ``layer_bytes`` : volume BL + EL relevé
    dans la source (espace des flux annexe B). ``progress`` : fraction de la durée de ``playlist.mkv`` parcourue.
    """
    from core.matroska.editors.dovi import DolbyVisionConfigRecord, minimum_dovi_level
    from core.matroska.hevc.payload_rewriter import rewrite_file_video_payloads
    from core.runner import TaskCancelledError

    if progress is not None:
        progress(0.0)
    if layers_only:
        # Mode léger (extraction de couches seules) : BL et EL annexe B relues et confirmées, rien d'autre écrit.
        base = work_dir / "base.hevc"
        if require_space is not None:
            require_space((layer_bytes or playlist.stat().st_size + enhancement.stat().st_size) + 64 * 1024**2,
                          "flux annexe B")
        scan_layers(playlist, enhancement, base_track=0, written=written, enhancement_written=enhancement_written,
                    cancelled=cancelled, name=name, base_out=base, enhancement_out=work_dir / "enhancement.hevc",
                    observers=observers, shift_ms=shift_ms, progress=progress)
        if not keep_enhancement:
            enhancement.unlink()
        return base

    output = work_dir / "p7.mkv"
    layers = _open_layers(playlist, enhancement, base_track=0, written=written,
                          enhancement_written=enhancement_written, name=name)
    if require_space is not None:
        # La P7 remplace la BL de ``playlist.mkv`` : l'EL s'y ajoute (et sa copie annexe B, si demandée).
        size = playlist.stat().st_size + enhancement.stat().st_size * (2 if keep_enhancement_hevc else 1)
        require_space(size + max(size // 100, 8 * 1024**2), "p7.mkv")
    record = DolbyVisionConfigRecord(
        profile=7, level=minimum_dovi_level(width, height, float(Fraction(frame_rate))),
        rpu_present=True, el_present=True, bl_present=True, bl_signal_compat_id=6,
    )
    first_nals = _first_rank(layers, name)
    shift_ns = shift_ms * 1_000_000
    duration_ns = layers.reader.segment_duration_ns() or 0
    state: dict[str, int | None] = {"rank": 0, "minimum": None}

    def compose_with(el_blocks: Iterator[MatroskaBlock], el_handle: BinaryIO | None
                     ) -> Callable[[MatroskaBlock], HevcAccessUnit]:
        def compose(block: MatroskaBlock) -> HevcAccessUnit:
            rank = int(state["rank"] or 0) + 1
            state["rank"] = rank
            if cancelled is not None and rank % 256 == 0 and cancelled():
                raise TaskCancelledError()
            if progress is not None and duration_ns and rank % 256 == 0:
                progress(min(1.0, (_block_ns(block) + shift_ns) / duration_ns))
            enhancement_block = next(el_blocks, None)
            if enhancement_block is None or _block_ns(enhancement_block) - shift_ns != _block_ns(block):
                raise PassCheckError(f"BL et EL Dolby Vision désalignées à l'image {rank} ({name}).")
            enhancement_written.add(_block_ns(enhancement_block), enhancement_block.duration_ns,
                                    enhancement_block.payload)
            nals = _rank_nals(layers, block.payload, enhancement_block.payload, rank, name, el_handle)
            return HevcAccessUnit(nal_units=[HevcNalUnit(payload=nal, nal_type=_nal_type(nal),
                                                         first_slice_in_pic=False) for nal in nals])
        return compose

    def observe(block: MatroskaBlock, _rewritten: MatroskaBlock | None) -> None:
        # Blocs lus (avance retirée) : écriture confirmée et observateurs sur les instants de la passe.
        if block.lace_count > 1 or block.lacing_mode:
            raise PassCheckError(f"Bloc lacé dans {playlist.name} : non pris en charge ({name}).")
        if block.unrepresented_group_elements:
            # Élément de BlockGroup que l'écriture ne reproduit pas (ReferencePriority…) : la relecture de l'ancien
            # chemin refusait la différence.
            raise PassCheckError(f"Bloc de {playlist.name} à élément non reproductible ({name}).")
        target = written.get(block.track_number)
        observer = (observers or {}).get(block.track_number)
        if target is None and observer is None:
            return
        original = _block_ns(block) + shift_ns
        if target is not None:
            target.add(original, block.duration_ns, block.payload)
        if observer is not None:
            observer(replace(block, timestamp_ns=original, timestamp_ms=block.timestamp_ms + shift_ms)
                     if shift_ns else block)

    def on_written(block: MatroskaBlock) -> None:
        stamp = _block_ns(block)
        state["minimum"] = stamp if state["minimum"] is None else min(int(state["minimum"]), stamp)
        hook = (collect or {}).get(block.track_number)
        if hook is not None:
            hook(block)

    el_path = work_dir / "enhancement.hevc"
    with _closed(layers.enhancement_reader.blocks()) as el_blocks, \
            (el_path.open("wb") if keep_enhancement_hevc else nullcontext()) as el_handle:
        rewrite_file_video_payloads(
            source=playlist, track_index=0, output=output, cancel_cb=cancelled, dovi_record=record,
            transform=transform, observe=observe, shift_ms=shift_ms, leading=leading,
            compose=compose_with(el_blocks, el_handle), written=on_written,
            first_access_unit=HevcAccessUnit(nal_units=[
                HevcNalUnit(payload=nal, nal_type=_nal_type(nal), first_slice_in_pic=False) for nal in first_nals]),
        )
        if next(el_blocks, None) is not None:
            raise PassCheckError(f"Couche d'amélioration plus longue que la couche de base ({name}).")
    if not keep_enhancement:
        enhancement.unlink()
    minimum = state["minimum"]
    if minimum is None or minimum < 0:
        raise PassCheckError(f"p7.mkv : horodatage négatif ({minimum} ns) ({name}).")
    in_band: list[bytes] = []
    for nal in first_nals:
        if _nal_type(nal) in _PARAMETER_SETS and nal not in in_band:
            in_band.append(nal)
    check_p7_header(output, playlist, name=name, expected_record=record.to_bytes(), in_band=in_band)
    return output


@dataclass
class _Layers:
    """MKV de la passe ouverts : piste BL et EL, taille des préfixes de longueur, jeux de paramètres du ``hvcC``."""

    reader: MatroskaReader
    enhancement_reader: MatroskaReader
    base_number: int
    base_length: int
    base_sets: list[bytes]
    enhancement_length: int
    enhancement_sets: list[bytes]
    #: PPS connus de chaque couche (``hvcC`` puis jeux en bande, au fil du flux) : un slice n'en référence pas d'autre.
    base_pps: set[int] = field(default_factory=set)
    enhancement_pps: set[int] = field(default_factory=set)


def _open_layers(playlist: Path, enhancement: Path, *, base_track: int, written: dict[int, WrittenTrack],
                 enhancement_written: WrittenTrack, name: str) -> _Layers:
    """Ouvre les deux MKV de la passe (échelle 1 ms exigée, EL seule dans le sien) ; préfixes de longueur des pistes
    vidéo confirmées renseignés."""
    reader, enhancement_reader = MatroskaReader(playlist), MatroskaReader(enhancement)
    for opened in (reader, enhancement_reader):
        if opened.timestamp_scale_ns() != 1_000_000:
            raise PassCheckError(f"Échelle de temps de {opened.path.name} différente de 1 ms ({name}).")
    tracks = reader.tracks()
    base_private = tracks[base_track].codec_private
    enhancement_tracks = enhancement_reader.tracks()
    if len(enhancement_tracks) != 1:
        raise PassCheckError(f"Couche d'amélioration Dolby Vision vide ou multiple ({name}).")
    enhancement_private = enhancement_tracks[0].codec_private
    layers = _Layers(
        reader, enhancement_reader, tracks[base_track].number, _length_size(base_private),
        [nal for nal in _hvcc_parameter_sets(base_private) if _nal_type(nal) in _PARAMETER_SETS],
        _length_size(enhancement_private),
        [nal for nal in _hvcc_parameter_sets(enhancement_private) if _nal_type(nal) in _PARAMETER_SETS])
    layers.base_pps = {_pps_id(nal, name) for nal in layers.base_sets if _nal_type(nal) == 34}
    layers.enhancement_pps = {_pps_id(nal, name) for nal in layers.enhancement_sets if _nal_type(nal) == 34}
    enhancement_written.length_size = layers.enhancement_length
    for number, track in written.items():
        if track.video:
            track.length_size = _length_size(next(t for t in tracks if t.number == number).codec_private)
    return layers


def _pps_id(nal: bytes, name: str) -> int:
    """Identifiant de PPS d'une NAL : le sien pour un PPS (premier champ), celui qu'un slice référence (après
    ``first_slice_segment_in_pic_flag`` et, pour une IRAP, ``no_output_of_prior_pics_flag``)."""
    from core.matroska.hevc.poc import PocError, _Bits, _rbsp

    kind = _nal_type(nal)
    bits = _Bits(_rbsp(nal, 16))
    try:
        if kind < 32:
            bits.u(2 if kind in _IRAP else 1)
        value = bits.ue()
    except PocError as exc:
        raise PassCheckError(f"En-tête HEVC illisible ({exc}) ({name}).") from exc
    if value > 63:
        raise PassCheckError(f"Identifiant de PPS {value} hors limites ({name}).")
    return value


def _check_unit(nals: list[bytes], rank: int, name: str, layer: str, known_pps: set[int]) -> None:
    """Bloc d'une couche = exactement une unité d'accès, selon les frontières du découpeur annexe B
    (:func:`core.matroska.hevc.access_units.iter_hevc_access_units`) qui relisait la sortie de ``dovi_tool mux`` :
    le bloc ouvre une image (NAL préfixe ou premier slice), porte un slice, et aucun premier slice ni NAL préfixe ne
    suit un slice. En-têtes conformes (bit interdit nul, ``temporal_id`` non nul) : une NAL invalide de la BL, retirée
    par le découpeur, faisait échouer la relecture ; dans l'EL (enveloppée en NAL 63 valide), seuls slices et jeux de
    paramètres, que ``dovi_tool`` analyse, sont contrôlés. Chaque slice référence un PPS connu de sa couche (``known_pps``, complété
    par les PPS en bande) : ``dovi_tool mux`` refusait un PPS absent (« Invalid PPS index »)."""
    prefixes = _UNIT_PREFIXES if layer == "BL" else _EL_UNIT_PREFIXES
    has_slice = False
    for position, nal in enumerate(nals):
        kind = _nal_type(nal) if nal else -1
        is_slice = 0 <= kind < 32
        checked = layer == "BL" or is_slice or kind in _PARAMETER_SETS
        if len(nal) < (3 if is_slice else 2) or (checked and (nal[0] & 0x80 or not nal[1] & 0x07)):
            raise PassCheckError(f"NAL d'en-tête invalide dans la couche {layer} à l'image {rank} ({name}).")
        first_slice = is_slice and bool(nal[2] & 0x80)
        opens = first_slice or kind in prefixes
        # Le premier slice du bloc porte first_slice_segment_in_pic_flag, même derrière un AUD ou des jeux de
        # paramètres (sinon image sans début) ; après un slice, ni premier slice ni NAL préfixe (image suivante).
        if (position == 0 and not opens) or (has_slice and opens) or (is_slice and not has_slice and not first_slice):
            raise PassCheckError(f"Couche {layer} : bloc qui n'est pas exactement une image à l'image {rank} "
                                 f"({name}).")
        if kind == 34:
            known_pps.add(_pps_id(nal, name))
        elif is_slice and _pps_id(nal, name) not in known_pps:
            raise PassCheckError(f"Couche {layer} : slice qui référence un PPS absent à l'image {rank} ({name}).")
        has_slice = has_slice or is_slice
    if not has_slice:
        raise PassCheckError(f"Couche {layer} : bloc sans image à l'image {rank} ({name}).")


def _rank_nals(layers: _Layers, base_payload: bytes, enhancement_payload: bytes, rank: int, name: str,
               el_handle: BinaryIO | None = None) -> list[bytes]:
    """NAL de l'image P7 d'un rang (BL puis EL enveloppée, RPU nu) ; EL annexe B écrite dans ``el_handle``.

    Contrôles qui tiennent lieu de la relecture de l'ancien chemin : chaque couche forme une image, la BL ne porte
    ni RPU ni NAL 63 (``dovi_tool mux`` les écartait), l'EL exactement un RPU — un seul RPU par image P7."""
    base_nals = _annexb_access_unit(None, length_prefixed_nals(base_payload, layers.base_length), layers.base_sets)
    el_nals = _annexb_access_unit(el_handle, length_prefixed_nals(enhancement_payload, layers.enhancement_length),
                                  layers.enhancement_sets)
    if any(_nal_type(nal) in (_RPU, _EL) for nal in base_nals):
        raise PassCheckError(f"Couche de base porteuse d'un RPU ou d'une NAL 63 à l'image {rank} ({name}).")
    if sum(_nal_type(nal) == _RPU for nal in el_nals) != 1:
        raise PassCheckError(f"Couche d'amélioration sans RPU Dolby Vision unique à l'image {rank} ({name}).")
    _check_unit(base_nals, rank, name, "BL", layers.base_pps)
    _check_unit(el_nals, rank, name, "EL", layers.enhancement_pps)
    return written_sequence(base_nals, el_nals)


def _first_rank(layers: _Layers, name: str) -> list[bytes]:
    """NAL de la première image P7 (jeux de paramètres du ``hvcC``), lue par des itérateurs à part."""
    with _closed(layers.reader.blocks()) as blocks, _closed(layers.enhancement_reader.blocks()) as el_blocks:
        base = next((block for block in blocks if block.track_number == layers.base_number), None)
        enhancement_block = next(el_blocks, None)
        if base is None or enhancement_block is None:
            raise PassCheckError(f"Couche de base ou d'amélioration Dolby Vision vide ({name}).")
        return _rank_nals(layers, base.payload, enhancement_block.payload, 1, name)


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


#: Entiers réécrits par le writer (numéro et identifiant de piste) : comparés par valeur. FFmpeg écrit l'identifiant,
#: tiré au hasard, sur 8 octets ; le writer au plus court (un octet de moins quand le premier vaut 0).
_INTEGER_FIELDS = (b"\xd7", b"\x73\xc5")


def _entry_fields(raw_entry: bytes, *, ignored: tuple[bytes, ...] = ()) -> list[tuple[bytes, object]]:
    """Champs d'un TrackEntry, dans l'ordre : charge exacte, valeur pour le numéro et l'identifiant."""
    from core.matroska.reader import payload_children

    return [(element, int.from_bytes(payload, "big") if element in _INTEGER_FIELDS else payload)
            for element, payload in payload_children(raw_entry) if element not in ignored]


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


def check_p7_header(output: Path, playlist: Path, *, name: str, expected_record: bytes, in_band: list[bytes]) -> None:
    """En-tête de ``p7.mkv`` (sans lecture des blocs) : pistes recopiées à l'identique, piste vidéo modifiée seulement
    dans son CodecPrivate et son record, record P7, ``hvcC`` reconstruit depuis les jeux en bande de la première
    image, métadonnées conservées."""
    tracks = MatroskaReader(output).tracks()
    source_tracks = MatroskaReader(playlist).tracks()
    if len(tracks) != len(source_tracks):
        raise PassCheckError(f"p7.mkv : {len(tracks)} pistes pour {len(source_tracks)} attendues ({name}).")
    for track, source in zip(tracks[1:], source_tracks[1:]):
        if _entry_fields(track.raw_entry) != _entry_fields(source.raw_entry):
            raise PassCheckError(f"p7.mkv : piste {track.number} modifiée par la réécriture ({name}).")
    video = tracks[0]
    if _entry_fields(video.raw_entry, ignored=_REWRITTEN_VIDEO_FIELDS) != _entry_fields(
            source_tracks[0].raw_entry, ignored=_REWRITTEN_VIDEO_FIELDS):
        raise PassCheckError(f"p7.mkv : piste vidéo modifiée hors CodecPrivate et record Dolby Vision ({name}).")
    if dovi_record_of(video.raw_entry) != expected_record:
        raise PassCheckError(f"p7.mkv : record Dolby Vision P7 absent ou différent sur la piste vidéo ({name}).")
    if video.codec_private != _expected_hvcc(source_tracks[0].codec_private, in_band):
        raise PassCheckError(f"p7.mkv : hvcC différent de sa reconstruction depuis le flux ({name}).")
    _check_metadata(output, playlist, name)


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
class TrackEdit:
    """Contenu hors de la playlist d'une piste non vidéo, par rang de ses blocs **d'origine** (``playlist.mkv``).

    ``drop`` : blocs retirés (unités audio et jeux PGS avant ``IN`` ou à partir de ``OUT``, segments d'un jeu dont
    libbluray a neutralisé le PCS) ; ``end`` : (rang du dernier jeu encore affiché, ``OUT`` en ns dans le repère de
    ``p7.mkv``) ; ``earlier_ns`` : dernier jeu repris d'avant ``IN``, s'il y en a.
    """

    track_number: int
    drop: frozenset[int] = frozenset()
    end: tuple[int, int] | None = None
    earlier_ns: int | None = None


def track_transform(edits: list[TrackEdit]) -> Callable[[MatroskaBlock], list[MatroskaBlock]]:
    """Applique les :class:`TrackEdit` ; rangs comptés sur les seuls blocs d'origine de chaque piste."""
    from core.bluray_p7.subtitles import with_duration

    by_track = {edit.track_number: edit for edit in edits}
    ranks = {edit.track_number: -1 for edit in edits}
    previous = {edit.track_number: edit.earlier_ns for edit in edits}

    def apply(block: MatroskaBlock) -> list[MatroskaBlock]:
        edit = by_track.get(block.track_number)
        if edit is None:
            return [block]
        ranks[block.track_number] += 1
        rank = ranks[block.track_number]
        if rank in edit.drop:
            return []
        stamp = _block_ns(block)
        if edit.end is not None and rank == edit.end[0]:
            if edit.end[1] <= stamp:
                raise PassCheckError("dernier sous-titre PGS actif après OUT")
            block = with_duration(block, edit.end[1] - stamp, earlier_ns=previous[block.track_number])
        previous[block.track_number] = stamp
        return [block]

    return apply
