"""Assembleur natif : une lecture par route, ordre de sortie indépendant de la disposition des sources."""
from __future__ import annotations

from dataclasses import replace

import pytest
from pathlib import Path

from core.matroska import ebml
from core.matroska.assembly import (
    MatroskaAssemblyPlan,
    MatroskaAssemblyTrack,
    assembly_output_contract,
    compile_assembly_plan,
    merge_route_streams,
)
from core.matroska.ids import (
    CODEC_ID_ID,
    SIMPLE_TAG_ID,
    TAG_ID,
    TAG_NAME_ID,
    TAG_STRING_ID,
    TAG_TRACK_UID_ID,
    TAGS_ID,
    TARGETS_ID,
    TRACK_NUMBER_ID,
    TRACK_TYPE_ID,
    TRACK_UID_ID,
)
from core.matroska.mux_plan import MatroskaMuxPacket, MatroskaMuxPlan, MatroskaMuxTrack
from core.matroska.reader import MatroskaBlock, MatroskaReader, MatroskaTrack
from core.matroska.writer import MatroskaWriter, rewrite_tag_target_uids

_MS = 1_000_000


def _track(number: int, uid: int, kind: int, codec: str) -> MatroskaTrack:
    raw = b"".join((
        ebml.uint_element(TRACK_NUMBER_ID, number),
        ebml.uint_element(TRACK_UID_ID, uid),
        ebml.uint_element(TRACK_TYPE_ID, kind),
        ebml.ascii_element(CODEC_ID_ID, codec),
    ))
    return MatroskaTrack(number, uid, kind, codec, b"", "", "und", "", raw)


def _block(track: int, ms: int, payload: bytes, *, key: bool = True) -> MatroskaBlock:
    return MatroskaBlock(track, ms, 0x80 if key else 0, payload, timestamp_ns=ms * _MS)


def _write_source(path: Path, packets: list[MatroskaMuxPacket], *, tags: bytes = b"") -> None:
    """Source écrite dans l'ordre donné (flux paresseux : aucun réentrelacement par le writer)."""
    MatroskaWriter().write(MatroskaMuxPlan(
        path,
        (
            MatroskaMuxTrack(Path("v.mkv"), _track(1, 101, 1, "V_MPEG4/ISO/AVC"), 1, 101),
            MatroskaMuxTrack(Path("a.mkv"), _track(2, 102, 2, "A_AC3"), 2, 102),
        ),
        iter(packets),
        opaque_top_level=(tags,) if tags else (),
    ))


def _assemble(source: Path, output: Path, tracks: tuple[MatroskaAssemblyTrack, ...], **kwargs) -> Path:
    assembly = MatroskaAssemblyPlan(output=output, ordered_tracks=tracks, **kwargs)
    assembly = replace(assembly, expected_output_contract=assembly_output_contract(assembly))
    MatroskaWriter().write(compile_assembly_plan(assembly))
    return output


def _file_order(path: Path) -> list[tuple[int, int]]:
    return [(block.track_number, block.timestamp_ms) for block in MatroskaReader(path).blocks()]


def _max_lag_ms(order: list[tuple[int, int]]) -> int:
    highest, lag = 0, 0
    for _track_number, ms in order:
        highest = max(highest, ms)
        lag = max(lag, highest - ms)
    return lag


def test_badly_interleaved_source_is_reinterleaved(tmp_path: Path) -> None:
    """Audio écrit d'un bloc avant la vidéo (60 s d'avance) : sortie entrelacée par timestamp."""
    audio = [MatroskaMuxPacket(2, _block(2, ms, b"a"), i) for i, ms in enumerate(range(0, 60_000, 500))]
    video = [MatroskaMuxPacket(1, _block(1, ms, b"v"), i) for i, ms in enumerate(range(0, 60_000, 1000))]
    source = tmp_path / "bad.mkv"
    _write_source(source, audio + video)
    assert _max_lag_ms(_file_order(source)) >= 59_000

    output = _assemble(source, tmp_path / "out.mkv", (
        MatroskaAssemblyTrack(artifact=source, artifact_track_index=0, source_identity="s"),
        MatroskaAssemblyTrack(artifact=source, artifact_track_index=1, source_identity="s"),
    ))
    order = _file_order(output)
    assert _max_lag_ms(order) == 0
    assert [ms for track, ms in order if track == 1] == list(range(0, 60_000, 1000))
    assert [ms for track, ms in order if track == 2] == list(range(0, 60_000, 500))


def test_b_frames_keep_decode_order(tmp_path: Path) -> None:
    decode_order = [0, 120, 40, 80, 240, 160, 200]
    video = [MatroskaMuxPacket(1, _block(1, ms, f"v{ms}".encode(), key=i == 0), i)
             for i, ms in enumerate(decode_order)]
    audio = [MatroskaMuxPacket(2, _block(2, ms, b"a"), i) for i, ms in enumerate(range(0, 280, 20))]
    source = tmp_path / "bframes.mkv"
    _write_source(source, video + audio)
    output = _assemble(source, tmp_path / "out.mkv", (
        MatroskaAssemblyTrack(artifact=source, artifact_track_index=0, source_identity="s"),
        MatroskaAssemblyTrack(artifact=source, artifact_track_index=1, source_identity="s"),
    ))
    order = _file_order(output)
    assert [ms for track, ms in order if track == 1] == decode_order
    # Écart borné par la profondeur de réordonnancement des B-frames.
    assert _max_lag_ms(order) <= 80


def _track_tag(uid: int, value: str) -> bytes:
    return ebml.element(TAGS_ID, ebml.element(TAG_ID, b"".join((
        ebml.element(TARGETS_ID, ebml.uint_element(TAG_TRACK_UID_ID, uid)),
        ebml.element(SIMPLE_TAG_ID, ebml.string_element(TAG_NAME_ID, "COMMENT")
                     + ebml.string_element(TAG_STRING_ID, value)),
    ))))


def test_duplicated_track_with_divergent_offsets(tmp_path: Path) -> None:
    audio = [MatroskaMuxPacket(2, _block(2, ms, b"a"), i) for i, ms in enumerate(range(0, 120_000, 1000))]
    video = [MatroskaMuxPacket(1, _block(1, ms, b"v"), i) for i, ms in enumerate(range(0, 120_000, 1000))]
    source = tmp_path / "dup.mkv"
    _write_source(source, sorted(audio + video, key=lambda p: p.block.timestamp_ms),
                  tags=_track_tag(102, "audio"))
    source_uid = MatroskaReader(source).tracks()[1].uid
    assert source_uid == 102
    output = _assemble(source, tmp_path / "out.mkv", (
        MatroskaAssemblyTrack(artifact=source, artifact_track_index=0, source_identity="s"),
        MatroskaAssemblyTrack(artifact=source, artifact_track_index=1, source_identity="s"),
        MatroskaAssemblyTrack(artifact=source, artifact_track_index=1, source_identity="s",
                              time_shift_ms=60_000, provenance="copie"),
    ), tag_copy_sources=(source,))
    order = _file_order(output)
    assert _max_lag_ms(order) == 0
    assert [ms for track, ms in order if track == 3] == list(range(60_000, 180_000, 1000))
    # Le tag de la piste source suit ses deux copies.
    reader = MatroskaReader(output)
    output_uids = {track.number: track.uid for track in reader.tracks()}
    raw_tags = b"".join(reader.raw_top_level(TAGS_ID))
    for number in (2, 3):
        assert ebml.uint_element(TAG_TRACK_UID_ID, output_uids[number]) in raw_tags


def test_negative_offset_drops_packets_before_zero(tmp_path: Path) -> None:
    audio = [MatroskaMuxPacket(2, _block(2, ms, b"a"), i) for i, ms in enumerate(range(0, 5_000, 1000))]
    video = [MatroskaMuxPacket(1, _block(1, ms, b"v"), i) for i, ms in enumerate(range(0, 5_000, 1000))]
    source = tmp_path / "neg.mkv"
    _write_source(source, sorted(audio + video, key=lambda p: p.block.timestamp_ms))
    output = _assemble(source, tmp_path / "out.mkv", (
        MatroskaAssemblyTrack(artifact=source, artifact_track_index=0, source_identity="s"),
        MatroskaAssemblyTrack(artifact=source, artifact_track_index=1, source_identity="s", time_shift_ms=-2_000),
    ))
    assert [ms for track, ms in _file_order(output) if track == 2] == [0, 1000, 2000]


def test_rewrite_tags_duplicates_for_each_output_uid() -> None:
    rewritten = rewrite_tag_target_uids(_track_tag(7, "x"), track_uids={7: [70, 71]}, attachment_uids={})
    assert ebml.uint_element(TAG_TRACK_UID_ID, 70) in rewritten
    assert ebml.uint_element(TAG_TRACK_UID_ID, 71) in rewritten
    single = rewrite_tag_target_uids(_track_tag(7, "x"), track_uids={7: 70}, attachment_uids={})
    assert ebml.uint_element(TAG_TRACK_UID_ID, 70) in single


def test_merge_closes_every_route_when_interrupted() -> None:
    closed: list[str] = []

    def route(name: str):
        try:
            for ms in range(0, 10_000, 1000):
                yield MatroskaMuxPacket(1, _block(1, ms, name.encode()), ms)
        finally:
            closed.append(name)

    merged = merge_route_streams([route("a"), route("b")])
    next(merged)
    merged.close()  # type: ignore[attr-defined]
    assert sorted(closed) == ["a", "b"]


# ---------------------------------------------------------------------------
# Lecture partagée : une passe, files bornées, sous-titres clairsemés par les Cues
# ---------------------------------------------------------------------------

def _subtitle_track(number: int, uid: int) -> MatroskaTrack:
    return _track(number, uid, 17, "S_TEXT/UTF8")


def _write_av_subtitles(path: Path, *, subtitle_times: list[int], duration_ms: int = 600_000) -> None:
    """Vidéo + audio denses, sous-titres clairsemés ; Cues et statistiques écrits par le writer natif."""
    packets = [MatroskaMuxPacket(1, _block(1, ms, b"v" * 2000), i) for i, ms in enumerate(range(0, duration_ms, 1000))]
    packets += [MatroskaMuxPacket(2, _block(2, ms, b"a" * 500), i) for i, ms in enumerate(range(0, duration_ms, 500))]
    packets += [MatroskaMuxPacket(3, MatroskaBlock(3, ms, 0x80, f"s{ms}".encode(), timestamp_ns=ms * _MS,
                                                   duration_ms=1000, duration_ns=1000 * _MS), i)
                for i, ms in enumerate(subtitle_times)]
    MatroskaWriter().write(MatroskaMuxPlan(
        path,
        (
            MatroskaMuxTrack(Path("v.mkv"), _track(1, 101, 1, "V_MPEG4/ISO/AVC"), 1, 101),
            MatroskaMuxTrack(Path("a.mkv"), _track(2, 102, 2, "A_AC3"), 2, 102),
            MatroskaMuxTrack(Path("s.mkv"), _subtitle_track(3, 103), 3, 103),
        ),
        tuple(packets),
        regenerate_statistics=True,
    ))


def _all_tracks(source: Path) -> tuple[MatroskaAssemblyTrack, ...]:
    return tuple(MatroskaAssemblyTrack(artifact=source, artifact_track_index=i, source_identity="s") for i in range(3))


def test_sparse_subtitles_never_force_a_second_read(tmp_path: Path, monkeypatch) -> None:
    from core.matroska import assembly

    source = tmp_path / "sparse.mkv"
    _write_av_subtitles(source, subtitle_times=[5_000, 300_000, 590_000])
    detached: list[int] = []
    original = assembly._SharedArtifactRead._detach
    monkeypatch.setattr(assembly._SharedArtifactRead, "_detach",
                        lambda self, route: (detached.append(route.track_number), original(self, route))[1])
    # Budget minuscule : attendre le prochain sous-titre dans la passe partagée déborderait.
    monkeypatch.setattr(assembly, "SHARED_READ_QUEUE_BYTES", 64 * 1024)
    order = _file_order(_assemble(source, tmp_path / "out.mkv", _all_tracks(source)))
    assert detached == []
    assert [ms for track, ms in order if track == 3] == [5_000, 300_000, 590_000]
    assert _max_lag_ms(order) == 0


def test_incomplete_subtitle_cues_fail_explicitly(tmp_path: Path, monkeypatch) -> None:
    import pytest

    from core.matroska import assembly

    source = tmp_path / "cues.mkv"
    _write_av_subtitles(source, subtitle_times=[5_000, 300_000, 590_000])
    real_index = MatroskaReader.cue_block_index

    def partial_index(self, numbers):
        index = real_index(self, numbers)
        return {number: dict(sorted(values.items())[:-1]) for number, values in index.items()}

    monkeypatch.setattr(MatroskaReader, "cue_block_index", partial_index)
    monkeypatch.setattr(assembly, "_statistics_frame_counts", lambda _reader: {103: 2})
    with pytest.raises(ValueError, match="Cues.*incomplet"):
        _assemble(source, tmp_path / "out.mkv", _all_tracks(source))
    assert not (tmp_path / "out.mkv").exists()


def test_subtitle_cues_unused_when_statistics_disagree(tmp_path: Path, monkeypatch) -> None:
    from core.matroska import assembly

    source = tmp_path / "stats.mkv"
    _write_av_subtitles(source, subtitle_times=[5_000, 10_000], duration_ms=20_000)
    monkeypatch.setattr(assembly, "_statistics_frame_counts", lambda _reader: {103: 99})
    order = _file_order(_assemble(source, tmp_path / "out.mkv", _all_tracks(source)))
    assert [ms for track, ms in order if track == 3] == [5_000, 10_000]


def test_indexed_subtitles_stored_late_are_written_in_presentation_order(tmp_path: Path) -> None:
    """Cas réel (UHD, PGS) : la source range 308 s après 313 s ; la sortie les écrit à leur place."""
    from core.matroska.copy_check import block_fingerprints
    from core.matroska.validation import interleave_warnings, scan_interleave

    source = tmp_path / "late.mkv"
    _write_av_subtitles(source, subtitle_times=[5_000, 313_000, 308_000, 309_000, 400_000])
    stored = [ms for track, ms in _file_order(source) if track == 3]
    assert stored == [5_000, 313_000, 308_000, 309_000, 400_000]  # source mal rangée, Cues complets
    output = _assemble(source, tmp_path / "out.mkv", _all_tracks(source))
    order = _file_order(output)
    assert [ms for track, ms in order if track == 3] == [5_000, 308_000, 309_000, 313_000, 400_000]
    assert _max_lag_ms(order) == 0
    assert not interleave_warnings(scan_interleave(output))
    # Copie fidèle : mêmes blocs de sous-titres, seul leur rang change.
    assert block_fingerprints(output) == block_fingerprints(source)


def test_indexed_blocks_follow_the_given_order(tmp_path: Path) -> None:
    source = tmp_path / "index.mkv"
    _write_av_subtitles(source, subtitle_times=[5_000, 313_000, 308_000])
    reader = MatroskaReader(source)
    index = reader.cue_block_index({3})[3]
    assert sorted(index.values()) == [5_000, 308_000, 313_000]  # CueTime = horodatage (échelle 1 ms)
    assert reader.cue_block_positions({3}) == {3: set(index)}
    by_time = sorted(index, key=lambda position: (index[position], position))
    assert [block.timestamp_ms for block in reader.indexed_blocks(by_time, ordered=True)] == [5_000, 308_000, 313_000]
    assert [block.timestamp_ms for block in reader.indexed_blocks(by_time)] == [5_000, 313_000, 308_000]


def test_queue_budget_detaches_the_loaded_route_and_keeps_order(tmp_path: Path, monkeypatch) -> None:
    from core.matroska import assembly

    audio = [MatroskaMuxPacket(2, _block(2, ms, b"a" * 1000), i) for i, ms in enumerate(range(0, 60_000, 500))]
    video = [MatroskaMuxPacket(1, _block(1, ms, b"v" * 1000), i) for i, ms in enumerate(range(0, 60_000, 1000))]
    source = tmp_path / "bad.mkv"
    _write_source(source, audio + video)
    detached: list[int] = []
    original = assembly._SharedArtifactRead._detach
    monkeypatch.setattr(assembly._SharedArtifactRead, "_detach",
                        lambda self, route: (detached.append(route.track_number), original(self, route))[1])
    monkeypatch.setattr(assembly, "SHARED_READ_QUEUE_BYTES", 8 * 1024)
    order = _file_order(_assemble(source, tmp_path / "out.mkv", (
        MatroskaAssemblyTrack(artifact=source, artifact_track_index=0, source_identity="s"),
        MatroskaAssemblyTrack(artifact=source, artifact_track_index=1, source_identity="s"),
    )))
    assert detached == [2]  # l'audio écrit d'un bloc en avance passe sur sa propre lecture
    assert _max_lag_ms(order) == 0
    assert [ms for track, ms in order if track == 2] == list(range(0, 60_000, 500))


def test_incomplete_cues_detected_even_when_every_shared_route_is_detached(tmp_path: Path, monkeypatch) -> None:
    import pytest

    from core.matroska import assembly

    source = tmp_path / "detached.mkv"
    _write_av_subtitles(source, subtitle_times=[5_000, 300_000, 590_000])
    real_index = MatroskaReader.cue_block_index
    monkeypatch.setattr(MatroskaReader, "cue_block_index", lambda self, numbers: {
        number: dict(sorted(values.items())[:-1]) for number, values in real_index(self, numbers).items()
    })
    monkeypatch.setattr(assembly, "_statistics_frame_counts", lambda _reader: {103: 2})
    # Budget nul : vidéo et audio quittent la passe partagée dès les premiers blocs.
    monkeypatch.setattr(assembly, "SHARED_READ_QUEUE_BYTES", 0)
    with pytest.raises(ValueError, match="Cues.*incomplet"):
        _assemble(source, tmp_path / "out.mkv", _all_tracks(source))
    assert not (tmp_path / "out.mkv").exists()


def test_cue_pointing_to_another_track_is_refused(tmp_path: Path, monkeypatch) -> None:
    import pytest

    from core.matroska import assembly

    source = tmp_path / "wrong.mkv"
    _write_av_subtitles(source, subtitle_times=[5_000, 300_000, 590_000])
    real_index = MatroskaReader.cue_block_index

    def video_positions(self, numbers):
        video = dict(sorted(real_index(self, {1})[1].items())[:3])
        return {number: video for number in numbers}

    monkeypatch.setattr(MatroskaReader, "cue_block_index", video_positions)
    monkeypatch.setattr(assembly, "_statistics_frame_counts", lambda _reader: {103: 3})
    with pytest.raises(ValueError, match="désigne un bloc de la piste #1"):
        _assemble(source, tmp_path / "out.mkv", _all_tracks(source))


def test_dropped_packets_are_not_queued(tmp_path: Path, monkeypatch) -> None:
    from core.matroska import assembly

    audio = [MatroskaMuxPacket(2, _block(2, ms, b"a"), i) for i, ms in enumerate(range(0, 120_000, 20))]
    video = [MatroskaMuxPacket(1, _block(1, ms, b"v"), i) for i, ms in enumerate(range(0, 120_000, 1000))]
    source = tmp_path / "neg.mkv"
    _write_source(source, sorted(audio + video, key=lambda p: p.block.timestamp_ms))
    longest: list[int] = []
    original_pull = assembly._SharedArtifactRead._pull

    def spy(self):
        result = original_pull(self)
        longest.append(max((len(route.queue) for route in self._routes), default=0))
        return result

    monkeypatch.setattr(assembly._SharedArtifactRead, "_pull", spy)
    output = _assemble(source, tmp_path / "out.mkv", (
        MatroskaAssemblyTrack(artifact=source, artifact_track_index=0, source_identity="s"),
        MatroskaAssemblyTrack(artifact=source, artifact_track_index=1, source_identity="s", time_shift_ms=-100_000),
    ))
    # 5 000 paquets audio écartés (avant zéro) : aucun n'occupe la file.
    assert max(longest) < 100
    assert [ms for track, ms in _file_order(output) if track == 2] == list(range(0, 20_000, 20))


def test_pgs_display_expired_before_zero_stays_hidden_but_keeps_its_resources() -> None:
    """Jeu PGS affiché de 600 à 700 ms (durée Matroska), objet réaffiché à 1 000 ms sans être renvoyé, décalé de
    −800 ms : écran vide à 0 (aucune durée nulle, relue indéfinie), objet affiché à 200 ms."""
    from core.bluray_p7.pgs import Chronology, split_segments
    from core.matroska.assembly import _Route
    from core.matroska.reader import MatroskaBlock
    from tests._bluray_ts import end, pcs, subtitle, wds

    route = _Route(1, 0, -800 * 1_000_000, 1_000_000, "S_HDMV/PGS", True)
    shown = b"".join(subtitle(1))
    again = b"".join([pcs([(0, 0, False, 100, 900)], state=0), wds([(0, 100, 900, 4, 2)]), end()])
    packets = [*route.packets(0, MatroskaBlock(1, 600, 0x80, shown, duration_ms=100)),
               *route.packets(1, MatroskaBlock(1, 1000, 0x80, again, duration_ms=300))]
    assert all(packet.block.duration_ms != 0 for packet in packets)
    built = Chronology()
    for packet in packets:
        block = packet.block
        built.add(block.timestamp_ms, split_segments(block.payload), block.duration_ms)
    changes = built.finish()
    visible = [(change.time, not change.empty) for change in changes]
    assert visible == [(200, True), (500, False)]


def _route_chronology(blocks, shift_ms: int):
    """Chronologie décodée de la sortie d'une route PGS décalée, et celle de la source décalée (oracle)."""
    from core.bluray_p7.pgs import Chronology, split_segments
    from core.matroska.assembly import _Route

    route = _Route(1, 0, shift_ms * 1_000_000, 1_000_000, "S_HDMV/PGS", True)
    packets = [packet for rank, block in enumerate(blocks) for packet in route.packets(rank, block)]
    packets += route.flush()
    out, expected = Chronology(), Chronology()

    def plain(payload: bytes) -> bytes:
        import zlib

        return payload if payload[:1] == b"\x16" else zlib.decompress(payload)

    for packet in packets:
        out.add(packet.block.timestamp_ms, split_segments(plain(packet.block.payload)), packet.block.duration_ms)
    for block in blocks:
        expected.add(block.timestamp_ms + shift_ms, split_segments(plain(block.payload)), block.duration_ms)

    def visible(built):
        return [(change.time, not change.empty) for change in built.finish() if change.time >= 0] or []

    def at_zero(built):
        current = [change for change in built.finish() if change.time <= 0]
        return bool(current) and not current[-1].empty

    return visible(out), at_zero(out), [(max(0, time), shown) for time, shown in
                                        [(c.time, not c.empty) for c in expected.finish()] if time >= 0], \
        at_zero(expected)


def test_pgs_state_at_zero_follows_palette_updates_and_matroska_deadlines() -> None:
    """Mise à jour de palette qui garde l'objet affiché ; jeu de préparation sans durée avant l'échéance Matroska
    d'un affichage : à zéro, l'image est celle que la source décalée montre (visible, ou effacée à l'échéance)."""
    from core.matroska.reader import MatroskaBlock
    from tests._bluray_ts import end, erase, pcs, pds, subtitle, wds

    palette = b"".join([pcs([(0, 0, False, 100, 900)], state=0, palette_update=True),
                        pds([(1, 90, 128, 128, 255)], version=1), end()])
    prep = b"".join([pcs([(0, 0, False, 100, 900)], state=0), wds([(0, 100, 900, 4, 2)]), end()])
    updated = [MatroskaBlock(1, 500, 0x80, b"".join(subtitle(1))), MatroskaBlock(1, 600, 0x80, palette),
               MatroskaBlock(1, 1200, 0x80, b"".join(erase()))]
    visible, at_zero, expected, expected_at_zero = _route_chronology(updated, -800)
    assert at_zero is expected_at_zero is True and visible[-1] == (400, False)
    expired = [MatroskaBlock(1, 500, 0x80, b"".join(subtitle(1)), duration_ms=200),
               MatroskaBlock(1, 600, 0x80, prep), MatroskaBlock(1, 1300, 0x80, b"".join(erase()))]
    visible, at_zero, expected, expected_at_zero = _route_chronology(expired, -800)
    assert at_zero is expected_at_zero is False
    assert not any(shown for _time, shown in visible)


def test_pgs_object_loaded_before_zero_is_still_decodable_after_it() -> None:
    """Affichage à 500 ms, objet 1 chargé sans être affiché à 600 ms, affiché à 1 000 ms sans être renvoyé, effacé à
    1 300 ms ; décalé de −800 ms : même chronologie que la source décalée (objet décodable à 200 ms)."""
    from core.matroska.reader import MatroskaBlock
    from tests._bluray_ts import end, erase, ods, pcs, pds, subtitle, wds

    load = b"".join([pcs([(0, 0, False, 100, 900)], state=0), wds([(0, 100, 900, 4, 2)]),
                     pds([(2, 60, 128, 128, 255)]), ods(1, [[2] * 4, [2] * 4]), end()])
    show = b"".join([pcs([(1, 0, False, 100, 900)], state=0), wds([(0, 100, 900, 4, 2)]), end()])
    blocks = [MatroskaBlock(1, 500, 0x80, b"".join(subtitle(1))), MatroskaBlock(1, 600, 0x80, load),
              MatroskaBlock(1, 1000, 0x80, show), MatroskaBlock(1, 1300, 0x80, b"".join(erase()))]
    visible, at_zero, expected, expected_at_zero = _route_chronology(blocks, -800)
    assert at_zero is expected_at_zero is True
    assert [change for change in visible if change[0] > 0] == [change for change in expected if change[0] > 0] \
        == [(200, True), (500, False)]


@pytest.mark.parametrize("compressed", [False, True])
def test_pgs_palette_update_after_an_expired_display_shows_again(compressed: bool) -> None:
    """Affichage de 500 à 600 ms (durée Matroska), mise à jour de palette à 1 000 ms, effacement à 1 300 ms, décalés
    de −800 ms (charges brutes ou compressées zlib) : écran vide à zéro, image de 200 à 500 ms comme la source."""
    import zlib

    from core.matroska.reader import MatroskaBlock
    from tests._bluray_ts import end, erase, pcs, pds, subtitle

    pack = zlib.compress if compressed else (lambda data: data)
    palette = b"".join([pcs([(0, 0, False, 100, 900)], state=0, palette_update=True),
                        pds([(1, 90, 128, 128, 255)], version=1), end()])
    blocks = [MatroskaBlock(1, 500, 0x80, pack(b"".join(subtitle(1))), duration_ms=100),
              MatroskaBlock(1, 1000, 0x80, pack(palette)), MatroskaBlock(1, 1300, 0x80, pack(b"".join(erase())))]
    visible, at_zero, expected, expected_at_zero = _route_chronology(blocks, -800)
    assert at_zero is expected_at_zero is False
    assert [change for change in visible if change[0] > 0] == [change for change in expected if change[0] > 0] \
        == [(200, True), (500, False)]


def test_webvtt_cue_overlapping_zero_is_shortened_like_other_text() -> None:
    """Réplique WebVTT de 600 à 1 100 ms avancée de 800 ms : gardée de 0 à 300 ms."""
    from core.matroska.assembly import _Route
    from core.matroska.reader import MatroskaBlock

    route = _Route(1, 0, -800 * 1_000_000, 1_000_000, "D_WEBVTT/SUBTITLES", True)
    packets = route.packets(0, MatroskaBlock(1, 600, 0x80, b"Bonjour", duration_ms=500))
    assert [(packet.block.timestamp_ms, packet.block.duration_ms) for packet in packets] == [(0, 300)]


def test_pgs_acquisition_point_reusing_an_earlier_palette_keeps_it_at_zero() -> None:
    """Point d'acquisition qui s'appuie sur la palette d'un début d'époque antérieur, décalés de −800 ms : la reprise
    ne coupe pas au point d'acquisition, l'image est décodable et visible comme dans la source décalée."""
    from core.matroska.reader import MatroskaBlock
    from tests._bluray_ts import end, erase, ods, pcs, subtitle, wds

    acquisition = b"".join([pcs([(0, 0, False, 100, 900)], state=0x40), wds([(0, 100, 900, 4, 2)]),
                            ods(0, [[1] * 4, [0, 1, 1, 0]]), end()])
    blocks = [MatroskaBlock(1, 300, 0x80, b"".join(subtitle(1))), MatroskaBlock(1, 600, 0x80, acquisition),
              MatroskaBlock(1, 1200, 0x80, b"".join(erase()))]
    visible, at_zero, expected, expected_at_zero = _route_chronology(blocks, -800)
    assert at_zero is expected_at_zero is True
    assert [change for change in visible if change[0] > 0] == [change for change in expected if change[0] > 0]


def test_palette_update_without_objects_after_an_expired_display_shows_the_composition_again() -> None:
    """Image de 500 à 600 ms (durée Matroska), mise à jour de palette sans objet à 1 000 ms, effacement à 1 300 ms,
    décalés de −800 ms : écran vide à zéro, image rendue de 200 à 500 ms (composition effacée restituée)."""
    from core.matroska.reader import MatroskaBlock
    from tests._bluray_ts import end, erase, pcs, pds, subtitle

    palette = b"".join([pcs([], state=0, palette_update=True), pds([(1, 90, 128, 128, 255)], version=1), end()])
    blocks = [MatroskaBlock(1, 500, 0x80, b"".join(subtitle(1)), duration_ms=100),
              MatroskaBlock(1, 1000, 0x80, palette), MatroskaBlock(1, 1300, 0x80, b"".join(erase()))]
    visible, at_zero, expected, expected_at_zero = _route_chronology(blocks, -800)
    assert at_zero is expected_at_zero is False
    assert [change for change in visible if change[0] > 0] == [change for change in expected if change[0] > 0]


def test_palette_update_after_an_expired_display_keeps_the_cleared_composition_not_its_own_objects() -> None:
    """Mise à jour de palette qui déclare un objet forcé : le décodeur garde la composition affichée (non forcée) ;
    la reprise à zéro restitue celle-ci, comme la source décalée."""
    from core.matroska.reader import MatroskaBlock
    from tests._bluray_ts import end, erase, pcs, pds, subtitle

    palette = b"".join([pcs([(0, 0, True, 100, 900)], state=0, palette_update=True),
                        pds([(1, 90, 128, 128, 255)], version=1), end()])
    blocks = [MatroskaBlock(1, 500, 0x80, b"".join(subtitle(1)), duration_ms=100),
              MatroskaBlock(1, 1000, 0x80, palette), MatroskaBlock(1, 1300, 0x80, b"".join(erase()))]
    from core.bluray_p7.pgs import Chronology, split_segments
    from core.matroska.assembly import _Route

    route = _Route(1, 0, -800 * 1_000_000, 1_000_000, "S_HDMV/PGS", True)
    packets = [packet for rank, block in enumerate(blocks) for packet in route.packets(rank, block)] + route.flush()
    out, expected = Chronology(), Chronology()
    for packet in packets:
        out.add(packet.block.timestamp_ms, split_segments(packet.block.payload), packet.block.duration_ms)
    for block in blocks:
        expected.add(block.timestamp_ms - 800, split_segments(block.payload), block.duration_ms)
    shown = [(change.time, change.forced, change.forced_flags) for change in out.finish() if change.time > 0]
    wanted = [(change.time, change.forced, change.forced_flags) for change in expected.finish() if change.time > 0]
    assert shown == wanted
