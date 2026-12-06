"""Lecture unique d'une playlist Blu-ray (lot A1) : éligibilité, relevé, confrontations, neutralisations, PGS, D8."""
from __future__ import annotations

import zlib
from pathlib import Path

import numpy as np
import pytest

from core.bluray_p7 import clip as clip_module
from core.bluray_p7 import confirm, pgs
from core.bluray_p7.assemble import (
    _deduplicated, pgs_drop_transform, pgs_end_transform, pgs_insert_transform,
)
from core.bluray_p7.clip import IneligiblePlaylist, check_eligibility, parse_clpi, parse_single_play_item
from core.bluray_p7.head import ProbedStream, stream_groups
from core.bluray_p7.lpcm import ChannelDigest, LpcmCheckError, LpcmReference, compare as compare_lpcm
from core.bluray_p7.neutralized import NeutralizationError, check_neutralized
from core.bluray_p7.passe import PassPlan, pass_command
from core.bluray_p7.relay import Diagnostics
from core.bluray_p7.survey import MALFORMED, StreamSurvey, parse_pes_header
from core.matroska.reader import MatroskaBlock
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


@pytest.mark.parametrize("variant, reason", [
    ("partial", "une partie du clip"),
    ("two_items", "hors périmètre"),
    ("angles", "angles multiples"),
    ("two_stc", "plusieurs séquences"),
    ("ref_stc", "plusieurs séquences"),
    ("short_file", "taille du clip"),
    ("truncated_clpi", "illisible"),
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
    with pytest.raises(IneligiblePlaylist, match=reason) as raised:
        check_eligibility(_disc(tmp_path, **kwargs), ffprobe="ffprobe")
    assert "base seule" in str(raised.value) or "invalide" in str(raised.value)


def test_divergent_backup_copies_are_refused(tmp_path, opens):
    playlist = _disc(tmp_path)
    backup = playlist.parent.parent / "BACKUP" / "PLAYLIST"
    backup.mkdir(parents=True)
    (backup / playlist.name).write_bytes(ts.mpls(in_=IN, out=OUT + 1))
    with pytest.raises(IneligiblePlaylist, match="copies divergentes"):
        check_eligibility(playlist, ffprobe="ffprobe")
    (backup / playlist.name).write_bytes(playlist.read_bytes())
    assert check_eligibility(playlist, ffprobe="ffprobe").playlist == playlist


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
    info = parse_clpi(ts.clpi(packets_count=5, start=IN, end_=OUT))
    assert (info.number_of_source_packets, len(info.stc), info.stc[0].presentation_end) == (5, 1, OUT)
    item = parse_single_play_item(ts.mpls(in_=IN, out=OUT))
    assert (item.clip_id, item.in_ticks, item.out_ticks, item.multi_angle) == ("00001", IN, OUT, False)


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
    assert records["size"].tolist() == [len(p) for p in payloads]
    assert records["adler"].tolist() == [zlib.adler32(p, 0) for p in payloads]
    assert not survey.pids[0x1100].continuity_errors and not np.any(records["flags"] & MALFORMED)


def test_survey_detects_continuity_loss_and_malformed_pes(tmp_path):
    packets = ts.stream(0x1100, [ts.pes(bytes(400), pts=0), ts.pes(bytes(400), pts=9000)])
    del packets[1]  # paquet perdu au milieu du premier PES
    survey = _survey(tmp_path, ts.join(packets), {0x1100: "audio"})
    assert survey.pids[0x1100].continuity_errors
    assert np.any(survey.pids[0x1100].records()["flags"] & MALFORMED)  # longueur annoncée ≠ reçue
    broken = ts.stream(0x1100, [b"\0\0\2" + ts.pes(bytes(50), pts=0)[3:]])
    other = tmp_path / "x"
    other.mkdir()
    assert _survey(other, ts.join(broken), {0x1100: "audio"}).pids[0x1100].malformed


def test_survey_splits_shared_pid_digests_by_extension(tmp_path):
    truehd, ac3 = b"T" * 300, b"A" * 200
    data = ts.join(ts.stream(0x1100, [ts.pes(truehd, pts=0, extension=0x72), ts.pes(ac3, pts=0, extension=0x76)]))
    survey = _survey(tmp_path, data, {0x1100: "audio"}, groups={0x1100: {0x72: 0, 0x76: 1}})
    import hashlib
    assert survey.pids[0x1100].digest(0) == hashlib.blake2b(truehd, digest_size=32).hexdigest()
    assert survey.pids[0x1100].digest(1) == hashlib.blake2b(ac3, digest_size=32).hexdigest()
    assert parse_pes_header(ts.pes(b"x", pts=5, extension=0x76))[3] == 0x76


def test_survey_lists_null_packets_and_keeps_pgs_payloads(tmp_path):
    from core.bluray_p7.survey import iter_pes_payloads

    sets = ts.subtitle() + ts.erase()
    pgs_stream = ts.stream(0x1200, [ts.pes(segment, pts=90_000) for segment in sets])
    data = ts.join(pgs_stream)
    survey = _survey(tmp_path, data, {0x1200: "pgs"}, payload_pids={0x1200})
    assert [payload for _spn, _pts, _dts, payload in iter_pes_payloads(tmp_path / "pes-1200.bin")] == sets
    assert survey.null_count == len(data) // 192 - len(pgs_stream)


# -- confrontations ------------------------------------------------------------------------------------------------
def _crc(rows: list[tuple[int, int, int, bytes]]) -> np.ndarray:
    return np.array([(pts, pts, duration, len(payload), zlib.adler32(payload, 0))
                     for pts, duration, _unused, payload in rows], dtype=confirm.CRC)


def _records(rows: list[tuple[int, bytes]]) -> np.ndarray:
    return np.array([(k, pts, -1, len(payload), zlib.adler32(payload, 0), 0, -1)
                     for k, (pts, payload) in enumerate(rows)], dtype=confirm.RECORD)


def test_adler_combination_matches_concatenation():
    left, right = b"hello " * 50, b"world" * 37
    assert confirm.adler0_combine(zlib.adler32(left, 0), zlib.adler32(right, 0), len(right)) == \
        zlib.adler32(left + right, 0)


def test_coverage_accepts_one_to_one_and_same_time_grouping():
    spec = confirm.StreamSpec(0, 0x1100, 0, "audio", label="DTS-HD")
    core, extension = b"c" * 100, b"e" * 40
    records = _records([(100, core), (100, extension), (200, core), (200, extension)])
    packets = _crc([(0, 0, 0, core + extension), (100, 0, 0, core + extension)])
    result = confirm.check_coverage(spec, records, packets, origin=100)
    assert result.pes_per_packet.tolist() == [2, 2]


@pytest.mark.parametrize("case, message", [
    ("time", "PES source"), ("substituted", "charge"), ("split", "découpage"), ("missing", "octets"),
    ("grouped_times", "instants différents"),
])
def test_coverage_refusals(case, message):
    spec = confirm.StreamSpec(0, 0x1100, 0, "audio")
    a, b = b"a" * 64, b"b" * 64
    records = _records([(100, a), (190, b)])
    rows = {
        "time": [(0, 0, 0, a), (91, 0, 0, b)],
        "substituted": [(0, 0, 0, a), (90, 0, 0, b"c" * 64)],
        "split": [(0, 0, 0, a[:32]), (0, 0, 0, a[32:] + b)],
        "missing": [(0, 0, 0, a)],
        "grouped_times": [(0, 0, 0, a + b)],
    }[case]
    with pytest.raises(confirm.PassCheckError, match=message):
        confirm.check_coverage(spec, records, _crc(rows), origin=100)


def test_layer_pairing_at_the_tick():
    base = _records([(0, b"x"), (3754, b"y")])
    shifted = _records([(0, b"x"), (3755, b"y")])
    packets = _crc([(0, 0, 0, b"x"), (3754, 0, 0, b"y")])
    confirm.check_layer_pairing(base, base, packets, packets)
    with pytest.raises(confirm.PassCheckError, match="désappariées au rang 1"):
        confirm.check_layer_pairing(base, shifted, packets, packets)


def test_entry_points_end_and_bounds():
    base = np.array([(10, 2 * IN, -1, 1, 0, 0, -1), (20, 2 * IN + 3754, -1, 1, 0, 0, -1)], dtype=confirm.RECORD)
    confirm.check_entry_points(base, [(2 * IN, 10), ((2 * IN + 3754) & ~0x1FF, 20)], in_90k=2 * IN, frame_90k=3753.75)
    with pytest.raises(confirm.PassCheckError, match="aucun début"):
        confirm.check_entry_points(base, [(2 * IN, 11)], in_90k=2 * IN, frame_90k=3753.75)
    confirm.check_end(base, out_90k=2 * IN + 2 * 3754, frame_90k=3754)
    with pytest.raises(confirm.PassCheckError, match="incomplète"):
        confirm.check_end(base, out_90k=2 * IN + 10 * 3754, frame_90k=3754)
    audio = confirm.StreamSpec(0, 0x1100, 0, "audio")
    late = _records([(2 * IN + 90, b"a"), (2 * IN - 90, b"b")])  # PES ultérieur présenté avant IN
    with pytest.raises(confirm.PassCheckError, match="avant IN"):
        confirm.check_bounds(audio, late, in_90k=2 * IN, out_90k=2 * OUT, frame_90k=3754)
    confirm.check_bounds(audio, _records([(2 * OUT, b"a")]), in_90k=2 * IN, out_90k=2 * OUT, frame_90k=3754)
    graphics = confirm.StreamSpec(0, 0x1200, 0, "pgs")
    segments = _records([(2 * IN - 900, b"p"), (2 * IN + 9, b"c")])
    confirm.check_bounds(graphics, segments, in_90k=2 * IN, out_90k=2 * OUT, frame_90k=3754,
                         segment_types=np.array([confirm.PDS, confirm.PCS]))  # préparation datée avant IN
    with pytest.raises(confirm.PassCheckError, match="après OUT"):
        confirm.check_bounds(graphics, _records([(2 * OUT, b"c")]), in_90k=2 * IN, out_90k=2 * OUT,
                             frame_90k=3754, segment_types=np.array([confirm.PCS]))


def test_audio_gaps_and_pgs_units():
    packets = np.array([(0, 0, 2880, 1, 0), (2880, 2880, 2880, 1, 0), (9000, 9000, 2880, 1, 0)], dtype=confirm.CRC)
    assert confirm.audio_gaps(packets, 100) == [(2980, 3240)]
    kinds = np.array([confirm.PCS, confirm.WDS, confirm.END, confirm.WDS, confirm.END])
    assert confirm.pgs_units(kinds) == ([(0, 2), (3, 4)], {1})


def test_written_check_refuses_moved_or_altered_blocks():
    spec = confirm.StreamSpec(0, 0x1100, 0, "audio")
    packets = _crc([(0, 0, 0, b"a"), (900, 0, 0, b"b")])
    written = confirm.WrittenTrack(False)
    written.add(0, None, b"a")
    written.add(10_000_000, None, b"b")
    import hashlib
    digest = hashlib.blake2b(b"ab", digest_size=32).hexdigest()
    confirm.check_written(spec, packets, written, digest)
    with pytest.raises(confirm.PassCheckError, match="contenu"):
        confirm.check_written(spec, packets, written, hashlib.blake2b(b"ac", digest_size=32).hexdigest())
    moved = confirm.WrittenTrack(False)
    moved.add(0, None, b"a")
    moved.add(11_000_000, None, b"b")
    with pytest.raises(confirm.PassCheckError, match="11 ms au lieu de 10"):
        confirm.check_written(spec, packets, moved, digest)
    confirm.check_written(spec, packets, moved, digest, untimed={1})


# -- neutralisations -----------------------------------------------------------------------------------------------
def _neutralized_case(tmp_path: Path, *, audio_pts: list[int], wiped: list[int]):
    audio = ts.stream(0x1100, [ts.pes(bytes(100), pts=pts) for pts in audio_pts])
    video = ts.stream(0x1011, [ts.pes(bytes(100), pts=2 * IN + 3754 * k) for k in range(len(audio_pts))])
    original = ts.join(video, audio)
    m2ts = tmp_path / "clip.m2ts"
    m2ts.write_bytes(original)
    ranks = [rank for rank in range(len(original) // 192)
             if ((original[rank * 192 + 5] & 0x1F) << 8 | original[rank * 192 + 6]) == 0x1100]
    targets = [ranks[k] for k in wiped]
    delivered = ts.neutralize(original, targets)
    survey = _survey(tmp_path, delivered, {0x1100: "audio", 0x1011: "video"})
    starts = {pid: found.records()["spn"].astype(np.int64) for pid, found in survey.pids.items()}
    return m2ts, survey.null_positions(), starts


def test_preamble_before_in_is_justified(tmp_path):
    m2ts, nulls, starts = _neutralized_case(tmp_path, audio_pts=[2 * IN - 720, 2 * IN, 2 * IN + 2880], wiped=[0])
    report = check_neutralized(m2ts, nulls, layers={0x1011, 0x1015}, delivered_starts=starts, in_90k=2 * IN,
                               out_90k=2 * OUT)
    assert [(entry.pid, entry.side) for entry in report.pes] == [(0x1100, "before")]


def test_neutralization_inside_in_out_or_on_the_video_is_refused(tmp_path):
    m2ts, nulls, starts = _neutralized_case(tmp_path, audio_pts=[2 * IN, 2 * IN + 2880, 2 * IN + 5760], wiped=[1])
    with pytest.raises(NeutralizationError, match="perte inexpliquée"):
        check_neutralized(m2ts, nulls, layers={0x1011}, delivered_starts=starts, in_90k=2 * IN, out_90k=2 * OUT)
    with pytest.raises(NeutralizationError, match="couche vidéo"):
        check_neutralized(m2ts, nulls, layers={0x1100}, delivered_starts=starts, in_90k=2 * IN, out_90k=2 * OUT)


def test_audio_unit_at_out_is_delivered_after_out_is_neutralized(tmp_path):
    m2ts, nulls, starts = _neutralized_case(tmp_path, audio_pts=[2 * IN, 2 * OUT, 2 * OUT + 90], wiped=[2])
    report = check_neutralized(m2ts, nulls, layers={0x1011}, delivered_starts=starts, in_90k=2 * IN, out_90k=2 * OUT)
    assert [entry.side for entry in report.pes] == ["after"]
    other = tmp_path / "b"
    other.mkdir()
    m2ts, nulls, starts = _neutralized_case(other, audio_pts=[2 * IN, 2 * OUT], wiped=[1])
    with pytest.raises(NeutralizationError):
        check_neutralized(m2ts, nulls, layers={0x1011}, delivered_starts=starts, in_90k=2 * IN, out_90k=2 * OUT)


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


@pytest.mark.parametrize("broken", ["orphan", "no_end", "missing_object", "bad_rle"])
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
    else:
        sets = list(sets)
        sets[3] = ts.ods(0, [[1] * 4, [1] * 3])
    with pytest.raises(pgs.PgsDecodeError):
        pgs.chronology(_sets((0, sets)))


def test_inherited_display_is_truncated_only_from_an_autonomous_set():
    autonomous = pgs.inherited_set(_sets((100, ts.subtitle())), 500)
    assert autonomous is not None and autonomous[0] == 100
    chronology = pgs.chronology(_sets((100, ts.subtitle()), (900, ts.erase())), start=500)
    assert [(change.time, change.empty) for change in chronology] == [(500, False), (900, True)]
    update = [ts.pcs([(0, 0, False, 100, 900)], state=0), ts.wds([(0, 100, 900, 4, 2)]),
              ts.pds([(1, 9, 9, 9, 255)]), ts.end()]
    with pytest.raises(pgs.PgsDecodeError, match="plusieurs jeux"):
        pgs.inherited_set(_sets((100, ts.subtitle()), (200, update)), 500)
    assert pgs.inherited_set(_sets((100, ts.subtitle()), (200, ts.erase())), 500) is None


# -- transformations PGS de l'assemblage ---------------------------------------------------------------------------
def _block(track: int, ms: int, payload: bytes = b"x") -> MatroskaBlock:
    return MatroskaBlock(track_number=track, timestamp_ms=ms, flags=0x80, payload=payload,
                         timestamp_ns=ms * 1_000_000)


def test_pgs_end_duration_is_the_difference_of_quantized_ends():
    apply = pgs_end_transform(3, last_rank=1, out_relative_90k=90 * 5000 + 44)  # OUT hors grille : 5000,49 ms
    first, last = apply(_block(3, 1000))[0], apply(_block(3, 4000))[0]
    assert first.duration_ns is None and last.duration_ns == 1_000_000_000
    assert apply(_block(2, 4500))[0].duration_ns is None


def test_pgs_drop_and_insert_transforms():
    drop = pgs_drop_transform(3, {1})
    assert [len(drop(_block(3, ms))) for ms in (0, 10, 20)] == [1, 0, 1]
    insert = pgs_insert_transform(3, at_relative_90k=0, segments=ts.subtitle())
    produced = insert(_block(2, 0)) + insert(_block(2, 21))
    assert [block.track_number for block in produced] == [3, 2, 2]
    assert produced[0].payload == b"".join(ts.subtitle())


def test_parameter_sets_copied_by_annexb_conversion_are_deduplicated():
    vps, sps = bytes([0x40, 0x01, 1]), bytes([0x42, 0x01, 2])
    assert _deduplicated([vps, sps + b"\0", vps, sps, bytes([0x26, 1, 3])]) == [vps, sps, bytes([0x26, 1, 3])]
    altered = bytes([0x42, 0x01, 9])
    assert len(_deduplicated([vps, altered, vps, sps])) == 3  # hvcC différent du flux : NAL en plus, détecté


# -- D8 ------------------------------------------------------------------------------------------------------------
def _lpcm_payload(layout: int, samples: list[list[int]], bits: int = 16) -> bytes:
    header = (len(samples) * len(samples[0]) * bits // 8).to_bytes(2, "big") + bytes([(layout << 4) | 1,
                                                                                      (1 if bits == 16 else 3) << 6])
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
    assert mono.channels == 1


# -- passe, diagnostics, sondage -------------------------------------------------------------------------------------
def test_pass_command_maps_indexes_converts_lpcm_and_surveys_every_layer(tmp_path):
    plan = PassPlan(0, 1, (4, 7), raw_base=True, flac=frozenset({7}), probesize=123, analyzeduration_us=456)
    command = pass_command("ffmpeg", plan, tmp_path)
    assert command[command.index("-probesize") + 1] == "123"
    assert ["-map", "0:4"] == command[command.index("-map", command.index("-map") + 2):][:2]
    assert ["-c:2", "flac"] == command[command.index("-c:2"):command.index("-c:2") + 2]
    framecrc = command[command.index(str(tmp_path / "enhancement.mkv")):]
    assert [framecrc[i + 1] for i, value in enumerate(framecrc) if value == "-map"] == ["0:0", "0:1", "0:4", "0:7"]
    assert command.count("-avoid_negative_ts") == 2


def test_diagnostics_are_attributed_to_their_stream():
    diagnostics = Diagnostics()
    for line in (
        "[in#0/mpegts @ 0x1] [warning] PES packet size mismatch",
        "[in#0/mpegts @ 0x1] [warning] Packet corrupt (stream = 33, dts = 1).",
        "[mpegts @ 0x1] [debug] Continuity check failed for pid 4360 expected 3 got 5",
        "[in#0/mpegts @ 0x1] [warning] timestamp discontinuity (stream id=4113): 1, new offset= -1",
        "[mpegts @ 0x1] [verbose] DTS discontinuity in stream 3: packet 4 with DTS 1",
        "[matroska @ 0x1] [warning] Timestamps are unset in a packet for stream 3.",
    ):
        diagnostics.consume(line)
    diagnostics.finish()
    assert [index for index, _line in diagnostics.transport] == [33, 33]
    assert [pid for pid, _line in diagnostics.continuity] == [4360]
    assert [pid for pid, _line in diagnostics.corrections] == [4113]
    assert [target for target, _line in diagnostics.muxer] == [(-1, 3)]


def test_shared_pid_streams_are_split_by_extension():
    def stream(index, codec):
        return ProbedStream(index, 0x1100, "audio", codec, {})

    groups = stream_groups({1: stream(1, "truehd"), 2: stream(2, "ac3"),
                            3: ProbedStream(3, 0x1101, "audio", "dts", {})})
    assert groups == {1: (0, frozenset({0x72})), 2: (1, frozenset({0x76})), 3: (0, None)}
    assert not ProbedStream(4, 0x1102, "audio", "ac3", {"sample_rate": "0", "channels": 2}).characterized()


# -- réécriture multi-pistes étendue (record P7, transformation, observation) ---------------------------------------
def test_rewrite_writes_the_p7_record_and_applies_the_caller_transform(tmp_path):
    from core.bluray_p7.assemble import dovi_record_of
    from core.matroska.ebml import ascii_element, element, uint_element
    from core.matroska.editors.dovi import DolbyVisionConfigRecord
    from core.matroska.hevc.payload_rewriter import rewrite_file_video_payloads
    from core.matroska.ids import CODEC_ID_ID, TRACK_NUMBER_ID, TRACK_TYPE_ID, TRACK_UID_ID, VIDEO_ID
    from core.matroska.mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack
    from core.matroska.reader import MatroskaReader, MatroskaTrack
    from core.matroska.writer import MatroskaWriter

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
    MatroskaWriter().write(MatroskaMuxPlan(
        output=source,
        tracks=tuple(MatroskaMuxTrack(source=source, source_track=track, output_number=track.number,
                                      output_uid=track.uid) for track in tracks),
        packets=tuple(MatroskaMuxPacket(block.track_number, block, index) for index, block in enumerate(packets)),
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
        transform=pgs_drop_transform(2, {1}), observe=lambda block, _written: seen.append(block.track_number))
    assert result.dovi_mapping_written and result.frames_rewritten == 2
    reader = MatroskaReader(output)
    assert dovi_record_of(reader.tracks()[0].raw_entry) == record.to_bytes()
    assert [block.track_number for block in reader.blocks()] == [1, 2, 1]
    assert sorted(seen) == [1, 1, 2, 2]


# -- orchestration : diagnostics, orphelins, empreintes, espace, relais --------------------------------------------
def _streams() -> dict[int, ProbedStream]:
    return {0: ProbedStream(0, 0x1011, "video", "hevc", {}), 1: ProbedStream(1, 0x1015, "video", "hevc", {}),
            2: ProbedStream(2, 0x1100, "audio", "ac3", {}), 3: ProbedStream(3, 0x1200, "subtitle",
                                                                             "hdmv_pgs_subtitle", {})}


def _diagnostics(*lines: str) -> Diagnostics:
    diagnostics = Diagnostics()
    for line in lines:
        diagnostics.consume(line)
    diagnostics.finish()
    return diagnostics


@pytest.mark.parametrize("line, incomplete, refused", [
    ("[mpegts @ 0x1] [debug] Continuity check failed for pid 4352 expected 1 got 3", set(), True),
    ("[mpegts @ 0x1] [debug] Continuity check failed for pid 4608 expected 1 got 3", {0x1200}, False),
    ("[mpegts @ 0x1] [debug] Continuity check failed for pid 4609 expected 1 got 3", set(), False),  # hors passe
    ("[in#0/mpegts @ 0x1] [warning] timestamp discontinuity (stream id=4352): 1, new offset= -1", set(), True),
    ("[in#0/mpegts @ 0x1] [debug] Inter stream timestamp discontinuity 39989333", set(), True),
    ("[matroska @ 0x1] [warning] Timestamps are unset in a packet for stream 2.", {0x1200}, False),
    ("[matroska @ 0x1] [warning] Timestamps are unset in a packet for stream 0.", {0x1200}, True),
    ("[vost#0:1/copy @ 0x1] [warning] Non-monotonic DTS in output stream 0:1", set(), False),
    ("[vost#0:0/copy @ 0x1] [warning] Non-monotonic DTS in output stream 0:0", set(), True),
])
def test_diagnostic_rules(line, incomplete, refused):
    from core.bluray_p7.prepare import _check_diagnostics

    plan = PassPlan(0, 1, (2, 3))
    notes: list[str] = []
    call = lambda: _check_diagnostics(_diagnostics(line), Diagnostics(), _streams(), plan,  # noqa: E731
                                      incomplete=incomplete, name="essai", note=notes.append)
    if refused:
        with pytest.raises(confirm.PassCheckError):
            call()
    else:
        call()


def test_orphan_segments_are_admitted_only_after_a_pcs_cut_at_out():
    from core.bluray_p7.neutralized import NeutralizedPes
    from core.bluray_p7.prepare import _require_attributed_orphans

    units, orphans = [(0, 4), (5, 6)], {1}
    payloads = [(10 * k, 0, -1, b"x") for k in range(7)]
    cut = NeutralizedPes(0x1200, 45, 2 * OUT, -1, "after", data=bytearray(ts.pes(ts.pcs([]), pts=2 * OUT)))
    _require_attributed_orphans(units, orphans, payloads, [cut], "PGS")
    with pytest.raises(confirm.PassCheckError, match="sans PCS"):
        _require_attributed_orphans(units, orphans, payloads, [], "PGS")
    with pytest.raises(confirm.PassCheckError, match="sans PCS"):
        _require_attributed_orphans([(0, 1), (2, 6)], {0}, payloads, [cut], "PGS")  # orphelin suivi d'un jeu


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
    _check_fingerprints(clip, survey, survey.null_positions())
    altered = bytearray(delivered)
    altered[20 * 192 + 100] ^= 1
    (tmp_path / "s").mkdir()
    survey = StreamSurvey(tmp_path / "s", {0x1100: "audio"})
    survey.feed(bytes(altered))
    survey.close()
    with pytest.raises(confirm.PassCheckError, match="Empreinte"):
        _check_fingerprints(clip, survey, survey.null_positions())


def test_space_estimate_peaks_at_the_rewrite_and_refuses_early(tmp_path, opens, monkeypatch):
    from core.bluray_p7 import space

    playlist = _disc(tmp_path, packets_count=4096)
    m2ts = playlist.parents[1] / "STREAM" / "00001.m2ts"
    rows = ts.stream(0x1011, [ts.pes(bytes(184 * 40))] * 60) + ts.stream(0x1015, [ts.pes(bytes(184 * 10))] * 60)
    data = ts.join(rows)
    data += bytes(ts.null_packet()) * (4096 - len(data) // 192)
    m2ts.write_bytes(data[:4096 * 192])
    clip = check_eligibility(playlist, ffprobe="ffprobe")
    estimate = space.estimate(clip, base_pid=0x1011, enhancement_pid=0x1015, retained_pids=set(), raw_base=False,
                              pgs_pids=set())
    assert estimate.peak == estimate.steps["réécriture"] and estimate.base > estimate.enhancement > 0
    monkeypatch.setattr(space, "disk_usage", lambda _path: type("U", (), {"free": estimate.peak - 1})())
    with pytest.raises(space.InsufficientSpace, match="insuffisant"):
        space.require_space(tmp_path, estimate.peak, "préparation complète")


def _python(code: str) -> list[str]:
    import sys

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
    assert received.read_bytes() == data and survey.pids[0x1100].count == 20


def test_relay_reports_premature_end_and_cancellation(tmp_path):
    from core.bluray_p7.relay import RelayCancelled, relay

    short = _python("import sys; sys.stdout.buffer.write(bytes(192 * 32)); sys.exit(0)")
    sink = _python("import sys; sys.stdin.buffer.read()")
    result = relay(short, sink, StreamSurvey(tmp_path, {0x1100: "audio"}))
    assert result.delivered_bytes == 192 * 32  # fin prématurée : compte d'octets confronté par l'appelant
    endless = _python("import sys, time\nwhile True:\n    sys.stdout.buffer.write(bytes(192 * 32)); time.sleep(0.01)")
    calls = {"n": 0}

    def cancelled() -> bool:
        calls["n"] += 1
        return calls["n"] > 5

    other = tmp_path / "c"
    other.mkdir()
    with pytest.raises(RelayCancelled):
        relay(endless, sink, StreamSurvey(other, {0x1100: "audio"}), cancelled=cancelled)
