"""Lecture unique d'une playlist Blu-ray Dolby Vision P7 (lot A1) : chemin de production et contrats FFmpeg.

Titre réel requis pour la préparation complète (``MUXIVEO_TEST_BLURAY_P7_PLAYLIST`` : `.mpls` d'un seul PlayItem
couvrant son clip, BL + EL Dolby Vision, durée ≥ 180 s pour s'ouvrir par ``bluray:``) : lu intégralement, jamais
coupé par ``-t``. Les contrats FFmpeg (LPCM → FLAC, regroupement PGS du muxeur) tournent sur médias synthétiques.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from core.bluray_p7.confirm import pgs_units
from core.bluray_p7.lpcm import FlacVerifier, LpcmCheckError, compare, lpcm_select, stream_bits
from core.bluray_p7.survey import WINDOW, StreamSurvey, annexb_nals, iter_pes_payloads
from core.matroska.reader import MatroskaReader
from core.workflows.common.ffmpeg_runtime import matroska_output_args
from tests import _bluray_ts as ts

PLAYLIST = os.environ.get("MUXIVEO_TEST_BLURAY_P7_PLAYLIST")
pytestmark = pytest.mark.skipif(not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
                                reason="FFmpeg et ffprobe requis")


def _feed(survey: StreamSurvey, data: bytes) -> None:
    for offset in range(0, len(data), WINDOW):
        window = data[offset:offset + WINDOW]
        survey.feed(window[:len(window) - len(window) % 192])
    survey.close()


@pytest.mark.parametrize("layout, channels", [("stereo", 2), ("5.1(side)", 6), ("7.1", 8)])
@pytest.mark.parametrize("sample_format", ["s16", "s32"])
def test_lpcm_flac_conversion_is_bit_exact_against_the_independent_reference(tmp_path, layout, channels,
                                                                            sample_format):
    source = tmp_path / "lpcm.m2ts"
    pan = "|".join(f"c{i}={0.1 * (i + 1):.1f}*c0" for i in range(channels))
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anoisesrc=d=1:c=pink:r=48000:a=0.5",
                    "-af", f"aformat=channel_layouts=mono,pan={layout}|{pan}", "-c:a", "pcm_bluray",
                    "-sample_fmt", sample_format, "-streamid", "0:0x1100", "-f", "mpegts", "-mpegts_m2ts_mode", "1",
                    str(source)], check=True, timeout=120)
    survey = StreamSurvey(tmp_path, {0x1100: "audio"}, lpcm_pids={0x1100})
    _feed(survey, source.read_bytes())
    converted = tmp_path / "flac.mkv"
    # Repère Matroska à 1 ms, comme toute écriture de Muxiveo (FFmpeg master choisit 10 µs par défaut).
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(source), "-map", "0:a", "-c:a", "flac",
                    *matroska_output_args("ffmpeg", converted), str(converted)], check=True, timeout=120)
    reader = MatroskaReader(converted)
    reference = survey.lpcm[0x1100]
    blocks = list(reader.blocks())
    # Positions : premier bloc FLAC à l'origine du fichier converti, chaque bloc suivant au compte d'échantillons.
    first_90k = blocks[0].timestamp_ms * 90
    verifier = FlacVerifier("ffmpeg", reader.tracks()[0].codec_private, channels=reference.channels,
                            rate=reference.rate, bits=reference.bits, first_90k=first_90k, label=layout)
    for block in blocks:
        verifier.feed(block.payload, block.timestamp_ms * 1_000_000)
    compare(reference, verifier.finish(), label=layout)
    # Disposition, fréquence, profondeur : celles de la source, lues par FFprobe sur les deux fichiers.
    probed = [json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-select_streams", "a:0", "-of", "json", str(path)],
        check=True, capture_output=True, text=True, timeout=60).stdout)["streams"][0] for path in (source, converted)]
    for key in ("sample_rate", "channels", "channel_layout"):
        assert str(probed[0].get(key)) == str(probed[1].get(key)), key
    assert stream_bits(probed[0]) == stream_bits(probed[1]) == (16 if sample_format == "s16" else 24)
    # Un bloc FLAC en moins : échantillons manquants, refus ; un bloc déplacé : position refusée.
    shortened = FlacVerifier("ffmpeg", reader.tracks()[0].codec_private, channels=reference.channels,
                             rate=reference.rate, bits=reference.bits, first_90k=first_90k, label=layout)
    for block in blocks[:-1]:
        shortened.feed(block.payload, block.timestamp_ms * 1_000_000)
    with pytest.raises(LpcmCheckError):
        compare(reference, shortened.finish(), label=layout)
    moved = FlacVerifier("ffmpeg", reader.tracks()[0].codec_private, channels=reference.channels,
                         rate=reference.rate, bits=reference.bits, first_90k=first_90k, label=layout)
    for rank, block in enumerate(blocks):
        moved.feed(block.payload, (block.timestamp_ms + (40 if rank == 2 else 0)) * 1_000_000)
    with pytest.raises(LpcmCheckError, match="attendu"):
        moved.finish()


@pytest.mark.parametrize("early, late", [(0, 0), (1, 0), (0, 1), (-1, -1), (1, 1), (200, 449)])
def test_lpcm_is_cut_to_the_playlist_before_the_flac_encoder(tmp_path, early, late):
    """PES LPCM avant IN, à OUT et après : absents du FLAC, positions et échantillons exacts, même quand une borne
    tombe à un tick d'un début de PES."""
    source, converted = tmp_path / "lpcm.m2ts", tmp_path / "flac.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anoisesrc=d=1:c=pink:r=48000:a=0.5", "-ac", "2",
                    "-c:a", "pcm_bluray", "-sample_fmt", "s16", "-streamid", "0:0x1100", "-f", "mpegts",
                    "-mpegts_m2ts_mode", "1", str(source)], check=True, timeout=120)
    survey = StreamSurvey(tmp_path, {0x1100: "audio"})
    _feed(survey, source.read_bytes())
    stamps = survey.pids[0x1100].records()["pts"].tolist()
    start, end = stamps[3] + early, stamps[-2] + late
    kept = [stamp for stamp in stamps if start <= stamp < end]
    (tmp_path / "cut").mkdir()
    survey = StreamSurvey(tmp_path / "cut", {0x1100: "audio"}, lpcm_pids={0x1100}, lpcm_bounds=(start, end))
    _feed(survey, source.read_bytes())
    reference, origin = survey.lpcm[0x1100], stamps[0] - 5_400_000
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-copyts", "-itsoffset", f"{-origin / 90000:.6f}", "-i", str(source),
                    "-map", "0:a", "-c:a", "flac", "-filter:0", lpcm_select(48000, stamps[0] - origin, start - origin, end - origin),
                    "-avoid_negative_ts", "disabled", *matroska_output_args("ffmpeg", converted), str(converted)],
                   check=True, timeout=120)
    reader = MatroskaReader(converted)
    verifier = FlacVerifier("ffmpeg", reader.tracks()[0].codec_private, channels=2, rate=48000, bits=16,
                            first_90k=reference.first_90k - origin)
    for block in reader.blocks():
        verifier.feed(block.payload, block.timestamp_ns)
    compare(reference, verifier.finish(), label="coupé")
    assert reference.first_90k == kept[0] and reference.samples == 240 * len(kept)


def test_muxer_writes_pgs_orphan_segments_as_their_own_block_on_their_track(tmp_path):
    """Contrat de ``pgs_frame_merge`` posé par la passe : un jeu dont le PCS a disparu (neutralisé à OUT) devient un
    bloc à part **de sa piste**, que :func:`pgs_units` compte comme groupe orphelin à retirer ; les autres flux ne
    reçoivent rien (inséré par le seul muxeur, ce bloc partirait sur le flux 0) et aucun paquet n'est dit corrompu."""
    complete = [ts.subtitle(1), ts.erase(), ts.subtitle(2)]
    cut = [ts.subtitle(1), ts.erase(), ts.subtitle(2)[1:]]  # dernier jeu privé de son PCS

    def stream(pid: int, sets: list) -> list:
        return ts.stream(pid, [ts.pes(segment, pts=90_000 * (rank + 1)) for rank, group in enumerate(sets)
                               for segment in group])

    source = tmp_path / "pgs.m2ts"
    source.write_bytes(ts.join(ts.program_tables([(0x1200, 0x90), (0x1201, 0x90)])
                               + stream(0x1200, complete) + stream(0x1201, cut)))
    survey = StreamSurvey(tmp_path, {0x1201: "pgs"}, payload_pids={0x1201})
    _feed(survey, source.read_bytes())
    kinds = np.array([payload[0] for _spn, _pts, _dts, payload in iter_pes_payloads(tmp_path / "pes-1201.bin")])
    units, orphans = pgs_units(kinds)
    output, crc = tmp_path / "pgs.mkv", tmp_path / "pgs.crc"
    log = subprocess.run(["ffmpeg", "-loglevel", "level+debug", "-y", "-f", "mpegts", "-i", str(source), "-map", "0:0",
                          "-map", "0:1", "-c", "copy", "-bsf:0", "pgs_frame_merge", "-bsf:1", "pgs_frame_merge",
                          str(output), "-map", "0:0", "-map", "0:1", "-c", "copy", "-f", "framecrc", str(crc)],
                         check=True, capture_output=True, text=True, timeout=120).stderr
    blocks: dict[int, list] = {1: [], 2: []}
    for block in MatroskaReader(output).blocks():
        blocks[block.track_number].append(block)
    assert len(blocks[1]) == 3 and len(blocks[2]) == len(units) == 3 and orphans == {2}
    assert all(block.payload[0] == 0x16 for block in blocks[1]) and blocks[2][2].payload[0] == 0x17
    assert "Packet corrupt" not in log and "F=0x2" not in crc.read_text()


@pytest.mark.skipif(not PLAYLIST, reason="MUXIVEO_TEST_BLURAY_P7_PLAYLIST absent")
def test_real_playlist_prepares_a_verified_p7_artifact(tmp_path):
    from core.bluray_dovi import detect_bluray_dolby_vision
    from core.bluray_p7.prepare import inspect_playlist, prepare_bluray_playlist
    from core.dovi_profile_detector import DoviProfileDetector

    playlist = Path(str(PLAYLIST))
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-playlist", str(int(playlist.stem)), "-i",
         f"bluray:{playlist.parents[2]}", "-show_streams", "-of", "json"],
        check=True, capture_output=True, text=True, timeout=300).stdout)["streams"]
    pair = detect_bluray_dolby_vision(playlist, probe, DoviProfileDetector(), ffprobe="ffprobe")
    assert pair is not None
    # Une piste de chaque codec audio du disque et un PGS ; BL brute en seconde piste (D6).
    first_of: dict[str, int] = {}
    for stream in probe:
        if stream.get("codec_type") in ("audio", "subtitle"):
            first_of.setdefault(str(stream.get("codec_name")), stream["index"])
    retained = list(first_of.values())

    def run(command: list[str], _label: str) -> None:
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, timeout=3600)

    inventory = inspect_playlist(playlist, tmp_path / "inventory", ffmpeg="ffmpeg", ffprobe="ffprobe")
    signatures = {index: entry.signature for index, entry in inventory.items()}
    prepared = prepare_bluray_playlist(playlist, pair, tmp_path / "p7", retained=retained, ffmpeg="ffmpeg",
                                       ffprobe="ffprobe", dovi_tool="dovi_tool", run=run,
                                       expected_signatures=signatures, raw_base=True)
    streams = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=index,start_time:stream_side_data=dv_profile,"
         "el_present_flag", "-of", "json", str(prepared.path)],
        check=True, capture_output=True, text=True, timeout=120).stdout)["streams"]
    assert len(streams) == 2 + len(retained) and prepared.raw_base_track == 1
    assert "side_data_list" not in streams[1] or not any(
        "dv_profile" in item for item in streams[1]["side_data_list"])  # BL brute : aucun record Dolby Vision
    record = streams[0]["side_data_list"][0]
    assert (record["dv_profile"], record["el_present_flag"]) == (7, 1)
    assert sorted(prepared.tracks) == sorted(retained)
    assert sorted(path.name for path in prepared.path.parent.iterdir()) == sorted(
        ["p7.mkv", *(path.name for path in prepared.pgs_references.values())])


_FILTER = r'''
import subprocess, sys
mode, command = sys.argv[1], sys.argv[2:]
reader = subprocess.Popen(command, stdout=subprocess.PIPE)
out = sys.stdout.buffer
done = 0
state = {"armed": None, "count": 0, "cut": False}
def pid(packet):
    return ((packet[5] & 0x1F) << 8) | packet[6]
def wipe(packet):
    packet[5] |= 0x1F
    packet[6] = 0xFF
while chunk := reader.stdout.read(192 * 32 * 64):
    data = bytearray(chunk)
    for offset in range(0, len(data) - len(data) % 192, 192):
        packet = data[offset:offset + 192]
        value = pid(packet)
        position = done + offset
        if mode == "first_gop" and value == 0x1011 and position < 4 << 20:
            wipe(packet)
        elif mode == "bl_run" and value == 0x1011 and position > 64 << 20 and state["count"] < 16:
            if not packet[5] & 0x40 or state["count"]:
                wipe(packet)
                state["count"] += 1
        elif mode in ("audio_pes", "pgs_pes") and position > 64 << 20 and not state["cut"]:
            target = 0x1100 if mode == "audio_pes" else 0x12A0
            if value == target:
                if packet[5] & 0x40:
                    if state["armed"]:
                        state["cut"] = True
                    else:
                        state["armed"] = True
                if state["armed"] and not state["cut"]:
                    wipe(packet)
        data[offset:offset + 192] = packet
    if mode == "truncate" and done > 256 << 20:
        reader.kill()
        sys.exit(0)
    out.write(bytes(data))
    done += len(data)
sys.exit(reader.wait())
'''


@pytest.mark.skipif(not PLAYLIST, reason="MUXIVEO_TEST_BLURAY_P7_PLAYLIST absent")
@pytest.mark.parametrize("mode, message", [
    ("first_gop", "couche vidéo"),  # premier GOP BL remplacé à taille constante
    ("bl_run", "couche vidéo"),  # 16 paquets BL au milieu : continuité, EP et rangs intacts
    ("truncate", "incomplète"),  # lecteur arrêté en cours, code 0
    ("audio_pes", "libbluray le lit"),  # PES audio dans IN–OUT neutralisé
    ("pgs_pes", "hors du filtre"),  # PID PGS que libbluray ne filtre pas
])
def test_real_playlist_defects_are_refused_by_the_production_path(tmp_path, monkeypatch, mode, message):
    import sys

    from core.bluray_dovi import detect_bluray_dolby_vision
    from core.bluray_p7 import prepare as prepare_module
    from core.bluray_p7.confirm import PassCheckError
    from core.dovi_profile_detector import DoviProfileDetector

    playlist = Path(str(PLAYLIST))
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-playlist", str(int(playlist.stem)), "-i",
         f"bluray:{playlist.parents[2]}", "-show_streams", "-of", "json"],
        check=True, capture_output=True, text=True, timeout=300).stdout)["streams"]
    pair = detect_bluray_dolby_vision(playlist, probe, DoviProfileDetector(), ffprobe="ffprobe")
    assert pair is not None
    wanted = {0x1100, 0x12A0}
    retained = [stream["index"] for stream in probe if int(str(stream.get("id")), 0) in wanted][:2]
    inventory = prepare_module.inspect_playlist(playlist, tmp_path / "inventory", ffmpeg="ffmpeg", ffprobe="ffprobe")
    script = tmp_path / "filter.py"
    script.write_text(_FILTER)
    original = prepare_module.reader_command
    monkeypatch.setattr(prepare_module, "reader_command",
                        lambda ffmpeg, clip: [sys.executable, str(script), mode, *original(ffmpeg, clip)])
    with pytest.raises(PassCheckError, match=message):
        prepare_module.prepare_bluray_playlist(
            playlist, pair, tmp_path / "p7", retained=retained, ffmpeg="ffmpeg", ffprobe="ffprobe",
            dovi_tool="dovi_tool", run=lambda command, _label: subprocess.run(command, check=True, timeout=3600),
            expected_signatures={index: entry.signature for index, entry in inventory.items()})
    assert not (tmp_path / "p7").exists()


@pytest.mark.skipif(not PLAYLIST, reason="MUXIVEO_TEST_BLURAY_P7_PLAYLIST absent")
def test_real_pgs_sets_cut_by_libbluray_at_both_bounds(tmp_path, monkeypatch):
    """Vrai libbluray, passe complète, mêmes coupes sur des pistes qu'il filtre (0x1200…) et qu'il livre entières
    (0x12A0… des UHD) : effacement à OUT → retiré, sous-titre terminé à OUT ; sous-titre commencé avant IN → présent
    dès l'origine, octets inchangés. Contre-épreuve : rupture sur un autre jeu d'un PID filtré → refus."""
    import sys

    from core.bluray_dovi import detect_bluray_dolby_vision
    from core.bluray_p7 import pgs
    from core.bluray_p7 import prepare as prepare_module
    from core.bluray_p7.clip import parse_single_play_item
    from core.bluray_p7.confirm import PassCheckError
    from core.dovi_profile_detector import DoviProfileDetector
    from tests.integration._bluray_edit import edited_title

    item = parse_single_play_item(Path(str(PLAYLIST)).read_bytes())
    playlist = edited_title(Path(str(PLAYLIST)), tmp_path / "disc", cut_at_out={0x12A0: 0x1200, 0x12A1: 0x12A1},
                            before_in={0x12A2: 0x1202, 0x12A3: 0x12A3}, in_90k=item.in_ticks * 2, out_90k=item.out_ticks * 2)
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-playlist", str(int(playlist.stem)), "-i", f"bluray:{playlist.parents[2]}",
         "-show_streams", "-of", "json"], check=True, capture_output=True, text=True, timeout=300).stdout)["streams"]
    pair = detect_bluray_dolby_vision(playlist, probe, DoviProfileDetector(), ffprobe="ffprobe")
    assert pair is not None
    by_pid = {int(str(stream.get("id")), 0): stream["index"] for stream in probe}
    ending, opening = [by_pid[0x1200], by_pid[0x12A1]], [by_pid[0x1202], by_pid[0x12A3]]
    inventory = prepare_module.inspect_playlist(playlist, tmp_path / "inventory", ffmpeg="ffmpeg", ffprobe="ffprobe")
    warnings: list[str] = []

    def prepare(folder: str):
        return prepare_module.prepare_bluray_playlist(
            playlist, pair, tmp_path / folder, retained=[by_pid[0x1100], *ending, *opening], ffmpeg="ffmpeg",
            ffprobe="ffprobe", dovi_tool="dovi_tool", warn=warnings.append,
            run=lambda command, _label: subprocess.run(command, check=True, stdout=subprocess.DEVNULL, timeout=3600),
            expected_signatures={index: entry.signature for index, entry in inventory.items()})

    prepared = prepare("p7")
    out_ms = int((prepared.out_90k - prepared.origin_90k) / 90 + 0.5)
    blocks: dict[int, list] = {prepared.tracks[index] + 1: [] for index in ending + opening}
    for block in MatroskaReader(prepared.path).blocks():
        if block.track_number in blocks:
            blocks[block.track_number].append(block)
    assert all(block.payload[0] == 0x16 for found in blocks.values() for block in found)  # aucun groupe orphelin
    for index in ending:
        last = blocks[prepared.tracks[index] + 1][-1]
        assert last.timestamp_ms + last.duration_ms == out_ms
    for index in opening:
        found = blocks[prepared.tracks[index] + 1]
        source = [payload for _spn, _pts, _dts, payload in iter_pes_payloads(prepared.pgs_references[index])]
        first_set = source[:[payload[0] for payload in source].index(0x80) + 1]
        assert found[0].timestamp_ms == 0 and found[0].payload == b"".join(first_set)
        shown = pgs.chronology([(block.timestamp_ms, pgs.split_segments(block.payload)) for block in found])
        assert not shown[0].empty and shown[0].time == 0 and shown[1].empty
    assert not warnings  # coupes ordinaires : rien à signaler

    script = tmp_path / "filter.py"
    script.write_text(_FILTER.replace("0x12A0", "0x1200"))
    original = prepare_module.reader_command
    monkeypatch.setattr(prepare_module, "reader_command",
                        lambda ffmpeg, clip: [sys.executable, str(script), "pgs_pes", *original(ffmpeg, clip)])
    with pytest.raises(PassCheckError, match="libbluray le lit"):
        prepare("refused")


@pytest.mark.parametrize("variable, selections", [
    ("MUXIVEO_TEST_BLURAY_TRUEHD_CLIP", (["truehd"], ["ac3"], ["truehd", "ac3", "dts"])),
    ("MUXIVEO_TEST_BLURAY_EAC3_CLIP", (["eac3"],)),
])
def test_real_audio_streams_are_covered_and_confirmed(tmp_path, variable, selections):
    """Tête d'un clip réel (``.m2ts``) : TrueHD découpé en unités d'accès, seul ou avec l'AC-3 du même PID, DTS-HD et
    Dolby Digital Plus 7.1 (cœur et extension regroupés) : couverts par le relevé et écrits à l'identique."""
    from core.bluray_p7.confirm import ExpectedUnits, StreamSpec, WrittenTrack, check_coverage, check_written, \
        parse_framecrc, stream_records
    from core.bluray_p7.head import ProbedStream, pid_groups, stream_groups

    if not os.environ.get(variable):
        pytest.skip(f"{variable} absent")
    clip = Path(os.environ[variable])
    with clip.open("rb") as handle:
        rows = np.frombuffer(bytearray(handle.read(192 * 32 * 12000)), dtype=np.uint8).reshape(-1, 192)
    pid = ((rows[:, 5].astype(np.int32) & 0x1F) << 8) | rows[:, 6]
    for value in np.unique(pid[(pid >= 0x1011) & (pid < 0x1FFF)]).tolist():
        # Dernier PES de chaque PID, coupé par la lecture partielle : bourrage.
        last = np.flatnonzero((pid == value) & ((rows[:, 5] & 0x40) != 0))[-1]
        tail = np.flatnonzero((pid == value) & (np.arange(len(rows)) >= last))
        rows[tail, 5] |= 0x1F
        rows[tail, 6] = 0xFF
    source = tmp_path / "head.m2ts"
    source.write_bytes(rows.tobytes())
    listed = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(source)],
                                       check=True, capture_output=True, text=True, timeout=120).stdout)["streams"]
    streams = {raw["index"]: ProbedStream(raw["index"], int(raw["id"], 0), raw["codec_type"], raw["codec_name"], raw)
               for raw in listed if raw["codec_type"] == "audio"}
    by_codec = {name: next(index for index, stream in streams.items() if stream.codec_name == name)
                for name in {name for selection in selections for name in selection}}
    if "truehd" in by_codec:
        assert streams[by_codec["truehd"]].pid == streams[by_codec["ac3"]].pid
    groups = stream_groups(streams)
    for rank, selection in enumerate(selections):
        folder = tmp_path / str(rank)
        folder.mkdir()
        indexes = [by_codec[name] for name in selection]
        survey = StreamSurvey(
            folder, {streams[index].pid: "audio" for index in indexes},
            groups=pid_groups(groups, {index: stream.pid for index, stream in streams.items()}),
            codecs={streams[index].pid: {groups[other][0]: streams[other].codec_name for other in indexes
                                         if streams[other].pid == streams[index].pid} for index in indexes})
        _feed(survey, source.read_bytes())
        maps = [part for index in indexes for part in ("-map", f"0:{index}")]
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "mpegts", "-i", str(source), *maps, "-c", "copy",
                        "-avoid_negative_ts", "disabled", *matroska_output_args("ffmpeg", folder / "x.mkv"),
                        str(folder / "x.mkv"), *maps, "-c", "copy", "-f", "framecrc", str(folder / "x.crc")],
                       check=True, timeout=300)
        crc = parse_framecrc(folder / "x.crc")
        written: dict[int, WrittenTrack] = {}
        specs: list[StreamSpec] = []
        for position, index in enumerate(indexes):
            spec = StreamSpec(position, streams[index].pid, groups[index][0], "audio", groups[index][1],
                              codec=streams[index].codec_name)
            records, ranks = stream_records(survey.pids[spec.pid].records(), spec)
            origin = int(records[0]["pts"]) - int(crc[position][0]["pts"])
            check_coverage(spec, records, crc[position], origin, ranks=ranks,
                           units_path=survey.pids[spec.pid].units_path)
            written[position + 1] = WrittenTrack(False, expected=ExpectedUnits.from_packets(crc[position]))
            specs.append(spec)
        for block in MatroskaReader(folder / "x.mkv").blocks():
            written[block.track_number].add(block.timestamp_ns, block.duration_ns, block.payload)
        for spec in specs:
            check_written(spec, written[spec.crc_index + 1], survey.pids[spec.pid].digest(spec.group))


@pytest.mark.skipif(not PLAYLIST, reason="MUXIVEO_TEST_BLURAY_P7_PLAYLIST absent")
@pytest.mark.parametrize("delimiters", ["source", "generic", "absent"])
def test_real_layers_are_combined_as_expected_whatever_their_delimiters(tmp_path, delimiters):
    """``dovi_tool`` réel : chaque image combinée puis mise en bloc est la suite attendue des NAL de ses couches, avec
    les délimiteurs du disque, d'un remux (type d'image générique) ou sans délimiteur, et fin de séquence finale."""
    from core.bluray_p7.assemble import length_prefixed_nals, mux_command, written_sequence
    from core.matroska.hevc.access_units import iter_hevc_access_units
    from core.matroska.hevc.payload_rewriter import _au_to_block_payload

    clip = next((Path(str(PLAYLIST)).parents[1] / "STREAM").glob("*.m2ts"))
    survey = StreamSurvey(tmp_path, {0x1011: "video", 0x1015: "video"}, payload_pids={0x1011, 0x1015})
    with clip.open("rb") as handle:
        _feed(survey, handle.read(WINDOW * 8))
    layers = []
    for pid in (0x1011, 0x1015):
        frames = [list(annexb_nals(entry[3])) for entry in iter_pes_payloads(tmp_path / f"pes-{pid:04x}.bin")][:96]
        for frame in frames:
            assert (frame[0][0] >> 1) & 0x3F == 35
            frame[:1] = {"source": frame[:1], "generic": [bytes([0x46, 1, 0x10])], "absent": []}[delimiters]
        frames[-1].append(bytes([36 << 1, 1]))
        layers.append(frames)
    paths = [tmp_path / "bl.hevc", tmp_path / "el.hevc"]
    for path, frames in zip(paths, layers):
        path.write_bytes(b"".join(b"\0\0\0\1" + nal for frame in frames for nal in frame))
    subprocess.run(mux_command("dovi_tool", *paths, tmp_path / "p7.hevc"), check=True, stdout=subprocess.DEVNULL,
                   timeout=120)
    units = [length_prefixed_nals(_au_to_block_payload(unit, 4), 4) for unit in iter_hevc_access_units(
        tmp_path / "p7.hevc")]
    assert units == [written_sequence(base, enhancement) for base, enhancement in zip(*layers)]


@pytest.mark.skipif(not PLAYLIST, reason="MUXIVEO_TEST_BLURAY_P7_PLAYLIST absent")
def test_real_playlist_remux_reads_the_disc_once_and_keeps_every_track_in_place(tmp_path, qt_app):
    """Remux réel (backend natif) d'une playlist P7 inspectée comme dans l'interface, avec une piste décalée et une BL
    brute : P7 en tête, audio identique à la lecture ``bluray:``, chaque piste à sa place (décalage compris), et
    aucune lecture de la playlist après la passe."""
    from core.inspector import FileInspector
    from core.workflows.remux import RemuxWorkflow
    from core.workflows.remux_models import RemuxConfig, SourceInput, clone_track_entry, tracks_from_file_info
    from tests.integration._synth import wait_task

    playlist = Path(str(PLAYLIST))
    info = FileInspector().inspect(playlist)
    assert info.bluray_dolby_vision is not None
    tracks = tracks_from_file_info(info)
    video = next(track for track in tracks if track.bluray_dolby_vision is not None)
    raw = clone_track_entry(video)
    raw.bluray_base_only = True
    audio = [track for track in tracks if track.track_type == "audio"][:2]
    audio[1].time_shift_ms = 250
    subtitle = next(track for track in tracks if track.track_type == "subtitle")
    lines = [video, raw, *audio, subtitle]
    output = tmp_path / "remux.mkv"
    config = RemuxConfig([SourceInput(playlist, 0, [*tracks, raw])], output,
                         [(0, line.mkv_tid, line.entry_id) for line in lines], keep_chapters=False,
                         mux_backend="auto", work_dir=tmp_path / "work")
    logs: list[str] = []
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", dovi_tool_bin="dovi_tool")
    workflow.log_message.connect(lambda level, message: logs.append(f"{level} {message}"))
    commands: list[list[str]] = []
    original = subprocess.Popen

    def spy(command, *args, **kwargs):
        commands.append([str(part) for part in command])
        return original(command, *args, **kwargs)

    import unittest.mock

    with unittest.mock.patch("subprocess.Popen", spy):
        state = wait_task(workflow.run(config), timeout=900.0)
    assert state["failed"] is None, (state["failed"], logs[-10:])
    after = commands[next(rank for rank, command in enumerate(commands) if "pipe:0" in command) + 1:]
    assert not [command for command in after if any("bluray:" in part or part.endswith(".m2ts") for part in command)]
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                       "stream=index,codec_name,start_time:stream_side_data=dv_profile",
                                       "-of", "json", str(output)],
                                      check=True, capture_output=True, text=True, timeout=120).stdout)["streams"]
    assert [stream["codec_name"] for stream in probe] == ["hevc", "hevc", "dts", "dts", "hdmv_pgs_subtitle"][:len(probe)]
    assert probe[0]["side_data_list"][0]["dv_profile"] == 7 and "side_data_list" not in probe[1]
    # Placement : celui de la lecture bluray: (même repère), décalage de la ligne compris.
    reading = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-playlist", str(int(playlist.stem)), "-i", f"bluray:{playlist.parents[2]}",
         "-show_entries", "stream=index,start_time:format=start_time", "-of", "json"],
        check=True, capture_output=True, text=True, timeout=300).stdout)
    origin = float(reading["format"]["start_time"])
    starts = {stream["index"]: float(stream["start_time"]) - origin for stream in reading["streams"]}
    for position, line in ((2, audio[0]), (3, audio[1])):
        assert abs(float(probe[position]["start_time"]) - starts[line.mkv_tid] - line.time_shift_ms / 1000) < 0.002
    hashes = [subprocess.run(["ffmpeg", "-v", "error", *source, "-map", f"0:{index}", "-c", "copy", "-f", "streamhash",
                              "-hash", "md5", "-"], check=True, capture_output=True, text=True,
                             timeout=600).stdout.split("=")[-1]
              for source, index in ((["-i", str(output)], 2),
                                    (["-playlist", str(int(playlist.stem)), "-i", f"bluray:{playlist.parents[2]}"],
                                     audio[0].mkv_tid))]
    assert hashes[0] == hashes[1]


@pytest.mark.skipif(not PLAYLIST, reason="MUXIVEO_TEST_BLURAY_P7_PLAYLIST absent")
def test_real_playlist_remux_gives_the_same_track_identifiers_twice(tmp_path, qt_app):
    """Deux remux de la même sélection : mêmes identifiants de piste (artefact écrit en bitexact, UID dérivés de la
    playlist et non du dossier de travail)."""
    from core.inspector import FileInspector
    from core.workflows.remux import RemuxWorkflow
    from core.workflows.remux_models import RemuxConfig, SourceInput, tracks_from_file_info
    from tests.integration._synth import wait_task

    playlist = Path(str(PLAYLIST))
    tracks = tracks_from_file_info(FileInspector().inspect(playlist))
    lines = [next(track for track in tracks if track.bluray_dolby_vision is not None),
             next(track for track in tracks if track.track_type == "audio")]
    identifiers = []
    for run in range(2):
        output = tmp_path / f"remux-{run}.mkv"
        state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", dovi_tool_bin="dovi_tool").run(
            RemuxConfig([SourceInput(playlist, 0, tracks)], output, [(0, line.mkv_tid, line.entry_id) for line in lines],
                        keep_chapters=False, mux_backend="auto", work_dir=tmp_path / f"work-{run}")), timeout=900.0)
        assert state["failed"] is None, state["failed"]
        identifiers.append([track.uid for track in MatroskaReader(output).tracks()])
        output.unlink()
    assert identifiers[0] == identifiers[1]


@pytest.mark.skipif(not PLAYLIST, reason="MUXIVEO_TEST_BLURAY_P7_PLAYLIST absent")
def test_real_playlist_encode_reads_the_disc_once_and_keeps_every_track_in_place(tmp_path, qt_app):
    """Encodage réel (copie P7, deux audio dont un décalé, un PGS) : toutes les pistes lues dans l'artefact de la
    passe unique, aucune lecture de la playlist ensuite, P7 conservée, audio identique à la lecture ``bluray:`` et
    placé comme elle (décalage compris)."""
    import unittest.mock

    from core.inspector import FileInspector
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.encode import AudioTrackSettings, EncodeConfig, EncodeWorkflow, VideoEncodeSettings
    from tests.integration._synth import wait_task

    playlist = Path(str(PLAYLIST))
    info = FileInspector().inspect(playlist)
    pair = info.bluray_dolby_vision
    assert pair is not None
    audio = [track.index for track in info.audio_tracks][:2]
    subtitle = info.subtitle_tracks[0].index
    output = tmp_path / "encode.mkv"
    config = EncodeConfig(
        playlist, output, work_dir=tmp_path / "work",
        video=VideoEncodeSettings(codec="copy", stream_index=pair.base_index, bluray_dolby_vision_pair=True),
        audio_tracks=[AudioTrackSettings(index, source_path=playlist) for index in audio],
        subtitle_tracks=[(playlist, subtitle)], copy_subtitles=False, keep_chapters=False, mux_backend="auto",
        track_time_offsets=[TrackOffset("audio", playlist, audio[1], 250)],
    )
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", generate_nfo=False)
    logs: list[str] = []
    workflow.log_message.connect(lambda level, message: logs.append(f"{level} {message}"))
    commands: list[list[str]] = []
    original = subprocess.Popen

    def spy(command, *args, **kwargs):
        commands.append([str(part) for part in command])
        return original(command, *args, **kwargs)

    with unittest.mock.patch("subprocess.Popen", spy):
        state = wait_task(workflow.run(config), timeout=900.0)
    assert state["failed"] is None, (state["failed"], logs[-10:])
    after = commands[next(rank for rank, command in enumerate(commands) if "pipe:0" in command) + 1:]
    assert not [command for command in after if any("bluray:" in part or part.endswith(".m2ts") for part in command)]
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                       "stream=index,codec_name,start_time:stream_side_data=dv_profile",
                                       "-of", "json", str(output)],
                                      check=True, capture_output=True, text=True, timeout=120).stdout)["streams"]
    assert [stream["codec_name"] for stream in probe] == ["hevc", "dts", "dts", "hdmv_pgs_subtitle"]
    assert probe[0]["side_data_list"][0]["dv_profile"] == 7
    reading = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-playlist", str(int(playlist.stem)), "-i", f"bluray:{playlist.parents[2]}",
         "-show_entries", "stream=index,start_time:format=start_time", "-of", "json"],
        check=True, capture_output=True, text=True, timeout=300).stdout)
    origin = float(reading["format"]["start_time"])
    starts = {stream["index"]: float(stream["start_time"]) - origin for stream in reading["streams"]}
    for position, index, shift in ((1, audio[0], 0), (2, audio[1], 0.25)):
        assert abs(float(probe[position]["start_time"]) - starts[index] - shift) < 0.002
    hashes = [subprocess.run(["ffmpeg", "-v", "error", *source, "-map", f"0:{index}", "-c", "copy", "-f", "streamhash",
                              "-hash", "md5", "-"], check=True, capture_output=True, text=True,
                             timeout=600).stdout.split("=")[-1]
              for source, index in ((["-i", str(output)], 1),
                                    (["-playlist", str(int(playlist.stem)), "-i", f"bluray:{playlist.parents[2]}"],
                                     audio[0]))]
    assert hashes[0] == hashes[1]


@pytest.mark.skipif(not PLAYLIST, reason="MUXIVEO_TEST_BLURAY_P7_PLAYLIST absent")
def test_real_playlist_extraction_reads_the_disc_once_for_a_mixed_request(tmp_path, qt_app):
    """Extraction réelle mixte (P7 Matroska, audio, PGS ``.sup``, BL, RPU) : une seule lecture de la playlist, aucune
    commande ``bluray:`` ensuite ; P7 signalée, audio identique à la lecture de la playlist, ``.sup`` décodable ; puis
    RPU seul en mode léger (sans P7 combinée)."""
    import unittest.mock

    from core.bluray_p7.subtitles import read_sup
    from core.inspector import FileInspector
    from core.jobs import extract as jobs
    from core.service.context import CancelToken

    playlist = Path(str(PLAYLIST))
    info = FileInspector().inspect(playlist)
    pair = info.bluray_dolby_vision
    assert pair is not None
    audio = info.audio_tracks[0].index
    subtitle = info.subtitle_tracks[0].index
    plans = [jobs.plan_track(info, pair.base_index, container=True), jobs.plan_track(info, audio),
             jobs.plan_track(info, subtitle), jobs.plan_track(info, pair.base_index, layer="bl"),
             jobs.plan_track(info, pair.base_index, layer="rpu"), jobs.plan_track(info, subtitle, container=True),
             jobs.plan_track(info, pair.enhancement_index, container=True),
             jobs.plan_track(info, pair.base_index, layer="el")]
    tools = jobs.ExtractTools("ffmpeg", "dovi_tool", ffprobe="ffprobe")
    run = jobs.tool_runner(CancelToken())
    outputs = [tmp_path / plan.default_name for plan in plans]
    commands: list[list[str]] = []
    original = subprocess.Popen

    def spy(command, *args, **kwargs):
        commands.append([str(part) for part in command])
        return original(command, *args, **kwargs)

    with unittest.mock.patch("subprocess.Popen", spy):
        source = jobs.prepare_bluray_extraction(info, plans, tools=tools, run=run, work_root=tmp_path / "work",
                                                output_path=outputs[0])
        assert source is not None and not source.light
        try:
            for plan, output in zip(plans, outputs):
                jobs.extract(info, plan, output, tools=tools, run=run, source=source)
        finally:
            source.close()
    after = commands[next(rank for rank, command in enumerate(commands) if "pipe:0" in command) + 1:]
    assert not [command for command in after if any("bluray:" in part or part.endswith(".m2ts") for part in command)]
    assert all(output.stat().st_size > 0 for output in outputs)
    side = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream_side_data=dv_profile",
                                      "-of", "json", str(outputs[0])], check=True, capture_output=True, text=True,
                                     timeout=120).stdout)["streams"][0]
    assert side["side_data_list"][0]["dv_profile"] == 7
    hashes = [subprocess.run(["ffmpeg", "-v", "error", *source_args, "-map", f"0:{index}", "-c", "copy", "-f",
                              "streamhash", "-hash", "md5", "-"], check=True, capture_output=True, text=True,
                             timeout=600).stdout.split("=")[-1]
              for source_args, index in ((["-i", str(outputs[1])], 0),
                                         (["-playlist", str(int(playlist.stem)), "-i", f"bluray:{playlist.parents[2]}"],
                                          audio))]
    assert hashes[0] == hashes[1]
    assert read_sup(outputs[2]) is not None

    def first_pts(path: Path) -> str:
        return subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
                               "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(path)], check=True,
                              capture_output=True, text=True, timeout=120).stdout.split()[0]

    # EL en Matroska et P7 extraites sur le même repère que l'artefact (premier instant identique).
    assert first_pts(outputs[6]) == first_pts(outputs[0])
    # Mode léger (RPU + EL, une passe) : mêmes octets que le mode complet.
    light_plans = [jobs.plan_track(info, pair.base_index, layer="rpu"), jobs.plan_track(info, pair.base_index, layer="el")]
    light_outputs = [tmp_path / "seul.rpu.bin", tmp_path / "seul.el.hevc"]
    light_source = jobs.prepare_bluray_extraction(info, light_plans, tools=tools, run=run, work_root=tmp_path / "work",
                                                  output_path=light_outputs[0])
    assert light_source is not None and light_source.light
    try:
        for plan, output in zip(light_plans, light_outputs):
            jobs.extract(info, plan, output, tools=tools, run=run, source=light_source)
    finally:
        light_source.close()
    assert light_outputs[0].read_bytes() == outputs[4].read_bytes()
    assert light_outputs[1].read_bytes() == outputs[7].read_bytes()


@pytest.mark.skipif(not PLAYLIST, reason="MUXIVEO_TEST_BLURAY_P7_PLAYLIST absent")
@pytest.mark.parametrize("mode", ["x265_dv", "fel_nvenc"])
def test_real_playlist_reencode_keeps_dolby_vision_and_tracks(tmp_path, qt_app, monkeypatch, mode):
    """Réencodage réel d'une playlist P7 (A5) : x265 avec copie Dolby Vision, ou FEL intégré (mvo-fel) encodé par
    NVENC avec copie DV ; audio et PGS de la playlist lus dans l'artefact, aucune lecture ``bluray:`` après la passe ;
    sortie P8.1 (RPU à chaque image), autant d'images que la playlist, audio identique à la lecture ``bluray:``."""
    import dataclasses
    import os
    import unittest.mock

    from core.inspector import FileInspector
    from core.workflows.encode import AudioTrackSettings, EncodeConfig, EncodeWorkflow, VideoEncodeSettings
    from tests.integration._synth import wait_task

    library = os.environ.get("MUXIVEO_TEST_FEL_LIBRARY", "")
    if mode == "fel_nvenc":
        if not library:
            pytest.skip("MUXIVEO_TEST_FEL_LIBRARY absent")
        from core.fel.engine import FelEngine

        engine = FelEngine(Path(library))
        monkeypatch.setattr(FelEngine, "installed", classmethod(lambda cls: engine))
    playlist = Path(str(PLAYLIST))
    info = FileInspector().inspect(playlist)
    pair = info.bluray_dolby_vision
    assert pair is not None
    audio = info.audio_tracks[0].index
    subtitle = info.subtitle_tracks[0].index
    output = tmp_path / f"{mode}.mkv"
    codec = "libx265" if mode == "x265_dv" else "hevc_nvenc"
    video = VideoEncodeSettings(
        codec=codec, stream_index=pair.base_index, bluray_dolby_vision_pair=True,
        preset="ultrafast" if codec == "libx265" else "p1", crf=26, copy_dv=True, bit_depth="10",
        bake_dovi_fel=mode == "fel_nvenc", source_bit_depth=10, source_color_transfer="smpte2084")
    config = EncodeConfig(
        playlist, output, work_dir=tmp_path / "work", video=video,
        audio_tracks=[AudioTrackSettings(audio, source_path=playlist)],
        subtitle_tracks=[(playlist, subtitle)], copy_subtitles=False, keep_chapters=False, mux_backend="auto",
        duration_s=info.duration_s)
    from core.bluray_p7 import prepare as prepare_module

    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", generate_nfo=False)
    logs: list[str] = []
    workflow.log_message.connect(lambda level, message: logs.append(f"{level} {message}"))
    commands: list[list[str]] = []
    original = subprocess.Popen
    relays: list[int] = []
    # Plages de commandes lancées pendant chaque sondage de tête (lecteur arrêté à ``MAX_PROBE_BYTES``) et pendant le
    # relais (lecture complète) : toute commande qui touche le disque doit relever de l'une d'elles ou être un
    # sondage FFprobe borné.
    windows: dict[str, list[tuple[int, int]]] = {"head": [], "relay": []}
    original_relay, original_head = prepare_module.relay, prepare_module.probe_head

    def counted_relay(*args, **kwargs):
        relays.append(len(commands))
        start = len(commands)
        try:
            return original_relay(*args, **kwargs)
        finally:
            windows["relay"].append((start, len(commands)))

    def counted_head(*args, **kwargs):
        start = len(commands)
        try:
            return original_head(*args, **kwargs)
        finally:
            windows["head"].append((start, len(commands)))

    monkeypatch.setattr(prepare_module, "relay", counted_relay)
    monkeypatch.setattr(prepare_module, "probe_head", counted_head)

    def spy(command, *args, **kwargs):
        commands.append([str(part) for part in command])
        return original(command, *args, **kwargs)

    with unittest.mock.patch("subprocess.Popen", spy):
        state = wait_task(workflow.run(config), timeout=1800.0)
    assert state["failed"] is None, (state["failed"], logs[-12:])
    assert len(relays) == 1, "une seule lecture complète de la playlist"
    if mode == "fel_nvenc":  # FEL classé, confirmé et intégré : aucun repli sur la BL
        everything = logs + state["progress"]
        assert any("FEL confirmé" in line for line in everything), everything[-20:]
        assert not [line for line in everything if "repli BL" in line or "sur le BL" in line]
    # Encodeur réellement lancé ; FEL : il lit les images reconstruites par le plugin (NUT sur pipe:0).
    encoders = [command for command in commands if codec in command]
    assert encoders, "encodeur attendu absent des commandes"
    if mode == "fel_nvenc":  # images reconstruites par le plugin (NUT sur pipe:0 ; transport direct non configuré)
        assert any(any(command[rank:rank + 4] == ["-f", "nut", "-i", "pipe:0"] for rank in range(len(command)))
                   for command in encoders)
    # Toute la trace : une seule commande lit le disque pendant le relais (la lecture complète) ; les autres accès
    # sont des sondages bornés — lecteurs des sondages de tête, FFprobe d'en-tête (aucun parcours des paquets ou des
    # images), FFmpeg limité en images, octets ou durée (détection du profil Dolby Vision) —, jamais après le relais.
    def inside(rank: int, kind: str) -> bool:
        return any(start <= rank < end for start, end in windows[kind])

    def bounded_probe(command: list[str]) -> bool:
        if Path(command[0]).name.startswith("ffmpeg"):
            return any(option in command for option in ("-frames:v", "-fs", "-t", "-to"))
        walks = any(option in command for option in ("-count_packets", "-count_frames", "-show_packets",
                                                      "-show_frames"))
        entries = " ".join(command[rank + 1] for rank, part in enumerate(command[:-1]) if part == "-show_entries")
        return (Path(command[0]).name.startswith("ffprobe") and not walks
                and ("-read_intervals" in command or not any(kind in entries for kind in ("packet", "frame"))))

    disc = [rank for rank, command in enumerate(commands)
            if any("bluray:" in part or part.endswith(".m2ts") for part in command)]
    assert len([rank for rank in disc if inside(rank, "relay")]) == 1, "une seule lecture du disque par le relais"
    stray = [commands[rank] for rank in disc if not inside(rank, "relay") and not inside(rank, "head")
             and not bounded_probe(commands[rank])]
    assert not stray, stray
    assert not [rank for rank in disc if rank >= windows["relay"][0][1]], "accès au disque après la lecture complète"
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name:stream_side_data=dv_profile,dv_bl_signal_compatibility_id",
         "-of", "json", str(output)], check=True, capture_output=True, text=True, timeout=120).stdout)["streams"]
    assert [stream["codec_name"] for stream in probe] == ["hevc", info.audio_tracks[0].codec, "hdmv_pgs_subtitle"]
    record = probe[0]["side_data_list"][0]
    assert (record["dv_profile"], record["dv_bl_signal_compatibility_id"]) == (8, 1)

    def count(source_args: list[str], index: int, *, decoded: bool = False) -> int:
        option, field = ("-count_frames", "nb_read_frames") if decoded else ("-count_packets", "nb_read_packets")
        return int(json.loads(subprocess.run(
            ["ffprobe", "-v", "error", *source_args, "-select_streams", str(index), option,
             "-show_entries", f"stream={field}", "-of", "json"], check=True, capture_output=True, text=True,
            timeout=1800).stdout)["streams"][0][field])

    reading = ["-playlist", str(int(playlist.stem)), "-i", f"bluray:{playlist.parents[2]}"]
    frames = count(["-i", str(output)], 0, decoded=True)  # images décodées, pas seulement des paquets
    assert frames == count(reading, pair.base_index, decoded=True) > 0
    # RPU image par image : L1 de chaque image de la sortie = L1 de la même image de la playlist (EL d'origine).
    enhancement = tmp_path / "playlist-el.hevc"
    subprocess.run(["ffmpeg", "-v", "error", *reading, "-map", f"0:{pair.enhancement_index}", "-c", "copy",
                    "-f", "hevc", str(enhancement)], check=True, capture_output=True, timeout=900)
    written_l1 = _l1_sequence(output, tmp_path)
    assert len(written_l1) == frames and None not in written_l1 and written_l1 == _l1_sequence(enhancement, tmp_path)
    # Audio et PGS non vides ; audio identique à la lecture de la playlist et placé comme elle face à la vidéo ;
    # premier sous-titre placé comme à la lecture.
    assert count(["-i", str(output)], 1) == count(reading, audio) > 0
    assert count(["-i", str(output)], 2) > 1

    def first_pts(source_args: list[str], index: int) -> float:
        return float(subprocess.run(
            ["ffprobe", "-v", "error", *source_args, "-select_streams", str(index), "-read_intervals", "%+#1",
             "-show_entries", "packet=pts_time", "-of", "csv=p=0"], check=True, capture_output=True, text=True,
            timeout=300).stdout.split()[0].split(",")[0])  # FFmpeg récent : champs vides ajoutés en CSV

    for written, read in ((1, audio), (2, subtitle)):
        assert abs((first_pts(["-i", str(output)], written) - first_pts(["-i", str(output)], 0))
                   - (first_pts(reading, read) - first_pts(reading, pair.base_index))) < 0.002

    def packet_times(source_args: list[str], index: int) -> list[float]:
        lines = subprocess.run(["ffprobe", "-v", "error", *source_args, "-select_streams", str(index),
                                "-show_entries", "packet=pts_time", "-of", "csv=p=0"], check=True,
                               capture_output=True, text=True, timeout=900).stdout.split()
        return [float(line.split(",")[0]) for line in lines if line.split(",")[0] not in ("", "N/A")]

    # Audio placé comme à la lecture sur toute la piste (chaque paquet, rapporté au départ vidéo, tolérance 1 ms
    # du Matroska).
    written_origin, read_origin = first_pts(["-i", str(output)], 0), first_pts(reading, pair.base_index)
    written_audio = [time - written_origin for time in packet_times(["-i", str(output)], 1)]
    read_audio = [time - read_origin for time in packet_times(reading, audio)]
    assert len(written_audio) == len(read_audio)
    assert max(abs(left - right) for left, right in zip(written_audio, read_audio)) < 0.002
    if mode == "fel_nvenc":
        # Apport du FEL : mêmes réglages sans intégration (BL seule) → images différentes à plusieurs instants.
        base_only = tmp_path / "bl_seule.mkv"
        bl_video = dataclasses.replace(video, bake_dovi_fel=False)
        # Configuration neuve : ``video_tracks`` (rempli à la construction) suivrait sinon l'ancienne vidéo.
        state = wait_task(workflow.run(EncodeConfig(
            playlist, base_only, work_dir=tmp_path / "work-bl", video=bl_video,
            audio_tracks=[AudioTrackSettings(audio, source_path=playlist)], subtitle_tracks=[(playlist, subtitle)],
            copy_subtitles=False, keep_chapters=False, mux_backend="auto", duration_s=info.duration_s)),
            timeout=1800.0)
        assert state["failed"] is None, state["failed"]

        def frame_md5(path: Path, at: float) -> str:
            return subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{at:.3f}", "-i", str(path), "-map", "0:v:0",
                                   "-frames:v", "1", "-f", "framemd5", "-"], check=True, capture_output=True,
                                  text=True, timeout=300).stdout.splitlines()[-1].split(",")[-1]

        instants = (30.0, 90.0, 150.0)
        assert sum(frame_md5(output, at) != frame_md5(base_only, at) for at in instants) >= 2
    hashes = [subprocess.run(["ffmpeg", "-v", "error", *source, "-map", f"0:{index}", "-c", "copy", "-f", "streamhash",
                              "-hash", "md5", "-"], check=True, capture_output=True, text=True,
                             timeout=600).stdout.split("=")[-1]
              for source, index in ((["-i", str(output)], 1), (reading, audio))]
    assert hashes[0] == hashes[1]


def _rpu_nals_per_access_unit(path: Path) -> list[int]:
    """Nombre de NAL RPU Dolby Vision (type 62) de chaque bloc de la première piste vidéo d'un MKV."""
    from core.matroska.reader import MatroskaReader

    reader = MatroskaReader(path)
    reader.segment()
    track = next(track for track in reader.tracks() if track.track_type == 1)
    private = track.codec_private
    length_size = (private[21] & 0x03) + 1 if len(private) >= 23 and private[0] == 1 else 4
    counts: list[int] = []
    for block in reader.blocks(track_numbers={track.number}):
        payload, position, count = block.payload, 0, 0
        while position + length_size <= len(payload):
            size = int.from_bytes(payload[position:position + length_size], "big")
            start = position + length_size
            assert size >= 2 and start + size <= len(payload), "NAL tronqué"
            count += (payload[start] >> 1) & 0x3F == 62
            position = start + size
        counts.append(count)
    return counts


def _l1_sequence(rpu_source: Path, work: Path) -> list[tuple]:
    """L1 (min, max, moyenne) de chaque image du RPU de ``rpu_source`` (HEVC ou Matroska), ordre d'affichage."""
    rpu, export = work / f"{rpu_source.stem}-l1.bin", work / f"{rpu_source.stem}-l1.json"
    subprocess.run(["dovi_tool", "-m", "0", "extract-rpu", "-i", str(rpu_source), "-o", str(rpu)], check=True,
                   capture_output=True, timeout=900)
    subprocess.run(["dovi_tool", "export", "-i", str(rpu), "-d", f"all={export}"], check=True, capture_output=True,
                   timeout=900)

    def level1(node):
        if isinstance(node, dict):
            if "Level1" in node:
                return tuple(sorted(node["Level1"].items()))
            return next((found for value in node.values() if (found := level1(value)) is not None), None)
        if isinstance(node, list):
            return next((found for value in node if (found := level1(value)) is not None), None)
        return None

    return [level1(frame) for frame in json.loads(export.read_text(encoding="utf-8"))]


@pytest.mark.skipif(not PLAYLIST, reason="MUXIVEO_TEST_BLURAY_P7_PLAYLIST absent")
def test_real_playlist_previews_rebuild_p7_aligned_with_the_source(tmp_path, qt_app, monkeypatch):
    """Aperçus d'une playlist P7 (A5, découpe BL / EL réunies, décision de l'utilisateur) : aperçu image juste avant
    une coupe de plan, RPU du clip encodé = tranche unique et contiguë du RPU de la playlist, image livrée au rang
    attendu ; aperçu vidéo : clip Dolby Vision P8.1, un RPU par image."""
    from fractions import Fraction

    from core.inspector import FileInspector
    from core.workflows.encode import EncodeConfig, EncodePreviewRequest, EncodeWorkflow, VideoEncodeSettings
    from tests.integration._synth import wait_task

    playlist = Path(str(PLAYLIST))
    info = FileInspector().inspect(playlist)
    pair = info.bluray_dolby_vision
    assert pair is not None
    reading = ["-playlist", str(int(playlist.stem)), "-i", f"bluray:{playlist.parents[2]}"]
    enhancement = tmp_path / "playlist-el.hevc"
    subprocess.run(["ffmpeg", "-v", "error", *reading, "-map", f"0:{pair.enhancement_index}", "-c", "copy",
                    "-f", "hevc", str(enhancement)], check=True, capture_output=True, timeout=900)
    source_l1 = _l1_sequence(enhancement, tmp_path)
    rate = Fraction(pair.frame_rate)
    # Changement de L1 après 30 s (début de plan, ou de réglage) : l'aperçu demandé 0,1 s avant englobe les deux
    # côtés, sa tranche de RPU est donc localisable sans ambiguïté.
    cut = next(rank for rank in range(int(30 * rate), len(source_l1)) if source_l1[rank] != source_l1[rank - 1])
    instant = float(Fraction(cut) / rate) - 0.1
    workflow = EncodeWorkflow(ffmpeg_bin="ffmpeg", generate_nfo=False)
    kept: list[Path] = []
    original_remove = workflow._remove_preview_temp

    def keep_clip(path: Path) -> None:
        if path.suffix == ".mkv" and not path.name.endswith("_source.mkv"):
            kept.append(path)
            return
        original_remove(path)

    monkeypatch.setattr(workflow, "_remove_preview_temp", keep_clip)
    video = VideoEncodeSettings(codec="libx265", stream_index=pair.base_index, bluray_dolby_vision_pair=True,
                                preset="ultrafast", crf=28, copy_dv=True, bit_depth="10", source_bit_depth=10,
                                source_color_transfer="smpte2084")
    config = EncodeConfig(playlist, tmp_path / "sortie.mkv", work_dir=tmp_path / "work", video=video,
                          audio_tracks=[], copy_subtitles=False, keep_chapters=False, duration_s=info.duration_s)
    state = wait_task(workflow.run_preview(config, EncodePreviewRequest(mode="image", timecode_s=instant)),
                      timeout=600)
    assert state["failed"] is None, state["failed"]
    capture = json.loads(state["finished"])["captures"][0]
    assert Path(capture["image_path"]).is_file()
    clip_l1 = _l1_sequence(kept[0], tmp_path)
    offsets = [o for o in range(len(source_l1) - len(clip_l1) + 1) if source_l1[o:o + len(clip_l1)] == clip_l1]
    assert len(offsets) == 1, "RPU du clip : tranche unique et contiguë de celui de la playlist"
    start = offsets[0]
    assert start <= cut < start + len(clip_l1), "le clip couvre la coupe demandée"
    expected = next(rank for rank in range(len(source_l1)) if Fraction(rank) / rate >= Fraction(instant) - Fraction(1, 2000))
    # Image livrée : rang dans le clip déduit de son instant source, borné au clip, puis pixels comparés à cette
    # image du clip rendue par la même commande.
    in_clip = round(float(capture["scene_time_s"]) * float(rate)) - start
    assert 0 <= in_clip < len(clip_l1) and start + in_clip == expected
    # Référence indépendante de la sélection par rang de l'aperçu : instant de l'image dans le clip (ordre
    # d'affichage, ffprobe), recherche exacte par -ss, même tone mapping.
    times = sorted(float(value.split(",")[0]) for value in subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "frame=best_effort_timestamp_time",
         "-of", "csv=p=0", str(kept[0])], check=True, capture_output=True, text=True, timeout=300).stdout.split())
    assert len(times) == len(clip_l1)
    hdr_kind = workflow._encoded_preview_hdr_kind(kept[0], video, playlist, pair.base_index)
    reference = tmp_path / "attendue.png"
    tonemap = workflow._preview_image_tonemap_filter(hdr_kind)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{times[in_clip] - times[0] - 0.0005:.6f}", "-i",
                    str(kept[0]), "-map", "0:v:0", *(["-vf", tonemap] if tonemap else []), "-frames:v", "1",
                    str(reference)], check=True, capture_output=True, timeout=300)

    def pixels(path: Path) -> str:
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "framemd5", "-"], check=True,
                              capture_output=True, text=True, timeout=120).stdout.splitlines()[-1].split(",")[-1]

    assert pixels(Path(capture["image_path"])) == pixels(reference)
    kept.clear()
    state = wait_task(workflow.run_preview(config, EncodePreviewRequest(mode="video", timecode_s=instant,
                                                                         duration_s=2.0)), timeout=600)
    assert state["failed"] is None, state["failed"]
    clip = Path(json.loads(state["finished"])["video_path"])
    record = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream_side_data=dv_profile,dv_bl_signal_compatibility_id", "-of", "json", str(clip)],
        check=True, capture_output=True, text=True, timeout=120).stdout)["streams"][0]["side_data_list"][0]
    assert (record["dv_profile"], record["dv_bl_signal_compatibility_id"]) == (8, 1)
    frames = int(json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames", "-show_entries",
         "stream=nb_read_frames", "-of", "json", str(clip)], check=True, capture_output=True, text=True,
        timeout=300).stdout)["streams"][0]["nb_read_frames"])
    clip_rpu = _l1_sequence(clip, tmp_path)
    assert len(clip_rpu) == frames > 0 and None not in clip_rpu  # un RPU (L1 compris) par image décodée
    # Exactement un NAL RPU (type 62) dans chaque unité d'accès de l'extrait.
    assert _rpu_nals_per_access_unit(clip) == [1] * frames
