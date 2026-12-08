"""Lecture unique d'une playlist Blu-ray (lot A1) : éligibilité, relevé, confrontations, neutralisations, PGS, D8."""
from __future__ import annotations

import dataclasses
import hashlib
import sys
import zlib
from pathlib import Path

import numpy as np
import pytest

from core.bluray_p7 import clip as clip_module
from core.bluray_p7 import confirm, pgs
from core.bluray_p7.assemble import TrackEdit, _annexb_access_unit, _expected_hvcc, track_transform, written_sequence
from core.bluray_p7.audio_frames import SplitState, split_units
from core.bluray_p7.clip import IneligiblePlaylist, check_eligibility, parse_clpi, parse_entry_points, \
    parse_single_play_item
from core.bluray_p7.head import ProbedStream, stream_groups
from core.bluray_p7.lpcm import ChannelDigest, LpcmCheckError, LpcmReference, compare as compare_lpcm, \
    flac_block_samples, flac_streaminfo
from core.bluray_p7.neutralized import NeutralizationError, check_neutralized, explained_break, filter_list
from core.bluray_p7.passe import PassPlan, pass_command
from core.bluray_p7.relay import Diagnostics
from core.bluray_p7.survey import COMPOSITION, MALFORMED, PUSI_SKIPPED, StreamSurvey, iter_units, libbluray_pts, \
    parse_pes_header
from core.matroska.reader import MatroskaBlock, MatroskaReader
from tests import _bluray_ts as ts

IN, OUT = 1_000_000, 2_000_000  # 45 kHz


# -- éligibilité --------------------------------------------------------------------------------------------------
def _disc(tmp_path: Path, *, packets_count: int = 64, size: int | None = None, clpi_bytes: bytes | None = None,
          mpls_bytes: bytes | None = None) -> Path:
    root = tmp_path / "disc"
    for folder in ("PLAYLIST", "CLIPINF", "STREAM"):
        (root / "BDMV" / folder).mkdir(parents=True)
    (root / "BDMV" / "index.bdmv").write_bytes(b"INDX0200")
    (root / "BDMV" / "PLAYLIST" / "00800.mpls").write_bytes(mpls_bytes or ts.mpls(in_=IN, out=OUT))
    (root / "BDMV" / "CLIPINF" / "00001.clpi").write_bytes(
        clpi_bytes or ts.clpi(packets_count=packets_count, start=IN, end_=OUT))
    data = ts.join([ts.null_packet() for _ in range(packets_count)])
    (root / "BDMV" / "STREAM" / "00001.m2ts").write_bytes(data[:size] if size is not None else data)
    return root / "BDMV" / "PLAYLIST" / "00800.mpls"


@pytest.fixture
def opens(monkeypatch):
    monkeypatch.setattr(clip_module, "require_bluray_opens", lambda *args, **kwargs: None)


def test_eligible_playlist_covering_its_clip(tmp_path, opens):
    clip = check_eligibility(_disc(tmp_path), ffprobe="ffprobe")
    assert (clip.in_90k, clip.out_90k, clip.source_packets) == (2 * IN, 2 * OUT, 64)
    assert clip.stn_counts == (1, 1, 1, 0) and clip.entry_points == (((2 * IN) & ~0x1FF, 0),)


@pytest.mark.parametrize("variant, reason", [
    ("partial", "une partie du clip"),
    ("two_items", "hors périmètre"),
    ("angles", "angles multiples"),
    ("two_stc", "plusieurs séquences"),
    ("ref_stc", "plusieurs séquences"),
    ("short_file", "taille du clip"),
    ("truncated_clpi", "illisible"),
    ("ep_beyond_clip", "table EP"),
    ("ep_disordered", "table EP"),
    ("ep_outside_block", "table EP"),
])
def test_ineligible_playlists_are_refused_base_only(tmp_path, opens, variant, reason):
    kwargs: dict = {}
    if variant == "partial":
        kwargs["mpls_bytes"] = ts.mpls(in_=IN + 45, out=OUT)
    elif variant == "two_items":
        kwargs["mpls_bytes"] = ts.mpls(in_=IN, out=OUT, items=2)
    elif variant == "angles":
        kwargs["mpls_bytes"] = ts.mpls(in_=IN, out=OUT, angles=True)
    elif variant == "two_stc":
        kwargs["clpi_bytes"] = ts.clpi(packets_count=64, start=IN, end_=OUT, stc=2)
    elif variant == "ref_stc":
        kwargs["mpls_bytes"] = ts.mpls(in_=IN, out=OUT, ref_stc=1)
    elif variant == "short_file":
        kwargs["size"] = 63 * 192
    elif variant == "truncated_clpi":
        full = ts.clpi(packets_count=64, start=IN, end_=OUT)
        kwargs["clpi_bytes"] = full[:full.index(IN.to_bytes(4, "big")) - 6]  # coupée juste après le compteur
    elif variant == "ep_beyond_clip":
        kwargs["clpi_bytes"] = ts.clpi(packets_count=64, start=IN, end_=OUT, entry_points=[(2 * IN, 64)])
    elif variant == "ep_disordered":
        kwargs["clpi_bytes"] = ts.clpi(packets_count=64, start=IN, end_=OUT,
                                       entry_points=[(2 * IN, 10), (2 * IN + 4096, 5)])
    else:
        body = ts.ep_map(0x1011, [(2 * IN, 0)])[4:-4]  # bloc CPI annoncé sans la table fine qu'il désigne
        kwargs["clpi_bytes"] = ts.clpi(packets_count=64, start=IN, end_=OUT, cpi=len(body).to_bytes(4, "big") + body)
    with pytest.raises(IneligiblePlaylist, match=reason) as raised:
        check_eligibility(_disc(tmp_path, **kwargs), ffprobe="ffprobe")
    assert "base seule" in str(raised.value) or "invalide" in str(raised.value)


def test_divergent_or_unreadable_backup_copies_are_refused(tmp_path, opens, monkeypatch):
    playlist = _disc(tmp_path)
    backup = playlist.parent.parent / "BACKUP" / "PLAYLIST"
    backup.mkdir(parents=True)
    (backup / playlist.name).write_bytes(ts.mpls(in_=IN, out=OUT + 1))
    with pytest.raises(IneligiblePlaylist, match="copies divergentes"):
        check_eligibility(playlist, ffprobe="ffprobe")
    (backup / playlist.name).write_bytes(playlist.read_bytes())
    assert check_eligibility(playlist, ffprobe="ffprobe").playlist == playlist
    original = Path.read_bytes

    def unreadable(path: Path) -> bytes:
        if "BACKUP" in str(path):
            raise PermissionError("refusé")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", unreadable)
    with pytest.raises(IneligiblePlaylist, match="illisible"):
        check_eligibility(playlist, ffprobe="ffprobe")


def test_encrypted_aligned_unit_is_refused(tmp_path, opens):
    playlist = _disc(tmp_path)
    m2ts = playlist.parents[1] / "STREAM" / "00001.m2ts"
    data = bytearray(m2ts.read_bytes())
    data[32 * 192] |= 0xC0  # indicateur de copie de la seconde unité alignée
    m2ts.write_bytes(bytes(data))
    with pytest.raises(IneligiblePlaylist, match="chiffré"):
        check_eligibility(playlist, ffprobe="ffprobe")


def test_clpi_and_play_item_parsers_are_strict():
    with pytest.raises(ValueError):
        parse_clpi(b"HDMV0300" + bytes(10))
    data = ts.clpi(packets_count=5000, start=IN, end_=OUT, entry_points=[(2 * IN, 3), (2 * IN + 3754, 3000)])
    info = parse_clpi(data)
    assert (info.number_of_source_packets, len(info.stc), info.stc[0].presentation_end) == (5000, 1, OUT)
    assert parse_entry_points(data, info, 0x1011) == (((2 * IN) & ~0x1FF, 3), ((2 * IN + 3754) & ~0x1FF, 3000))
    with pytest.raises(ValueError, match="sans le PID"):
        parse_entry_points(data, info, 0x1015)
    item = parse_single_play_item(ts.mpls(in_=IN, out=OUT, stn=(1, 4, 2, 1)))
    assert (item.clip_id, item.in_ticks, item.out_ticks, item.multi_angle) == ("00001", IN, OUT, False)
    assert item.stn_counts == (1, 4, 2, 1)
    broken = bytearray(ts.mpls(in_=IN, out=OUT))
    broken[58:62] = (12).to_bytes(4, "big")  # section PlayList plus courte que son PlayItem
    with pytest.raises(ValueError, match="hors de sa section"):
        parse_single_play_item(bytes(broken))


# -- relevé indépendant --------------------------------------------------------------------------------------------
def _survey(tmp_path: Path, data: bytes, pids: dict[int, str], **kwargs) -> StreamSurvey:
    survey = StreamSurvey(tmp_path, pids, **kwargs)
    survey.feed(data)
    survey.close()
    return survey


def test_survey_records_pes_times_sizes_and_framecrc_adler(tmp_path):
    payloads = [bytes([k]) * (100 + 150 * k) for k in range(4)]
    data = ts.join(ts.stream(0x1100, [ts.pes(p, pts=9000 * k) for k, p in enumerate(payloads)]))
    survey = _survey(tmp_path, data, {0x1100: "audio"})
    records = survey.pids[0x1100].records()
    assert records["pts"].tolist() == [0, 9000, 18000, 27000]
    assert records["size"].tolist() == records["csize"].tolist() == [len(p) for p in payloads]
    assert records["adler"].tolist() == [zlib.adler32(p, 0) for p in payloads]
    assert not survey.pids[0x1100].breaks and not np.any(records["flags"] & MALFORMED)


def test_survey_records_continuity_breaks_and_malformed_pes(tmp_path):
    packets = ts.stream(0x1100, [ts.pes(bytes(400), pts=0), ts.pes(bytes(400), pts=9000)])
    del packets[1]  # paquet perdu au milieu du premier PES
    survey = _survey(tmp_path, ts.join(packets), {0x1100: "audio"})
    spn, previous, expected, got = survey.pids[0x1100].breaks[0]
    assert (expected, got) == (1, 2) and previous < spn
    assert np.any(survey.pids[0x1100].records()["flags"] & MALFORMED)  # longueur annoncée ≠ reçue
    cases = {
        "start": b"\0\0\2" + ts.pes(bytes(50), pts=0)[3:],
        "pts": ts.pes(bytes(50)),  # audio sans PTS
        "marker": bytearray(ts.pes(bytes(50), pts=0)),
    }
    cases["marker"][9] &= 0xFE  # bit de marquage du PTS
    for label, raw in cases.items():
        other = tmp_path / label
        other.mkdir()
        found = _survey(other, ts.join(ts.stream(0x1100, [bytes(raw)])), {0x1100: "audio"})
        assert found.pids[0x1100].malformed, label


def test_survey_splits_shared_pid_digests_by_extension_and_finds_each_stream(tmp_path):
    truehd, ac3 = b"T" * 300, b"A" * 200
    data = ts.join(ts.stream(0x1100, [ts.pes(ac3, pts=90, extension=0x76), ts.pes(truehd, pts=180, extension=0x72)]))
    survey = _survey(tmp_path, data, {0x1100: "audio"}, groups={0x1100: {0x72: 0, 0x76: 1}})
    assert survey.pids[0x1100].digest(0) == hashlib.sha1(truehd).hexdigest()
    assert survey.pids[0x1100].digest(1) == hashlib.sha1(ac3).hexdigest()
    assert survey.pids[0x1100].firsts[0][1] == 180 and survey.pids[0x1100].firsts[1][1] == 90
    assert parse_pes_header(ts.pes(b"x", pts=5, extension=0x76))[3] == 0x76


def test_survey_keeps_pgs_payloads_and_takes_the_first_composition(tmp_path):
    from core.bluray_p7.survey import iter_pes_payloads

    preparation = [ts.pds([(1, 1, 1, 1, 255)])]
    sets = preparation + ts.subtitle() + ts.erase()
    pgs_stream = ts.stream(0x1200, [ts.pes(segment, pts=90_000 + 10 * k) for k, segment in enumerate(sets)])
    data = ts.join(pgs_stream)
    survey = _survey(tmp_path, data, {0x1200: "pgs"}, payload_pids={0x1200})
    assert [payload for _spn, _pts, _dts, payload in iter_pes_payloads(tmp_path / "pes-1200.bin")] == sets
    assert survey.pids[0x1200].firsts[0][1] == 90_010  # premier PCS, pas la palette préparatoire
    assert survey.pids[0x1200].records()["flags"].tolist()[:2] == [0, COMPOSITION]
    assert survey.null_count == len(data) // 192 - len(pgs_stream)


def _ac3_frame(code: int = 8) -> bytes:
    """Trame AC-3 48 kHz (``frmsizecod`` ``code``) : synchronisation, en-tête, bourrage."""
    words = (64, 80, 96, 112, 128, 160, 192, 224, 256)[code >> 1]
    frame = bytearray(words * 2)
    frame[0:2] = b"\x0b\x77"
    frame[4] = code
    frame[5] = 8 << 3
    return bytes(frame)


def test_audio_units_are_split_independently_of_ffmpeg(tmp_path):
    two = _ac3_frame() + _ac3_frame()
    size = len(_ac3_frame())
    assert split_units("ac3", two, SplitState()) == ([(size, 1536), (size, 1536)], 48000)
    assert split_units("ac3", two[:-1], SplitState()) is None
    major = bytearray(32)
    major[0:2] = (0xF000 | 16).to_bytes(2, "big")
    major[4:8] = b"\xf8\x72\x6f\xba"
    minor = bytearray(16)
    minor[0:2] = (0xF000 | 8).to_bytes(2, "big")
    state = SplitState()
    assert split_units("truehd", bytes(major) + bytes(minor), state) == ([(32, 40), (16, 40)], 48000)
    assert split_units("truehd", bytes(minor), state) == ([(16, 40)], 48000)  # fréquence reprise
    data = ts.join(ts.stream(0x1100, [ts.pes(two, pts=0)]))
    survey = _survey(tmp_path, data, {0x1100: "audio"}, codecs={0x1100: {0: "ac3"}})
    record = survey.pids[0x1100].records()[0]
    assert (int(record["units"]), int(record["samples"]), int(record["rate"])) == (2, 3072, 48000)
    assert [(rank, sizes.tolist()) for rank, sizes, _samples in iter_units(survey.pids[0x1100].units_path)] == \
        [(0, [size, size])]


def test_libbluray_timestamp_reading_matches_the_filter():
    rows = np.array([ts.packets(0x1100, ts.pes(bytes(10), pts=12345))[0], ts.packets(0x1100, ts.pes(bytes(10)))[0]])
    pts, flags = libbluray_pts(rows)
    assert pts.tolist() == [12345, -1] and flags.tolist() == [0, 0]
    errored = rows.copy()
    errored[:, 5] |= 0x80  # erreur de transport : début non examiné
    assert libbluray_pts(errored)[1].tolist() == [PUSI_SKIPPED, PUSI_SKIPPED]


# -- confrontations ------------------------------------------------------------------------------------------------
def _crc(rows: list[tuple[int, int, int, bytes]], flags: int = 1) -> np.ndarray:
    return np.array([(pts, pts, duration, len(payload), zlib.adler32(payload, 0), flags)
                     for pts, duration, _unused, payload in rows], dtype=confirm.CRC)


def _records(rows: list[tuple[int, bytes]], **fields) -> np.ndarray:
    array = np.zeros(len(rows), dtype=confirm.RECORD)
    for k, (pts, payload) in enumerate(rows):
        array[k] = (k, pts, -1, len(payload), zlib.adler32(payload, 0), 0, -1, len(payload), 0, 0, 0)
    for name, values in fields.items():
        array[name] = values
    return array


def test_adler_combination_matches_concatenation():
    left, right = b"hello " * 50, b"world" * 37
    assert confirm.adler0_combine(zlib.adler32(left, 0), zlib.adler32(right, 0), len(right)) == \
        zlib.adler32(left + right, 0)
    parts = [b"a" * 7, b"bc" * 9, b"d" * 3]
    runs = confirm._adler_runs(np.array([zlib.adler32(p, 0) for p in parts]), np.array([len(p) for p in parts]),
                               np.array([0]))
    assert int(runs[0]) == zlib.adler32(b"".join(parts), 0)


def test_framecrc_is_converted_with_flags_and_side_data(tmp_path):
    path = tmp_path / "releve.crc"
    path.write_text("#tb 0: 1/90000\n0,     -11262,          0,     3753,     2138, 0x0a2942cc, S=1, MPEGTS Stream "
                    "ID,        1, 0x00e100e1\n0,      -7508,      30030,     3753,      206, 0x8e740bb6, F=0x2, S=1, "
                    "MPEGTS Stream ID,        1, 0x00e100e1\n")
    found = confirm.parse_framecrc(path)[0]
    assert found["pts"].tolist() == [0, 30030] and found["flags"].tolist() == [1, 2]
    spec = confirm.StreamSpec(0, 0x1011, 0, "video")
    with pytest.raises(confirm.PassCheckError, match="corrompu"):
        confirm.check_coverage(spec, _records([(0, b"x" * 2138), (30030, b"y" * 206)]), found, origin=0)


@pytest.mark.parametrize("chunk", [1, 2, confirm.CHUNK])
def test_coverage_accepts_dts_grouping_and_ac3_split_frames(tmp_path, chunk):
    dts = confirm.StreamSpec(0, 0x1101, 0, "audio", label="DTS-HD", codec="dts")
    core, extension = b"c" * 100, b"e" * 40
    records = _records([(100, core), (100, extension), (200, core), (200, extension)])
    confirm.check_coverage(dts, records, _crc([(0, 0, 0, core + extension), (100, 0, 0, core + extension)]),
                           origin=100, chunk=chunk)
    ac3 = confirm.StreamSpec(0, 0x1100, 0, "audio", label="AC-3", codec="ac3")
    two = _ac3_frame() + _ac3_frame()
    data = ts.join(ts.stream(0x1100, [ts.pes(two, pts=9000), ts.pes(two, pts=9000 + 5760)]))
    survey = _survey(tmp_path, data, {0x1100: "audio"}, codecs={0x1100: {0: "ac3"}})
    size = len(_ac3_frame())
    halves = [(0, 2880, 0, two[:size]), (2880, 2880, 0, two[size:]), (5760, 2880, 0, two[:size]),
              (8640, 2880, 0, two[size:])]
    confirm.check_coverage(ac3, survey.pids[0x1100].records(), _crc(halves), origin=9000,
                           units_path=survey.pids[0x1100].units_path, chunk=chunk)
    moved = list(halves)
    moved[1] = (2881, 2880, 0, two[size:])
    with pytest.raises(confirm.PassCheckError, match="cadence"):
        confirm.check_coverage(ac3, survey.pids[0x1100].records(), _crc(moved), origin=9000,
                               units_path=survey.pids[0x1100].units_path, chunk=chunk)
    off_boundary = [(0, 0, 0, two[:size - 12]), (2880, 0, 0, two[size - 12:])] + halves[2:]
    with pytest.raises(confirm.PassCheckError, match="frontière d'unité"):
        confirm.check_coverage(ac3, survey.pids[0x1100].records(), _crc(off_boundary), origin=9000,
                               units_path=survey.pids[0x1100].units_path, chunk=chunk)


@pytest.mark.parametrize("case, message", [
    ("time", "PES source"), ("substituted", "charge"), ("straddle", "à cheval"), ("missing", "octets"),
    ("grouped_times", "ne regroupe pas"), ("no_pts", "sans PTS"), ("split_video", "ne se découpe pas"),
])
def test_coverage_refusals(case, message):
    a, b = b"a" * 64, b"b" * 64
    records = _records([(100, a), (190, b)])
    rows = {
        "time": [(0, 0, 0, a), (91, 0, 0, b)],
        "substituted": [(0, 0, 0, a), (90, 0, 0, b"c" * 64)],
        "straddle": [(0, 0, 0, a[:32]), (0, 0, 0, a[32:] + b)],
        "missing": [(0, 0, 0, a)],
        "grouped_times": [(0, 0, 0, a + b)],
        "no_pts": [(0, 0, 0, a), (90, 0, 0, b)],
        "split_video": [(0, 0, 0, a[:32]), (0, 0, 0, a[32:]), (90, 0, 0, b)],
    }[case]
    packets = _crc(rows)
    if case == "no_pts":
        packets["pts"][1] = -(1 << 62)
    kind = "video" if case == "split_video" else "audio"
    with pytest.raises(confirm.PassCheckError, match=message):
        confirm.check_coverage(confirm.StreamSpec(0, 0x1100, 0, kind, codec="ac3" if kind == "audio" else "hevc"),
                               records, packets, origin=100)


def test_layer_pairing_at_the_tick():
    base = _records([(0, b"x"), (3754, b"y")])
    shifted = _records([(0, b"x"), (3755, b"y")])
    packets = _crc([(0, 0, 0, b"x"), (3754, 0, 0, b"y")])
    confirm.check_layer_pairing(base, base, packets, packets)
    with pytest.raises(confirm.PassCheckError, match="désappariées au rang 1"):
        confirm.check_layer_pairing(base, shifted, packets, packets)


def test_entry_points_end_and_bounds():
    base = _records([(2 * IN, b"x"), (2 * IN + 3754, b"y")], spn=[10, 20])
    confirm.check_entry_points(base, [(2 * IN, 10), ((2 * IN + 3754) & ~0x1FF, 20)], in_90k=2 * IN, frame_90k=3753.75)
    with pytest.raises(confirm.PassCheckError, match="aucun début"):
        confirm.check_entry_points(base, [(2 * IN, 10), (2 * IN + 3754, 21)], in_90k=2 * IN, frame_90k=3753.75)
    with pytest.raises(confirm.PassCheckError, match="première entrée EP"):
        confirm.check_entry_points(base, [((2 * IN + 3754) & ~0x1FF, 20)], in_90k=2 * IN, frame_90k=3753.75)
    confirm.check_end(base, out_90k=2 * IN + 2 * 3754, frame_90k=3754)
    with pytest.raises(confirm.PassCheckError, match="incomplète"):
        confirm.check_end(base, out_90k=2 * IN + 10 * 3754, frame_90k=3754)
    video = confirm.StreamSpec(1, 0x1015, 0, "video")
    confirm.check_bounds(video, _records([(2 * IN, b"a")]), in_90k=2 * IN, out_90k=2 * OUT, frame_90k=3754)
    for stamp in (2 * IN - 3754, 2 * OUT):  # image EL ultérieure présentée hors de la playlist
        with pytest.raises(confirm.PassCheckError, match="hors de la playlist"):
            confirm.check_bounds(video, _records([(2 * IN, b"a"), (stamp, b"b")]), in_90k=2 * IN,
                                 out_90k=2 * OUT, frame_90k=3754)


def test_audio_outside_the_playlist_is_cut_not_refused():
    """Unités avant IN ou à partir de OUT écartées ; une unité commencée juste avant OUT reste entière."""
    packets = _crc([(stamp - 100, 2880, 0, b"a") for stamp in (2 * IN - 90, 2 * IN, 2 * OUT - 1, 2 * OUT)])
    outside, first = confirm.out_of_playlist(packets, 100, in_90k=2 * IN, out_90k=2 * OUT)
    assert outside.tolist() == [0, 3] and first == 2 * IN
    assert confirm.out_of_playlist(packets[:1], 100, in_90k=2 * IN, out_90k=2 * OUT)[1] is None


def test_default_duration_must_be_the_duration_of_each_unit():
    packets = _crc([(0, 2880, 0, b"a"), (2880, 2880, 0, b"b")])
    confirm.check_default_duration("AC-3", 32_000_000, packets)
    confirm.check_default_duration("AC-3", None, packets)
    with pytest.raises(confirm.PassCheckError, match="64 ms"):
        confirm.check_default_duration("AC-3", 64_000_000, packets)


def test_audio_gaps_and_pgs_units():
    packets = np.array([(0, 0, 2880, 1, 0, 1), (2880, 2880, 2880, 1, 0, 1), (9000, 9000, 2880, 1, 0, 1)],
                       dtype=confirm.CRC)
    assert confirm.audio_gaps(packets, 100) == ([(5860, 3240)], 1)
    kinds = np.array([confirm.PCS, confirm.WDS, confirm.END, confirm.WDS, confirm.END])
    assert confirm.pgs_units(kinds) == ([(0, 2), (3, 4)], {1})


def test_written_check_compares_each_block_with_its_unit():
    spec = confirm.StreamSpec(0, 0x1100, 0, "audio")
    packets = _crc([(0, 0, 0, b"a"), (900, 0, 0, b"bc")])
    digest = hashlib.sha1(b"abc").hexdigest()

    def write(blocks, **kwargs) -> confirm.WrittenTrack:
        written = confirm.WrittenTrack(False, expected=confirm.ExpectedUnits.from_packets(packets, **kwargs))
        for stamp, payload in blocks:
            written.add(stamp, None, payload)
        return written

    confirm.check_written(spec, write([(0, b"a"), (10_000_000, b"bc")]), digest)
    with pytest.raises(confirm.PassCheckError, match="contenu"):
        confirm.check_written(spec, write([(0, b"a"), (10_000_000, b"bd")]), digest)
    with pytest.raises(confirm.PassCheckError, match="octets"):  # [ab][c] pour [a][bc] : même empreinte globale
        confirm.check_written(spec, write([(0, b"ab"), (10_000_000, b"c")]), digest)
    with pytest.raises(confirm.PassCheckError, match="11 ms au lieu de 10"):
        confirm.check_written(spec, write([(0, b"a"), (11_000_000, b"bc")]), digest)
    confirm.check_written(spec, write([(0, b"a"), (11_000_000, b"bc")], untimed={1}), digest)


# -- neutralisations : état exact du filtre de libbluray -------------------------------------------------------------
def _neutralized_case(tmp_path: Path, *, audio_pts: list[int], wiped: list[int], pid: int = 0x1100,
                      counts: tuple[int, int, int, int] = (1, 1, 0, 0), extra: list | None = None):
    audio = ts.stream(pid, [ts.pes(bytes(100), pts=pts) for pts in audio_pts])
    video = ts.stream(0x1011, [ts.pes(bytes(100), pts=2 * IN + 3754 * k) for k in range(len(audio_pts))])
    original = ts.join(video, audio, *(extra or []))
    m2ts = tmp_path / "clip.m2ts"
    m2ts.write_bytes(original)
    ranks = [rank for rank in range(len(original) // 192)
             if ((original[rank * 192 + 5] & 0x1F) << 8 | original[rank * 192 + 6]) == pid]
    delivered = ts.neutralize(original, [ranks[k] for k in wiped])
    filtered = filter_list(*counts)
    survey = _survey(tmp_path, delivered, {pid: "audio", 0x1011: "video"}, filter_pids=frozenset(filtered))
    return dict(m2ts=m2ts, positions=survey.null_positions(), filtered=filtered, delivered=survey.pusi_log(),
                in_90k=2 * IN, out_90k=2 * OUT)


def test_preamble_before_in_is_justified(tmp_path):
    case = _neutralized_case(tmp_path, audio_pts=[2 * IN - 720, 2 * IN, 2 * IN + 2880], wiped=[0])
    report = check_neutralized(layers={0x1011, 0x1015}, **case)
    assert [(entry.pid, entry.side) for entry in report.pes] == [(0x1100, "before")]


def test_neutralization_inside_in_out_or_on_the_video_is_refused(tmp_path):
    case = _neutralized_case(tmp_path, audio_pts=[2 * IN, 2 * IN + 2880, 2 * IN + 5760], wiped=[1])
    with pytest.raises(NeutralizationError, match="perte inexpliquée"):
        check_neutralized(layers={0x1011}, **case)
    with pytest.raises(NeutralizationError, match="couche vidéo"):
        check_neutralized(layers={0x1100}, **case)


def test_audio_unit_at_out_is_read_and_after_out_is_neutralized(tmp_path):
    case = _neutralized_case(tmp_path, audio_pts=[2 * IN, 2 * OUT, 2 * OUT + 90], wiped=[2])
    assert [entry.side for entry in check_neutralized(layers={0x1011}, **case).pes] == ["after"]
    other = tmp_path / "b"
    other.mkdir()
    with pytest.raises(NeutralizationError):
        check_neutralized(layers={0x1011}, **_neutralized_case(other, audio_pts=[2 * IN, 2 * OUT], wiped=[1]))


def test_each_new_pes_is_justified_by_its_own_timestamp(tmp_path):
    """PES à OUT après un PES neutralisé au-delà de OUT : libbluray le relit, sa neutralisation est refusée."""
    with pytest.raises(NeutralizationError, match="libbluray le lit"):
        check_neutralized(layers={0x1011}, **_neutralized_case(
            tmp_path, audio_pts=[2 * IN, 2 * OUT + 90, 2 * OUT], wiped=[1, 2]))


def test_pid_outside_the_filter_list_or_a_delivered_pes_libbluray_would_wipe_is_refused(tmp_path):
    case = _neutralized_case(tmp_path, audio_pts=[2 * IN - 720, 2 * IN], wiped=[0], pid=0x1108)
    with pytest.raises(NeutralizationError, match="hors du filtre"):  # STN : un seul flux audio (0x1100)
        check_neutralized(layers={0x1011}, **case)
    other = tmp_path / "b"
    other.mkdir()
    case = _neutralized_case(other, audio_pts=[2 * IN - 720, 2 * IN], wiped=[])
    with pytest.raises(NeutralizationError, match="livré alors que"):
        check_neutralized(layers={0x1011}, **case)


def test_pg_behind_an_ig_is_unfiltered_until_the_ig_passes(tmp_path):
    ig = ts.stream(0x1400, [ts.pes(bytes(20), pts=2 * IN + 9000)])
    # PG lu en entier tant que l'IG n'est pas passée en lecture : aucune neutralisation attendue avant.
    case = _neutralized_case(tmp_path, audio_pts=[2 * IN - 720, 2 * IN], wiped=[], pid=0x1200,
                             counts=(1, 0, 1, 1), extra=[ig])
    check_neutralized(layers={0x1011}, **case)
    other = tmp_path / "b"
    other.mkdir()
    case = _neutralized_case(other, audio_pts=[2 * IN - 720, 2 * IN], wiped=[0], pid=0x1200, counts=(1, 0, 1, 1),
                             extra=[ig])
    with pytest.raises(NeutralizationError, match="libbluray le lit"):
        check_neutralized(layers={0x1011}, **case)
    third = tmp_path / "c"
    third.mkdir()
    case = _neutralized_case(third, audio_pts=[2 * IN - 720, 2 * IN], wiped=[0], pid=0x1200, counts=(1, 0, 1, 0))
    assert [entry.side for entry in check_neutralized(layers={0x1011}, **case).pes] == ["before"]


def test_continuity_break_is_explained_only_by_neutralized_packets():
    neutralized = np.array([12, 13, 40], dtype=np.int64)
    assert explained_break(neutralized, 10, 15, 4, 6)
    assert not explained_break(neutralized, 10, 15, 4, 7)
    assert not explained_break(neutralized, 20, 30, 4, 5)


# -- PGS -----------------------------------------------------------------------------------------------------------
def _sets(*groups: tuple[int, list[bytes]]) -> list[tuple[int, list[bytes]]]:
    return list(groups)


def test_pgs_chronology_keeps_only_effective_changes():
    preparation = [ts.pcs([(0, 0, False, 100, 900)], state=0), ts.wds([(0, 100, 900, 4, 2)]),
                   ts.ods(5, [[2] * 4, [2] * 4]), ts.end()]
    changes = pgs.chronology(_sets((600, ts.subtitle()), (700, preparation), (1200, ts.erase())))
    assert [(change.time, change.empty) for change in changes] == [(600, False), (1200, True)]
    bounded = pgs.chronology(_sets((600, ts.subtitle())), end=900)
    assert [(change.time, change.empty) for change in bounded] == [(600, False), (900, True)]
    with_duration = pgs.chronology(_sets((600, ts.subtitle())), durations=[300])
    assert [(change.time, change.empty) for change in with_duration] == [(600, False), (900, True)]


def test_pgs_duration_survives_a_set_that_does_not_change_the_display():
    preparation = [ts.pcs([(0, 0, False, 100, 900)], state=0), ts.wds([(0, 100, 900, 4, 2)]),
                   ts.ods(5, [[2] * 4, [2] * 4]), ts.end()]
    changes = pgs.chronology(_sets((0, ts.subtitle()), (20, preparation), (100, ts.erase())),
                             durations=[25, None, None])
    assert [(change.time, change.empty) for change in changes] == [(0, False), (25, True)]


def test_pgs_render_composes_the_graphics_plane():
    one = [ts.pcs([(0, 0, False, 100, 900)]), ts.wds([(0, 100, 900, 8, 2)]), ts.pds([(1, 200, 128, 128, 255)]),
           ts.ods(0, [[1] * 8, [1] * 8]), ts.end()]
    two = [ts.pcs([(0, 0, False, 100, 900), (1, 0, False, 104, 900)]), ts.wds([(0, 100, 900, 8, 2)]),
           ts.pds([(1, 200, 128, 128, 255)]), ts.ods(0, [[1] * 4, [1] * 4]), ts.ods(1, [[1] * 4, [1] * 4]), ts.end()]
    assert pgs.chronology(_sets((0, one)))[0].image == pgs.chronology(_sets((0, two)))[0].image
    clipped = [ts.pcs([(0, 0, False, 100, 900)]), ts.wds([(0, 100, 900, 4, 2)]), ts.pds([(1, 200, 128, 128, 255)]),
               ts.ods(0, [[1] * 8, [1] * 8]), ts.end()]
    assert pgs.chronology(_sets((0, clipped)))[0].image != pgs.chronology(_sets((0, one)))[0].image


def test_pgs_forced_flag_is_compared_even_on_transparent_objects():
    normal = pgs.chronology(_sets((0, ts.subtitle())))
    forced = pgs.chronology(_sets((0, ts.subtitle(forced=True))))
    with pytest.raises(pgs.PgsDecodeError):
        pgs.compare(normal, forced, label="essai")
    transparent = [ts.pcs([(0, 0, True, 100, 900)]), ts.wds([(0, 100, 900, 4, 2)]),
                   ts.pds([(1, 0, 128, 128, 0)]), ts.ods(0, [[1] * 4, [1] * 4]), ts.end()]
    unforced = list(transparent)
    unforced[0] = ts.pcs([(0, 0, False, 100, 900)])
    left, right = pgs.chronology(_sets((0, transparent))), pgs.chronology(_sets((0, unforced)))
    assert left[0].image == right[0].image  # même rendu
    with pytest.raises(pgs.PgsDecodeError):
        pgs.compare(left, right, label="essai")


@pytest.mark.parametrize("broken", ["orphan", "no_end", "missing_object", "bad_rle", "plane"])
def test_pgs_invalid_structures_are_refused(broken):
    sets = ts.subtitle()
    if broken == "orphan":
        segments = [(0, segment) for segment in [ts.wds([(0, 0, 0, 1, 1)]), ts.end()]]
        with pytest.raises(pgs.PgsDecodeError, match="orphelin"):
            list(pgs.group_display_sets(segments))
        return
    if broken == "no_end":
        with pytest.raises(pgs.PgsDecodeError):
            pgs.chronology(_sets((0, sets[:-1])))
        return
    if broken == "missing_object":
        sets = [sets[0], sets[1], sets[2], sets[4]]
    elif broken == "bad_rle":
        sets = list(sets)
        sets[3] = ts.ods(0, [[1] * 4, [1] * 3])
    else:
        sets = list(sets)
        sets[0] = sets[0][:3] + (9000).to_bytes(2, "big") + sets[0][5:]  # plan graphique hors bornes
    with pytest.raises(pgs.PgsDecodeError):
        pgs.chronology(_sets((0, sets)))


def _pgs_plan(tmp_path: Path, sets: list[tuple[int, list[bytes]]]):
    from core.bluray_p7.subtitles import PgsTrack, plan_track
    from core.bluray_p7.survey import write_pes_payloads

    path = tmp_path / "pes.bin"
    entries = [(time, display_set) for time, display_set in sets]
    write_pes_payloads(path, [(10 * rank, pts, -1, segment) for rank, (pts, segment) in enumerate(
        (time, segment) for time, display_set in entries for segment in display_set)])
    return plan_track(PgsTrack.read(path), [], tmp_path / "ref", in_90k=90_000, out_90k=900_000, origin=0)


_UPDATE = [ts.pcs([(0, 0, False, 100, 900)], state=0), ts.wds([(0, 100, 900, 4, 2)]), ts.pds([(1, 9, 9, 9, 255)]),
           ts.end()]


@pytest.mark.parametrize("label, sets, drop, leading, open_rank, shown", [
    ("ordinaire", [(180_000, ts.subtitle()), (270_000, ts.erase())], [], 0, None, [(2000, False), (3000, True)]),
    ("effacement après OUT", [(180_000, ts.subtitle()), (990_000, ts.erase())], [1], 0, 0,
     [(2000, False), (10000, True)]),
    ("sous-titre à OUT", [(180_000, ts.subtitle()), (270_000, ts.erase()), (900_000, ts.subtitle(2))], [2], 0, None,
     [(2000, False), (3000, True)]),
    ("visible à IN", [(9_000, ts.subtitle()), (270_000, ts.erase())], [0], 1, None, [(1000, False), (3000, True)]),
    ("visible de bout en bout", [(9_000, ts.subtitle())], [0], 1, -1, [(1000, False), (10000, True)]),
    ("effacé avant IN", [(9_000, ts.subtitle()), (18_000, ts.erase()), (180_000, ts.subtitle(2))], [0, 1], 0, 2,
     [(2000, False), (10000, True)]),
    ("bâti sur deux jeux", [(9_000, ts.subtitle()), (18_000, _UPDATE), (270_000, ts.erase())], [0, 1], 2, None,
     [(1000, False), (3000, True)]),
    ("ressources d'avant IN réutilisées", [(9_000, ts.subtitle()), (18_000, ts.erase()), (180_000, _UPDATE),
                                          (270_000, ts.erase())], [0, 1], 2, None, [(2000, False), (3000, True)]),
    ("mise à jour exactement à IN", [(9_000, ts.subtitle()), (90_000, _UPDATE), (270_000, ts.erase())], [0], 1, None,
     [(1000, False), (3000, True)]),
    ("piste vide", [], [], 0, None, []),
])
def test_pgs_track_shows_exactly_what_the_playlist_presents(tmp_path, label, sets, drop, leading, open_rank, shown):
    plan = _pgs_plan(tmp_path, sets)
    assert plan.warning is None, label
    assert (sorted(plan.drop), len(plan.leading), plan.open_rank) == (drop, leading, open_rank)
    assert [(change.time, change.empty) for change in plan.expected] == shown


def test_pgs_track_atypical_in_the_source_is_copied_with_a_warning(tmp_path):
    broken = ts.subtitle()
    broken[3] = ts.ods(0, [[1] * 4, [1] * 3])
    plan = _pgs_plan(tmp_path, [(180_000, broken), (270_000, ts.erase()), (990_000, ts.erase())])
    assert plan.warning and plan.expected is None and sorted(plan.drop) == [2] and not plan.leading


def test_pgs_memo_never_confuses_two_different_displays():
    memo = pgs.PgsMemo()
    images = set()
    for color in (1, 2, 3, 1):
        built = pgs.Chronology(memo)
        built.add(0, ts.subtitle(color))
        images.add(built.finish()[0].image)
    palette = ts.subtitle(1)
    palette[2] = ts.pds([(1, 10, 128, 128, 255)])
    built = pgs.Chronology(memo)
    built.add(0, palette)
    assert built.finish()[0].image not in images and len(memo.renders) == 4


# -- transformations PGS de l'assemblage ---------------------------------------------------------------------------
def _block(track: int, ms: int, payload: bytes = b"x") -> MatroskaBlock:
    return MatroskaBlock(track_number=track, timestamp_ms=ms, flags=0x80, payload=payload,
                         timestamp_ns=ms * 1_000_000)


def test_track_edits_are_indexed_on_original_blocks():
    from core.bluray_p7.subtitles import PgsPlan, leading_blocks

    apply = track_transform([TrackEdit(3, drop=frozenset({1}), end=(2, 5_000_000_000), earlier_ns=0)])
    produced = [block for source in (_block(2, 0), _block(3, 1000), _block(3, 2000), _block(3, 4000), _block(2, 4500))
                for block in apply(source)]
    assert [(block.track_number, block.timestamp_ms) for block in produced] == [(2, 0), (3, 1000), (3, 4000), (2, 4500)]
    last = produced[2]
    assert last.duration_ns == 1_000_000_000 and last.flags == 0 and last.is_keyframe and not last.references_ns
    dependent = track_transform([TrackEdit(3, end=(1, 5_000_000_000))])
    dependent(_block(3, 1000))
    last = dependent(MatroskaBlock(track_number=3, timestamp_ms=4000, flags=0, payload=b"x",
                                   timestamp_ns=4_000_000_000))[0]
    assert not last.is_keyframe and last.references_ns == (-3_000_000_000,)  # jeu non clé : reste non clé
    with pytest.raises(confirm.PassCheckError, match="après OUT"):
        track_transform([TrackEdit(3, end=(0, 1_000_000))])(_block(3, 2000))
    plan = PgsPlan(Path("ref"), frozenset(), leading=[b"".join(ts.subtitle()), b"".join(_UPDATE)], open_rank=-1)
    first, second = leading_blocks(plan, 3, at_ms=0, out_ms=9000)
    assert first.is_keyframe and first.duration_ns is None
    assert not second.is_keyframe and second.duration_ns == 9_000_000_000 and second.references_ns == (0,)


def test_written_p7_sequence_follows_dovi_tool_and_the_rewriter():
    aud, vps, sps = bytes([35 << 1, 1, 0x50]), bytes([0x40, 0x01, 1]), bytes([0x42, 0x01, 2])
    sei, slice_ = bytes([39 << 1, 1, 5]), bytes([19 << 1, 1, 7])
    el_aud, el_slice, rpu = bytes([35 << 1, 1, 0x50]), bytes([1 << 1, 1, 2]), bytes([62 << 1, 1, 1])
    assert written_sequence([aud, sei, vps, sps, slice_], [el_aud, el_slice, rpu]) == [
        aud, vps, sps, sei, slice_, b"\x7e\x01" + el_aud, b"\x7e\x01" + el_slice, rpu]
    # Dernière image d'un disque réel : fin de séquence dans chaque couche, après le RPU dans l'EL.
    eos = bytes([36 << 1, 1])
    assert written_sequence([aud, slice_, eos], [el_aud, el_slice, rpu, eos]) == [
        aud, slice_, eos, b"\x7e\x01" + el_aud, b"\x7e\x01" + el_slice, rpu, b"\x7e\x01" + eos]
    # Doublon exact de jeu de paramètres : retiré une fois, comme le réécrivain ; jeu différent : NAL en plus.
    assert written_sequence([vps, vps, slice_], [rpu]).count(vps) == 1
    assert len(written_sequence([vps, bytes([0x40, 0x01, 9]), slice_], [rpu])) == 4


def test_irap_without_parameter_sets_gets_those_of_the_hvcc(tmp_path):
    vps, sps, pps = bytes([0x40, 1, 1]), bytes([0x42, 1, 2]), bytes([0x44, 1, 3])
    idr, trail = bytes([19 << 1, 1, 9]), bytes([1 << 1, 1, 9])
    with (tmp_path / "x.hevc").open("wb") as handle:
        assert _annexb_access_unit(handle, [idr], [vps, sps, pps]) == [vps, sps, pps, idr]
        assert _annexb_access_unit(handle, [trail], [vps, sps, pps]) == [trail]
        with pytest.raises(confirm.PassCheckError, match="jeux de paramètres"):
            _annexb_access_unit(handle, [idr], [])
    header = bytes([1]) + bytes(21)
    built = _expected_hvcc(header + bytes([0x00]), [vps, sps, pps])
    assert built[22] == 3 and vps in built and built.endswith(len(pps).to_bytes(2, "big") + pps)


# -- D8 ------------------------------------------------------------------------------------------------------------
def _lpcm_payload(layout: int, samples: list[list[int]], bits: int = 16, rate_code: int = 1) -> bytes:
    header = (len(samples) * len(samples[0]) * bits // 8).to_bytes(2, "big") + bytes(
        [(layout << 4) | rate_code, (1 if bits == 16 else 3) << 6])
    body = b"".join(value.to_bytes(bits // 8, "big", signed=True) for frame in samples for value in frame)
    return header + body


def test_lpcm_reference_reorders_hdmv_channels_like_ffmpeg():
    # 5.1 HDMV : L R C Ls Rs LFE → ordre FFmpeg L R C LFE Ls Rs.
    reference = LpcmReference()
    reference.feed_pes(_lpcm_payload(9, [[1, 2, 3, 4, 5, 6]]))
    expected = ChannelDigest()
    expected.feed(np.array([[1, 2, 3, 6, 4, 5]], dtype=np.int32) << 16)
    compare_lpcm(expected, reference, label="5.1")
    altered = ChannelDigest()
    altered.feed(np.array([[1, 2, 3, 6, 4, 4]], dtype=np.int32) << 16)
    with pytest.raises(LpcmCheckError):
        compare_lpcm(altered, reference, label="5.1")
    mono = LpcmReference()
    mono.feed_pes(_lpcm_payload(1, [[7, 99]]))  # canal de bourrage écarté
    assert mono.channels == 1 and mono.rate == 48000
    with pytest.raises(LpcmCheckError, match="variable"):
        mono.feed_pes(_lpcm_payload(1, [[7, 99]], rate_code=4))  # fréquence changée en cours de piste


def test_flac_header_and_block_sizes_are_read_natively():
    info = bytearray(34)
    packed = (48000 << 12) | ((6 - 1) << 9) | ((24 - 1) << 4)
    info[10:13] = (packed >> 8).to_bytes(3, "big")
    info[13] = packed & 0xFF
    assert flac_streaminfo(b"fLaC" + bytes([0x80, 0, 0, 34]) + bytes(info)) == (48000, 6, 24)
    assert flac_block_samples(bytes([0xFF, 0xF8, 0xC9, 0x18, 0x00, 0x00])) == 4096
    assert flac_block_samples(bytes([0xFF, 0xF8, 0x79, 0x18, 0x00, 0x11, 0xFF, 0x00])) == 0x11FF + 1
    with pytest.raises(LpcmCheckError):
        flac_block_samples(bytes(8))


# -- passe, diagnostics, sondage -------------------------------------------------------------------------------------
def test_pass_command_maps_indexes_keeps_raw_base_second_and_surveys_every_layer(tmp_path):
    plan = PassPlan(0, 1, (4, 7), raw_base=True, flac=frozenset({7}), probesize=123, analyzeduration_us=456)
    assert plan.playlist_streams == (0, 0, 4, 7)
    command = pass_command("ffmpeg", plan, tmp_path)
    assert command[command.index("-probesize") + 1] == "123"
    assert ["-c:3", "flac"] == command[command.index("-c:3"):command.index("-c:3") + 2]
    framecrc = command[command.index(str(tmp_path / "enhancement.mkv")):]
    assert [framecrc[i + 1] for i, value in enumerate(framecrc) if value == "-map"] == ["0:0", "0:1", "0:4", "0:7"]
    assert command.count("-avoid_negative_ts") == 3


def test_diagnostics_count_every_line_per_key():
    diagnostics = Diagnostics()
    for _ in range(500):
        diagnostics.consume("[mpegts @ 0x1] [debug] Continuity check failed for pid 4609 expected 1 got 3")
    for line in (
        "[mpegts @ 0x1] [debug] Continuity check failed for pid 4352 expected 3 got 5",
        "[in#0/mpegts @ 0x1] [warning] timestamp discontinuity (stream id=4113): 1, new offset= -1",
        "[mpegts @ 0x1] [verbose] DTS discontinuity in stream 3: packet 4 with DTS 1",
        "[matroska @ 0x2] [warning] Timestamps are unset in a packet for stream 3.",
        "[vost#0:1/copy @ 0x3] [warning] Non-monotonic DTS; previous: 1, current: 0",
        "[in#0/mpegts @ 0x1] [warning] Packet corrupt (stream = 33, dts = 1).",
        "[in#0/mpegts @ 0x9] [warning] PES packet size mismatch",
        "[in#0/mpegts @ 0x9] [warning] Packet corrupt (stream = 7, dts = 2).",
    ):
        diagnostics.consume(line)
    diagnostics.finish()
    assert [(key, count) for key, count, _examples in diagnostics.entries("transport")] == [(33, 1), (7, 2)]
    counts = {key: count for key, count, _examples in diagnostics.entries("continuity")}
    assert counts == {(4609, 1, 3): 500, (4352, 3, 5): 1}  # la ligne utile n'est jamais masquée
    assert diagnostics.first("correction") and diagnostics.first("transport")
    assert [key for key, _count, _examples in diagnostics.entries("muxer")] == [
        ("matroska", "0x2", 3, "timestamps are unset"), (-1, 0, 1, "non-monotonic dts")]


def test_shared_pid_streams_are_split_by_extension():
    def stream(index, codec):
        return ProbedStream(index, 0x1100, "audio", codec, {})

    groups = stream_groups({1: stream(1, "truehd"), 2: stream(2, "ac3"),
                            3: ProbedStream(3, 0x1101, "audio", "dts", {})})
    assert groups == {1: (0, frozenset({0x72})), 2: (1, frozenset({0x76})), 3: (0, None)}
    assert not ProbedStream(4, 0x1102, "audio", "ac3", {"sample_rate": "0", "channels": 2}).characterized()
    assert ProbedStream(1, 0x1100, "audio", "truehd", {}, 0).signature != \
        ProbedStream(1, 0x1100, "audio", "truehd", {}, 1).signature


# -- réécriture multi-pistes étendue (record P7, transformation, observation, tags) --------------------------------
def test_rewrite_writes_the_p7_record_applies_the_caller_transform_and_keeps_one_statistics_set(tmp_path):
    from core.bluray_p7.assemble import _normalized_tags, dovi_record_of
    from core.matroska.ebml import ascii_element, element, uint_element
    from core.matroska.editors.dovi import DolbyVisionConfigRecord
    from core.matroska.hevc.payload_rewriter import rewrite_file_video_payloads
    from core.matroska.ids import CODEC_ID_ID, TAGS_ID, TRACK_NUMBER_ID, TRACK_TYPE_ID, TRACK_UID_ID, VIDEO_ID
    from core.matroska.mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack
    from core.matroska.reader import MatroskaTrack
    from core.matroska.writer import MatroskaWriter, build_track_statistics_tags_element

    aud, idr = bytes([35 << 1, 1, 0x50]), bytes([19 << 1, 1, 0x80]) + bytes(24)

    def entry(number: int, kind: int, codec: str) -> bytes:
        extra = element(VIDEO_ID, uint_element(bytes.fromhex("b0"), 64) + uint_element(bytes.fromhex("ba"), 32)) \
            if kind == 1 else b""
        return b"".join((uint_element(TRACK_NUMBER_ID, number), uint_element(TRACK_UID_ID, number),
                         uint_element(TRACK_TYPE_ID, kind), ascii_element(CODEC_ID_ID, codec), extra))

    tracks = (
        MatroskaTrack(number=1, uid=1, track_type=1, codec_id="V_MPEGH/ISO/HEVC", codec_private=b"",
                      language_bcp47="", language="und", name="", raw_entry=entry(1, 1, "V_MPEGH/ISO/HEVC")),
        MatroskaTrack(number=2, uid=2, track_type=17, codec_id="S_HDMV/PGS", codec_private=b"",
                      language_bcp47="", language="und", name="", raw_entry=entry(2, 17, "S_HDMV/PGS")),
    )
    video = [MatroskaBlock(track_number=1, timestamp_ms=40 * k, flags=0x80 if k == 0 else 0,
                           payload=b"".join(len(n).to_bytes(4, "big") + n for n in (aud, idr)), is_keyframe=k == 0)
             for k in range(2)]
    subtitles = [MatroskaBlock(track_number=2, timestamp_ms=40 * k, flags=0x80, payload=b"".join(ts.subtitle()))
                 for k in range(2)]
    source = tmp_path / "playlist.mkv"
    packets = [video[0], subtitles[0], video[1], subtitles[1]]
    stale = build_track_statistics_tags_element({1: (9, 9, 9), 2: (9, 9, 9)}, writing_app="vieux")
    MatroskaWriter().write(MatroskaMuxPlan(
        output=source,
        tracks=tuple(MatroskaMuxTrack(source=source, source_track=track, output_number=track.number,
                                      output_uid=track.uid) for track in tracks),
        packets=tuple(MatroskaMuxPacket(block.track_number, block, index) for index, block in enumerate(packets)),
        opaque_top_level=(stale,),
    ))
    injected = tmp_path / "combined.hevc"
    el, rpu = bytes([63 << 1, 1]) + bytes([0x40, 1, 9]), bytes([62 << 1, 1, 0x19, 8])
    injected.write_bytes(b"".join(b"\0\0\0\1" + nal for nal in (aud, idr, el, rpu, aud, idr, el, rpu)))
    record = DolbyVisionConfigRecord(profile=7, level=6, rpu_present=True, el_present=True, bl_present=True,
                                     bl_signal_compat_id=6)
    seen: list[int] = []
    output = tmp_path / "p7.mkv"
    result = rewrite_file_video_payloads(
        source=source, track_index=0, injected_hevc=injected, output=output, dovi_record=record,
        transform=track_transform([TrackEdit(2, drop=frozenset({1}))]),
        observe=lambda block, _written: seen.append(block.track_number))
    assert result.dovi_mapping_written and result.frames_rewritten == 2
    reader = MatroskaReader(output)
    assert dovi_record_of(reader.tracks()[0].raw_entry) == record.to_bytes()
    assert [block.track_number for block in reader.blocks()] == [1, 2, 1]
    assert sorted(seen) == [1, 1, 2, 2]
    written_tags = b"".join(reader.raw_top_level(TAGS_ID))
    # Un seul jeu de statistiques par piste, régénéré (l'ancien, recopié, est retiré).
    assert written_tags.count(b"_STATISTICS_WRITING_APP") == 2 and b"vieux" not in written_tags
    assert _normalized_tags(reader.raw_top_level(TAGS_ID)) == _normalized_tags(
        MatroskaReader(source).raw_top_level(TAGS_ID))


# -- orchestration : diagnostics, orphelins, empreintes, espace, relais, sélection ----------------------------------
def _diagnostics(*lines: str) -> Diagnostics:
    diagnostics = Diagnostics()
    for line in lines:
        diagnostics.consume(line)
    diagnostics.finish()
    return diagnostics


@pytest.mark.parametrize("line, admitted, refused", [
    ("[mpegts @ 0x1] [debug] Continuity check failed for pid 4352 expected 1 got 3", set(), True),
    ("[mpegts @ 0x1] [debug] Continuity check failed for pid 4608 expected 1 got 3", {(0x1200, 1, 3)}, False),
    ("[mpegts @ 0x1] [debug] Continuity check failed for pid 4608 expected 1 got 4", {(0x1200, 1, 3)}, True),
    ("[mpegts @ 0x1] [debug] Continuity check failed for pid 4609 expected 1 got 3", set(), False),  # hors passe
    ("[in#0/mpegts @ 0x1] [warning] timestamp discontinuity (stream id=4370): 1, new offset= -1", set(), True),
    ("[in#0/mpegts @ 0x1] [debug] Inter stream timestamp discontinuity 39989333", set(), True),
    ("[in#0/mpegts @ 0x1] [warning] Packet corrupt (stream = 3, dts = 1).", {(0x1200, 1, 3)}, True),
    ("[in#0/mpegts @ 0x1] [warning] Packet corrupt (stream = 33, dts = 1).", set(), False),  # flux écarté
    ("[in#0/mpegts @ 0x1] [warning] PES packet size mismatch", set(), True),  # jamais rattachée : refus
    ("[matroska @ 0x1] [warning] Timestamps are unset in a packet for stream 2.", {(0x1200, 1, 3)}, False),
    ("[framecrc @ 0x1] [warning] Timestamps are unset in a packet for stream 3.", {(0x1200, 1, 3)}, False),
    ("[matroska @ 0x1] [warning] Timestamps are unset in a packet for stream 2.", set(), True),
    ("[matroska @ 0x1] [warning] Timestamps are unset in a packet for stream 0.", {(0x1200, 1, 3)}, True),
    ("[aost#0:1/copy @ 0x1] [warning] Non-monotonic DTS; previous: 1, current: 0", set(), False),
    ("[vost#0:0/copy @ 0x1] [warning] Non-monotonic DTS; previous: 1, current: 0", set(), True),
    ("[matroska @ 0x1] [warning] Application provided invalid, non monotonically increasing dts", set(), True),
])
def test_diagnostic_rules(line, admitted, refused):
    from core.bluray_p7.prepare import _check_diagnostics

    plan = PassPlan(0, 1, (2, 3))
    with_orphans = {3} if admitted else set()

    def call() -> None:
        _check_diagnostics(_diagnostics(line), Diagnostics(), plan, admitted=admitted, pgs_with_orphans=with_orphans,
                           playlist_ranks={0: 0, 2: 1, 3: 2}, survey_ranks={0: 0, 1: 1, 2: 2, 3: 3},
                           pass_pids={0x1011, 0x1015, 0x1100, 0x1200}, name="essai", note=lambda _m: None)

    if refused:
        with pytest.raises(confirm.PassCheckError):
            call()
    else:
        call()


def test_orphan_segments_are_admitted_only_after_a_pcs_cut_at_out():
    from core.bluray_p7.neutralized import NeutralizedPes
    from core.bluray_p7.prepare import _require_attributed_orphans
    from core.bluray_p7.subtitles import PgsTrack

    def track(units, orphans):
        return PgsTrack(Path("x"), np.arange(7) * 10, np.zeros(7), units, orphans)

    cut = NeutralizedPes(0x1200, 45, 2 * OUT, -1, "after", data=bytearray(ts.pes(ts.pcs([]), pts=2 * OUT)))
    _require_attributed_orphans(track([(0, 4), (5, 6)], {1}), [cut], "PGS")
    with pytest.raises(confirm.PassCheckError, match="sans PCS"):
        _require_attributed_orphans(track([(0, 4), (5, 6)], {1}), [], "PGS")
    with pytest.raises(confirm.PassCheckError, match="sans PCS"):  # PES livré entre le PCS coupé et l'orphelin
        _require_attributed_orphans(track([(0, 5), (6, 6)], {1}), [cut], "PGS")


def test_an_admitted_pgs_message_never_hides_another_one_of_the_same_muxer():
    from core.bluray_p7.prepare import _check_diagnostics

    lines = ["[matroska @ 0x1] [warning] Timestamps are unset in a packet for stream 2.",
             "[matroska @ 0x1] [warning] Encoder did not produce proper pts, making some up."]

    def call(*extra: str) -> None:
        _check_diagnostics(_diagnostics(*lines, *extra), Diagnostics(), PassPlan(0, 1, (2, 3)), admitted=set(),
                           pgs_with_orphans={3}, playlist_ranks={0: 0, 2: 1, 3: 2},
                           survey_ranks={0: 0, 1: 1, 2: 2, 3: 3}, pass_pids=set(), name="essai", note=lambda _m: None)

    call()
    for extra in ("[matroska @ 0x1] [warning] Application provided invalid, non monotonically increasing dts",
                  "[matroska @ 0x1] [error] Application provided invalid, non monotonically increasing dts",
                  "[matroska @ 0x7] [warning] Encoder did not produce proper pts, making some up."):
        if "0x7" in extra:
            lines = [lines[0]]
        with pytest.raises(confirm.PassCheckError):
            call(extra)


def test_head_and_tail_fingerprints_tolerate_only_justified_nulls(tmp_path, opens):
    from core.bluray_p7.prepare import _check_fingerprints

    playlist = _disc(tmp_path, packets_count=64)
    clip = check_eligibility(playlist, ffprobe="ffprobe")
    original = bytearray(clip.m2ts.read_bytes())
    original[10 * 192 + 5:10 * 192 + 7] = bytes([0x11, 0x00])  # paquet audio d'origine
    clip.m2ts.write_bytes(bytes(original))
    delivered = ts.neutralize(bytes(original), [10])
    survey = StreamSurvey(tmp_path, {0x1100: "audio"})
    survey.feed(delivered)
    survey.close()
    _check_fingerprints(clip, survey)
    altered = bytearray(delivered)
    altered[20 * 192 + 100] ^= 1
    (tmp_path / "s").mkdir()
    survey = StreamSurvey(tmp_path / "s", {0x1100: "audio"})
    survey.feed(bytes(altered))
    survey.close()
    with pytest.raises(confirm.PassCheckError, match="Empreinte"):
        _check_fingerprints(clip, survey)


def test_space_estimate_counts_surveys_from_sampled_pes_and_refuses_early(tmp_path, opens, monkeypatch):
    from core.bluray_p7 import space

    playlist = _disc(tmp_path, packets_count=4096)
    m2ts = playlist.parents[1] / "STREAM" / "00001.m2ts"
    rows = ts.stream(0x1011, [ts.pes(bytes(184 * 40))] * 60) + ts.stream(0x1015, [ts.pes(bytes(184 * 10))] * 60)
    data = ts.join(rows)
    data += bytes(ts.null_packet()) * (4096 - len(data) // 192)
    m2ts.write_bytes(data[:4096 * 192])
    clip = check_eligibility(playlist, ffprobe="ffprobe")
    estimate = space.estimate(clip, base_pid=0x1011, enhancement_pid=0x1015, retained_pids=set(), raw_base=False,
                              pgs_pids=set(), split_pids=set(), filter_pids={0x1011})
    assert estimate.peak == estimate.steps["assemblage"] and estimate.base > estimate.enhancement > 0
    assert set(estimate.steps) == {"passe", "assemblage"}  # ni annexe B, ni combined.hevc
    assert estimate.surveys > 120 * 50  # PES relevés, débuts du filtre et lignes du relevé FFmpeg comptés
    both = space.estimate(clip, base_pid=0x1011, enhancement_pid=0x1015, retained_pids=set(), raw_base=False,
                          pgs_pids=set(), split_pids=set(), filter_pids={0x1011}, keep_enhancement=True,
                          keep_enhancement_hevc=True)
    one = space.estimate(clip, base_pid=0x1011, enhancement_pid=0x1015, retained_pids=set(), raw_base=False,
                         pgs_pids=set(), split_pids=set(), filter_pids={0x1011}, keep_enhancement=True)
    # EL gardée en Matroska et en annexe B : les deux présentes pendant l'assemblage.
    assert both.steps["assemblage"] - one.steps["assemblage"] >= both.enhancement
    monkeypatch.setattr(space, "disk_usage", lambda _path: type("U", (), {"free": estimate.peak - 1})())
    monkeypatch.setattr(space, "RELEASE_WAIT_S", 0.0)
    with pytest.raises(space.InsufficientSpace, match="insuffisant"):
        space.require_space(tmp_path, estimate.peak, "préparation complète")
    from core.runner import TaskCancelledError

    with pytest.raises(TaskCancelledError):  # annulation pendant l'attente : jamais une erreur d'espace
        space.require_space(tmp_path, estimate.peak, "p7.mkv", cancelled=lambda: True)
    with pytest.raises(TaskCancelledError):  # même si la place suffit : l'étape suivante ne démarre pas
        space.require_space(tmp_path, 1, "p7.mkv", cancelled=lambda: True)
    assert "juste" in space.check_estimate(tmp_path, estimate)  # manque inférieur à l'incertitude : averti
    monkeypatch.setattr(space, "disk_usage", lambda _path: type("U", (), {"free": estimate.peak // 2})())
    with pytest.raises(space.InsufficientSpace):
        space.check_estimate(tmp_path, estimate)
    free = iter([0, 0, estimate.peak])  # espace rendu peu après une suppression
    monkeypatch.setattr(space, "RELEASE_WAIT_S", 30.0)
    monkeypatch.setattr(space, "disk_usage", lambda _path: type("U", (), {"free": next(free)})())
    space.require_space(tmp_path, estimate.peak, "préparation complète")


def _python(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def test_relay_feeds_pass_and_survey_the_same_bytes(tmp_path):
    from core.bluray_p7.relay import relay

    data = ts.join(ts.stream(0x1100, [ts.pes(bytes(500), pts=9000 * k) for k in range(20)]))
    source = tmp_path / "clip.m2ts"
    source.write_bytes(data)
    received = tmp_path / "received.bin"
    reader = _python(f"import sys; sys.stdout.buffer.write(open({str(source)!r}, 'rb').read())")
    passe = _python(f"import sys; open({str(received)!r}, 'wb').write(sys.stdin.buffer.read())")
    survey = StreamSurvey(tmp_path, {0x1100: "audio"})
    result = relay(reader, passe, survey)
    assert (result.delivered_bytes, result.reader_code, result.pass_code) == (len(data), 0, 0)
    assert received.read_bytes() == data and survey.pids[0x1100].count == 20 and not result.pass_left_early


def test_relay_reports_premature_end_early_exit_and_cancellation(tmp_path):
    from core.bluray_p7.relay import RelayCancelled, relay

    short = _python("import sys; sys.stdout.buffer.write(bytes(192 * 32)); sys.exit(0)")
    sink = _python("import sys; sys.stdin.buffer.read()")
    result = relay(short, sink, StreamSurvey(tmp_path, {0x1100: "audio"}))
    assert result.delivered_bytes == 192 * 32  # fin prématurée : compte d'octets confronté par l'appelant
    endless = _python("import sys, time\nwhile True:\n    sys.stdout.buffer.write(bytes(192 * 32)); time.sleep(0.01)")
    flood = _python("import sys\nwhile True:\n    sys.stdout.buffer.write(bytes(6144 * 1365))")
    quitter = _python("import sys; sys.exit(0)")  # consommateur sorti à 0 avant la fin des octets
    for label, kwargs, expected in (
        ("early", {}, None),
        ("cancel", {"cancelled": (lambda calls=iter(range(10**9)): next(calls) > 5)}, RelayCancelled),
    ):
        folder = tmp_path / label
        folder.mkdir()
        reader, consumer = (flood, quitter) if label == "early" else (endless, sink)
        if expected is None:
            found = relay(reader, consumer, StreamSurvey(folder, {0x1100: "audio"}), **kwargs)
            assert found.pass_left_early and found.reader_code != 0
        else:
            with pytest.raises(expected):
                relay(reader, consumer, StreamSurvey(folder, {0x1100: "audio"}), **kwargs)


def test_relay_cancellation_is_honoured_while_waiting_for_the_processes(tmp_path):
    from core.bluray_p7.relay import RelayCancelled, relay

    flood = _python("import sys\nwhile True:\n    sys.stdout.buffer.write(bytes(6144 * 1365))")
    stubborn = _python("import signal, sys, time\nsys.stdin.close()\nwhile True:\n    time.sleep(0.1)")
    state = {"calls": 0}

    def cancelled() -> bool:
        state["calls"] += 1
        return state["calls"] > 20

    with pytest.raises(RelayCancelled):
        relay(flood, stubborn, StreamSurvey(tmp_path, {0x1100: "audio"}), cancelled=cancelled)


def test_survey_failure_stops_both_processes(tmp_path, monkeypatch):
    from core.bluray_p7.relay import relay

    endless = _python("import sys, time\nwhile True:\n    sys.stdout.buffer.write(bytes(192 * 32)); time.sleep(0.01)")
    sink = _python("import sys; sys.stdin.buffer.read()")
    survey = StreamSurvey(tmp_path, {0x1100: "audio"})

    def broken(_window: bytes) -> None:
        raise RuntimeError("relevé en échec")

    monkeypatch.setattr(survey, "feed", broken)
    with pytest.raises(RuntimeError, match="relevé en échec"):
        relay(endless, sink, survey)


@pytest.mark.parametrize("retained, message", [((2, 2), "en double"), ((1,), "contient la BL et l'EL")])
def test_selection_is_validated_before_any_reading(tmp_path, retained, message):
    from core.bluray_dovi import BluRayDolbyVision
    from core.bluray_p7.prepare import prepare_bluray_playlist

    pair = BluRayDolbyVision(base_index=0, enhancement_index=1, base_pid=0x1011, enhancement_pid=0x1015, el_type="FEL",
                             width=3840, height=2160, frame_rate="24000/1001")
    with pytest.raises(confirm.PassCheckError, match=message):
        prepare_bluray_playlist(tmp_path / "00800.mpls", pair, tmp_path / "work", retained=retained,
                                expected_signatures={}, ffmpeg="ffmpeg", ffprobe="ffprobe")
    assert not (tmp_path / "work").exists()


def test_failed_cleanup_is_reported(tmp_path, monkeypatch):
    from core.bluray_p7 import prepare as prepare_module

    folder = tmp_path / "w"
    folder.mkdir()
    (folder / "f").write_bytes(b"x")
    original = prepare_module.shutil.rmtree

    def failing(path, **kwargs):
        handler = kwargs.get("onexc") or kwargs.get("onerror")
        handler(None, str(path / "f"), PermissionError("verrouillé"))

    monkeypatch.setattr(prepare_module.shutil, "rmtree", failing)
    assert prepare_module._remove_tree(folder) == [f"{folder / 'f'} : verrouillé"]
    monkeypatch.setattr(prepare_module.shutil, "rmtree", original)


# -- assemblage P7 de bout en bout (médias synthétiques, mux émulé) -------------------------------------------------
def _hvcc(vps: bytes, sps: bytes, pps: bytes) -> bytes:
    header = bytearray(23)
    header[0], header[21], header[22] = 1, 0x0F, 3
    for kind, nal in ((32, vps), (33, sps), (34, pps)):
        header += bytes([0x80 | kind]) + (1).to_bytes(2, "big") + len(nal).to_bytes(2, "big") + nal
    return bytes(header)


def _write_mkv(path: Path, tracks: tuple, blocks: list[MatroskaBlock]) -> None:
    from core.matroska.mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack
    from core.matroska.writer import MatroskaWriter

    MatroskaWriter().write(MatroskaMuxPlan(
        output=path,
        tracks=tuple(MatroskaMuxTrack(source=path, source_track=track, output_number=track.number,
                                      output_uid=track.uid) for track in tracks),
        packets=tuple(MatroskaMuxPacket(block.track_number, block, index) for index, block in enumerate(blocks)),
    ))


def _annexb_units(data: bytes) -> list[list[bytes]]:
    from core.bluray_p7.survey import annexb_nals

    units: list[list[bytes]] = []
    for nal in annexb_nals(data):
        if (nal[0] >> 1) & 0x3F == 35 or not units:
            units.append([])
        units[-1].append(nal)
    return units


def test_both_readers_flag_block_group_elements_the_writer_cannot_reproduce(tmp_path):
    """BlockGroup portant un ReferencePriority : signalé par le lecteur fenêtré comme par le lecteur séquentiel
    (repli), avec ou sans charge ; l'assemblage P7 refuse alors le bloc au lieu de le perdre."""
    from core.matroska.ebml import ascii_element, uint_element
    from core.matroska.ids import CODEC_ID_ID, TRACK_NUMBER_ID, TRACK_TYPE_ID, TRACK_UID_ID
    from core.matroska.reader import MatroskaTrack

    raw = b"".join((uint_element(TRACK_NUMBER_ID, 1), uint_element(TRACK_UID_ID, 1), uint_element(TRACK_TYPE_ID, 17),
                    ascii_element(CODEC_ID_ID, "S_HDMV/PGS")))
    track = MatroskaTrack(number=1, uid=1, track_type=17, codec_id="S_HDMV/PGS", codec_private=b"",
                          language_bcp47="", language="und", name="", raw_entry=raw)
    path = tmp_path / "group.mkv"
    _write_mkv(path, (track,), [MatroskaBlock(track_number=1, timestamp_ms=0, flags=0x80, payload=b"x" * 8,
                                              timestamp_ns=0, codec_state=b"MUXV")])
    data = path.read_bytes()
    assert data.count(b"\xa4\x84MUXV") == 1
    path.write_bytes(data.replace(b"\xa4\x84MUXV", b"\xfa\x84MUXV"))  # CodecState → ReferencePriority, même taille
    reader = MatroskaReader(path)
    assert [block.unrepresented_group_elements for block in reader.blocks()] == [True]
    for read_payload in (True, False):
        assert [block.unrepresented_group_elements
                for block in reader._blocks_stream(track_numbers=None, read_payload=read_payload,
                                                   first_lace_only=False)] == [True]


@pytest.mark.parametrize("defect", [None, "late_el", "short_el", "no_rpu", "bl_rpu", "two_pictures",
                                    "no_first_slice", "el_bad_header", "unrepresented",
                                    "aud_no_first_slice", "el_no_first_slice", "missing_pps", "el_sei_tid0",
                                    "el_reserved_prefix"])
def test_p7_assembly_composes_each_rank_from_the_layers(tmp_path, monkeypatch, defect):
    """P7 composée en mémoire, une lecture et une écriture : chaque image = BL puis EL enveloppée (RPU nu), comme
    ``dovi_tool mux`` suivi du réécrivain (oracle indépendant ci-dessous) ; refus qui tiennent lieu de l'ancienne
    relecture : couches désalignées, RPU absent ou dans la BL, bloc qui n'est pas une image, NAL d'en-tête invalide,
    élément de bloc que l'écriture ne reproduit pas."""
    from core.bluray_p7.assemble import assemble_p7
    from core.matroska.ebml import ascii_element, binary_element, element, uint_element
    from core.matroska.ids import CODEC_ID_ID, CODEC_PRIVATE_ID, TRACK_NUMBER_ID, TRACK_TYPE_ID, TRACK_UID_ID, \
        VIDEO_ID
    from core.matroska.reader import MatroskaTrack

    vps, sps, pps = bytes([0x40, 1, 0x0C]), bytes([0x42, 1, 0x01, 0x60]), bytes([0x44, 1, 0xC1])
    aud = bytes([35 << 1, 1, 0x50])

    def frame(k: int) -> bytes:
        # En-tête de slice : premier segment (1), no_output_of_prior_pics (IRAP : 0), PPS 0 (ue « 1 »).
        return bytes([(19 if k == 0 else 1) << 1, 1, 0xA0 if k == 0 else 0xC0, k + 1]) + bytes(12)

    def length_prefixed(nals: list[bytes]) -> bytes:
        return b"".join(len(nal).to_bytes(4, "big") + nal for nal in nals)

    def entry(number: int, kind: int, codec: str, private: bytes) -> bytes:
        extra = element(VIDEO_ID, uint_element(bytes.fromhex("b0"), 64) + uint_element(bytes.fromhex("ba"), 32)) \
            if kind == 1 else b""
        return b"".join((uint_element(TRACK_NUMBER_ID, number), uint_element(TRACK_UID_ID, number),
                         uint_element(TRACK_TYPE_ID, kind), ascii_element(CODEC_ID_ID, codec),
                         binary_element(CODEC_PRIVATE_ID, private) if private else b"", extra))

    def track(number: int, kind: int, codec: str, private: bytes = b"") -> MatroskaTrack:
        return MatroskaTrack(number=number, uid=number, track_type=kind, codec_id=codec, codec_private=private,
                             language_bcp47="", language="und", name="",
                             raw_entry=entry(number, kind, codec, private))

    base_private, el_private = _hvcc(vps, sps, pps), _hvcc(vps, sps, pps)
    count = 3
    rpu = [bytes([62 << 1, 1, 0x19, k]) for k in range(count)]

    def base_units(k: int) -> list[bytes]:
        nals = [aud, *([vps, sps, pps] if k == 0 else []), frame(k)]
        if k == 1 and defect == "bl_rpu":
            nals.append(rpu[k])
        if k == 1 and defect == "two_pictures":
            nals.append(frame(2))  # second premier slice : deux images dans un bloc
        if k == 1 and defect == "no_first_slice":
            nals = [bytes([1 << 1, 1, 0x00, 7])]  # slice sans premier segment, sans NAL préfixe
        if k == 1 and defect == "missing_pps":
            nals.append(bytes([1 << 1, 1, 0x0C, 7]))  # slice secondaire : PPS 11 (ue « 0001100 »), jamais transmis
        if k == 1 and defect == "aud_no_first_slice":
            nals = [aud, bytes([1 << 1, 1, 0x00, 7])]  # AUD puis slice sans premier segment
        return nals

    base_blocks = [MatroskaBlock(track_number=1, timestamp_ms=42 * k, flags=0x80 if k == 0 else 0,
                                 payload=length_prefixed(base_units(k)),
                                 timestamp_ns=42_000_000 * k, is_keyframe=k == 0) for k in range(count)]
    pgs_blocks = [MatroskaBlock(track_number=2, timestamp_ms=42 * k, flags=0x80, payload=b"".join(ts.subtitle(k + 1)),
                                timestamp_ns=42_000_000 * k, is_keyframe=True) for k in range(count)]
    playlist, enhancement = tmp_path / "playlist.mkv", tmp_path / "enhancement.mkv"
    _write_mkv(playlist, (track(1, 1, "V_MPEGH/ISO/HEVC", base_private), track(2, 17, "S_HDMV/PGS")),
               [block for pair in zip(base_blocks, pgs_blocks) for block in pair])
    eos = [bytes([36 << 1, 1])]  # marqueur de fin sur la dernière image, comme un film
    el_frames = [bytes([(19 if k == 0 else 1) << 1, 0 if defect == "el_bad_header" and k == 2 else 1,
                        0xA0 if k == 0 else 0xC0, 0x40 + k]) + bytes(6) for k in range(count)]
    if defect == "el_no_first_slice":
        el_frames[1] = bytes([1 << 1, 1, 0x00, 0x41]) + bytes(6)  # EL : AUD puis slice sans premier segment
    el_units = [[aud, *([vps, sps, pps] if k == 0 else []), el_frames[k],
                 *([] if defect == "no_rpu" and k == 1 else [rpu[k]]), *(eos if k == count - 1 else [])]
                for k in range(count)]
    if defect == "el_sei_tid0":
        el_units[1].insert(-1, bytes([40 << 1, 0, 0x80]))  # SEI suffixe à temporal_id nul : enveloppé, gardé
    if defect == "el_reserved_prefix":
        el_units[2][0] = bytes([41 << 1, 1, 0x80])  # NAL réservée 41 en tête de l'image EL (au lieu de l'AUD)
    late = 1 if defect == "late_el" else 0
    _write_mkv(enhancement, (track(1, 1, "V_MPEGH/ISO/HEVC", el_private),), [
        MatroskaBlock(track_number=1, timestamp_ms=42 * k + late * (k == 2), flags=0x80 if k == 0 else 0,
                      payload=length_prefixed(el_units[k]), timestamp_ns=(42 * k + late * (k == 2)) * 1_000_000,
                      is_keyframe=k == 0) for k in range(count - (defect == "short_el"))])

    written = {1: confirm.WrittenTrack(True), 2: confirm.WrittenTrack(False)}
    collected: list[MatroskaBlock] = []
    kwargs = dict(playlist=playlist, enhancement=enhancement, width=3840, height=2160, frame_rate="24000/1001",
                  cancelled=None, name="essai", written=written, enhancement_written=confirm.WrittenTrack(True),
                  collect={2: collected.append})
    if defect is not None and defect not in ("el_sei_tid0", "el_reserved_prefix"):
        message = {"late_el": "désalignées à l'image 3", "short_el": "désalignées à l'image 3",
                   "no_rpu": "sans RPU Dolby Vision unique à l'image 2",
                   "bl_rpu": "porteuse d'un RPU ou d'une NAL 63 à l'image 2",
                   "two_pictures": "pas exactement une image à l'image 2",
                   "no_first_slice": "pas exactement une image à l'image 2",
                   "aud_no_first_slice": "Couche BL : bloc qui n'est pas exactement une image à l'image 2",
                   "el_no_first_slice": "Couche EL : bloc qui n'est pas exactement une image à l'image 2",
                   "missing_pps": "Couche BL : slice qui référence un PPS absent à l'image 2",
                   "el_bad_header": "en-tête invalide dans la couche EL à l'image 3",
                   "unrepresented": "élément non reproductible"}[defect]
        if defect == "unrepresented":
            blocks = MatroskaReader.blocks

            def flagged(self, *args, **kwargs):
                for block in blocks(self, *args, **kwargs):
                    yield dataclasses.replace(block, unrepresented_group_elements=True) \
                        if block.track_number == 2 else block

            monkeypatch.setattr(MatroskaReader, "blocks", flagged)
        with pytest.raises(confirm.PassCheckError, match=message):
            assemble_p7(tmp_path, **kwargs)
        return
    output = assemble_p7(tmp_path, **kwargs)
    assert output.name == "p7.mkv" and len(collected) == count and written[1].count == count
    assert sorted(path.name for path in tmp_path.iterdir()) == ["p7.mkv", "playlist.mkv"]

    # Oracle indépendant : ce qu'écrivaient dovi_tool mux (EL enveloppée en NAL 63, RPU nu) puis le réécrivain
    # (doublons exacts de jeux de paramètres retirés, ordre H.265 stable).
    def oracle(k: int) -> list[bytes]:
        base = [aud, *([vps, sps, pps] if k == 0 else []), frame(k)]
        added = [nal if (nal[0] >> 1) & 0x3F == 62 else bytes([0x7E, 0x01]) + nal for nal in el_units[k]]
        order = {35: 0, 32: 10, 33: 10, 34: 10, 39: 20, 40: 40, 62: 50, 63: 50}
        kept: list[bytes] = []
        for nal in base + added:
            nal = nal.rstrip(b"\0")  # l'annexe B de l'outil perdait les octets nuls de fin (code de début suivant)
            if (nal[0] >> 1) & 0x3F in (32, 33, 34, 39) and nal in kept:
                continue
            kept.append(nal)
        return sorted(kept, key=lambda nal: order.get((nal[0] >> 1) & 0x3F, 30 if (nal[0] >> 1) & 0x3F < 32 else 35))

    reader = MatroskaReader(output)
    video = [block for block in reader.blocks() if block.track_number == 1]
    assert [block.payload for block in video] == [length_prefixed(oracle(k)) for k in range(count)]
    assert [block.timestamp_ns for block in video] == [42_000_000 * k for k in range(count)]
    assert reader.tracks()[0].codec_private == _expected_hvcc(base_private, [vps, sps, pps])


def test_pgs_payloads_survive_survey_windows_cutting_a_pes(tmp_path):
    from core.bluray_p7.survey import iter_pes_payloads

    sets = ts.subtitle() + ts.erase()
    data = ts.join(ts.stream(0x1200, [ts.pes(segment * 3, pts=90_000) for segment in sets]))
    survey = StreamSurvey(tmp_path, {0x1200: "pgs"}, payload_pids={0x1200})
    for offset in range(0, len(data), 192 * 3):  # fenêtres de trois paquets : PES coupés en chemin
        survey.feed(data[offset:offset + 192 * 3])
    survey.close()
    assert [payload for _spn, _pts, _dts, payload in iter_pes_payloads(tmp_path / "pes-1200.bin")] == \
        [segment * 3 for segment in sets]


# -- défauts de la seconde relecture ---------------------------------------------------------------------------------
def test_truehd_kept_alone_on_a_shared_pid_never_mixes_its_ac3_companion(tmp_path):
    from core.bluray_p7.head import pid_groups

    program = {1: ProbedStream(1, 0x1100, "audio", "truehd", {}), 2: ProbedStream(2, 0x1100, "audio", "ac3", {})}
    groups = stream_groups(program)
    truehd, ac3 = b"T" * 300, b"A" * 200
    data = ts.join(ts.stream(0x1100, [ts.pes(truehd, pts=0, extension=0x72), ts.pes(ac3, pts=0, extension=0x76)]))
    for label, pids in (("program", {1: 0x1100, 2: 0x1100}), ("alone", {1: 0x1100})):
        folder = tmp_path / label
        folder.mkdir()
        survey = _survey(folder, data, {0x1100: "audio"}, groups=pid_groups(groups, pids))
        assert survey.pids[0x1100].digest(0) == hashlib.sha1(truehd).hexdigest(), label


def test_ig_pes_exactly_at_out_unmasks_the_pg_behind_it(tmp_path):
    """IG à OUT : lue puis réinsérée derrière le PG dans le même appel ; le PG devient neutralisable."""
    ig = ts.stream(0x1400, [ts.pes(bytes(20), pts=2 * OUT)])
    kwargs = dict(audio_pts=[2 * IN, 2 * IN + 90, 2 * OUT + 90], pid=0x1200, counts=(1, 0, 1, 1))
    original = ts.join(ig, ts.stream(0x1011, [ts.pes(bytes(100), pts=2 * IN)]),
                       ts.stream(0x1200, [ts.pes(bytes(100), pts=pts) for pts in kwargs["audio_pts"]]))
    pid_of = [((original[r * 192 + 5] & 0x1F) << 8) | original[r * 192 + 6] for r in range(len(original) // 192)]
    ranks = [rank for rank, pid in enumerate(pid_of) if pid == 0x1200]
    ig_rank = pid_of.index(0x1400)
    m2ts = tmp_path / "clip.m2ts"
    m2ts.write_bytes(original)
    filtered = filter_list(1, 0, 1, 1)
    assert ig_rank < ranks[0]

    def check(folder: str, wiped: list[int]):
        (tmp_path / folder).mkdir()
        survey = _survey(tmp_path / folder, ts.neutralize(original, wiped), {0x1011: "video"},
                         filter_pids=frozenset(filtered))
        return check_neutralized(m2ts, survey.null_positions(), layers={0x1011}, filtered=filtered,
                                 delivered=survey.pusi_log(), in_90k=2 * IN, out_90k=2 * OUT)

    report = check("exact", [ig_rank, ranks[2]])
    assert [(entry.pid, entry.side) for entry in report.pes] == [(0x1400, "after"), (0x1200, "after")]
    with pytest.raises(NeutralizationError, match="livré alors que"):
        check("delivered", [ig_rank])  # PG après OUT livré alors que le filtre, démasqué, le neutralise


def test_pass_leaving_while_the_reader_waits_is_reported_at_once(tmp_path):
    import time

    from core.bluray_p7.relay import relay

    waiting = _python("import sys, time\nsys.stdout.buffer.write(bytes(192)); sys.stdout.flush(); time.sleep(60)")
    started = time.monotonic()
    result = relay(waiting, _python("import sys; sys.exit(0)"), StreamSurvey(tmp_path, {0x1100: "audio"}))
    assert result.pass_left_early and time.monotonic() - started < 20


def test_oversized_pes_is_abandoned_instead_of_growing_without_bound(tmp_path, monkeypatch):
    from core.bluray_p7 import survey as survey_module

    monkeypatch.setattr(survey_module, "MAX_PES_BYTES", 1000)
    data = ts.join(ts.stream(0x1011, [ts.pes(bytes(5000), pts=0, declared_length=False)]))
    survey = _survey(tmp_path, data, {0x1011: "video"})
    assert "début suivant absent" in survey.pids[0x1011].malformed[0][1]


def test_short_clip_info_extension_marker_and_trailing_pgs_bytes_are_refused():
    data = bytearray(ts.clpi(packets_count=64, start=IN, end_=OUT))
    data[40:44] = bytes(4)  # ClipInfo de longueur nulle : compteur lu au-delà du bloc
    with pytest.raises(ValueError, match="ClipInfo"):
        parse_clpi(bytes(data))
    header = bytearray(ts.pes(b"x", pts=5, extension=0x76))
    header[15] &= 0x7F  # bit marqueur de PES_extension_field_length
    assert "extension PES 2" in parse_pes_header(bytes(header))[4]
    for rank in (0, -1):  # octets surnuméraires dans le PCS, puis dans le END
        sets = ts.subtitle()
        sets[rank] = ts.segment(sets[rank][0], sets[rank][3:] + b"\0")
        with pytest.raises(pgs.PgsDecodeError):
            pgs.chronology(_sets((0, sets)))


def test_written_durations_are_compared_exactly():
    packets = _crc([(0, 2880, 0, b"a")])
    for duration_ns, refused in ((None, False), (32_000_000, False), (32_900_000, True)):
        written = confirm.WrittenTrack(False, expected=confirm.ExpectedUnits.from_packets(packets))
        written.add(0, duration_ns, b"a")
        assert (written.error is not None) is refused


def test_disk_records_leave_no_open_file_behind(tmp_path):
    from core.bluray_p7.survey import RECORD, DiskArray

    path = tmp_path / "records.bin"
    _records([(k, b"x") for k in range(5)]).tofile(path)
    records = DiskArray(path, RECORD)
    assert len(records) == 5 and records[1:3]["pts"].tolist() == [1, 2] and int(records[-1]["pts"]) == 4
    assert records["pts"].tolist() == list(range(5))
    if sys.platform.startswith("linux"):
        import os

        opened = {os.readlink(f"/proc/self/fd/{fd}") for fd in os.listdir("/proc/self/fd")
                  if os.path.islink(f"/proc/self/fd/{fd}")}
        assert str(path) not in opened and str(path) not in Path("/proc/self/maps").read_text()


def test_pass_map_must_match_the_probed_signature():
    from core.bluray_p7.prepare import _check_pass_map

    plan = PassPlan(0, 1, (2,))
    video = {"width": 3840, "height": 2160}
    streams = {0: ProbedStream(0, 0x1011, "video", "hevc", video), 1: ProbedStream(1, 0x1015, "video", "hevc", video),
               2: ProbedStream(2, 0x1100, "audio", "dts", {"sample_rate": "48000", "channel_layout": "5.1(side)"})}
    headers = {0: {"codec_id": "hevc", "dimensions": "3840x2160"}, 1: {"codec_id": "hevc", "dimensions": "3840x2160"},
               2: {"codec_id": "dts", "sample_rate": "48000", "channel_layout_name": "5.1(side)"}}
    journal = _diagnostics("[info]   Stream #0:0[0x1011]: Video: hevc (Main 10)",
                           "[info]   Stream #0:1[0x1015], 25, 1/90000: Video: hevc (Main 10)",
                           "[info]   Stream #0:2[0x1100]: Audio: dts (DTS-HD MA) ([134][0][0][0] / 0x0086)",
                           "[info]   Stream #0:0: Video: hevc (Main 10)").input_streams
    _check_pass_map(headers, journal, plan, streams, "essai")
    with pytest.raises(confirm.PassCheckError, match="entrée de la passe"):  # même format, autre PID
        _check_pass_map(headers, {**journal, 2: (0x1101, "dts")}, plan, streams, "essai")
    headers[2]["codec_id"] = "ac3"
    with pytest.raises(confirm.PassCheckError, match="codec_id"):
        _check_pass_map(headers, journal, plan, streams, "essai")


def test_survey_closes_every_file_when_one_close_fails(tmp_path):
    data = ts.join(ts.stream(0x1100, [ts.pes(bytes(50), pts=0)]), ts.stream(0x1101, [ts.pes(bytes(50), pts=0)]))
    survey = StreamSurvey(tmp_path, {0x1100: "audio", 0x1101: "audio"}, payload_pids={0x1100, 0x1101},
                          filter_pids=frozenset({0x1100}))
    survey.feed(data + data)

    class Full:
        def __init__(self, handle):
            self.handle = handle

        def write(self, raw):
            return self.handle.write(raw)

        def close(self):
            self.handle.close()
            raise OSError(28, "plus de place")

    payloads = [found._payloads for found in survey.pids.values()]
    survey.pids[0x1100]._payloads = Full(payloads[0])
    with pytest.raises(OSError, match="plus de place"):
        survey.close()
    assert all(handle.closed for handle in (*payloads, survey._pusi, *(f._handle for f in survey.pids.values())))


def test_imposed_origin_is_exact_at_the_tick():
    for origin in (377910000 - 5_400_000, 1, 8_589_934_591):
        command = pass_command("ffmpeg", PassPlan(0, 1, origin_90k=origin), Path("w"))
        offset_us = round(float(command[command.index("-itsoffset") + 1]) * 1_000_000)
        assert round(offset_us * 90000 / 1_000_000) == -origin and "-copyts" in command


def test_source_padding_is_never_a_reason_to_refuse(tmp_path, monkeypatch):
    """Multiplex plein de bourrage d'origine : relu par lots et compté ; la neutralisation au milieu reste trouvée."""
    from core.bluray_p7 import neutralized as module

    monkeypatch.setattr(module, "_WINDOW", 700)
    monkeypatch.setattr(module, "_RUN_UNITS", 5)
    padding = [ts.null_packet() for _ in range(3000)]
    for label, wiped, sides in (("ok", [0], ["before"]), ("lost", [0, 1], None)):
        folder = tmp_path / label
        folder.mkdir()
        case = _neutralized_case(folder, audio_pts=[2 * IN - 720, 2 * IN, 2 * IN + 2880], wiped=wiped, extra=[padding])
        if sides is None:
            with pytest.raises(NeutralizationError, match="libbluray le lit"):
                check_neutralized(layers={0x1011}, **case)
        else:
            report = check_neutralized(layers={0x1011}, **case)
            assert [entry.side for entry in report.pes] == sides and report.padding >= 3000


def test_atypical_pgs_outside_the_playlist_changes_nothing_inside(tmp_path):
    broken = ts.subtitle(2)
    broken[3] = ts.ods(0, [[1] * 4, [1] * 3])
    after = _pgs_plan(tmp_path, [(180_000, ts.subtitle()), (900_000, broken)])
    assert after.warning is None and after.open_rank == 0 and after.expected[-1].time == 10_000
    before = _pgs_plan(tmp_path, [(9_000, broken), (180_000, ts.subtitle()), (270_000, ts.erase())])
    assert before.warning is None and [change.time for change in before.expected] == [2000, 3000]


def test_last_pgs_set_without_end_is_copied(tmp_path):
    plan = _pgs_plan(tmp_path, [(180_000, ts.subtitle()), (270_000, ts.erase()), (360_000, ts.subtitle(2)[:-1])])
    assert plan.warning and not plan.drop and plan.open_rank == 2  # copié, et terminé à OUT
    assert confirm.pgs_units(np.array([0x16, 0x17, 0x80, 0x16, 0x17])) == ([(0, 2), (3, 4)], set())


def test_failed_reference_write_releases_its_source(tmp_path):
    from core.bluray_p7.survey import write_pes_payloads

    closed = []

    def entries():
        try:
            yield 1, 2, 3, b"x"
            yield 1, 2, 3, "pas des octets"
        finally:
            closed.append(True)

    source = entries()
    with pytest.raises(TypeError):
        write_pes_payloads(tmp_path / "ref", source)
    assert closed


def test_track_identifier_starting_with_a_zero_byte_is_not_a_difference():
    """FFmpeg tire l'identifiant de piste au hasard et l'écrit sur 8 octets : une fois sur 256, il commence par 0."""
    from core.bluray_p7.assemble import _entry_fields
    from core.matroska.ebml import ascii_element, element, uint_element
    from core.matroska.ids import CODEC_ID_ID, TRACK_NUMBER_ID, TRACK_UID_ID

    def entry(uid: bytes, codec: str = "A_AC3") -> bytes:
        return uint_element(TRACK_NUMBER_ID, 4) + element(TRACK_UID_ID, uid) + ascii_element(CODEC_ID_ID, codec)

    uid = bytes([0, 1, 2, 3, 4, 5, 6, 7])
    assert _entry_fields(entry(uid)) == _entry_fields(entry(uid[1:]))
    assert _entry_fields(entry(uid)) != _entry_fields(entry(bytes([1]) + uid[1:]))
    assert _entry_fields(entry(uid)) != _entry_fields(entry(uid, "A_EAC3"))


def test_sup_extraction_keeps_exact_times_and_clears_a_display_still_shown_at_out(tmp_path):
    """``.sup`` depuis la référence de la passe : jeu affiché avant ``IN`` repris à ``IN``, jeu présenté à son PTS exact
    (90 kHz, repère de l'artefact), effacement écrit à ``OUT`` et vérifié au décodage."""
    from core.bluray_p7 import pgs
    from core.bluray_p7.subtitles import read_sup, write_sup
    from core.bluray_p7.survey import write_pes_payloads
    from tests._bluray_ts import subtitle

    origin, in_90k, out_90k = 1_000_000, 1_090_000, 1_900_000
    reference = tmp_path / "pgs.ref"
    write_pes_payloads(reference, [(1, in_90k - 90_000, in_90k - 90_000, b"".join(subtitle(2))),
                                   (2, in_90k + 45_001, in_90k + 45_001, b"".join(subtitle(1)))])
    output = tmp_path / "piste.sup"
    write_sup(reference, output, in_90k=in_90k, out_90k=out_90k, origin_90k=origin)
    sets = read_sup(output)
    assert [time for time, _segments in sets] == [in_90k - origin, in_90k + 45_001 - origin, out_90k - origin]
    built = pgs.Chronology()
    for time, display_set in sets:
        built.add(time, display_set)
    changes = built.finish()
    assert changes[-1].empty and changes[-1].time == out_90k - origin


def test_sup_keeps_the_state_shown_at_in_even_when_replaced_a_few_ticks_later(tmp_path):
    """Sous-titre forcé visible à ``IN``, remplacé 5 ticks après : son état initial reste dans le ``.sup`` ; origine
    de l'artefact 20 ticks après ``IN`` : repère conservé (effacement à ``OUT − origine``), aucun PTS négatif."""
    from core.bluray_p7 import pgs
    from core.bluray_p7.subtitles import read_sup, write_sup
    from core.bluray_p7.survey import write_pes_payloads
    from tests._bluray_ts import subtitle

    in_90k, out_90k = 1_090_000, 1_900_000
    reference = tmp_path / "pgs.ref"
    write_pes_payloads(reference, [(1, in_90k - 900, in_90k - 900, b"".join(subtitle(2, forced=True))),
                                   (2, in_90k + 5, in_90k + 5, b"".join(subtitle(1)))])
    output = tmp_path / "piste.sup"
    write_sup(reference, output, in_90k=in_90k, out_90k=out_90k, origin_90k=in_90k)
    sets = read_sup(output)
    assert [time for time, _segments in sets] == [0, 5, out_90k - in_90k]
    built = pgs.Chronology()
    for time, display_set in sets:
        built.add(time, display_set)
    assert [change.time for change in built.finish()][:2] == [0, 5]
    write_sup(reference, output, in_90k=in_90k, out_90k=out_90k, origin_90k=in_90k + 20)
    assert [time for time, _segments in read_sup(output)] == [0, 0, out_90k - in_90k - 20]


def test_sup_epoch_opened_by_two_sets_before_in_is_cleared_at_out(tmp_path):
    """Époque ouverte avant ``IN`` par deux jeux (affichage puis composition sans WDS) : deux jeux distincts repris à
    ``IN``, effacement écrit à ``OUT`` (fusionnés, le décodage échouait et le sous-titre restait affiché)."""
    from core.bluray_p7 import pgs
    from core.bluray_p7.subtitles import read_sup, write_sup
    from core.bluray_p7.survey import write_pes_payloads
    from tests._bluray_ts import pcs, segment, subtitle

    in_90k, out_90k = 1_000, 3_000
    reference = tmp_path / "pgs.ref"
    write_pes_payloads(reference, [(1, 900, 900, b"".join(subtitle(2))),
                                   (2, 950, 950, pcs([(0, 0, True, 100, 900)], state=0, number=1)
                                    + segment(pgs.END))])
    output = tmp_path / "piste.sup"
    write_sup(reference, output, in_90k=in_90k, out_90k=out_90k, origin_90k=in_90k)
    sets = read_sup(output)
    assert [time for time, _segments in sets] == [0, 0, 2_000]
    changes = pgs.chronology(sets)
    assert [(change.time, change.empty) for change in changes] == [(0, False), (2_000, True)]


def test_sup_broken_preamble_before_in_does_not_drop_the_clear_at_out(tmp_path):
    """Jeu défectueux avant ``IN`` (sans END) puis nouvelle époque après ``IN`` : le jeu défectueux est écarté, le
    sous-titre suivant est effacé à ``OUT`` (le décodage abandonné au premier défaut publiait sans effacement)."""
    from core.bluray_p7 import pgs
    from core.bluray_p7.subtitles import read_sup, write_sup
    from core.bluray_p7.survey import write_pes_payloads
    from tests._bluray_ts import ods, pcs, pds, segment, subtitle, wds

    in_90k, out_90k = 1_000, 3_000
    reference = tmp_path / "pgs.ref"
    write_pes_payloads(reference, [(1, 900, 900, b"".join(subtitle(2)[:-1])),
                                   (2, 1_100, 1_100, b"".join(subtitle(1)))])
    output = tmp_path / "piste.sup"
    write_sup(reference, output, in_90k=in_90k, out_90k=out_90k, origin_90k=in_90k)
    sets = read_sup(output)
    assert [time for time, _segments in sets] == [100, 2_000]
    assert [(change.time, change.empty) for change in pgs.chronology(sets)] == [(100, False), (2_000, True)]
    # Jeu dépendant du préambule défectueux juste après IN (objet absent sans le jeu défectueux) : écarté.
    write_pes_payloads(reference, [(1, 900, 900, b"".join(subtitle(2)[:-1])),
                                   (2, 1_050, 1_050, pcs([(5, 0, False, 100, 900)], state=0x00)
                                    + wds([(0, 100, 900, 4, 2)]) + segment(pgs.END)),
                                   (3, 1_100, 1_100, b"".join(subtitle(1)))])
    write_sup(reference, output, in_90k=in_90k, out_90k=out_90k, origin_90k=in_90k)
    sets = read_sup(output)
    assert [time for time, _segments in sets] == [100, 2_000]
    assert [(change.time, change.empty) for change in pgs.chronology(sets)] == [(100, False), (2_000, True)]
    # Jeu autonome (fenêtre, palette de toutes ses entrées, objet propres) sans début d'époque : gardé ; jeu suivant
    # qui réclame un objet perdu : écarté, la reprise continue jusqu'à l'époque suivante.
    autonomous = (pcs([(0, 0, False, 100, 900)], state=0x00) + wds([(0, 100, 900, 4, 2)])
                  + pds([(0, 16, 128, 128, 0), (3, 200, 128, 128, 255)]) + ods(0, [[3] * 4, [0, 3, 3, 0]])
                  + segment(pgs.END))
    lost_object = pcs([(5, 0, False, 100, 900)], state=0x00) + wds([(0, 100, 900, 4, 2)]) + segment(pgs.END)
    write_pes_payloads(reference, [(1, 900, 900, b"".join(subtitle(2)[:-1])), (2, 1_050, 1_050, autonomous),
                                   (3, 1_075, 1_075, lost_object), (4, 1_100, 1_100, b"".join(subtitle(1)))])
    write_sup(reference, output, in_90k=in_90k, out_90k=out_90k, origin_90k=in_90k)
    sets = read_sup(output)
    assert [time for time, _segments in sets] == [50, 100, 2_000]
    assert [(change.time, change.empty) for change in pgs.chronology(sets)][0] == (50, False)
    assert pgs.chronology(sets)[-1].empty and pgs.chronology(sets)[-1].time == 2_000
    # Objet d'une entrée de palette absente de l'état reconstruit (définie par le jeu perdu) : écarté, jamais
    # publié tronqué.
    partial = (pcs([(0, 0, False, 100, 900)], state=0x00) + wds([(0, 100, 900, 4, 2)])
               + pds([(0, 16, 128, 128, 0)]) + ods(0, [[3] * 4, [0, 3, 3, 0]]) + segment(pgs.END))
    write_pes_payloads(reference, [(1, 900, 900, b"".join(subtitle(2)[:-1])), (2, 1_050, 1_050, partial),
                                   (3, 1_100, 1_100, b"".join(subtitle(1)))])
    write_sup(reference, output, in_90k=in_90k, out_90k=out_90k, origin_90k=in_90k)
    assert [time for time, _segments in read_sup(output)] == [100, 2_000]


def test_pgs_recovery_rules_shared_by_sup_and_artifact(tmp_path):
    """Reprise après un jeu défectueux d'avant ``IN`` : entrée de palette redéfinie par un jeu écarté oubliée ;
    contrôle des entrées sur la zone réellement rendue ; jeu autonome d'avant ``IN`` repris aussi par l'oracle de
    l'artefact ; défaut propre à un jeu après ``IN`` : copie telle quelle (r54), jamais écarté comme dépendant."""
    from core.bluray_p7 import pgs
    from core.bluray_p7.subtitles import _expected, read_sup, write_sup
    from core.bluray_p7.survey import write_pes_payloads
    from tests._bluray_ts import ods, pcs, pds, segment, subtitle, wds

    in_90k, out_90k = 1_000, 3_000
    reference, output = tmp_path / "pgs.ref", tmp_path / "piste.sup"
    broken = b"".join(subtitle(2)[:-1])
    window = wds([(0, 100, 900, 4, 2)])
    autonomous = (pcs([(0, 0, False, 100, 900)], state=0x00) + window
                  + pds([(0, 16, 128, 128, 0), (3, 200, 128, 128, 255)]) + ods(0, [[3] * 4, [0, 3, 3, 0]])
                  + segment(pgs.END))

    def times(entries):
        write_pes_payloads(reference, entries)
        write_sup(reference, output, in_90k=in_90k, out_90k=out_90k, origin_90k=in_90k)
        return [time for time, _segments in read_sup(output)]

    # 1. Jeu écarté (objet perdu) qui redéfinit l'entrée 3 : le jeu suivant qui s'en sert est écarté aussi.
    rejected = pcs([(5, 0, False, 100, 900)], state=0x00) + pds([(3, 90, 100, 100, 255)]) + segment(pgs.END)
    reuse = pcs([(0, 0, False, 100, 900)], state=0x00) + segment(pgs.END)
    assert times([(1, 900, 900, broken), (2, 1_050, 1_050, autonomous), (3, 1_060, 1_060, rejected),
                  (4, 1_070, 1_070, reuse), (5, 1_100, 1_100, b"".join(subtitle(1)))]) == [50, 100, 2_000]
    # 2. Entrée absente seulement hors de la fenêtre (5e colonne masquée) : jeu gardé.
    masked = (pcs([(0, 0, False, 100, 900)], state=0x00) + window
              + pds([(0, 16, 128, 128, 0), (3, 200, 128, 128, 255)])
              + ods(0, [[3, 3, 3, 3, 7], [0, 3, 3, 0, 7]]) + segment(pgs.END))
    assert times([(1, 900, 900, broken), (2, 1_050, 1_050, masked),
                  (3, 1_100, 1_100, b"".join(subtitle(1)))]) == [50, 100, 2_000]
    # 4. Défaut propre (RLE incohérent) après IN pendant la reprise : copié tel quel, avec les jeux suivants.
    bad_rle = (pcs([(0, 0, False, 100, 900)], state=0x00) + window + pds([(3, 200, 128, 128, 255)])
               + ods(0, [[3] * 4, [3] * 3]) + segment(pgs.END))
    assert times([(1, 900, 900, broken), (2, 1_050, 1_050, autonomous), (3, 1_075, 1_075, bad_rle),
                  (4, 1_100, 1_100, b"".join(subtitle(1)))]) == [50, 75, 100]
    # 3. Oracle de l'artefact : jeu autonome juste avant IN repris (affiché dès IN), comme dans le .sup.
    write_pes_payloads(reference, [(1, 800, 800, broken), (2, 950, 950, autonomous)])
    changes, epoch = _expected(reference, pgs.PgsMemo(), in_90k=in_90k, out_90k=out_90k, origin=in_90k,
                               cancelled=None)
    assert len(epoch) == 1 and changes and not changes[0].empty
    assert times([(1, 800, 800, broken), (2, 950, 950, autonomous)]) == [0, 2_000]
