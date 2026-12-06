"""``prepare_bluray_playlist`` : lecture unique d'une playlist Blu-ray d'un segment → ``p7.mkv`` (P7 + pistes).

Éligibilité, sondage adaptatif sur la tête livrée (E2), passe unique relayée (libbluray → passe + relevé
indépendant), confrontations (diagnostics, couverture, appariement, table EP, fin de lecture, bornes, neutralisations,
écriture confirmée), assemblage P7, oracle PGS sur ``p7.mkv``. Aucun appelant n'est basculé dans ce lot : le chemin
historique (``core/bluray_dovi.py``) reste celui du remux, de l'encodage, des aperçus et de l'extraction.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import shutil
from typing import Callable, Sequence

import numpy as np

from core.bluray_dovi import BluRayDolbyVision, clip_entry_points
from core.bluray_p7 import pgs
from core.bluray_p7.assemble import assemble_p7, pgs_drop_transform, pgs_end_transform, pgs_insert_transform
from core.bluray_p7.clip import EligibleClip, IneligiblePlaylist, M2TS_PACKET, BASE_ONLY, check_eligibility
from core.bluray_p7.confirm import (
    PassCheckError, StreamSpec, WrittenTrack, audio_gaps, check_bounds, check_coverage, check_end,
    check_entry_points, check_layer_pairing, check_written, parse_framecrc, pass_origin, pgs_units, quantized_ms,
    stream_records,
)
from core.bluray_p7.head import ProbedStream, probe_head, stream_groups
from core.bluray_p7.lpcm import FlacVerifier, LpcmCheckError, compare as compare_lpcm
from core.bluray_p7.neutralized import NeutralizationError, check_neutralized
from core.bluray_p7.passe import PassPlan, pass_command
from core.bluray_p7.relay import Diagnostics, RelayCancelled, reader_command, relay
from core.bluray_p7.space import estimate, require_space
from core.bluray_p7.survey import MAX_NULL_PACKETS, NULL_PID, WINDOW, StreamSurvey, iter_pes_payloads
from core.subprocess_utils import run_probe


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
    pgs_references: dict[int, Path]
    warnings: tuple[str, ...] = field(default_factory=tuple)


def _kind(stream: ProbedStream) -> str:
    if stream.codec_type == "video":
        return "video"
    if stream.codec_name == "hdmv_pgs_subtitle":
        return "pgs"
    if stream.codec_type == "subtitle":
        return "ig"
    return "audio"


def _index_map(clip: EligibleClip, ffprobe: str) -> dict[int, dict]:
    """Index démultiplexé → flux (PID, nature), d'après la table des programmes lue par ``bluray:``."""
    result = run_probe([
        ffprobe, "-v", "error", "-playlist", str(clip.playlist_id), "-probesize", "5000000",
        "-i", f"bluray:{clip.disc_root}", "-show_entries", "stream=index,id,codec_type,codec_name", "-of", "json",
    ], timeout=120)
    if result.returncode:
        raise IneligiblePlaylist(f"Playlist Blu-ray illisible par FFprobe ; {BASE_ONLY}.")
    return {stream["index"]: stream for stream in json.loads(result.stdout or "{}").get("streams", [])
            if isinstance(stream.get("index"), int)}


def _pid_of(stream: dict) -> int:
    try:
        return int(str(stream.get("id")), 0)
    except ValueError:
        return -1


def prepare_bluray_playlist(
    source: Path, pair: BluRayDolbyVision, work_dir: Path, *, retained: Sequence[int], raw_base: bool = False,
    expected_signatures: dict[int, tuple] | None = None, ffmpeg: str, ffprobe: str, dovi_tool: str,
    run: Callable[[list[str], str], object], cancelled: Callable[[], bool] | None = None,
    warn: Callable[[str], None] | None = None, keep_enhancement: bool = False,
) -> PreparedPlaylist:
    """Prépare ``work_dir/p7.mkv`` (``work_dir`` créé ici, supprimé en cas d'échec).

    ``retained`` : index démultiplexés des pistes retenues (ordre des pistes de l'artefact après la vidéo) ;
    ``raw_base`` : BL brute gardée en dernière piste (D6) ; ``expected_signatures`` : signatures relevées par
    l'inspection, confrontées à celles des octets livrés (index ↔ signature).
    """
    work_dir.mkdir()
    try:
        return _prepare(source, pair, work_dir, retained=tuple(retained), raw_base=raw_base,
                        expected=expected_signatures or {}, ffmpeg=ffmpeg, ffprobe=ffprobe, dovi_tool=dovi_tool,
                        run=run, cancelled=cancelled, warn=warn, keep_enhancement=keep_enhancement)
    except BaseException:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise


def _prepare(
    source: Path, pair: BluRayDolbyVision, work_dir: Path, *, retained: tuple[int, ...], raw_base: bool,
    expected: dict[int, tuple], ffmpeg: str, ffprobe: str, dovi_tool: str, run: Callable[[list[str], str], object],
    cancelled: Callable[[], bool] | None, warn: Callable[[str], None] | None, keep_enhancement: bool,
) -> PreparedPlaylist:
    from core.runner import TaskCancelledError
    from core.workflows.common.ffmpeg_runtime import matroska_output_args

    warnings: list[str] = []

    def note(message: str) -> None:
        warnings.append(message)
        if warn is not None:
            warn(message)

    name = source.name
    clip = check_eligibility(source, ffprobe=ffprobe)
    streams = _index_map(clip, ffprobe)
    if (_pid_of(streams.get(pair.base_index, {})) != pair.base_pid
            or _pid_of(streams.get(pair.enhancement_index, {})) != pair.enhancement_pid):
        raise PassCheckError(f"Dolby Vision Blu-ray : index des couches différents de l'inspection ({name}) ; "
                             f"{BASE_ONLY}.")
    needed = {pair.base_pid: "video", pair.enhancement_pid: "video"}
    for index in retained:
        listed = streams.get(index)
        if listed is None:
            raise PassCheckError(f"Piste {index} absente de la playlist Blu-ray ({name}).")
        needed[_pid_of(listed)] = "video" if listed.get("codec_type") == "video" else "other"
    probe = probe_head(clip, work_dir, ffmpeg=ffmpeg, ffprobe=ffprobe, needed=needed, cancelled=cancelled)
    signatures: dict[int, tuple] = {}
    flac: set[int] = set()
    readable: dict[int, ReadableCodec] = {}
    for index in (pair.base_index, pair.enhancement_index, *retained):
        probed = probe.streams.get(index)
        if probed is None or probed.pid != _pid_of(streams.get(index, {})):
            raise PassCheckError(f"Index {index} : flux différent entre l'inspection et les octets livrés ({name}) ; "
                                 f"{BASE_ONLY}.")
        stream = probed
        signatures[index] = stream.signature
        if index in expected and tuple(expected[index]) != stream.signature:
            raise PassCheckError(f"Index {index} : signature différente entre l'inspection et la passe ({name}) ; "
                                 f"{BASE_ONLY}.")
        if index in retained and (index in probe.late or not stream.characterized()):
            raise PassCheckError(
                f"Piste {index} ({stream.codec_name}) non caractérisée : départ trop tardif pour une passe unique "
                f"({name}) ; retirez la piste ou {BASE_ONLY}.")
        if stream.codec_name == "pcm_bluray":
            bits = int(stream.raw.get("bits_per_raw_sample") or 0)
            if bits not in (16, 24):
                raise PassCheckError(f"Piste {index} : LPCM {bits} bits non convertible sans perte ({name}) ; "
                                     "retirez la piste.")
            flac.add(index)
            readable[index] = ReadableCodec("flac", bits, int(stream.raw.get("channels") or 0), stream.signature)
    groups = stream_groups(probe.streams)
    kinds = {index: _kind(probe.streams[index]) for index in (pair.base_index, pair.enhancement_index, *retained)}
    pgs_indexes = [index for index in retained if kinds[index] == "pgs"]
    estimate_ = estimate(
        clip, base_pid=pair.base_pid, enhancement_pid=pair.enhancement_pid,
        retained_pids={probe.streams[index].pid for index in retained}, raw_base=raw_base,
        pgs_pids={probe.streams[index].pid for index in pgs_indexes}, keep_enhancement=keep_enhancement,
        cancelled=cancelled)
    require_space(work_dir, estimate_.peak, "préparation complète")

    # -- passe unique ---------------------------------------------------------------------------------------
    plan = PassPlan(pair.base_index, pair.enhancement_index, retained, raw_base, frozenset(flac),
                    probe.probesize, probe.analyzeduration_us)
    pid_groups: dict[int, dict[int, int]] = {}
    for index, (group, extensions) in groups.items():
        if extensions is not None and index in kinds:
            for extension in extensions:
                pid_groups.setdefault(probe.streams[index].pid, {})[extension] = group
    survey_pids = {probe.streams[index].pid: ("video" if kinds[index] == "video" else kinds[index])
                   for index in plan.survey_streams}
    survey = StreamSurvey(work_dir, survey_pids,
                          payload_pids={probe.streams[index].pid for index in pgs_indexes}, groups=pid_groups,
                          lpcm_pids={probe.streams[index].pid for index in flac})
    command = pass_command(ffmpeg, plan, work_dir, timestamp_args=matroska_output_args(ffmpeg, work_dir / "x.mkv"))
    try:
        result = relay(reader_command(ffmpeg, clip), command, survey, cancelled=cancelled)
    except RelayCancelled as exc:
        raise TaskCancelledError() from exc
    if result.reader_code or result.pass_code:
        tail = (result.passe.tail or result.reader.tail)
        raise PassCheckError(f"Lecture unique de la playlist Blu-ray en échec ({name}) : "
                             f"{tail[-1] if tail else 'code ' + str(result.pass_code or result.reader_code)}")
    if result.delivered_bytes != clip.size_bytes:
        raise PassCheckError(
            f"Lecture de la playlist incomplète ({name}) : {result.delivered_bytes} octets livrés pour "
            f"{clip.size_bytes} ; {BASE_ONLY}.")
    if survey.encrypted_units or survey.sync_losses:
        raise PassCheckError(f"Clip {clip.m2ts.name} chiffré ou désynchronisé pendant la lecture ; {BASE_ONLY}.")
    if survey.null_count > MAX_NULL_PACKETS:
        raise PassCheckError(f"Clip {clip.m2ts.name} riche en bourrage : neutralisations non vérifiables ; "
                             f"{BASE_ONLY}.")
    nulls = survey.null_positions()
    layers = {pair.base_pid, pair.enhancement_pid}
    records = {pid: survey.pids[pid].records() for pid in survey.pids}
    try:
        neutralized = check_neutralized(
            clip.m2ts, nulls, layers=layers,
            delivered_starts={pid: found["spn"].astype(np.int64) for pid, found in records.items()},
            in_90k=clip.in_90k, out_90k=clip.out_90k,
            keep_payload={probe.streams[index].pid for index in pgs_indexes}, cancelled=cancelled)
    except NeutralizationError as exc:
        raise PassCheckError(f"Lecture de la playlist ({name}) : {exc} ; {BASE_ONLY}.") from exc
    _check_fingerprints(clip, survey, nulls)
    incomplete = _incomplete_sets(neutralized, {probe.streams[index].pid for index in pgs_indexes})
    _check_diagnostics(result.passe, result.reader, probe.streams, plan, incomplete=incomplete, name=name, note=note)
    for pid, found in survey.pids.items():
        if found.continuity_errors and pid not in incomplete:
            raise PassCheckError(f"Perte de transport sur le PID 0x{pid:04x} (paquet {found.continuity_errors[0]}) "
                                 f"({name}).")
        if found.transport_errors:
            raise PassCheckError(f"Erreur de transport sur le PID 0x{pid:04x} ({name}).")

    # -- confrontations ------------------------------------------------------------------------------------
    crc = parse_framecrc(work_dir / "releve.crc")
    specs = [StreamSpec(rank, probe.streams[index].pid, groups[index][0], kinds[index], groups[index][1],
                        label=f"piste {index} ({probe.streams[index].codec_name})")
             for rank, index in enumerate(plan.survey_streams)]
    by_index = dict(zip(plan.survey_streams, specs))
    base_spec, enhancement_spec = by_index[pair.base_index], by_index[pair.enhancement_index]
    base_records = records[pair.base_pid]
    origin = pass_origin(base_records, crc.get(0, np.zeros(0)))
    frame_90k = 90000 / float(eval_rate(pair.frame_rate))
    stream_recs = {}
    for spec in specs:
        packets = crc.get(spec.crc_index)
        if packets is None:
            raise PassCheckError(f"{spec.name} absente du relevé de la passe ({name}).")
        stream_recs[spec.crc_index] = stream_records(records[spec.pid], spec)
        check_coverage(spec, stream_recs[spec.crc_index], packets, origin)
    check_layer_pairing(stream_recs[base_spec.crc_index], stream_recs[enhancement_spec.crc_index],
                        crc[base_spec.crc_index], crc[enhancement_spec.crc_index])
    check_entry_points(base_records, ((round(seconds * 90000), spn) for seconds, spn
                                      in clip_entry_points(clip.clpi, pair.base_pid)),
                       in_90k=clip.in_90k, frame_90k=frame_90k)
    check_end(base_records, out_90k=clip.out_90k, frame_90k=frame_90k)
    segment_types: dict[int, np.ndarray] = {}
    for index in pgs_indexes:
        spec = by_index[index]
        payloads = [payload for _spn, _pts, _dts, payload in iter_pes_payloads(work_dir / f"pes-{spec.pid:04x}.bin")]
        segment_types[index] = np.array([payload[0] if payload else -1 for payload in payloads], dtype=np.int16)
    for index in retained:
        spec = by_index[index]
        check_bounds(spec, stream_recs[spec.crc_index], in_90k=clip.in_90k, out_90k=clip.out_90k,
                     frame_90k=frame_90k, segment_types=segment_types.get(index))
        if spec.kind == "audio":
            gaps = audio_gaps(crc[spec.crc_index], origin)
            if gaps and index in flac:
                # FLAC recollerait les échantillons de part et d'autre du trou : placement perdu.
                raise PassCheckError(f"{spec.name} : LPCM discontinu, conversion FLAC impossible sans déplacer le son "
                                     f"({name}) ; retirez la piste.")
            for instant, gap in gaps[:5]:
                note(f"Source discontinue : {spec.name}, trou de {gap / 90:.1f} ms à {instant / 90000:.3f} s.")

    # -- assemblage et écriture confirmée -------------------------------------------------------------------
    playlist_tracks = {index: rank for rank, index in enumerate(plan.playlist_streams)}
    written = {rank + 1: WrittenTrack(kinds[index] == "video") for rank, index in enumerate(plan.playlist_streams)}
    enhancement_written = WrittenTrack(True)
    transforms = []
    expected_pgs: dict[int, list[pgs.Change]] = {}
    pgs_plans: dict[int, tuple[list[tuple[int, int]], set[int]]] = {}
    for index in pgs_indexes:
        spec = by_index[index]
        track = playlist_tracks[index] + 1
        units, orphans = pgs_units(segment_types[index])
        pgs_plans[index] = (units, orphans)
        pes_list = list(iter_pes_payloads(work_dir / f"pes-{spec.pid:04x}.bin"))
        if orphans:
            _require_attributed_orphans(units, orphans, pes_list, neutralized.by_pid(spec.pid), spec.name)
            transforms.append(pgs_drop_transform(track, orphans))
        reference = _pgs_reference(pes_list, neutralized.by_pid(spec.pid))
        try:
            chronology = pgs.chronology(reference, end=clip.out_90k, start=clip.in_90k)
            inherited = pgs.inherited_set(reference, clip.in_90k)
        except pgs.PgsDecodeError as exc:
            raise PassCheckError(f"{spec.name} : {exc} ; retirez la piste ({name}).") from exc
        if inherited is not None and inherited[0] < clip.in_90k:
            # Affichage hérité d'avant IN (PCS neutralisé) : jeu autonome réinséré à IN (troncature).
            transforms.append(pgs_insert_transform(track, at_relative_90k=clip.in_90k - origin,
                                                   segments=inherited[1]))
        expected_pgs[index] = [
            pgs.Change(int(quantized_ms(np.array([change.time - origin]))[0]), change.image, change.forced,
                       change.forced_flags)
            for change in chronology
        ]
        segments = [pgs.split_segments(payload) for _spn, _pts, _dts, payload in pes_list]
        complete = [unit for rank, unit in enumerate(units) if rank not in orphans]
        try:
            delivered = pgs.chronology(
                (int(crc[spec.crc_index]["pts"][first]) + origin,
                 [segment for rank in range(first, last + 1) for segment in segments[rank]])
                for first, last in complete)
        except pgs.PgsDecodeError as exc:
            raise PassCheckError(f"{spec.name} : sous-titres livrés non décodables ({exc})") from exc
        if delivered and not delivered[-1].empty:
            last_complete = max(rank for rank in range(len(units)) if rank not in orphans)
            transforms.append(pgs_end_transform(track, last_rank=last_complete,
                                                out_relative_90k=clip.out_90k - origin))
    transform = _chain(transforms) if transforms else None

    def space(needed: int, what: str) -> None:
        require_space(work_dir, needed, what)

    collected: dict[int, list] = {playlist_tracks[index] + 1: [] for index in pgs_indexes}
    verifiers = _flac_verifiers(work_dir / "playlist.mkv", ffmpeg, flac, playlist_tracks, survey, probe.streams)
    try:
        p7 = assemble_p7(
            work_dir, playlist=work_dir / "playlist.mkv", enhancement=work_dir / "enhancement.mkv",
            width=pair.width, height=pair.height, frame_rate=pair.frame_rate, ffmpeg=ffmpeg, dovi_tool=dovi_tool,
            run=run, cancelled=cancelled, name=name, written=written, enhancement_written=enhancement_written,
            transform=transform, keep_enhancement=keep_enhancement, require_space=space, collect=collected,
            observers={track: verifier.feed for track, verifier in verifiers.items()})
        for index in flac:
            track = playlist_tracks[index] + 1
            spec = by_index[index]
            decoded = verifiers.pop(track).finish()
            compare_lpcm(survey.lpcm[spec.pid], decoded, label=spec.name)
            first = int(quantized_ms(crc[spec.crc_index]["pts"][:1])[0])
            if not written[track].timestamps or written[track].timestamps[0] // 1_000_000 != first:
                raise PassCheckError(f"{spec.name} : FLAC placé ailleurs que le LPCM source ({name}).")
    except LpcmCheckError as exc:
        raise PassCheckError(f"Conversion LPCM → FLAC ({name}) : {exc} ; retirez la piste.") from exc
    finally:
        for verifier in verifiers.values():
            verifier.abort()
    for index, rank in playlist_tracks.items():
        if index in flac:
            continue  # contrôle décodé D8
        spec = by_index[index]
        written_units: list[tuple[int, int]] | None = None
        untimed: set[int] | None = None
        if spec.kind == "pgs":
            written_units, untimed = pgs_plans[index]
        check_written(spec, crc[spec.crc_index], written[rank + 1], survey.pids[spec.pid].digest(spec.group),
                      units=written_units, untimed=untimed)
    if raw_base:
        check_written(base_spec, crc[base_spec.crc_index], written[len(plan.playlist_streams)],
                      survey.pids[pair.base_pid].digest())
    check_written(enhancement_spec, crc[enhancement_spec.crc_index], enhancement_written,
                  survey.pids[pair.enhancement_pid].digest())
    _check_pgs_output(collected, {playlist_tracks[index] + 1: expected for index, expected in expected_pgs.items()},
                      name)
    for leftover in ("playlist.mkv", "releve.crc", *(path.name for path in work_dir.glob("survey-*.bin"))):
        (work_dir / leftover).unlink(missing_ok=True)
    return PreparedPlaylist(
        path=p7, tracks={index: rank for index, rank in playlist_tracks.items() if index in retained},
        raw_base_track=len(plan.playlist_streams) - 1 if raw_base else None, signatures=signatures,
        readable=readable, origin_90k=origin, in_90k=clip.in_90k, out_90k=clip.out_90k,
        pgs_references={index: work_dir / f"pes-{by_index[index].pid:04x}.bin" for index in pgs_indexes},
        warnings=tuple(warnings))


def _flac_verifiers(playlist: Path, ffmpeg: str, flac: set[int], tracks: dict[int, int], survey: StreamSurvey,
                    streams: dict[int, ProbedStream]) -> dict[int, FlacVerifier]:
    """Un décodeur FLAC par piste convertie (D8), nourri pendant la lecture au rang de ``playlist.mkv``."""
    if not flac:
        return {}
    from core.matroska.reader import MatroskaReader

    by_number = {track.number: track for track in MatroskaReader(playlist).tracks()}
    verifiers: dict[int, FlacVerifier] = {}
    try:
        for index in sorted(flac):
            track = tracks[index] + 1
            channels = int(streams[index].raw.get("channels") or 0)
            verifiers[track] = FlacVerifier(ffmpeg, by_number[track].codec_private, channels)
    except BaseException:
        for verifier in verifiers.values():
            verifier.abort()
        raise
    return verifiers


def eval_rate(rate: str) -> float:
    from fractions import Fraction

    return float(Fraction(rate))


def _chain(transforms: list) -> Callable:
    def apply(block):
        blocks = [block]
        for transform in transforms:
            blocks = [result for item in blocks for result in transform(item)]
        return blocks

    return apply


def _pgs_reference(payloads: list[tuple[int, int, int, bytes]], neutralized: list) -> list[tuple[int, list[bytes]]]:
    """Jeux d'affichage de la référence PGS : PES livrés et PES neutralisés avant ``IN`` (état hérité), datés au PTS
    source, dans l'ordre du clip. Les groupes orphelins (jeu dont libbluray a neutralisé le PCS à ``OUT``) sont
    écartés : ils ne changent pas l'affichage."""
    from core.bluray_p7.survey import parse_pes_header

    stamped: list[tuple[int, int, bytes]] = []
    for entry in neutralized:
        if entry.side != "before":
            continue
        _pts, _dts, length, _extension, defect = parse_pes_header(bytes(entry.data))
        if defect:
            raise PassCheckError("PES PGS neutralisé illisible")
        stamped.append((entry.spn, entry.pts, bytes(entry.data[length:])))
    stamped.extend((spn, pts, payload) for spn, pts, _dts, payload in payloads)
    stamped.sort(key=lambda item: item[0])
    segments = [(pts, segment) for _spn, pts, payload in stamped for segment in pgs.split_segments(payload)]
    sets: list[tuple[int, list[bytes]]] = []
    current: list[bytes] | None = None
    time = 0
    for stamp, segment in segments:
        if segment[0] == pgs.PCS:
            if current is not None:
                raise PassCheckError("Référence PGS non décodable : jeu d'affichage sans END")
            current, time = [segment], stamp
        elif current is None:
            continue  # segment orphelin : contrôlé par _require_attributed_orphans
        else:
            current.append(segment)
            if segment[0] == pgs.END:
                sets.append((time, current))
                current = None
    return sets


def _require_attributed_orphans(units: list[tuple[int, int]], orphans: set[int],
                                payloads: list[tuple[int, int, int, bytes]], neutralized: list, label: str) -> None:
    """Groupes orphelins admis seulement s'ils suivent un PCS que libbluray a neutralisé après ``OUT`` (jeu incomplet
    à la borne) et terminent la piste ; tout autre segment sans PCS est une perte inexpliquée."""
    from core.bluray_p7.survey import parse_pes_header

    cut = [entry.spn for entry in neutralized if entry.side == "after" and entry.data
           and bytes(entry.data)[parse_pes_header(bytes(entry.data))[2]:][:1] == bytes([pgs.PCS])]
    complete = [rank for rank in range(len(units)) if rank not in orphans]
    for rank in orphans:
        first_spn = payloads[units[rank][0]][0]
        if not cut or first_spn < min(cut) or (complete and max(complete) > rank):
            raise PassCheckError(f"{label} : segments PGS sans PCS livrés hors d'un jeu coupé à OUT ; retirez la piste.")


def _incomplete_sets(neutralized, pgs_pids: set[int]) -> set[int]:
    """PID PGS dont libbluray a neutralisé le PCS d'un jeu à une borne (segments suivants livrés sans lui)."""
    found = set()
    for entry in neutralized.pes:
        if entry.pid in pgs_pids and entry.side == "after":
            found.add(entry.pid)
    return found


def _check_fingerprints(clip: EligibleClip, survey: StreamSurvey, nulls: np.ndarray) -> None:
    """Tête et queue livrées = celles du ``.m2ts``, octets de PID exceptés pour les seuls paquets livrés en 0x1FFF
    (déjà justifiés par la relecture)."""
    size = clip.size_bytes
    with clip.m2ts.open("rb") as handle:
        head = handle.read(len(survey.head))
        handle.seek(max(0, size - len(survey.tail)))
        tail = handle.read(len(survey.tail))
    for label, delivered, original, start in (("tête", survey.head, head, 0),
                                              ("queue", survey.tail, tail, size - len(survey.tail))):
        if len(delivered) != len(original):
            raise PassCheckError(f"Empreinte de {label} du clip lu différente du fichier")
        left = bytearray(delivered)
        right = bytearray(original)
        first = start // M2TS_PACKET
        last = (start + len(delivered)) // M2TS_PACKET
        for spn in nulls[(nulls >= first) & (nulls < last)].tolist():
            offset = (int(spn) - first) * M2TS_PACKET
            for buffer in (left, right):
                buffer[offset + 5] &= 0xE0
                buffer[offset + 6] = 0
        if left != right:
            raise PassCheckError(f"Empreinte de {label} du clip lu différente du fichier ; {BASE_ONLY}.")


def _check_diagnostics(passe: Diagnostics, reader: Diagnostics, streams: dict[int, ProbedStream], plan: PassPlan,
                       *, incomplete: set[int], name: str, note: Callable[[str], None]) -> None:
    """Règles des diagnostics : correction temporelle → refus ; perte de transport sur un flux de la passe → refus
    (seule exception : jeu PGS incomplet aux bornes) ; muxeur sur la vidéo → refus, ailleurs WARN."""
    pass_indexes = set(plan.survey_streams)
    pass_pids = {streams[index].pid for index in pass_indexes}
    for pid, line in passe.corrections + reader.corrections:
        if pid is None or pid in pass_pids:
            raise PassCheckError(f"Correction temporelle du démultiplexeur ({name}) : {line.strip()} ; {BASE_ONLY}.")
    for pid, line in passe.continuity:
        if pid in pass_pids and pid not in incomplete:
            raise PassCheckError(f"Perte de transport ({name}) : {line.strip()} ; {BASE_ONLY}.")
    for index, line in passe.transport:
        if index is None or index in pass_indexes:
            if index is not None and streams[index].pid in incomplete:
                continue
            raise PassCheckError(f"Perte de transport ({name}) : {line.strip()} ; {BASE_ONLY}.")
    video_outputs = {(0, 0), (1, 0), *(((0, len(plan.playlist_streams) - 1),) if plan.raw_base else ())}
    # Jeu PGS incomplet aux bornes : le muxeur signale l'horodatage absent du groupe orphelin (bloc retiré ensuite).
    orphan_outputs = {rank for rank, index in enumerate(plan.playlist_streams)
                      if index in streams and streams[index].pid in incomplete}
    unset_allowed = False
    for target, line in passe.muxer:
        if target is not None and target[0] == -1 and target[1] in orphan_outputs:
            unset_allowed = True
            note(f"Muxeur ({name}) : {line.strip()} (jeu PGS incomplet à OUT, retiré)")
            continue
        if target is None and unset_allowed and "did not produce proper pts" in line:
            continue
        if target is None or target in video_outputs or target[0] in (2, -1):
            raise PassCheckError(f"Avertissement du muxeur sur la vidéo ({name}) : {line.strip()}.")
        note(f"Muxeur ({name}) : {line.strip()}")
    if passe.errors or reader.errors:
        raise PassCheckError(f"Lecture unique en erreur ({name}) : {(passe.errors + reader.errors)[0].strip()}.")


def _check_pgs_output(blocks: dict[int, list], expected: dict[int, list[pgs.Change]], name: str) -> None:
    """Oracle PGS sur ``p7.mkv`` (blocs gardés pendant sa relecture) : chronologie décodée de chaque piste =
    chronologie attendue, à la ms."""
    for track, wanted in expected.items():
        try:
            sets = [((b.timestamp_ns if b.timestamp_ns is not None else b.timestamp_ms * 1_000_000) // 1_000_000,
                     pgs.split_segments(b.payload)) for b in blocks[track]]
            durations = [None if b.duration_ns is None else b.duration_ns // 1_000_000 for b in blocks[track]]
            pgs.compare(wanted, pgs.chronology(sets, durations=durations), label=f"p7.mkv, piste {track}")
        except pgs.PgsDecodeError as exc:
            raise PassCheckError(f"Sous-titres PGS de p7.mkv ({name}) : {exc}") from exc


__all__ = ["PreparedPlaylist", "ReadableCodec", "prepare_bluray_playlist", "NULL_PID", "WINDOW"]
