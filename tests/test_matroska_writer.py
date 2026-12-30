from dataclasses import replace
from pathlib import Path
from datetime import datetime, timezone

import pytest

from core.matroska.ebml import ascii_element, element, string_element, uint_element
from core.matroska.ids import CODEC_ID_ID, DEFAULT_DURATION_ID, TRACK_NUMBER_ID, TRACK_TYPE_ID, TRACK_UID_ID
from core.matroska.ids import CUES_ID, INFO_ID, SEEK_HEAD_ID, TRACKS_ID
from core.matroska.ids import (
    SIMPLE_TAG_ID, TAGS_ID, TAG_ID, TAG_NAME_ID, TAG_STRING_ID,
    TAG_TRACK_UID_ID, TARGETS_ID,
)
from core.matroska.editors.statistics import MatroskaTrackStatisticsEditor
from core.matroska.mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack, deterministic_uid
from core.matroska.reader import MatroskaBlock, MatroskaReader, MatroskaTrack
from core.matroska.contract import ExpectedMatroskaTrack, MatroskaOutputContract
from core.matroska.validation import MatroskaPacketValidation, _probe_packet_validation, validate_matroska_output
from core.matroska.writer import (
    MatroskaWriteCancelled,
    MatroskaWriteProgress,
    MatroskaWriter,
    build_track_statistics_tags_element,
    rewrite_tag_target_uids,
)
from core.version import APP_VERSION_LABEL


def source_track(number: int, uid: int, codec: str, kind: int) -> MatroskaTrack:
    raw = b"".join((uint_element(TRACK_NUMBER_ID, number), uint_element(TRACK_UID_ID, uid), uint_element(TRACK_TYPE_ID, kind), ascii_element(CODEC_ID_ID, codec)))
    return MatroskaTrack(number, uid, kind, codec, b"", "", "und", "", raw)


@pytest.mark.parametrize("accepted", [True, False])
def test_native_structural_rejection_can_be_overridden_before_commit(tmp_path, accepted):
    output = tmp_path / "out.mkv"
    output.write_bytes(b"previous result")
    track = MatroskaMuxTrack(Path("source.mkv"), source_track(1, 1, "V_MPEG4/ISO/AVC", 1), 1, 1)
    plan = MatroskaMuxPlan(output, (track,), ())
    messages = []

    def decide(candidate, message):
        assert output.read_bytes() == b"previous result"
        assert candidate.is_file()
        messages.append(message)
        return accepted

    if accepted:
        MatroskaWriter().write(plan, validation_error_handler=decide)
        assert len(MatroskaReader(output).tracks()) == 1
    else:
        with pytest.raises(ValueError, match="aucun paquet"):
            MatroskaWriter().write(plan, validation_error_handler=decide)
        assert output.read_bytes() == b"previous result"
    assert len(messages) == 1
    assert not output.with_suffix(".mkv.partial").exists()


def test_writer_roundtrips_multiple_tracks_and_packets(tmp_path: Path) -> None:
    video = source_track(7, 70, "V_MPEG4/ISO/AVC", 1)
    audio = source_track(7, 71, "A_AAC", 2)
    tracks = (
        MatroskaMuxTrack(Path("v.mkv"), video, 1, deterministic_uid("v"), language="und", name="Video"),
        MatroskaMuxTrack(Path("a.mkv"), audio, 2, deterministic_uid("a"), language="fra", name="Audio"),
    )
    packets = (
        MatroskaMuxPacket(1, MatroskaBlock(7, 0, 0x80, b"video")),
        MatroskaMuxPacket(2, MatroskaBlock(7, 5, 0x80, b"audio", duration_ms=20, references=(-1,))),
    )
    output = tmp_path / "out.mkv"
    MatroskaWriter().write(MatroskaMuxPlan(output, tracks, packets, duration_ms=25))
    reader = MatroskaReader(output)
    assert [(track.number, track.codec_id, track.language, track.name) for track in reader.tracks()] == [(1, "V_MPEG4/ISO/AVC", "und", "Video"), (2, "A_AAC", "fra", "Audio")]
    assert [(block.track_number, block.timestamp_ms, block.payload) for block in reader.blocks()] == [(1, 0, b"video"), (2, 5, b"audio")]
    assert not output.with_suffix(".mkv.partial").exists()
    top_level_ids = [item.element_id for item in reader.top_level()]
    assert top_level_ids[0] == SEEK_HEAD_ID
    assert INFO_ID in top_level_ids and TRACKS_ID in top_level_ids and CUES_ID in top_level_ids


def test_writer_validation_reuses_written_packet_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """La validation native ne relit pas les blocs déjà comptés par le writer."""
    video = source_track(7, 70, "V_MPEG4/ISO/AVC", 1)
    audio = source_track(7, 71, "A_AAC", 2)
    tracks = (
        MatroskaMuxTrack(Path("v.mkv"), video, 1, deterministic_uid("v")),
        MatroskaMuxTrack(Path("a.mkv"), audio, 2, deterministic_uid("a")),
    )
    plan = MatroskaMuxPlan(
        tmp_path / "summary.mkv",
        tracks,
        (
            MatroskaMuxPacket(1, MatroskaBlock(7, 0, 0x80, b"video")),
            MatroskaMuxPacket(2, MatroskaBlock(7, 5, 0x80, b"audio", duration_ms=20)),
        ),
        duration_ms=25,
    )
    contract = MatroskaOutputContract(
        track_types=("video", "audio"),
        expected_tracks=(
            ExpectedMatroskaTrack("video", require_packets=True),
            ExpectedMatroskaTrack("audio", require_packets=True),
        ),
    )
    received: list[MatroskaPacketValidation] = []

    def validate_without_block_scan(path: Path, summary: MatroskaPacketValidation) -> None:
        received.append(summary)
        monkeypatch.setattr(
            MatroskaReader,
            "blocks",
            lambda _reader: (_ for _ in ()).throw(AssertionError("scan des blocs inattendu")),
        )
        assert validate_matroska_output(path, contract, packet_validation=summary) == []

    MatroskaWriter().write(plan, external_validator=validate_without_block_scan)

    assert len(received) == 1
    assert received[0].track_numbers == frozenset({1, 2})
    assert received[0].max_packet_timestamp_ns == 25_000_000
    assert received[0].last_delta_by_track == {}
    # Entrelacement mesuré pendant l'écriture : aucun retard.
    assert received[0].interleave is not None and not received[0].interleave.lagged_packets


def test_streaming_packets_match_tuple_output_and_patch_duration(tmp_path: Path) -> None:
    from core.matroska.writer import _interleave_packets

    video = source_track(7, 70, "V_MPEG4/ISO/AVC", 1)
    audio = source_track(7, 71, "A_AAC", 2)
    tracks = (
        MatroskaMuxTrack(Path("v.mkv"), video, 1, deterministic_uid("v"), language="und", name="Video"),
        MatroskaMuxTrack(Path("a.mkv"), audio, 2, deterministic_uid("a"), language="fra", name="Audio"),
    )
    packets = (
        MatroskaMuxPacket(1, MatroskaBlock(7, 0, 0x80, b"video"), 0),
        MatroskaMuxPacket(2, MatroskaBlock(7, 5, 0x80, b"audio", duration_ms=20, references=(-1,)), 1),
        MatroskaMuxPacket(1, MatroskaBlock(7, 40, 0x00, b"video2"), 2),
    )
    via_tuple = tmp_path / "tuple.mkv"
    MatroskaWriter().write(MatroskaMuxPlan(via_tuple, tracks, packets))
    via_stream = tmp_path / "stream.mkv"
    lazy = iter(_interleave_packets(packets))
    MatroskaWriter().write(MatroskaMuxPlan(via_stream, tracks, lazy))
    assert via_stream.read_bytes() == via_tuple.read_bytes()


def test_deterministic_uid_is_stable_and_nonzero() -> None:
    assert deterministic_uid("source", 1) == deterministic_uid("source", 1)
    assert deterministic_uid("source", 1) != deterministic_uid("source", 2)
    assert deterministic_uid("source", 1) > 0


def test_writer_emits_segment_title(tmp_path: Path) -> None:
    source = source_track(1, 10, "V_MPEG4/ISO/AVC", 1)
    output = tmp_path / "title.mkv"
    plan = MatroskaMuxPlan(
        output,
        (MatroskaMuxTrack(Path("v.mkv"), source, 1, 20),),
        (MatroskaMuxPacket(1, MatroskaBlock(1, 0, 0x80, b"video")),),
        title="Titre exact",
    )
    MatroskaWriter().write(plan)
    assert MatroskaReader(output).segment_title() == "Titre exact"


def test_track_statistics_tag_exposes_subtitle_element_count() -> None:
    """Les statistiques natives ont le contrat de validation MediaInfo."""
    tags = build_track_statistics_tags_element({
        1234: (2, 29, 550_000_000),
        5678: (0, 0, 0),
    }, writing_app=f"Muxiveo {APP_VERSION_LABEL.removeprefix('v')}", written_at_utc=datetime(2026, 7, 25, 12, 34, 56, tzinfo=timezone.utc))

    for name in (b"BPS", b"DURATION", b"NUMBER_OF_FRAMES", b"NUMBER_OF_BYTES"):
        assert name in tags
    assert b"_STATISTICS_TAGS" in tags
    assert b"_STATISTICS_WRITING_APP" in tags
    assert f"Muxiveo {APP_VERSION_LABEL.removeprefix('v')}".encode() in tags
    assert b"_STATISTICS_WRITING_DATE_UTC" in tags
    assert b"2026-07-25 12:34:56 UTC" in tags
    assert b"00:00:00.550000000" in tags
    assert b"421" in tags
    assert uint_element(TAG_TRACK_UID_ID, 1234) in tags
    assert uint_element(TAG_TRACK_UID_ID, 5678) not in tags


def test_fresh_track_statistics_replace_copied_source_statistics() -> None:
    old_statistics = build_track_statistics_tags_element({1234: (1, 10, 100_000_000)})

    rewritten = rewrite_tag_target_uids(
        old_statistics,
        track_uids={1234: 5678},
        attachment_uids={},
        drop_track_statistics=True,
    )

    assert b"NUMBER_OF_FRAMES" not in rewritten


def test_copied_track_tag_uid_is_remapped() -> None:
    simple = element(
        SIMPLE_TAG_ID,
        string_element(TAG_NAME_ID, "TITLE") + string_element(TAG_STRING_ID, "Commentaire"),
    )
    targeted = element(
        TAGS_ID,
        element(TAG_ID, element(TARGETS_ID, uint_element(TAG_TRACK_UID_ID, 10)) + simple),
    )
    rewritten = rewrite_tag_target_uids(targeted, track_uids={10: 900}, attachment_uids={})
    assert uint_element(TAG_TRACK_UID_ID, 900) in rewritten
    assert uint_element(TAG_TRACK_UID_ID, 10) not in rewritten


def test_stale_source_crc32_is_stripped_from_rebuilt_tags() -> None:
    from core.matroska.ids import CRC32_ID

    simple = element(
        SIMPLE_TAG_ID,
        string_element(TAG_NAME_ID, "TITLE") + string_element(TAG_STRING_ID, "Commentaire"),
    )
    stale_crc = element(CRC32_ID, b"\x01\x02\x03\x04")
    targeted = element(
        TAGS_ID,
        stale_crc + element(TAG_ID, element(TARGETS_ID, uint_element(TAG_TRACK_UID_ID, 10)) + simple),
    )
    rewritten = rewrite_tag_target_uids(targeted, track_uids={10: 900}, attachment_uids={})
    assert stale_crc not in rewritten
    assert uint_element(TAG_TRACK_UID_ID, 900) in rewritten


def test_tag_for_unselected_track_is_discarded() -> None:
    simple = element(
        SIMPLE_TAG_ID,
        string_element(TAG_NAME_ID, "TITLE") + string_element(TAG_STRING_ID, "Retiré"),
    )
    targeted = element(
        TAGS_ID,
        element(TAG_ID, element(TARGETS_ID, uint_element(TAG_TRACK_UID_ID, 10)) + simple),
    )
    rewritten = rewrite_tag_target_uids(targeted, track_uids={}, attachment_uids={})
    assert "Retiré".encode() not in rewritten


def test_sub_millisecond_timestamp_roundtrips_without_precision_loss(tmp_path: Path) -> None:
    source = source_track(1, 10, "A_AAC", 2)
    output = tmp_path / "precision.mkv"
    block = MatroskaBlock(1, 2, 0x80, b"audio", timestamp_ns=1_500_000)
    MatroskaWriter().write(MatroskaMuxPlan(
        output,
        (MatroskaMuxTrack(Path("a.mkv"), source, 1, 20),),
        (MatroskaMuxPacket(1, block),),
        timestamp_scale_ns=1_000,
        duration_ns=1_500_000,
    ))
    decoded = list(MatroskaReader(output).blocks())
    assert decoded[0].timestamp_ns == 1_500_000


def test_validation_failure_removes_partial_and_preserves_existing_output(tmp_path: Path) -> None:
    source = source_track(1, 10, "A_AAC", 2)
    output = tmp_path / "atomic.mkv"
    output.write_bytes(b"previous")
    plan = MatroskaMuxPlan(
        output,
        (MatroskaMuxTrack(Path("a.mkv"), source, 1, 20),),
        (MatroskaMuxPacket(1, MatroskaBlock(1, 0, 0x80, b"audio")),),
    )

    def reject(_path: Path, _packet_validation: object) -> None:
        raise RuntimeError("invalid")

    with pytest.raises(RuntimeError, match="invalid"):
        MatroskaWriter().write(plan, external_validator=reject)
    assert output.read_bytes() == b"previous"
    assert not output.with_suffix(".mkv.partial").exists()


def test_writer_preserves_xiph_lacing_as_one_block(tmp_path: Path) -> None:
    source = source_track(1, 10, "A_AAC", 2)
    # Deux frames Xiph: count-1=1, taille première=1, puis a + bb.
    block = MatroskaBlock(
        1, 0, 0x82, b"a", lace_index=0, lace_count=2,
        lacing_mode=1, encoded_frames_payload=b"\x01\x01abb",
    )
    output = tmp_path / "laced.mkv"
    MatroskaWriter().write(MatroskaMuxPlan(
        output,
        (MatroskaMuxTrack(Path("a.mkv"), source, 1, 20),),
        (MatroskaMuxPacket(1, block),),
    ))
    decoded = list(MatroskaReader(output).blocks())
    assert [item.payload for item in decoded] == [b"a", b"bb"]
    assert {item.lacing_mode for item in decoded} == {1}


def test_block_group_without_reference_is_indexed_as_keyframe(tmp_path: Path) -> None:
    source = source_track(1, 10, "V_MPEG4/ISO/AVC", 1)
    output = tmp_path / "block-group-keyframe.mkv"
    packet = MatroskaMuxPacket(
        1,
        MatroskaBlock(1, 0, 0, b"intra", duration_ms=40, is_keyframe=True),
    )
    MatroskaWriter().write(MatroskaMuxPlan(
        output,
        (MatroskaMuxTrack(Path("v.mkv"), source, 1, 20),),
        (packet,),
    ))
    reader = MatroskaReader(output)
    decoded = list(reader.blocks())
    assert decoded[0].is_keyframe is True
    assert reader.raw_top_level(CUES_ID)


def test_subtitle_gaps_do_not_inflate_segment_duration(tmp_path: Path) -> None:
    """Un écart important entre sous-titres ne doit pas gonfler la durée Info ni faire échouer la validation."""
    video = source_track(1, 10, "V_MPEG4/ISO/AVC", 1)
    sub = source_track(2, 20, "S_HDMV/PGS", 17)
    tracks = (
        MatroskaMuxTrack(Path("v.mkv"), video, 1, deterministic_uid("v")),
        MatroskaMuxTrack(Path("s.mkv"), sub, 2, deterministic_uid("s")),
    )
    # Vidéo de 0 à 1000 ms (durée par frame 40 ms)
    # Sous-titres à 100 ms, puis 800 ms (écart 700 ms sans durée explicite), puis 950 ms
    packets = [
        MatroskaMuxPacket(1, MatroskaBlock(1, t, 0x80, b"v", duration_ms=40))
        for t in range(0, 1040, 40)
    ]
    packets.extend([
        MatroskaMuxPacket(2, MatroskaBlock(2, 100, 0x80, b"s1")),
        MatroskaMuxPacket(2, MatroskaBlock(2, 800, 0x80, b"s2")),
        MatroskaMuxPacket(2, MatroskaBlock(2, 950, 0x80, b"s3")),
    ])
    packets.sort(key=lambda p: p.block.timestamp_ms)
    output = tmp_path / "subs_gap.mkv"
    contract = MatroskaOutputContract(
        track_types=("video", "subtitle"),
        duration_coherent=True,
    )
    summary_holder: list[MatroskaPacketValidation] = []

    def validator(path: Path, summary: MatroskaPacketValidation) -> None:
        summary_holder.append(summary)
        errors = validate_matroska_output(path, contract, packet_validation=summary)
        assert errors == []

    MatroskaWriter().write(
        MatroskaMuxPlan(output, tracks, tuple(packets)),
        external_validator=validator,
    )
    reader = MatroskaReader(output)
    duration_ns = reader.segment_duration_ns()
    # La durée doit correspondre à la fin de la vidéo (1040 ms), pas 800 + 700 = 1500 ms !
    assert duration_ns is not None
    assert duration_ns <= 1_040_000_000
    assert summary_holder


def test_writer_progress_reports_percent(tmp_path: Path) -> None:
    output = tmp_path / "progress.mkv"
    video = source_track(1, 101, "V_MPEGH/ISO/HEVC", 1)
    tracks = (MatroskaMuxTrack(Path("v.mkv"), video, 1, 101),)
    packets = [
        MatroskaMuxPacket(1, MatroskaBlock(1, t, 0x80, b"frame", duration_ms=40))
        for t in range(0, 400, 40)
    ]
    plan = MatroskaMuxPlan(
        output, tracks, tuple(packets),
        duration_ms=400,
        total_packets=len(packets),
    )
    progress_events: list[MatroskaWriteProgress] = []
    MatroskaWriter().write(
        plan,
        progress_cb=progress_events.append,
    )

    assert progress_events
    stages = [p.stage for p in progress_events]
    assert "clusters" in stages
    assert "commit" in stages

    commit_event = next(p for p in progress_events if p.stage == "commit")
    assert commit_event.percent == 100
    assert commit_event.total_packets == len(packets)

    for p in progress_events:
        if p.percent is not None:
            assert 0 <= p.percent <= 100



def _many_packets(count: int, size: int) -> tuple[MatroskaMuxTrack, list[MatroskaMuxPacket]]:
    video = source_track(1, 10, "V_MPEG4/ISO/AVC", 1)
    track = MatroskaMuxTrack(Path("v.mkv"), video, 1, deterministic_uid("v"))
    packets = [MatroskaMuxPacket(1, MatroskaBlock(1, index * 40, 0x80, bytes([index % 251]) * size), index)
               for index in range(count)]
    return track, packets


def test_background_cluster_writes_keep_cluster_offsets_and_cues(tmp_path: Path, monkeypatch) -> None:
    """Clusters écrits par le fil d'écriture : file bornée minuscule, positions des Cues exactes."""
    import core.matroska.writer as module

    monkeypatch.setattr(module, "_BACKGROUND_WRITE_BYTES", 1)
    monkeypatch.setattr(module, "_MAX_CLUSTER_PAYLOAD_BYTES", 64 * 1024)
    track, packets = _many_packets(200, 5000)
    output = tmp_path / "out.mkv"
    MatroskaWriter().write(MatroskaMuxPlan(output, (track,), tuple(packets)))
    reader = MatroskaReader(output)
    assert [block.payload for block in reader.blocks()] == [packet.block.payload for packet in packets]
    clusters = reader.cluster_elements()
    assert len(clusters) > 10
    # Chaque Cue désigne le début d'un Cluster réel.
    segment = reader.segment()
    cluster_positions = {cluster.offset - segment.payload_offset for cluster in clusters}
    cue_positions = reader.cue_block_positions({1})
    assert cue_positions and {cluster for cluster, _relative in cue_positions[1]} <= cluster_positions


def test_background_write_error_fails_the_write_and_removes_partial(tmp_path: Path, monkeypatch) -> None:
    import core.matroska.writer as module

    real_init = module._BackgroundWriter.__init__

    class Failing:
        def __init__(self, fh):
            self._fh = fh
            self._count = 0

        def write(self, data):
            self._count += 1
            if self._count > 3:
                raise OSError(28, "No space left on device")
            return self._fh.write(data)

        def tell(self):
            return self._fh.tell()

    def failing_init(self, fh, **kwargs):
        real_init(self, Failing(fh), **kwargs)

    monkeypatch.setattr(module._BackgroundWriter, "__init__", failing_init)
    monkeypatch.setattr(module, "_MAX_CLUSTER_PAYLOAD_BYTES", 16 * 1024)
    track, packets = _many_packets(100, 5000)
    output = tmp_path / "out.mkv"
    with pytest.raises(OSError, match="No space left"):
        MatroskaWriter().write(MatroskaMuxPlan(output, (track,), tuple(packets)))
    assert not output.exists()
    assert not list(tmp_path.glob("*.partial"))


def test_cancel_during_clusters_abandons_background_writes(tmp_path: Path, monkeypatch) -> None:
    import threading

    import core.matroska.writer as module

    monkeypatch.setattr(module, "_MAX_CLUSTER_PAYLOAD_BYTES", 16 * 1024)
    track, packets = _many_packets(200, 5000)
    calls = {"count": 0}

    def cancel() -> bool:
        calls["count"] += 1
        return calls["count"] > 20

    output = tmp_path / "out.mkv"
    with pytest.raises(MatroskaWriteCancelled):
        MatroskaWriter().write(MatroskaMuxPlan(output, (track,), tuple(packets)), cancel_cb=cancel)
    assert not output.exists()
    assert not list(tmp_path.glob("*.partial"))
    assert not [thread for thread in threading.enumerate() if thread.name == "matroska-writer"]


class _SlowFile:
    """Fichier dont chaque écriture attend ``release`` (fil d'écriture bloqué à volonté)."""

    def __init__(self) -> None:
        import threading

        self.started = threading.Event()
        self.release = threading.Event()
        self.data: list[bytes] = []
        self.closed = False

    def tell(self) -> int:
        return 0

    def write(self, data: bytes) -> int:
        self.started.set()
        assert self.release.wait(5)
        assert not self.closed, "écriture sur un fichier fermé"
        self.data.append(bytes(data))
        return len(data)


def test_background_writer_abandon_during_a_write_keeps_its_accounting(monkeypatch) -> None:
    import threading

    from core.matroska.writer import _BackgroundWriter

    failures: list[BaseException | None] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: failures.append(args.exc_value))
    fh = _SlowFile()
    sink = _BackgroundWriter(fh, limit=100)  # type: ignore[arg-type]
    sink.write(b"a")
    assert fh.started.wait(5)
    sink.write([b"b", b"c"], 2)
    threading.Timer(0.1, fh.release.set).start()
    sink.close(abandon=True)
    assert fh.data == [b"a"]
    assert sink._error is None and sink._pending == 0
    assert not sink._thread.is_alive()
    assert failures == []


def test_background_writer_blocks_the_producer_when_the_queue_is_full(monkeypatch) -> None:
    """Borne du module lue à l'instanciation ; le producteur entre réellement en attente."""
    import threading

    import core.matroska.writer as module

    monkeypatch.setattr(module, "_BACKGROUND_WRITE_BYTES", 1)
    fh = _SlowFile()
    sink = module._BackgroundWriter(fh)  # type: ignore[arg-type]
    sink.write(b"a")
    assert fh.started.wait(5)
    waiting = threading.Event()
    real_wait = sink._cond.wait

    def observed_wait(timeout=None):
        if threading.current_thread().name == "producteur":
            waiting.set()
        return real_wait(timeout)

    sink._cond.wait = observed_wait  # type: ignore[method-assign]
    done = threading.Event()
    producer = threading.Thread(target=lambda: (sink.write(b"b"), done.set()), name="producteur", daemon=True)
    producer.start()
    assert waiting.wait(5)  # file pleine : le producteur attend la fin de l'écriture en cours
    assert not done.is_set()
    fh.release.set()
    assert done.wait(5)
    sink.close()
    assert fh.data == [b"a", b"b"]
    assert sink.position == 2


def test_cancelled_write_abandons_the_writer_before_closing_the_file(tmp_path: Path, monkeypatch) -> None:
    import core.matroska.writer as module

    order: list[str] = []
    real_close = module._BackgroundWriter.close

    def close(self, *, abandon=False):
        order.append(f"abandon fichier_fermé={self._fh.closed}" if abandon else "fin")
        return real_close(self, abandon=abandon)

    monkeypatch.setattr(module._BackgroundWriter, "close", close)
    monkeypatch.setattr(module, "_MAX_CLUSTER_PAYLOAD_BYTES", 16 * 1024)
    track, packets = _many_packets(200, 5000)
    calls = {"count": 0}

    def cancel() -> bool:
        calls["count"] += 1
        return calls["count"] > 20

    with pytest.raises(MatroskaWriteCancelled):
        MatroskaWriter().write(MatroskaMuxPlan(tmp_path / "out.mkv", (track,), tuple(packets)), cancel_cb=cancel)
    assert order == ["abandon fichier_fermé=False"]


def _declared_track(kind: int, codec: str, frame_ns: int, number: int = 1) -> MatroskaMuxTrack:
    source = source_track(number, number, codec, kind)
    return MatroskaMuxTrack(Path("s.mkv"), replace(
        source, default_duration_ns=frame_ns,
        raw_entry=source.raw_entry + uint_element(DEFAULT_DURATION_ID, frame_ns),
    ), number, number)


def _summaries(output: Path, tracks, packets) -> list[MatroskaPacketValidation]:
    """Résumés de l'écriture, de la relecture et de la mesure des statistiques d'une même sortie."""
    written: list[MatroskaPacketValidation] = []
    MatroskaWriter().write(
        MatroskaMuxPlan(output, tuple(tracks), tuple(packets)),
        external_validator=lambda _path, summary: written.append(summary))
    reader = MatroskaReader(output)
    default = {track.number: track.default_duration_ns for track in reader.tracks()}
    return [
        *written, _probe_packet_validation(reader, set(default), workers=1),
        MatroskaTrackStatisticsEditor._measure(reader, default_duration_ns=default)[1],
    ]


def _duration_errors(output: Path, summary: MatroskaPacketValidation) -> list[str]:
    kinds = tuple({1: "video", 2: "audio"}[track.track_type] for track in MatroskaReader(output).tracks())
    contract = MatroskaOutputContract(track_types=kinds)
    return [error for error in validate_matroska_output(output, contract, packet_validation=summary)
            if "Durée du segment incohérente" in error]


@pytest.mark.parametrize("kind, codec, frame_ns, blocks, end_ns", [
    # 24 i/s déclarées, fin à 30 i/s : dernière image plus longue que le dernier écart (33 ms).
    (1, "V_MPEG4/ISO/AVC", 41_666_667, ((0, 1), (42, 1), (67, 1), (100, 1)), 141_666_667),
    # Dernier bloc audio de quatre trames.
    (2, "A_AAC", 20_000_000, ((0, 1), (20, 4)), 100_000_000),
])
def test_last_packet_lasts_its_declared_frames(tmp_path: Path, kind, codec, frame_ns, blocks, end_ns) -> None:
    """Dernier paquet sans durée : DefaultDuration × trames, admis par tous les contrôles."""
    output = tmp_path / "out.mkv"
    packets = [
        MatroskaMuxPacket(1, MatroskaBlock(1, at, 0x80, b"t") if count == 1 else MatroskaBlock(
            1, at, 0x80 | 0x04, b"t" * count, lace_count=count, encoded_frames_payload=bytes((count - 1,)) + b"t" * count))
        for at, count in blocks
    ]
    summaries = _summaries(output, [_declared_track(kind, codec, frame_ns)], packets)

    assert [summary.declared_end_ns for summary in summaries] == [end_ns] * 3
    for summary in summaries:
        assert _duration_errors(output, summary) == []
        cut = replace(summary, declared_end_ns=0, max_packet_timestamp_ns=1_000_000, last_delta_by_track={})
        assert _duration_errors(output, cut)


def test_slow_track_does_not_widen_the_duration_check(tmp_path: Path) -> None:
    """Une image à 1 i/s au début ne donne aucune marge à l'audio qui finit bien plus tard."""
    output = tmp_path / "slow.mkv"
    tracks = [_declared_track(1, "V_MPEG4/ISO/AVC", 1_000_000_000), _declared_track(2, "A_AAC", 20_000_000, 2)]
    packets = [MatroskaMuxPacket(1, MatroskaBlock(1, 0, 0x80, b"v")),
               *(MatroskaMuxPacket(2, MatroskaBlock(2, at, 0x80, b"a")) for at in range(0, 3_000, 20))]
    for summary in _summaries(output, tracks, packets):
        assert _duration_errors(output, summary) == []
        early = replace(summary, max_packet_timestamp_ns=2_200_000_000, declared_end_ns=2_220_000_000)
        assert _duration_errors(output, early)


@pytest.mark.parametrize("frame_ns, count", [(400_000_000_000, 1), (60_000_000_000, 7)])
def test_probe_finds_a_long_last_image_far_from_the_end(tmp_path: Path, frame_ns: int, count: int) -> None:
    """Images très longues : le dernier bloc, loin avant les derniers Clusters, finit quand même après l'audio."""
    output = tmp_path / "slides.mkv"
    tracks = [_declared_track(1, "V_MPEG4/ISO/AVC", frame_ns), _declared_track(2, "A_AAC", 100_000_000, 2)]
    audio = [MatroskaMuxPacket(2, MatroskaBlock(2, at, 0x80, b"a")) for at in range(0, 400_000, 100)]
    last = MatroskaMuxPacket(1, MatroskaBlock(1, 60_000, 0x80, b"v") if count == 1 else MatroskaBlock(
        1, 60_000, 0x80 | 0x04, b"v" * count, lace_count=count,
        encoded_frames_payload=bytes((count - 1,)) + b"v" * count))
    packets = [MatroskaMuxPacket(1, MatroskaBlock(1, 0, 0x80, b"v")), *audio[:600],
               last, *audio[600:]]
    summaries = _summaries(output, tracks, packets)
    assert len(MatroskaReader(output).cluster_elements()) > 10
    for summary in summaries:
        assert summary.declared_end_ns == 60_000_000_000 + count * frame_ns
        assert _duration_errors(output, summary) == []


def test_probe_reads_no_extra_cluster_at_usual_frame_rates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Piste vidéo finie avant l'audio à 25 i/s : seuls le début et la fin sont lus."""
    output = tmp_path / "short.mkv"
    tracks = [_declared_track(1, "V_MPEG4/ISO/AVC", 40_000_000), _declared_track(2, "A_AAC", 100_000_000, 2)]
    packets = [MatroskaMuxPacket(1, MatroskaBlock(1, 0, 0x80, b"v")),
               *(MatroskaMuxPacket(2, MatroskaBlock(2, at, 0x80, b"a")) for at in range(0, 400_000, 100))]
    MatroskaWriter().write(MatroskaMuxPlan(output, tuple(tracks), tuple(packets)))
    reader = MatroskaReader(output)
    total = len(reader.cluster_elements())
    scanned: list[int] = []
    original = MatroskaReader.block_summaries

    def counted(self, *, workers=1, clusters=None):
        scanned.append(len(clusters))
        return original(self, workers=workers, clusters=clusters)

    monkeypatch.setattr(MatroskaReader, "block_summaries", counted)
    assert _probe_packet_validation(reader, {1, 2}, workers=1).track_numbers == {1, 2}
    assert total > 8 and scanned == [8, total]
