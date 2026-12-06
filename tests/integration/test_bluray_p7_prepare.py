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
from core.bluray_p7.lpcm import FlacVerifier, LpcmCheckError, compare, stream_bits
from core.bluray_p7.survey import WINDOW, StreamSurvey, iter_pes_payloads
from core.matroska.reader import MatroskaReader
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
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(source), "-map", "0:a", "-c:a", "flac", str(converted)],
                   check=True, timeout=120)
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


def test_muxer_writes_pgs_orphan_segments_as_their_own_block(tmp_path):
    """Contrat de ``pgs_frame_merge`` (inséré d'office pour le Matroska) : un jeu dont le PCS a disparu (neutralisé à
    OUT) devient un bloc à part, que :func:`pgs_units` compte comme groupe orphelin à retirer."""
    sets = [ts.subtitle(1), ts.erase(), ts.subtitle(2)[1:]]  # dernier jeu privé de son PCS
    segments = [segment for group in sets for segment in group]
    times = [90_000] * len(sets[0]) + [180_000] * len(sets[1]) + [270_000] * len(sets[2])
    pes_list = [ts.pes(segment, pts=pts) for segment, pts in zip(segments, times)]
    source = tmp_path / "pgs.m2ts"
    source.write_bytes(ts.join(ts.program_tables([(0x1200, 0x90)]) + ts.stream(0x1200, pes_list)))
    survey = StreamSurvey(tmp_path, {0x1200: "pgs"}, payload_pids={0x1200})
    _feed(survey, source.read_bytes())
    kinds = np.array([payload[0] for _spn, _pts, _dts, payload in iter_pes_payloads(tmp_path / "pes-1200.bin")])
    units, orphans = pgs_units(kinds)
    output = tmp_path / "pgs.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "mpegts", "-i", str(source), "-map", "0:s:0", "-c", "copy",
                    str(output)], check=True, timeout=120)
    blocks = [block for block in MatroskaReader(output).blocks()]
    assert len(blocks) == len(units) == 3 and orphans == {2}
    assert blocks[2].payload[0] == ts.wds([])[0]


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
    retained = [stream["index"] for stream in probe
                if stream.get("codec_type") in ("audio", "subtitle") and stream["index"] not in
                (pair.base_index, pair.enhancement_index)][:4]

    def run(command: list[str], _label: str) -> None:
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, timeout=3600)

    inventory = inspect_playlist(playlist, tmp_path / "inventory", ffmpeg="ffmpeg", ffprobe="ffprobe")
    signatures = {index: entry.signature for index, entry in inventory.items()}
    prepared = prepare_bluray_playlist(playlist, pair, tmp_path / "p7", retained=retained, ffmpeg="ffmpeg",
                                       ffprobe="ffprobe", dovi_tool="dovi_tool", run=run,
                                       expected_signatures=signatures)
    streams = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=index,start_time:stream_side_data=dv_profile,"
         "el_present_flag", "-of", "json", str(prepared.path)],
        check=True, capture_output=True, text=True, timeout=120).stdout)["streams"]
    assert len(streams) == 1 + len(retained)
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
