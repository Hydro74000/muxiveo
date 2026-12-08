"""``prepare_bluray_playlist`` : lecture unique d'une playlist Blu-ray d'un segment → ``p7.mkv`` (P7 + pistes).

Éligibilité, sondage adaptatif sur la tête livrée (E2), passe unique relayée (libbluray → passe + relevé
indépendant), confrontations (diagnostics, couverture, appariement, table EP, fin de lecture, bornes, neutralisations
confrontées à l'état exact du filtre de libbluray, écriture confirmée), assemblage P7, oracle PGS sur ``p7.mkv``.
Aucun appelant n'est basculé dans ce lot : le chemin historique (``core/bluray_dovi.py``) reste celui du remux, de
l'encodage, des aperçus et de l'extraction.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import shutil
import sys
from typing import Callable, Iterator, Sequence

import numpy as np

from core.bluray_dovi import BluRayDolbyVision
from core.bluray_p7.assemble import TrackEdit, assemble_p7, track_transform
from core.bluray_p7.clip import BASE_ONLY, EligibleClip, IneligiblePlaylist, M2TS_PACKET, check_eligibility
from core.bluray_p7.confirm import (
    CHUNK, CRC, CRC_LINE_MIN, ExpectedUnits, PassCheckError, StreamSpec, WrittenTrack, audio_gaps, check_bounds, check_coverage,
    check_default_duration, check_end, check_entry_points, check_layer_pairing, check_written, convert_framecrc,
    load_crc, out_of_playlist, pass_origin, quantized_ms, stream_records,
)
from core.bluray_p7.head import MAX_PROBE_BYTES, ProbedStream, pid_groups, probe_head, stream_groups
from core.bluray_p7.lpcm import FlacVerifier, LpcmCheckError, compare as compare_lpcm, lpcm_select, stream_bits
from core.bluray_p7.neutralized import (
    NeutralizationError, NeutralizationReport, check_neutralized, explained_break, filter_list,
)
from core.bluray_p7.passe import PassPlan, pass_command
from core.bluray_p7.progress import ASSEMBLY, CHECKS, LAYERS, READING, Progress
from core.bluray_p7.relay import Diagnostics, RelayCancelled, cancel_event, reader_command, relay
from core.bluray_p7.space import MARGIN_BYTES, check_estimate, estimate, require_space
from core.bluray_p7.subtitles import PgsPlan, PgsTrack, WrittenSubtitles, leading_blocks, plan_track
from core.bluray_p7.survey import NULL_PID, DiskArray, StreamSurvey
from core.matroska.hevc.access_units import HevcStreamCancelled
from core.matroska.hevc.payload_rewriter import HevcPayloadAlignmentError
from core.matroska.reader import MatroskaBlock, MatroskaReader, payload_children
from core.matroska.writer import MatroskaWriteCancelled
from core.subprocess_utils import ProbeCancelledError, run_probe


#: Avance de la passe (90 kHz, nombre entier de ms) : contenu antérieur à ``IN`` écrit à un instant positif, puis retiré.
PASS_LEAD_90K = 60 * 90000


@dataclass(frozen=True)
class ReadableCodec:
    """Piste convertie (D8) : codec lisible, profondeur utile, canaux ; signature d'origine conservée."""

    codec: str
    bits: int
    channels: int
    original_signature: tuple


@dataclass(frozen=True)
class PreparedPlaylist:
    """Artefact de la lecture unique et sa correspondance avec les flux de la playlist."""

    path: Path
    tracks: dict[int, int]  # index démultiplexé → rang de piste dans p7.mkv
    raw_base_track: int | None
    signatures: dict[int, tuple]
    readable: dict[int, ReadableCodec]
    origin_90k: int
    in_90k: int
    out_90k: int
    #: Référence PGS de la passe par index : PES livrés **et** neutralisés relus, dans l'ordre du clip, PTS / DTS
    #: source (format de :func:`core.bluray_p7.survey.iter_pes_payloads`).
    pgs_references: dict[int, Path]
    warnings: tuple[str, ...] = field(default_factory=tuple)
    #: Avance de l'artefact sur la lecture ``bluray:`` (ms) : premier contenu antérieur au départ du format. Les
    #: pistes de l'artefact y sont ``advance_ms`` plus tard que dans la lecture de la playlist.
    advance_ms: int = 0
    #: Jeux PGS d'avant ``IN`` repris à ``IN`` (octets d'origine), par index : extraction ``.sup`` exacte.
    pgs_leading: dict[int, list[bytes]] = field(default_factory=dict)
    #: Mode léger (``layers_only``) : flux annexe B confirmés de la BL et de l'EL (``path`` : BL) ; sinon ``None``.
    base_hevc: Path | None = None
    enhancement_hevc: Path | None = None


@dataclass(frozen=True)
class InventoryStream:
    """Flux de l'inventaire d'une playlist (E2) : signature, caractérisation, départ au-delà de la borne."""

    index: int
    signature: tuple
    characterized: bool
    late: bool


def _kind(stream: dict) -> str:
    codec_type, codec = stream.get("codec_type"), stream.get("codec_name")
    if codec_type == "video":
        return "video"
    if codec_type == "audio":
        return "audio"
    if codec == "hdmv_pgs_subtitle":
        return "pgs"
    if codec == "hdmv_text_subtitle":
        return "text"
    return "other"


def _index_map(clip: EligibleClip, ffprobe: str, cancelled: Callable[[], bool] | None) -> dict[int, dict]:
    """Index démultiplexé → flux (PID, nature), d'après la table des programmes lue par ``bluray:`` ; clé ``-1`` :
    départ de la lecture ``bluray:`` (``start_time`` du format, 90 kHz), origine que voit l'utilisateur."""
    from core.runner import TaskCancelledError

    try:
        with cancel_event(cancelled) as event:
            result = run_probe([
                ffprobe, "-v", "error", "-playlist", str(clip.playlist_id), "-probesize", "5000000",
                "-i", f"bluray:{clip.disc_root}", "-show_entries", "stream=index,id,codec_type,codec_name:format=start_time",
                "-of", "json",
            ], timeout=120, cancel_event=event)
    except ProbeCancelledError as exc:
        raise TaskCancelledError() from exc
    if result.returncode:
        raise IneligiblePlaylist(f"Playlist Blu-ray illisible par FFprobe ; {BASE_ONLY}.")
    payload = json.loads(result.stdout or "{}")
    found = {stream["index"]: stream for stream in payload.get("streams", []) if isinstance(stream.get("index"), int)}
    start = (payload.get("format") or {}).get("start_time")
    if start not in (None, "N/A"):
        found[-1] = {"start_90k": round(float(start) * 90000)}
    return found


def _pid_of(stream: dict) -> int:
    try:
        return int(str(stream.get("id")), 0)
    except ValueError:
        return -1


def _eligible(source: Path, ffprobe: str, cancelled: Callable[[], bool] | None) -> EligibleClip:
    from core.runner import TaskCancelledError

    try:
        with cancel_event(cancelled) as event:
            return check_eligibility(source, ffprobe=ffprobe, cancel_event=event)
    except ProbeCancelledError as exc:
        raise TaskCancelledError() from exc


def inspect_playlist(source: Path, work_dir: Path, *, ffmpeg: str, ffprobe: str,
                     cancelled: Callable[[], bool] | None = None,
                     warn: Callable[[str], None] | None = None) -> dict[int, InventoryStream]:
    """Inventaire E2 : tous les flux de la playlist sondés sur la tête livrée par libbluray (signatures exigées
    ensuite par :func:`prepare_bluray_playlist`) ; un flux absent du sondage reste listé, non caractérisé.
    ``work_dir`` créé ici et supprimé à la fin (échec de suppression signalé)."""
    clip = _eligible(Path(source), ffprobe, cancelled)
    streams = _index_map(clip, ffprobe, cancelled)
    streams.pop(-1, None)
    needed = {index: stream for index, stream in streams.items() if _kind(stream) != "other"}
    work_dir.mkdir()
    try:
        require_space(work_dir, min(clip.size_bytes, MAX_PROBE_BYTES) + MARGIN_BYTES, "sondage",
                      cancelled=cancelled)
        probe = probe_head(clip, work_dir, ffmpeg=ffmpeg, ffprobe=ffprobe, needed=needed, program=streams,
                           cancelled=cancelled)
    finally:
        failures = _remove_tree(work_dir)
        if failures and warn is not None:
            warn(f"Dossier de sondage non supprimé entièrement ({len(failures)} élément(s)) : {failures[0]}")
    found: dict[int, InventoryStream] = {}
    for index in needed:
        probed = probe.streams.get(index)
        if probed is None:
            found[index] = InventoryStream(index, (), False, True)
            continue
        found[index] = InventoryStream(index, probed.signature, probed.characterized() and index not in probe.late,
                                       index in probe.late)
    return found


def prepare_bluray_playlist(
    source: Path, pair: BluRayDolbyVision, work_dir: Path, *, retained: Sequence[int], raw_base: bool = False,
    expected_signatures: dict[int, tuple], ffmpeg: str, ffprobe: str, dovi_tool: str,
    run: Callable[[list[str], str], object], cancelled: Callable[[], bool] | None = None,
    warn: Callable[[str], None] | None = None, keep_enhancement: bool = False, layers_only: bool = False,
    keep_enhancement_hevc: bool = False, progress: Progress | None = None,
) -> PreparedPlaylist:
    """Prépare ``work_dir/p7.mkv`` (``work_dir`` créé ici, supprimé en cas d'échec).

    ``layers_only`` (extraction de couches seules, aucune piste retenue) : même passe et mêmes confrontations, seuls
    les flux annexe B confirmés de la BL et de l'EL sont rendus (``base_hevc``, ``enhancement_hevc``) — ni P7
    combinée ni réécriture. ``keep_enhancement_hevc`` : flux annexe B de l'EL confirmé par la passe gardé aussi en
    mode complet (``enhancement_hevc``, extraction de l'EL).

    ``retained`` : index démultiplexés des pistes retenues (ordre des pistes de l'artefact après la vidéo, et après
    la BL brute en seconde piste si ``raw_base``, D6) ; ``expected_signatures`` : signatures de l'inventaire
    (:func:`inspect_playlist`) pour **chaque** couche et piste retenue, confrontées à celles des octets livrés.
    ``progress`` : phase (:mod:`core.bluray_p7.progress`) et fraction accomplie, ``None`` pour une phase sans mesure.
    """
    work_dir.mkdir()
    try:
        try:
            return _prepare(Path(source), pair, work_dir, retained=tuple(retained), raw_base=raw_base,
                            expected=expected_signatures, ffmpeg=ffmpeg, ffprobe=ffprobe, dovi_tool=dovi_tool,
                            run=run, cancelled=cancelled, warn=warn, keep_enhancement=keep_enhancement,
                            layers_only=layers_only, keep_enhancement_hevc=keep_enhancement_hevc,
                            progress=progress)
        except PassCheckError as exc:
            # D3 : tout refus de confrontation propose la base seule.
            if "base seule" in str(exc):
                raise
            raise PassCheckError(f"{str(exc).rstrip('.')} ; {BASE_ONLY}.") from exc
    except BaseException as exc:
        failures = _remove_tree(work_dir)
        if failures:
            message = f"Dossier de préparation non supprimé entièrement ({len(failures)} élément(s)) : {failures[0]}"
            if warn is not None:
                warn(message)
            add_note = getattr(exc, "add_note", None)
            if add_note is not None:
                add_note(message)
        raise


def _remove_tree(path: Path) -> list[str]:
    """Supprime ``path`` ; rend les échecs (jamais absorbés en silence)."""
    failures: list[str] = []

    def record(_function: object, item: str, error: object) -> None:
        failures.append(f"{item} : {error[1] if isinstance(error, tuple) else error}")

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=record)
    else:
        shutil.rmtree(path, onerror=record)
    return failures


def _prepare(
    source: Path, pair: BluRayDolbyVision, work_dir: Path, *, retained: tuple[int, ...], raw_base: bool,
    expected: dict[int, tuple], ffmpeg: str, ffprobe: str, dovi_tool: str, run: Callable[[list[str], str], object],
    cancelled: Callable[[], bool] | None, warn: Callable[[str], None] | None, keep_enhancement: bool,
    layers_only: bool = False, keep_enhancement_hevc: bool = False, progress: Progress | None = None,
) -> PreparedPlaylist:
    from core.runner import TaskCancelledError
    from core.workflows.common.ffmpeg_runtime import matroska_output_args

    warnings: list[str] = []

    def note(message: str) -> None:
        warnings.append(message)
        if warn is not None:
            warn(message)

    def check_cancel() -> None:
        if cancelled is not None and cancelled():
            raise TaskCancelledError()

    name = source.name
    if layers_only and (retained or raw_base):
        raise ValueError("Mode léger : couches seules, aucune piste retenue.")
    layers = (pair.base_index, pair.enhancement_index)
    if len(set(retained)) != len(retained):
        raise PassCheckError(f"Pistes retenues en double ({name}) : une piste ne se retient qu'une fois.")
    if set(retained) & set(layers):
        raise PassCheckError(
            f"Couche Dolby Vision retenue comme piste ({name}) : la P7 contient la BL et l'EL (BL seule : "
            "option « BL brute en seconde piste »).")
    clip = _eligible(source, ffprobe, cancelled)
    if pair.base_pid != 0x1011:
        raise PassCheckError(f"Dolby Vision Blu-ray : couche de base hors du PID vidéo principal ({name}) ; "
                             f"{BASE_ONLY}.")
    streams = _index_map(clip, ffprobe, cancelled)
    reading_start = streams.pop(-1, {}).get("start_90k")
    if (_pid_of(streams.get(pair.base_index, {})) != pair.base_pid
            or _pid_of(streams.get(pair.enhancement_index, {})) != pair.enhancement_pid):
        raise PassCheckError(f"Dolby Vision Blu-ray : index des couches différents de l'inspection ({name}) ; "
                             f"{BASE_ONLY}.")
    kinds: dict[int, str] = {}
    for index in (*layers, *retained):
        listed = streams.get(index)
        if listed is None:
            raise PassCheckError(f"Piste {index} absente de la playlist Blu-ray ({name}).")
        kinds[index] = _kind(listed)
        if kinds[index] == "other" or (index in retained and kinds[index] == "video"):
            raise PassCheckError(f"Piste {index} ({listed.get('codec_name')}) non prise en charge par la lecture "
                                 f"unique ({name}) ; retirez la piste ou {BASE_ONLY}.")
    require_space(work_dir, min(clip.size_bytes, MAX_PROBE_BYTES) + MARGIN_BYTES, "sondage",
                  cancelled=cancelled)
    probe = probe_head(clip, work_dir, ffmpeg=ffmpeg, ffprobe=ffprobe,
                       needed={index: streams[index] for index in (*layers, *retained)}, program=streams,
                       cancelled=cancelled)
    groups = stream_groups(probe.streams)
    signatures: dict[int, tuple] = {}
    flac: set[int] = set()
    readable: dict[int, ReadableCodec] = {}
    for index in (*layers, *retained):
        probed = probe.streams.get(index)
        if probed is None or probed.pid != _pid_of(streams[index]):
            raise PassCheckError(f"Index {index} : flux différent entre l'inspection et les octets livrés ({name}) ; "
                                 f"{BASE_ONLY}.")
        signatures[index] = probed.signature
        if index not in expected:
            raise PassCheckError(f"Index {index} : signature d'inventaire absente ({name}) ; {BASE_ONLY}.")
        if tuple(expected[index]) != probed.signature:
            raise PassCheckError(f"Index {index} : signature différente entre l'inspection et la passe ({name}) ; "
                                 f"{BASE_ONLY}.")
        if index in probe.late or not probed.characterized():
            if index in layers:
                raise PassCheckError(f"Couche Dolby Vision non caractérisée par le sondage ({name}) ; {BASE_ONLY}.")
            raise PassCheckError(
                f"Piste {index} ({probed.codec_name}) non caractérisée (aucun contenu présenté avant la borne : piste "
                f"vide ou départ tardif) ({name}) ; retirez la piste ou {BASE_ONLY}.")
        if probed.codec_name == "pcm_bluray":
            bits = stream_bits(probed.raw)
            if bits not in (16, 24):
                raise PassCheckError(f"Piste {index} : LPCM {bits} bits non convertible sans perte ({name}) ; "
                                     f"retirez la piste ou {BASE_ONLY}.")
            flac.add(index)
            readable[index] = ReadableCodec("flac", bits, int(probed.raw.get("channels") or 0), probed.signature)
    pids = {index: probe.streams[index].pid for index in (*layers, *retained)}
    pgs_indexes = [index for index in retained if kinds[index] == "pgs"]
    pgs_pids = {pids[index] for index in pgs_indexes}
    filtered = filter_list(clip.stn_counts[0], clip.stn_counts[1], clip.stn_counts[2], clip.stn_counts[3])
    estimate_ = estimate(
        clip, base_pid=pair.base_pid, enhancement_pid=pair.enhancement_pid,
        retained_pids={pids[index] for index in retained}, raw_base=raw_base, pgs_pids=pgs_pids,
        split_pids={pids[index] for index in retained if probe.streams[index].codec_name == "truehd"},
        filter_pids=set(filtered),
        keep_enhancement=keep_enhancement, cancelled=cancelled, layers_only=layers_only,
        keep_enhancement_hevc=keep_enhancement_hevc)
    check_cancel()
    if (tight := check_estimate(work_dir, estimate_)) is not None:
        note(tight)
    check_cancel()

    # -- passe unique ---------------------------------------------------------------------------------------
    # Repère de la lecture ``bluray:`` (celui de l'inspection, des décalages et des synchros de l'utilisateur) ;
    # à défaut, départ de la couche de base.
    pass_start = (reading_start if reading_start is not None else probe.firsts[pair.base_index]) - PASS_LEAD_90K
    plan = PassPlan(pair.base_index, pair.enhancement_index, retained, raw_base, frozenset(flac),
                    probe.probesize, probe.analyzeduration_us, frozenset(pgs_indexes),
                    {index: lpcm_select(int(probe.streams[index].raw["sample_rate"]),
                                        probe.firsts[index] - pass_start, clip.in_90k - pass_start,
                                        clip.out_90k - pass_start) for index in flac}, pass_start)
    codecs: dict[int, dict[int, str]] = {}
    for index in retained:
        codecs.setdefault(pids[index], {})[groups[index][0]] = probe.streams[index].codec_name
    survey = StreamSurvey(
        work_dir, {pids[index]: kinds[index] for index in plan.survey_streams}, payload_pids=pgs_pids,
        groups=pid_groups(groups, {index: stream.pid for index, stream in probe.streams.items()}), lpcm_pids={pids[index] for index in flac},
        lpcm_bounds=(clip.in_90k, clip.out_90k), codecs=codecs,
        filter_pids=frozenset(filtered))
    command = pass_command(ffmpeg, plan, work_dir, timestamp_args=matroska_output_args(ffmpeg, work_dir / "x.mkv"))

    if progress is not None:
        progress(READING, 0.0)
    try:
        result = relay(reader_command(ffmpeg, clip), command, survey, cancelled=cancelled,
                       on_progress=None if progress is None else
                       (lambda delivered: progress(READING, delivered / max(1, clip.size_bytes))))
    except RelayCancelled as exc:
        raise TaskCancelledError() from exc
    except LpcmCheckError as exc:
        raise PassCheckError(f"LPCM de la source illisible ({name}) : {exc} ; retirez la piste ou {BASE_ONLY}.") \
            from exc
    if result.pass_left_early:
        raise PassCheckError(f"Passe arrêtée avant la fin de la lecture ({name}) : "
                             f"{result.passe.tail[-1] if result.passe.tail else 'code ' + str(result.pass_code)} ; "
                             f"{BASE_ONLY}.")
    if result.reader_code or result.pass_code:
        tail = (result.passe.tail or result.reader.tail)
        raise PassCheckError(f"Lecture unique de la playlist Blu-ray en échec ({name}) : "
                             f"{tail[-1] if tail else 'code ' + str(result.pass_code or result.reader_code)} ; "
                             f"{BASE_ONLY}.")
    if result.delivered_bytes != clip.size_bytes:
        raise PassCheckError(
            f"Lecture de la playlist incomplète ({name}) : {result.delivered_bytes} octets livrés pour "
            f"{clip.size_bytes} ; {BASE_ONLY}.")
    if survey.encrypted_units or survey.sync_losses:
        raise PassCheckError(f"Clip {clip.m2ts.name} chiffré ou désynchronisé pendant la lecture ; {BASE_ONLY}.")
    check_cancel()
    if progress is not None:
        progress(CHECKS, None)
    # Conversion : le relevé binaire coexiste avec le texte ; majorant = lignes de longueur minimale.
    require_space(work_dir, (work_dir / "releve.crc").stat().st_size // CRC_LINE_MIN * CRC.itemsize + MARGIN_BYTES,
                  "relevé de la passe", cancelled=cancelled)
    headers: dict[int, dict[str, str]] = {}
    crc_paths = convert_framecrc(work_dir / "releve.crc", work_dir, headers=headers, cancelled=cancelled)
    (work_dir / "releve.crc").unlink()
    crc = {index: load_crc(path) for index, path in crc_paths.items()}
    records = {pid: survey.pids[pid].records() for pid in survey.pids}
    base_packets = crc.get(0, np.zeros(0))
    origin = pass_origin(records[pair.base_pid], base_packets)
    try:
        neutralized = check_neutralized(
            clip.m2ts, survey.null_positions(), layers={pair.base_pid, pair.enhancement_pid}, filtered=filtered,
            delivered=survey.pusi_log(), in_90k=clip.in_90k, out_90k=clip.out_90k, keep_payload=pgs_pids,
            cancelled=cancelled)
    except NeutralizationError as exc:
        raise PassCheckError(f"Lecture de la playlist ({name}) : {exc} ; {BASE_ONLY}.") from exc
    _check_fingerprints(clip, survey)
    if origin != plan.origin_90k:
        raise PassCheckError(f"Origine de la passe différente de celle demandée ({name}) ; {BASE_ONLY}.")
    _check_pass_map(headers, result.passe.input_streams, plan, probe.streams, name)
    specs = [StreamSpec(rank, pids[index], groups[index][0], kinds[index], groups[index][1],
                        label=f"piste {index} ({probe.streams[index].codec_name})",
                        codec=probe.streams[index].codec_name)
             for rank, index in enumerate(plan.survey_streams)]
    by_index = dict(zip(plan.survey_streams, specs))
    admitted = _admitted_breaks(survey, neutralized, pgs_pids, name)
    playlist_ranks = {index: rank for rank, index in enumerate(plan.playlist_streams)}
    # Groupes PGS orphelins attribués (rangs exacts des PES et des blocs) avant diagnostics et couverture.
    pgs_tracks: dict[int, PgsTrack] = {}
    untimed_records: dict[int, set[int]] = {}
    for index in pgs_indexes:
        track_ = PgsTrack.read(work_dir / f"pes-{pids[index]:04x}.bin", cancelled)
        _require_attributed_orphans(track_, neutralized.by_pid(pids[index]), by_index[index].name)
        pgs_tracks[index] = track_
        untimed_records[index] = {rank for unit in track_.orphans
                                  for rank in range(track_.units[unit][0], track_.units[unit][1] + 1)}
    _check_diagnostics(result.passe, result.reader, plan, admitted=admitted,
                       pgs_with_orphans={index for index in pgs_indexes if pgs_tracks[index].orphans},
                       playlist_ranks=playlist_ranks, survey_ranks={index: spec.crc_index for index, spec in
                                                                    by_index.items()},
                       pass_pids=set(pids.values()), name=name, note=note)

    # -- confrontations ------------------------------------------------------------------------------------
    base_spec, enhancement_spec = by_index[pair.base_index], by_index[pair.enhancement_index]
    frame_90k = 90000 / eval_rate(pair.frame_rate)
    stream_recs: dict[int, DiskArray | np.ndarray] = {}
    for spec in specs:
        check_cancel()
        packets = crc.setdefault(spec.crc_index, np.zeros(0, dtype=CRC))  # sous-titres vides : aucun paquet
        stream_recs[spec.crc_index], ranks = stream_records(records[spec.pid], spec)
        index = plan.survey_streams[spec.crc_index]
        check_coverage(spec, stream_recs[spec.crc_index], packets, origin, ranks=ranks,
                       units_path=survey.pids[spec.pid].units_path, untimed=untimed_records.get(index))
    check_layer_pairing(stream_recs[base_spec.crc_index], stream_recs[enhancement_spec.crc_index],
                        crc[base_spec.crc_index], crc[enhancement_spec.crc_index])
    check_entry_points(records[pair.base_pid], clip.entry_points, in_90k=clip.in_90k, frame_90k=frame_90k)
    check_end(records[pair.base_pid], out_90k=clip.out_90k, frame_90k=frame_90k)
    for index in layers:
        check_bounds(by_index[index], stream_recs[by_index[index].crc_index], in_90k=clip.in_90k,
                     out_90k=clip.out_90k, frame_90k=frame_90k)

    # -- contenu hors de la playlist : audio et sous-titres coupés à IN et OUT -------------------------------
    starts = [min(int(quantized_ms(window["pts"]).min()) for window in _windows(crc[base_spec.crc_index]))]
    edits: list[TrackEdit] = []
    for index in retained:
        spec = by_index[index]
        if spec.kind != "audio":
            continue
        check_cancel()
        packets = crc[spec.crc_index]
        gaps, total = audio_gaps(packets, origin)
        if total and index in flac:
            # FLAC recollerait les échantillons de part et d'autre du trou : placement perdu.
            raise PassCheckError(f"{spec.name} : LPCM discontinu, conversion FLAC impossible sans déplacer le son "
                                 f"({name}) ; retirez la piste ou {BASE_ONLY}.")
        for instant, gap in gaps[:5]:
            note(f"Source discontinue : {spec.name}, trou de {gap / 90:.1f} ms à "
                 f"{(instant - clip.in_90k) / 90000:.3f} s.")
        if total > 5:
            note(f"Source discontinue : {spec.name}, {total} trous au total.")
        outside, first_kept = out_of_playlist(packets, origin, in_90k=clip.in_90k, out_90k=clip.out_90k)
        if first_kept is None:
            raise PassCheckError(f"{spec.name} : aucun son dans la playlist ({name}) ; retirez la piste ou {BASE_ONLY}.")
        if outside.size and index not in flac:  # LPCM : déjà coupé avant l'encodeur FLAC
            edits.append(TrackEdit(playlist_ranks[index] + 1, frozenset(outside.tolist())))
        starts.append(int(quantized_ms(np.array([first_kept - origin]))[0]))
    _check_flac_signatures(work_dir / "playlist.mkv", ffprobe, flac, playlist_ranks, probe.streams, cancelled, name)
    pgs_plans: dict[int, PgsPlan] = {}
    for index in pgs_indexes:
        spec = by_index[index]
        planned = plan_track(pgs_tracks[index], neutralized.by_pid(spec.pid), work_dir / f"pgs-{spec.pid:04x}.ref",
                             in_90k=clip.in_90k, out_90k=clip.out_90k, origin=origin, cancelled=cancelled)
        pgs_plans[index] = planned
        if planned.warning:
            note(f"{spec.name} : {planned.warning} ({name}).")
        if planned.first_ms is not None:
            starts.append(planned.first_ms)
    # Origine de l'artefact : premier contenu présenté ; l'avance de la passe est un nombre entier de ms.
    # Origine = départ de la lecture ``bluray:`` : chaque piste garde la place que l'utilisateur lui a vue. Un premier
    # contenu plus précoce (au plus une demi-image) l'avance, pour qu'aucun instant ne soit négatif.
    shift_ms = min(PASS_LEAD_90K // 90, *starts)
    if shift_ms < PASS_LEAD_90K // 90:
        note(f"Origine de la vidéo Dolby Vision avancée de {PASS_LEAD_90K // 90 - shift_ms} ms sur la lecture de la "
             f"playlist ({name}).")
    final_origin = origin + shift_ms * 90
    out_ms = int(quantized_ms(np.array([clip.out_90k - origin]))[0]) - shift_ms
    at_ms = max(0, int(quantized_ms(np.array([clip.in_90k - origin]))[0]) - shift_ms)
    leading = []
    for index, planned in pgs_plans.items():
        number = playlist_ranks[index] + 1
        leading += leading_blocks(planned, number, at_ms=at_ms, out_ms=out_ms)
        end = None if planned.open_rank in (None, -1) else (int(planned.open_rank or 0), out_ms * 1_000_000)
        if planned.drop or end is not None:
            edits.append(TrackEdit(number, planned.drop, end, at_ms * 1_000_000 if planned.leading else None))
    transform = track_transform(edits) if edits else None

    # -- assemblage et écriture confirmée -------------------------------------------------------------------
    written: dict[int, WrittenTrack] = {}
    for rank, index in enumerate(plan.playlist_streams):
        spec = by_index[index]
        if index in flac:
            continue
        expected_units: ExpectedUnits
        if spec.kind == "pgs":
            expected_units = ExpectedUnits.from_packets(crc[spec.crc_index], units=pgs_tracks[index].units,
                                                        untimed=pgs_tracks[index].orphans)
        else:
            csizes = stream_recs[spec.crc_index]["csize"] if spec.kind == "video" else None
            expected_units = ExpectedUnits.from_packets(crc[spec.crc_index], csizes=csizes)
        written[rank + 1] = WrittenTrack(spec.kind == "video", expected=expected_units, label=spec.name)
    enhancement_written = WrittenTrack(True, expected=ExpectedUnits.from_packets(
        crc[enhancement_spec.crc_index], csizes=stream_recs[enhancement_spec.crc_index]["csize"]),
        label=enhancement_spec.name)
    subtitles = {playlist_ranks[index] + 1: WrittenSubtitles(planned, by_index[index].name)
                 for index, planned in pgs_plans.items()}
    written_tracks = {entry.number: entry for entry in MatroskaReader(work_dir / "playlist.mkv").tracks()}
    for rank, index in enumerate(plan.playlist_streams):
        if kinds[index] in ("video", "audio") and index not in flac:
            check_default_duration(by_index[index].name, _default_duration_ns(written_tracks[rank + 1].raw_entry),
                                   crc[by_index[index].crc_index])

    def space(needed: int, what: str) -> None:
        require_space(work_dir, needed, what, cancelled=cancelled)

    verifiers: dict[int, FlacVerifier] = {}
    try:
        for index in sorted(flac):
            spec = by_index[index]
            reference = survey.lpcm[spec.pid]
            track = playlist_ranks[index] + 1
            assert reference.first_90k is not None  # au moins une unité dans la playlist (contrôlé plus haut)
            first = reference.first_90k - origin
            verifiers[track] = FlacVerifier(ffmpeg, written_tracks[track].codec_private, channels=reference.channels, rate=reference.rate,
                                            bits=reference.bits, first_90k=first, label=spec.name,
                                            cancelled=cancelled,
                                            default_ns=_default_duration_ns(written_tracks[track].raw_entry))
        p7 = assemble_p7(
            work_dir, playlist=work_dir / "playlist.mkv", enhancement=work_dir / "enhancement.mkv",
            width=pair.width, height=pair.height, frame_rate=pair.frame_rate, dovi_tool=dovi_tool,
            run=run, cancelled=cancelled, name=name, written=written, enhancement_written=enhancement_written,
            layer_bytes=sum(int(window["size"].astype(np.int64).sum()) for index in layers
                            for window in _windows(records[pids[index]])),
            transform=transform, leading=leading, shift_ms=shift_ms, keep_enhancement=keep_enhancement,
            keep_enhancement_hevc=keep_enhancement_hevc,
            require_space=space, collect={track: oracle.feed for track, oracle in subtitles.items()},
            observers={track: _flac_observer(verifier) for track, verifier in verifiers.items()},
            layers_only=layers_only,
            progress=None if progress is None else (
                lambda fraction: progress(LAYERS if layers_only else ASSEMBLY, fraction)))
        for index in sorted(flac):
            spec = by_index[index]
            decoded = verifiers.pop(playlist_ranks[index] + 1).finish()
            compare_lpcm(survey.lpcm[spec.pid], decoded, label=spec.name)
    except LpcmCheckError as exc:
        raise PassCheckError(f"Conversion LPCM → FLAC ({name}) : {exc} ; retirez la piste ou {BASE_ONLY}.") from exc
    except (MatroskaWriteCancelled, HevcStreamCancelled) as exc:
        raise TaskCancelledError() from exc
    except HevcPayloadAlignmentError as exc:
        raise PassCheckError(f"Flux P7 non aligné sur la couche de base ({name}) : {exc} ; {BASE_ONLY}.") from exc
    finally:
        for verifier in verifiers.values():
            verifier.abort()
    for rank, index in enumerate(plan.playlist_streams):
        if index in flac:
            continue
        spec = by_index[index]
        source_digest = survey.pids[spec.pid].digest(spec.group)
        check_written(spec, written[rank + 1], source_digest)
    check_written(enhancement_spec, enhancement_written, survey.pids[pair.enhancement_pid].digest())
    if not layers_only:
        for oracle in subtitles.values():
            oracle.check(shift_ms)
    for leftover in ("playlist.mkv", *(path.name for path in work_dir.glob("survey-*.bin")),
                     *(path.name for path in work_dir.glob("units-*.bin")),
                     *(path.name for path in work_dir.glob("pes-*.bin")), "pusi.bin", "nulls.bin",
                     *(path.name for path in crc_paths.values())):
        (work_dir / leftover).unlink(missing_ok=True)
    return PreparedPlaylist(
        path=p7, tracks={index: playlist_ranks[index] for index in retained},
        raw_base_track=1 if raw_base else None, signatures=signatures,
        readable=readable, origin_90k=final_origin, in_90k=clip.in_90k, out_90k=clip.out_90k,
        pgs_references={index: planned.reference for index, planned in pgs_plans.items()}, warnings=tuple(warnings),
        advance_ms=PASS_LEAD_90K // 90 - shift_ms,
        pgs_leading={index: list(planned.leading) for index, planned in pgs_plans.items()},
        base_hevc=p7 if layers_only else None,
        enhancement_hevc=work_dir / "enhancement.hevc" if layers_only or keep_enhancement_hevc else None)


def _flac_observer(verifier: FlacVerifier) -> Callable[[MatroskaBlock], None]:
    def observe(block: MatroskaBlock) -> None:
        verifier.feed(block.payload, block.timestamp_ns if block.timestamp_ns is not None
                      else block.timestamp_ms * 1_000_000)

    return observe


def eval_rate(rate: str) -> float:
    from fractions import Fraction

    return float(Fraction(rate))


def _check_pass_map(headers: dict[int, dict[str, str]], listed: dict[int, tuple[int, str]], plan: PassPlan,
                    streams: dict[int, ProbedStream], name: str) -> None:
    """Carte effective de la passe : sur son entrée, chaque index porte le PID et le codec sondés (description de
    l'entrée au journal), et chaque flux mappé les paramètres de la signature (en-tête ``framecrc``)."""
    for rank, index in enumerate(plan.survey_streams):
        if listed.get(index) != (streams[index].pid, streams[index].codec_name):
            raise PassCheckError(f"Index {index} : flux {listed.get(index)} sur l'entrée de la passe pour "
                                 f"{(streams[index].pid, streams[index].codec_name)} au sondage ({name}) ; {BASE_ONLY}.")
        found, raw = headers.get(rank, {}), streams[index].raw
        wanted = {"codec_id": streams[index].codec_name}
        if streams[index].codec_type == "audio":
            wanted.update(sample_rate=str(raw.get("sample_rate")), channel_layout_name=str(raw.get("channel_layout")))
        elif streams[index].codec_type == "video":
            wanted["dimensions"] = f"{raw.get('width')}x{raw.get('height')}"
        for key, value in wanted.items():
            if found.get(key) != value:
                raise PassCheckError(f"Index {index} : {key} {found.get(key)} dans la passe pour {value} au sondage "
                                     f"({name}) ; {BASE_ONLY}.")


def _windows(array: object) -> Iterator[np.ndarray]:
    for start in range(0, len(array), CHUNK):  # type: ignore[arg-type]
        yield np.asarray(array[start:start + CHUNK])  # type: ignore[index]


def _default_duration_ns(raw_entry: bytes) -> int | None:
    value = dict(payload_children(raw_entry)).get(b"\x23\xe3\x83")
    return int.from_bytes(value, "big") if value else None


def _check_flac_signatures(playlist: Path, ffprobe: str, flac: set[int], ranks: dict[int, int],
                           streams: dict[int, ProbedStream], cancelled: Callable[[], bool] | None, name: str) -> None:
    """D8 : piste FLAC de ``playlist.mkv`` de même fréquence, canaux, disposition et profondeur que le LPCM."""
    from core.runner import TaskCancelledError

    if not flac:
        return
    try:
        with cancel_event(cancelled) as event:
            result = run_probe([ffprobe, "-v", "error", "-show_streams", "-of", "json", str(playlist)], timeout=120,
                               cancel_event=event)
    except ProbeCancelledError as exc:
        raise TaskCancelledError() from exc
    listed = {stream.get("index"): stream for stream in json.loads(result.stdout or "{}").get("streams", [])}
    for index in flac:
        written = listed.get(ranks[index], {})
        source = streams[index].raw
        found = [(str(stream.get(key)) for key in ("sample_rate", "channels", "channel_layout"))
                 for stream in (written, source)]
        left, right = (*found[0], stream_bits(written)), (*found[1], stream_bits(source))
        if left != right:
            raise PassCheckError(f"Conversion LPCM → FLAC ({name}) : FLAC {left} pour {right} à la source (fréquence, "
                                 f"canaux, disposition, profondeur) ; retirez la piste ou {BASE_ONLY}.")


def _require_attributed_orphans(track: PgsTrack, neutralized: list, label: str) -> None:
    """Groupe orphelin admis seulement s'il suit, sans PES livré entre eux, un PCS que libbluray a neutralisé après
    une lecture (jeu coupé à ``OUT``) ; tout autre segment sans PCS est une perte inexpliquée."""
    cut = sorted(entry.spn for entry in neutralized if entry.side == "after" and entry.composition)
    for rank in track.orphans:
        first_spn = int(track.spns[track.units[rank][0]])
        before = [spn for spn in cut if spn < first_spn]
        if not before or np.any((track.spns > before[-1]) & (track.spns < first_spn)):
            raise PassCheckError(f"{label} : segments PGS sans PCS livrés hors d'un jeu coupé à OUT ; retirez la "
                                 f"piste ou {BASE_ONLY}.")


def _admitted_breaks(survey: StreamSurvey, neutralized: NeutralizationReport, pgs_pids: set[int], name: str
                     ) -> set[tuple[int, int, int]]:
    """Ruptures de continuité admises : sur un PID PGS, au premier paquet livré après le PCS d'un jeu que
    libbluray a neutralisé (jeu coupé à ``OUT``), le saut égal aux paquets neutralisés ; toute autre → refus."""
    admitted: set[tuple[int, int, int]] = set()
    for pid, found in survey.pids.items():
        if found.malformed:
            spn, defect = found.malformed[0]
            raise PassCheckError(f"Flux PID 0x{pid:04x} malformé au paquet {spn} ({defect}) ({name}) ; {BASE_ONLY}.")
        if found.transport_errors:
            raise PassCheckError(f"Erreur de transport sur le PID 0x{pid:04x} (paquet {found.transport_errors[0]}) "
                                 f"({name}) ; {BASE_ONLY}.")
        if found.breaks_overflow:
            raise PassCheckError(f"Pertes de transport innombrables sur le PID 0x{pid:04x} ({name}) ; {BASE_ONLY}.")
        if not found.breaks:
            continue
        positions = neutralized.payload_positions(pid)
        cuts = sorted(entry.spn for entry in neutralized.by_pid(pid) if entry.side == "after" and entry.composition)
        for spn, previous, expected, got in found.breaks:
            attributed = pid in pgs_pids and any(previous < cut < spn for cut in cuts)
            if not attributed or not explained_break(positions, previous, spn, expected, got):
                raise PassCheckError(f"Perte de transport sur le PID 0x{pid:04x} (paquet {spn}) ({name}) ; "
                                     f"{BASE_ONLY}.")
            admitted.add((pid, expected, got))
    return admitted


def _check_fingerprints(clip: EligibleClip, survey: StreamSurvey) -> None:
    """Tête et queue livrées = celles du ``.m2ts``, octets de PID exceptés pour les seuls paquets livrés en 0x1FFF
    (déjà justifiés par la relecture)."""
    size = clip.size_bytes
    with clip.m2ts.open("rb") as handle:
        head = handle.read(len(survey.head))
        handle.seek(max(0, size - len(survey.tail)))
        tail = handle.read(len(survey.tail))
    for label, delivered, original in (("tête", survey.head, head), ("queue", survey.tail, tail)):
        if len(delivered) != len(original):
            raise PassCheckError(f"Empreinte de {label} du clip lu différente du fichier ; {BASE_ONLY}.")
        left, right = (np.frombuffer(data, dtype=np.uint8).reshape(-1, M2TS_PACKET).copy()
                       for data in (delivered, original))
        nulls = (((left[:, 5].astype(np.int32) & 0x1F) << 8) | left[:, 6]) == NULL_PID
        for rows in (left, right):
            rows[nulls, 5] &= 0xE0
            rows[nulls, 6] = 0
        if not np.array_equal(left, right):
            raise PassCheckError(f"Empreinte de {label} du clip lu différente du fichier ; {BASE_ONLY}.")


def _check_diagnostics(passe: Diagnostics, reader: Diagnostics, plan: PassPlan, *,
                       admitted: set[tuple[int, int, int]], pgs_with_orphans: set[int], playlist_ranks: dict[int, int],
                       survey_ranks: dict[int, int], pass_pids: set[int], name: str,
                       note: Callable[[str], None]) -> None:
    """Règles des diagnostics, sur le décompte complet : correction temporelle → refus ; perte de transport sur un
    flux de la passe (ou non attribuée) → refus, sauf rupture de continuité attribuée à un jeu PGS coupé à ``OUT`` ;
    muxeur : horodatage absent du seul groupe orphelin de ce jeu admis, vidéo → refus, ailleurs WARN ; erreur → refus."""
    pass_indexes = set(plan.survey_streams)
    for diagnostics in (passe, reader):
        if (line := diagnostics.first("correction")) is not None:
            raise PassCheckError(f"Correction temporelle du démultiplexeur ({name}) : {line.strip()} ; {BASE_ONLY}.")
        for key, _count, examples in diagnostics.entries("transport"):
            # Perte sur un flux hors de la passe (flux écarté) : sans effet sur l'artefact.
            if key is None or key in pass_indexes:
                raise PassCheckError(f"Perte de transport ({name}) : {examples[0].strip()} ; {BASE_ONLY}.")
        if (line := diagnostics.first("error")) is not None:
            raise PassCheckError(f"Lecture unique en erreur ({name}) : {line.strip()} ; {BASE_ONLY}.")
    for key, _count, examples in passe.entries("continuity"):
        triple = tuple(key) if isinstance(key, tuple) else ()
        if len(triple) == 3 and triple[0] in pass_pids and triple not in admitted:
            raise PassCheckError(f"Perte de transport ({name}) : {examples[0].strip()} ; {BASE_ONLY}.")
    video_outputs = {(0, 0), (1, 0), (2, 0), (2, 1), *(((0, 1),) if plan.raw_base else ())}
    orphan_matroska = {playlist_ranks[index] for index in pgs_with_orphans}
    orphan_framecrc = {survey_ranks[index] for index in pgs_with_orphans}
    unset_allowed: set[str] = set()
    for key, _count, examples in passe.entries("muxer"):
        line = examples[0].strip()
        if isinstance(key, tuple) and key[0] == -1:
            target = (int(key[1]), int(key[2]))
            if target in video_outputs:
                raise PassCheckError(f"Avertissement du muxeur sur la vidéo ({name}) : {line} ; {BASE_ONLY}.")
            note(f"Muxeur ({name}) : {line}")
            continue
        named = tuple(key) if isinstance(key, tuple) else (None, None, None)
        muxer, address, stream = named[0], named[1], named[2]
        if "Timestamps are unset" in line and stream is not None and (
                (muxer == "matroska" and stream in orphan_matroska) or (muxer == "framecrc" and stream in
                                                                         orphan_framecrc)):
            unset_allowed.add(f"{muxer}@{address}")
            continue  # segments d'un jeu coupé à OUT, retirés de p7.mkv
        if "did not produce proper pts" in line and f"{muxer}@{address}" in unset_allowed:
            continue
        raise PassCheckError(f"Avertissement du muxeur non attribuable ({name}) : {line} ; {BASE_ONLY}.")


__all__ = ["InventoryStream", "PreparedPlaylist", "ReadableCodec", "inspect_playlist", "prepare_bluray_playlist"]
