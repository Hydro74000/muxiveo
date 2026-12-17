"""Pistes image de tout conteneur : ``.sup`` et Matroska natifs, producteur FFmpeg sinon, magasin du processus."""
from __future__ import annotations

import gc
import io
import itertools
import os
import random
import struct
import threading
import time
import tracemalloc
import weakref
import zlib
from dataclasses import replace
from pathlib import Path

import pytest

from core.matroska.reader import MatroskaReader
from core.matroska.stream_source import open_stream_reader
from core.subtitles import pgs as pgs_mod
from core.subtitles import sources as sources_mod
from core.subtitles import vobsub as vobsub_mod
from core.subtitles.budget import DecodeBudget
from core.subtitles.cues import MissingStreamError, SubtitleSyncError
from core.subtitles.pgs import PgsReadError, read_pgs, track_from_segments
from core.subtitles.sources import (
    bitmap_request,
    load_bitmap_pair,
    load_bitmap_track,
    read_bitmap_track,
    source_files,
    source_key,
)
from core.subtitles.store import StoreRefused, SubtitleTrackStore, TrackLoad, TrackRequest
from core.subtitles.vobsub import VobSubReadError, read_vobsub
from core.subtitles.vobsub import track_from_blocks as vobsub_from_blocks
from core.workflows.common import native_stream_inputs
from tests._bluray_ts import rle
from tests.test_subtitles_pgs import GLYPH, clear, end, ods, ods_raw, pcs, pds, show, stamped, sup, wds
from tests.test_subtitles_pgs import _compression as pgs_compression
from tests.test_subtitles_pgs import _el, _uint
from tests.test_subtitles_pgs import _mkv as pgs_mkv
from tests.test_subtitles_vobsub import COLORS, OPAQUE, PRIVATE, STA, STP, colcon, shown, spu
from tests.test_subtitles_vobsub import _mkv as vobsub_mkv

MIB = 1024 * 1024
S = 1_000_000_000
SETS = ((1.0, show()), (3.0, clear()), (5.0, show(GLYPH[::-1], x=300)), (7.0, clear()))


def _payload(codec: str = "hdmv_pgs_subtitle", *, start: str = "0.000000", fmt: str = "matroska,webm",
             tags: dict | None = None) -> dict:
    return {"format": {"start_time": start, "format_name": fmt},
            "streams": [{"index": 0, "codec_type": "subtitle", "codec_name": codec, "start_time": start,
                         "tags": tags if tags is not None else {"language": "fre"}}]}


@pytest.fixture
def probe(monkeypatch):
    state = {"payload": _payload(), "calls": 0}

    def fake(_path, _ffprobe, _cancel, _cache=None):
        state["calls"] += 1
        return state["payload"]

    monkeypatch.setattr(sources_mod, "cached_subtitle_payload", fake)
    return state


def _pgs_blocks() -> list[tuple[int, None, bytes]]:
    return [(round(time_s * 1000), None, b"".join(segments)) for time_s, segments in SETS]


def _times(bitmap) -> list[tuple[float, float]]:
    return [(cue.start_ms, cue.end_ms) for cue in bitmap.cues()]


def test_sup_file_is_read_directly_and_put_on_the_source_axis(tmp_path, probe) -> None:
    path = tmp_path / "film.sup"
    path.write_bytes(sup(*SETS))
    probe["payload"] = _payload(start="1.000000", fmt="sup")
    bitmap = read_bitmap_track(path)
    assert (bitmap.reader, bitmap.codec, bitmap.language, bitmap.origin_ns) == ("sup", "hdmv_pgs_subtitle", "fre",
                                                                                1_000_000_000)
    assert _times(bitmap) == [(0.0, 2000.0), (4000.0, 6000.0)]  # origine retirée comme FFmpeg sans -copyts
    request = bitmap_request(path)
    assert (request.estimate, request.at_least) == (path.stat().st_size, True)


def test_matroska_pgs_and_vobsub_are_read_natively_with_the_format_origin(tmp_path, probe) -> None:
    pgs_path = tmp_path / "pgs.mkv"
    pgs_mkv(pgs_path, _pgs_blocks())
    probe["payload"] = _payload(start="0.500000")
    bitmap = read_bitmap_track(pgs_path, "0:s:0")
    assert (bitmap.reader, bitmap.origin_ns) == ("matroska", 500_000_000)
    assert _times(bitmap) == [(500.0, 2500.0), (4500.0, 6500.0)]
    vob_path = tmp_path / "vob.mkv"
    vobsub_mkv(vob_path, [(1000, None, shown()), (4000, 1500, shown(None, x=300))])
    probe["payload"] = _payload("dvd_subtitle")
    bitmap = read_bitmap_track(vob_path, 0)
    expected = vobsub_from_blocks([(S * 1, None, shown()), (S * 4, int(1.5 * S), shown(None, x=300))], PRIVATE)
    assert bitmap.reader == "matroska" and [s.key for s in bitmap.track.states] == [s.key for s in expected.states]


def test_other_streams_are_refused_explicitly(tmp_path, probe) -> None:
    path = tmp_path / "pgs.mkv"
    pgs_mkv(path, _pgs_blocks())
    probe["payload"] = _payload("subrip")
    with pytest.raises(SubtitleSyncError, match="aucun sous-titre image"):  # omis : premier sous-titre image
        read_bitmap_track(path)
    with pytest.raises(SubtitleSyncError, match="ni PGS ni VobSub"):  # désigné : refus explicite
        read_bitmap_track(path, "0:s:0")
    probe["payload"] = _payload()
    with pytest.raises(MissingStreamError):
        read_bitmap_track(path, 3)


def test_idx_pairs_with_its_sub_and_the_key_follows_both_files(tmp_path) -> None:
    assert source_files(Path("a/film.idx")) == (Path("a/film.idx"), Path("a/film.sub"))
    assert source_files(Path("a/FILM.IDX")) == (Path("a/FILM.IDX"), Path("a/FILM.SUB"))
    assert source_files(Path("a/film.sup")) == (Path("a/film.sup"),)
    idx, sub = tmp_path / "film.idx", tmp_path / "film.sub"
    idx.write_text("size: 720x576\n")
    assert source_key(idx, 0) is None  # .sub absent : illisible
    sub.write_bytes(b"\x00" * 10)
    first = source_key(idx, 0)
    sub.write_bytes(b"\x00" * 12)
    assert first is not None and source_key(idx, 0) not in (first, None) and source_key(idx, 1) != source_key(idx, 0)


def _with_statistics(path: Path, stored: int, *, at_end: bool = False) -> Path:
    """Balise de statistiques ``NUMBER_OF_BYTES`` ciblant la piste 1, après Tracks ou en fin de Segment (après les
    Clusters, sans SeekHead : trouvée par parcours) ; Segment agrandi."""
    tag = _el(0x7373, _el(0x63C0, _uint(0x63C5, 1)) + _el(0x67C8, _el(0x45A3, b"NUMBER_OF_BYTES")
                                                          + _el(0x4487, str(stored).encode())))
    tags = _el(0x1254C367, tag)
    data = path.read_bytes()
    tracks = data.index(b"\x16\x54\xae\x6b")
    end = len(data) if at_end else tracks + 12 + (int.from_bytes(data[tracks + 4:tracks + 12], "big")
                                                  & ((1 << 56) - 1))
    segment = data.index(b"\x18\x53\x80\x67")
    size = (int.from_bytes(data[segment + 4:segment + 12], "big") & ((1 << 56) - 1)) + len(tags)
    data = data[:segment + 4] + (size | (1 << 56)).to_bytes(8, "big") + data[segment + 12:end] + tags + data[end:]
    path.write_bytes(data)
    return path


def test_matroska_statistics_give_a_lower_bound_estimate(tmp_path, probe) -> None:
    path = tmp_path / "pgs.mkv"
    pgs_mkv(path, _pgs_blocks())
    assert (bitmap_request(path).estimate, bitmap_request(path).at_least) == (0, False)
    _with_statistics(path, 4096)
    request = bitmap_request(path)
    assert (request.estimate, request.at_least) == (4096, True)
    assert _times(read_bitmap_track(path)) == [(1000.0, 3000.0), (5000.0, 7000.0)]  # fichier toujours lisible


class _Inputs:
    """Producteur FFmpeg simulé : flux Matroska tiré d'un fichier, charges en vues (comme une fenêtre de lecture)."""

    def __init__(self, data: bytes, opened: list) -> None:
        self._data = data
        self._opened = opened

    def __call__(self, ffmpeg: str, folder: Path, **kwargs):
        self._opened.append(("inputs", ffmpeg, kwargs["ffprobe_bin"]))
        self._folder = folder
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        pass

    def open(self, spec):
        self._opened.append(("open", spec))
        reader = open_stream_reader(io.BytesIO(self._data), self._folder / "header.mkv")
        blocks = reader.blocks

        def viewed(**kwargs):
            for block in blocks(**kwargs):
                yield replace(block, payload=memoryview(block.payload))

        reader.blocks = viewed  # type: ignore[method-assign]
        return reader


@pytest.mark.parametrize("suffix,fmt", [(".m2ts", "mpegts"), (".mp4", "mov,mp4,m4a,3gp,3g2,mj2"), (".idx", "vobsub")])
def test_other_containers_go_through_the_ffmpeg_producer_without_origin(tmp_path, probe, monkeypatch, suffix,
                                                                         fmt) -> None:
    stream = tmp_path / "stream.mkv"
    vobsub = suffix != ".m2ts"
    if vobsub:
        vobsub_mkv(stream, [(1000, None, shown()), (4000, 1500, shown(None, x=300))])
    else:
        pgs_mkv(stream, _pgs_blocks())
    opened: list = []
    monkeypatch.setattr(native_stream_inputs, "StreamInputs", _Inputs(stream.read_bytes(), opened))
    path = tmp_path / f"film{suffix}"
    path.write_bytes(b"")
    if suffix == ".idx":
        (tmp_path / "film.sub").write_bytes(b"")
    codec = "dvd_subtitle" if vobsub else "hdmv_pgs_subtitle"
    probe["payload"] = _payload(codec, start="600.000000", fmt=fmt)
    bitmap = read_bitmap_track(path, ffmpeg="ffmpeg-test")
    assert (bitmap.reader, bitmap.origin_ns, bitmap.codec) == ("ffmpeg", 0, codec)  # origine retirée par FFmpeg
    (_, ffmpeg, ffprobe), (_, spec) = opened
    assert (ffmpeg, ffprobe, spec.source, spec.stream_index, spec.kind, spec.codec, spec.origin_s) == (
        "ffmpeg-test", None, path, 0, "subtitle", codec, None)
    payloads = ([segment for display_set in bitmap.track.display_sets for segment in display_set.segments]
                if not vobsub else [packet.payload for packet in bitmap.track.packets])
    assert payloads and all(type(payload) is bytes for payload in payloads)  # copiées, jamais des vues
    expected = _times(replace(bitmap, track=read_bitmap_track(stream, ffmpeg="ffmpeg-test").track, origin_ns=0))
    assert _times(bitmap) == expected


def test_tracks_are_loaded_once_by_the_store_and_pinned_on_request(tmp_path, probe, monkeypatch) -> None:
    path = tmp_path / "pgs.mkv"
    pgs_mkv(path, _pgs_blocks())
    store = SubtitleTrackStore(64 * MIB)
    reads: list[Path] = []
    real = sources_mod._read

    def counted(path, *args, **kwargs):
        reads.append(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(sources_mod, "_read", counted)
    first = load_bitmap_track(path, store=store, pin=True)
    again = load_bitmap_track(path, store=store)
    assert again is first and len(reads) == 1
    key = source_key(path, 0, "ffmpeg")
    assert first.key == key and read_bitmap_track(path).key is None
    size, pins = store.cached()[key]
    assert pins == 1 and store.used == size > 0
    store.unpin(key)
    assert store.cached()[key] == (size, 0)


def test_pair_announced_too_large_is_refused_before_any_reading(tmp_path, probe, monkeypatch) -> None:
    ref, target = tmp_path / "ref.mkv", tmp_path / "target.mkv"
    for path in (ref, target):
        pgs_mkv(path, _pgs_blocks())
        _with_statistics(path, 300 * MIB)
    monkeypatch.setattr(sources_mod, "_read", lambda *_a, **_k: pytest.fail("lecture inattendue"))
    store = SubtitleTrackStore(512 * MIB)
    with pytest.raises(StoreRefused, match="ensemble"):
        load_bitmap_pair((ref, None), (target, None), store=store)
    assert store.used == 0 and store.cached() == {}


def test_reading_memory_beyond_the_load_budget_is_an_explicit_refusal(tmp_path, probe) -> None:
    path = tmp_path / "film.sup"
    path.write_bytes(sup(*SETS))
    probe["payload"] = _payload(fmt="sup")
    with pytest.raises(StoreRefused, match="mémoire de lecture"):
        read_bitmap_track(path, budget=DecodeBudget(16))


class _NoCache(DecodeBudget):
    """Décodages admis, caches toujours refusés."""

    def hold(self, size: int) -> bool:
        return False


@pytest.mark.parametrize("module", [pgs_mod, vobsub_mod])
def test_decoding_caches_are_counted_by_the_shared_ceiling_and_returned_after_the_reading(monkeypatch,
                                                                                         module) -> None:
    ceiling = DecodeBudget(64 * MIB)
    seen: list[int] = []
    close = module._PixelKeys.close

    def recorded(self) -> None:
        seen.append(ceiling.used)  # aucune réservation de décodage en cours : caches seuls
        close(self)

    monkeypatch.setattr(module._PixelKeys, "close", recorded)
    if module is pgs_mod:
        track = track_from_segments(stamped(*SETS), budget=DecodeBudget(parent=ceiling))
    else:
        track = vobsub_from_blocks([(S, None, shown()), (4 * S, None, shown(None, x=300))], PRIVATE,
                                   budget=DecodeBudget(parent=ceiling))
    assert track.states and seen and seen[0] > 0 and ceiling.used == 0


def test_without_room_for_the_caches_the_states_are_unchanged() -> None:
    track = track_from_segments(stamped(*SETS))
    # Sans place pour les caches : mêmes états, rien gardé.
    tight = track_from_segments(stamped(*SETS), budget=_NoCache())
    assert [(s.start_ns, s.end_ns, s.key) for s in tight.states] == [(s.start_ns, s.end_ns, s.key)
                                                                     for s in track.states]


def _heavy_sets(count: int) -> list:
    """Jeux d'objets distincts de RLE volumineuse (pixels aléatoires), chacun effacé ensuite."""
    rng = random.Random(7)
    sets: list = []
    for rank in range(count):
        rows = [[rng.randint(0, 1) for _ in range(400)] for _ in range(40)]
        sets += [(1.0 + 2 * rank, show(rows, x=100)), (2.0 + 2 * rank, clear())]
    return sets


def _rle_bytes(segments) -> int:
    """Octets de RLE portés par les ODS (en-tête de fragment retiré : 11 octets au premier, 4 ensuite)."""
    return sum(len(segment) - 3 - (11 if segment[6] & 0x80 else 4)
               for _time, _duration, segment in segments if segment[0] == 0x15)


def test_object_rle_assembled_beside_its_segments_is_counted() -> None:
    segments = stamped(*_heavy_sets(12))
    kept: list[int] = []
    track = track_from_segments(segments, on_kept=kept.append)
    rle = _rle_bytes(segments)
    size = sum(len(segment) + 128 for _t, _d, segment in segments)
    assert len(track.states) == 12 and rle > 100_000 and sum(kept) >= rle + size
    # Plafond entre les segments seuls et segments + objets : refus pendant la lecture, rien de gardé.

    def read(load):
        return track_from_segments(segments, on_kept=load.grow)

    store = SubtitleTrackStore(size + rle // 2)
    with pytest.raises(StoreRefused, match="pendant la lecture"):
        store.get(TrackRequest("objets", read, size))
    assert store.used == 0 and store.cached() == {}
    assert SubtitleTrackStore(3 * size).get(TrackRequest("objets", read, size)).states


def test_states_are_counted_while_they_are_built_and_cancellation_is_checked() -> None:
    segments = stamped(*_heavy_sets(12))
    checks: list[int] = []
    total = 0

    def counted(size: int) -> None:
        nonlocal total
        total += size
        if total > threshold:
            raise StoreRefused("plafond atteint pendant la lecture")

    track_from_segments(segments, check=lambda: checks.append(1))
    complete = len(checks)
    checks.clear()
    threshold = sum(len(segment) + 128 for _t, _d, segment in segments) + 30_000  # segments, puis états
    with pytest.raises(StoreRefused):
        track_from_segments(segments, on_kept=counted, check=lambda: checks.append(1))
    assert len(segments) < len(checks) < complete  # arrêt pendant la construction des états, pas après coup

    def cancelled() -> None:
        if len(checks) > 30:
            raise SubtitleSyncError("Lecture annulée.")
        checks.append(1)

    checks.clear()
    with pytest.raises(SubtitleSyncError, match="annulée"):
        vobsub_from_blocks([(S * rank, None, shown(x=rank)) for rank in range(1, 60)], PRIVATE, check=cancelled)


def test_sup_reading_is_cancellable(tmp_path, probe) -> None:
    path = tmp_path / "film.sup"
    path.write_bytes(sup(*SETS))
    probe["payload"] = _payload(fmt="sup")
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(SubtitleSyncError, match="annul"):
        read_bitmap_track(path, cancel_event=cancel)


def _with_track_scale(path: Path, scale: float) -> Path:
    """``TrackTimestampScale`` ajouté au TrackEntry (tailles de TrackEntry, Tracks et Segment mises à jour)."""
    element = _el(0x23314F, struct.pack(">d", scale))
    data = bytearray(path.read_bytes())
    for marker in (b"\x18\x53\x80\x67", b"\x16\x54\xae\x6b"):  # Segment, Tracks : en-tête de 4 + 8 octets
        at = bytes(data).index(marker) + 4
        data[at:at + 8] = ((int.from_bytes(data[at:at + 8], "big") & ((1 << 56) - 1)) + len(element)
                           | (1 << 56)).to_bytes(8, "big")
    entry = bytes(data).index(b"\x16\x54\xae\x6b") + 12  # TrackEntry : en-tête de 1 + 8 octets
    data[entry + 1:entry + 9] = ((int.from_bytes(data[entry + 1:entry + 9], "big") & ((1 << 56) - 1)) + len(element)
                                 | (1 << 56)).to_bytes(8, "big")
    data[entry + 9:entry + 9] = element
    path.write_bytes(bytes(data))
    return path


@pytest.mark.parametrize("codec", ["hdmv_pgs_subtitle", "dvd_subtitle"])
def test_track_timestamp_scale_sends_the_matroska_track_to_the_ffmpeg_producer(tmp_path, probe, monkeypatch,
                                                                                codec) -> None:
    pgs = codec == "hdmv_pgs_subtitle"
    probe["payload"] = _payload(codec)

    def written(name: str) -> Path:
        if pgs:
            return pgs_mkv_path(tmp_path, name)
        path = tmp_path / name
        vobsub_mkv(path, [(1000, None, shown()), (4000, 1500, shown(None, x=300))])
        return path

    path = _with_track_scale(written("scaled.mkv"), 2.0)
    with pytest.raises(PgsReadError if pgs else VobSubReadError, match="TrackTimestampScale"):
        (read_pgs if pgs else read_vobsub)(path)
    opened: list = []
    monkeypatch.setattr(native_stream_inputs, "StreamInputs", _Inputs(written("stream.mkv").read_bytes(), opened))
    assert read_bitmap_track(path).reader == "ffmpeg" and opened[1][1].origin_s is None


def test_cancellation_reaches_the_search_for_statistics_after_the_clusters(tmp_path, probe, monkeypatch) -> None:
    path = _with_statistics(pgs_mkv_path(tmp_path), 4096, at_end=True)
    assert bitmap_request(path).estimate == 4096  # trouvée par parcours
    cancel = threading.Event()
    monkeypatch.setattr(sources_mod, "_tracks_match_streams", lambda *_a: cancel.set() or True)
    with pytest.raises(SubtitleSyncError, match="annulée"):
        bitmap_request(path, cancel_event=cancel)


def test_store_key_of_a_producer_track_names_its_ffmpeg(tmp_path, probe) -> None:
    m2ts = tmp_path / "film.m2ts"
    m2ts.write_bytes(b"")
    probe["payload"] = _payload(fmt="mpegts")
    keys = {bitmap_request(m2ts, ffmpeg=binary).key for binary in ("ffmpeg-7.1.5", "ffmpeg-8", "ffmpeg-8")}
    assert len(keys) == 2
    mkv = pgs_mkv_path(tmp_path)  # même règle pour une piste native : la clé ne dépend jamais de la route
    probe["payload"] = _payload()
    assert len({bitmap_request(mkv, ffmpeg=binary).key for binary in ("ffmpeg-7.1.5", "ffmpeg-8")}) == 2


def pgs_mkv_path(tmp_path: Path, name: str = "pgs.mkv") -> Path:
    path = tmp_path / name
    pgs_mkv(path, _pgs_blocks())
    return path


def test_palettes_and_references_kept_by_the_states_are_counted() -> None:
    update = [(2.0 + rank, [pcs([(0, 0, False, 100, 900)], state=0, palette_update=True),
                            pds([(1, 235, 128, 128, 254 - rank)], version=rank + 1), end()]) for rank in range(20)]
    segments = stamped((1.0, show()), *update, (30.0, clear()))
    kept: list[int] = []
    track = track_from_segments(segments, on_kept=kept.append)
    assert len(track.states) == 21 and len({id(state.palette) for state in track.states}) == 21
    assert sum(kept) >= 21 * (1024 + 512 + 256)  # palette, état et placement de chacun


def test_objects_replaced_before_being_shown_are_given_back() -> None:
    rng = random.Random(3)
    big = [[[rng.randint(0, 1) for _ in range(400)] for _ in range(40)] for _ in range(10)]
    preload = [(3.0 + rank, [pcs([], state=0), *ods(0, rows, version=rank + 1), end()]) for rank, rows in enumerate(big)]
    shown_again = [pcs([(0, 0, False, 100, 900)], state=0), end()]
    segments = stamped((1.0, show()), (2.0, clear()), *preload, (20.0, shown_again), (21.0, clear()))
    kept: list[int] = []
    track = track_from_segments(segments, on_kept=kept.append)
    one = len(rle([list(row) for row in big[-1]]))
    assert len(track.states) == 2 and _rle_bytes(segments) > 9 * one
    stored = sum(len(segment) + 128 for display_set in track.display_sets for segment in display_set.segments)
    assert one < sum(kept) - stored < one + 20_000  # seul le dernier objet, affiché, reste débité en plus des segments
    assert min(itertools.accumulate(kept)) >= 0


def test_chg_colcon_bands_and_columns_are_counted() -> None:
    bands = [(500 + rank, 500 + rank, [(100 + 5 * column, (0, 1, 2, 3), (0, 15, 15, 15)) for column in range(15)])
             for rank in range(100)]
    payload = spu([(0, STA + COLORS + OPAQUE + colcon(bands)), (90, STP)], [[1] * 80 for _ in range(100)])
    kept: list[int] = []
    track = vobsub_from_blocks([(S, None, payload)], PRIVATE, on_kept=kept.append)
    assert len(track.packets[0].sequences[0].colcon) == 100
    assert sum(kept) >= 100 * 15 * 256


def _scenario() -> tuple[list, int]:
    """Objet fragmenté, palette seule, objet affiché remplacé, fusion à clé égale, purge d'époque ouverte, segment
    inconnu ; renvoie aussi la taille du RLE de l'objet remplacé (débit à ne jamais rendre tant qu'il est affiché)."""
    rng = random.Random(11)
    big_a = [[rng.randint(0, 1) for _ in range(300)] for _ in range(30)]
    big_b = [[rng.randint(0, 1) for _ in range(300)] for _ in range(30)]
    again = [pcs([(0, 0, False, 100, 900)], state=0), end()]
    sets = [
        (1.0, show(parts=2)),
        (2.0, [pcs([(0, 0, False, 100, 900)], state=0, palette_update=True), pds([(1, 200, 128, 128, 250)]), end()]),
        (3.0, [pcs([(0, 0, False, 100, 900)], state=0), *ods(0, big_a, version=1), bytes([0x99, 0, 1, 0]), end()]),
        (4.0, again),
        (5.0, show(big_b)),
        (6.0, clear()),
    ]
    return stamped(*sets), len(rle([list(row) for row in big_a]))


def _expected_pgs(track) -> int:
    """Débit attendu d'une piste lue par ``track_from_segments`` (forfaits du lecteur, calcul indépendant)."""
    segments = sum(len(segment) + 128 for display_set in track.display_sets for segment in display_set.segments)
    objects = {id(found): found for state in track.states for found in state.objects if found is not None}
    palettes = {id(state.palette): state.palette for state in track.states if state.palette is not None}
    return (segments + sum(len(found.rle) + 128 for found in objects.values())
            + sum(len(palette) + 128 for palette in palettes.values())
            + sum(512 + 256 * len(state.placements) + 40 * (len(state.display_sets) + len(state.dependencies))
                  for state in track.states))


def test_pgs_debits_are_exact_and_a_shown_object_is_never_given_back_early() -> None:
    segments, replaced = _scenario()
    load = TrackLoad(DecodeBudget(1 << 30), 0)
    temporary: list[int] = []

    def held(size: int) -> None:
        temporary.append(size)
        load.grow_temporary(size)

    track = track_from_segments(segments, on_kept=load.grow, on_temporary=held, on_settle=load.settle)
    assert len(track.states) == 4 and any("inconnu" in warning for warning in track.warnings)
    assert load.durable == _expected_pgs(track) and load.temporary == 0
    assert min(itertools.accumulate(temporary)) >= 0
    assert -(replaced + 128) not in temporary  # l'objet affiché n'est jamais rendu, même remplacé ou purgé


def test_every_refused_debit_leaves_nothing_counted() -> None:
    segments, _replaced = _scenario()
    positives = sum(1 for size in _debits(segments) if size > 0)
    for refused in range(1, positives + 1):
        store = SubtitleTrackStore(1 << 30)

        def read(load, refused=refused):
            seen, balance = [0], [0]

            def debit(grow):
                def counted(size: int) -> None:
                    if size > 0:
                        seen[0] += 1
                        if seen[0] == refused:
                            raise StoreRefused("Sous-titres : refus injecté.")
                    balance[0] += size
                    assert balance[0] >= 0, "débit rendu deux fois"
                    grow(size)
                return counted

            return track_from_segments(segments, on_kept=debit(load.grow), on_temporary=debit(load.grow_temporary),
                                       on_settle=load.settle, budget=load.budget)

        with pytest.raises(StoreRefused, match="injecté"):
            store.get(TrackRequest(("refus", refused), read))
        assert store.used == 0 and store.cached() == {}


def _debits(segments) -> list[int]:
    kept: list[int] = []
    track_from_segments(segments, on_kept=kept.append, on_temporary=kept.append, on_settle=lambda _size: None)
    return kept


def test_vobsub_debits_are_exact_and_merged_pieces_are_given_back() -> None:
    blocks = [(S * rank, None, shown(None)) for rank in range(1, 6)]  # même image contiguë : un seul état
    kept: list[int] = []
    track = vobsub_from_blocks(blocks, PRIVATE, on_kept=kept.append)
    assert len(track.states) == 1 and len(track.states[0].packets) == 5
    sequences = sum(256 for packet in track.packets for _sequence in packet.sequences)
    assert sum(kept) == 256 * len(track.packets) + sequences + 512 + 40 * 5
    assert min(itertools.accumulate(kept)) >= 0


def test_warnings_of_a_reading_are_bounded() -> None:
    invalid = bytes([7, 0, 2]) * 2000  # CHG_COLCON sans paramètres, répétée
    payload = spu([(0, STA + COLORS + OPAQUE + invalid), (90, STP)])
    track = vobsub_from_blocks([(S, None, payload)] * 3, PRIVATE)
    assert 1 < len(track.warnings) <= 201 and "non détaillé" in track.warnings[-1]


def test_a_merged_snapshot_lets_its_object_go_before_the_next_set(monkeypatch) -> None:
    refs: dict[int, weakref.ref] = {}
    alive: list[object] = []
    real = pgs_mod._snapshot

    def spy(epoch, pixels, warnings, index):
        if index == 2:  # jeu de purge appliqué : l'objet B du jeu fusionné ne doit plus vivre
            gc.collect()
            alive.append(refs[1]())
        snapshot = real(epoch, pixels, warnings, index)
        if snapshot.objects and snapshot.objects[0] is not None:
            refs[index] = weakref.ref(snapshot.objects[0])
        return snapshot

    monkeypatch.setattr(pgs_mod, "_snapshot", spy)
    same = [pcs([(0, 0, False, 100, 900)], state=0), *ods(0, GLYPH, version=1), end()]  # objet B, même image
    track = track_from_segments(stamped((1.0, show()), (2.0, same), (3.0, show(GLYPH[::-1]))), on_kept=lambda _s: None)
    assert track.states[0].display_sets == (0, 1) and alive == [None]


def test_vobsub_merged_pieces_are_never_debited() -> None:
    kept: list[int] = []
    vobsub_from_blocks([(S * rank, None, shown(None)) for rank in range(1, 6)], PRIVATE, on_kept=kept.append)
    assert max(itertools.accumulate(kept)) == sum(kept)  # aucun forfait débité puis rendu


def test_rejected_segments_are_never_debited() -> None:
    unknown = [bytes([0x99, 0, 0])] * 5000
    segments = stamped((1.0, [*unknown, *show()]), (3.0, clear()))
    stored = sum(len(segment) + 128 for _t, _d, segment in segments if segment[0] != 0x99)
    store = SubtitleTrackStore(stored + 100_000)  # 5 000 forfaits de segments écartés n'y tiendraient pas
    track = store.get(TrackRequest("inconnus", lambda load: track_from_segments(segments, on_kept=load.grow)))
    assert len(track.states) == 1


def _blocks_of(segments, size: int) -> list[tuple[int, None, bytes]]:
    """Segments concaténés et recoupés en blocs de ``size`` octets (segments à cheval), fin tronquée."""
    data = b"".join(segment for _t, _d, segment in segments) + b"\x16\x00\x20\x00"
    return [(S, None, data[offset:offset + size]) for offset in range(0, len(data), size)]


def test_block_and_sup_readings_debit_exactly_the_kept_segments(tmp_path, probe) -> None:
    segments, _replaced = _scenario()
    kept: list[int] = []
    track = pgs_mod.track_from_blocks(_blocks_of(segments, 37), on_kept=kept.append)
    assert len(track.states) == 4 and any("tronqué" in warning for warning in track.warnings)
    assert sum(kept) == _expected_pgs(track) and min(itertools.accumulate(kept)) >= 0
    path = tmp_path / "film.sup"
    path.write_bytes(b"".join(b"PG" + round(t * 90_000).to_bytes(4, "big") + bytes(4) + segment
                              for t, _d, segment in ((t / 1e9, d, seg) for t, d, seg in segments)))
    kept.clear()
    track = read_pgs(path, on_kept=kept.append)
    assert sum(kept) == _expected_pgs(track) and min(itertools.accumulate(kept)) >= 0


def test_a_sup_file_that_changes_while_read_is_refused(tmp_path, monkeypatch) -> None:
    path = tmp_path / "film.sup"
    path.write_bytes(sup(*SETS))

    class _Growing(type(Path())):  # type: ignore[misc]
        def stat(self, *args, **kwargs):
            real = super().stat(*args, **kwargs)
            return os.stat_result((real.st_mode, real.st_ino, real.st_dev, real.st_nlink, real.st_uid, real.st_gid,
                                   real.st_size - 10, int(real.st_atime), int(real.st_mtime), int(real.st_ctime)))

    monkeypatch.setattr(pgs_mod, "Path", _Growing)
    with pytest.raises(PgsReadError, match="modifié"):
        read_pgs(path, on_kept=lambda _size: None)


def test_a_large_block_is_split_without_being_copied() -> None:
    unknown = bytes([0x99]) + (65_000).to_bytes(2, "big") + bytes(65_000)
    block = unknown * 64 + b"".join(show()) + bytes([0x99, 0, 9])  # ≈ 4 Mio, fin d'un segment à cheval
    temporary: list[int] = []
    tracemalloc.start()
    try:
        track = pgs_mod.track_from_blocks([(S, None, block), (2 * S, None, bytes(9) + b"".join(clear()))],
                                          on_temporary=temporary.append)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(track.states) == 1 and peak < len(block) // 4  # aucune seconde copie du bloc
    assert sum(temporary) == 0 and min(itertools.accumulate(temporary)) >= 0


def test_a_replaced_object_is_dropped_before_its_debit_is_given_back(monkeypatch) -> None:
    made: list[weakref.ref] = []
    real = pgs_mod.PgsObject

    def tracked(*args, **kwargs):
        found = real(*args, **kwargs)
        made.append(weakref.ref(found))
        return found

    monkeypatch.setattr(pgs_mod, "PgsObject", tracked)
    rng = random.Random(5)
    first = [[rng.randint(0, 1) for _ in range(300)] for _ in range(20)]
    second = [[rng.randint(0, 1) for _ in range(200)] for _ in range(20)]
    preload = [(2.0, [pcs([], state=0), *ods(0, first, version=1), end()]),
               (3.0, [pcs([], state=0), *ods(0, second, version=2), end()])]
    alive_at_release: list[int] = []

    def kept(size: int) -> None:
        if size < 0:  # débit rendu : l'objet correspondant ne doit plus vivre
            alive_at_release.extend(len(found.rle) for ref in made if (found := ref()) is not None
                                    and len(found.rle) + 128 == -size)

    track_from_segments(stamped((1.0, show()), *preload, (4.0, clear())), on_kept=kept, on_temporary=kept,
                        on_settle=lambda _size: None)  # transfert d'un objet affiché : pas un rendu
    assert len(made) == 3 and alive_at_release == []


def test_a_sup_file_is_given_back_before_the_states_are_built(tmp_path) -> None:
    path = tmp_path / "film.sup"
    path.write_bytes(sup(*SETS))
    events: list[tuple[str, int]] = []
    read_pgs(path, on_kept=lambda size: events.append(("gardé", size)),
             on_temporary=lambda size: events.append(("tampon", size)))
    size = path.stat().st_size
    release = events.index(("tampon", -size))
    segments = sum(len(display_set.segments) for display_set in read_pgs(path).display_sets)
    assert events[0] == ("tampon", size) and release == 1 + segments  # regroupement, fichier rendu, puis états


def test_a_block_is_debited_before_its_reading_and_given_back_before_the_next(tmp_path, monkeypatch) -> None:
    big = (bytes([0x99]) + (60_000).to_bytes(2, "big") + bytes(60_000)) * 8 + b"".join(show())
    path = tmp_path / "pgs.mkv"
    pgs_mkv(path, [(1000, None, big), (3000, None, b"".join(clear()))])
    reader = MatroskaReader(path)
    balance: list[int] = []
    at_request: list[int] = []
    during_split: list[int] = []
    real_blocks, real_feed = reader.blocks, pgs_mod._SegmentStream.feed

    def blocks(**kwargs):
        before = kwargs["before_payload"]
        kwargs["before_payload"] = lambda size: (at_request.append(sum(balance)), before(size))
        yield from real_blocks(**kwargs)

    def feed(self, time_ns, duration_ns, payload):
        during_split.append(sum(balance))
        yield from real_feed(self, time_ns, duration_ns, payload)

    monkeypatch.setattr(reader, "blocks", blocks)
    monkeypatch.setattr(pgs_mod._SegmentStream, "feed", feed)
    track = pgs_mod.track_from_reader(reader, reader.tracks()[0], on_temporary=balance.append)
    reserve = 4 * (len(big) + 13)  # BlockGroup entier (Block : en-tête de 9 octets + 4 + charge), tampons du lecteur
    assert len(track.states) == 1
    assert during_split[0] == reserve + len(big)  # tampons du lecteur et charge décodée : débités pendant le découpage
    assert at_request == [0, reserve]  # charge rendue avant la demande suivante, tampons du lecteur pas encore lâchés
    assert sum(balance) == 0


def test_preloaded_objects_stay_temporary_and_never_raise_the_floor() -> None:
    rng = random.Random(9)
    rows = [[rng.randint(0, 1) for _ in range(300)] for _ in range(30)]
    preload = (2.0, [pcs([], state=0), *ods(1, rows), end()])  # objet 1 jamais affiché
    segments = stamped((1.0, show()), preload, (3.0, show(GLYPH[::-1])))
    load = TrackLoad(DecodeBudget(1 << 30), 0)
    seen: list[tuple[int, int]] = []
    real = pgs_mod._snapshot

    def spy(epoch, pixels, warnings, index):
        seen.append((load.durable, load.temporary))
        return real(epoch, pixels, warnings, index)

    pgs_mod_snapshot = pytest.MonkeyPatch()
    pgs_mod_snapshot.setattr(pgs_mod, "_snapshot", spy)
    try:
        track = track_from_segments(segments, on_kept=load.grow, on_temporary=load.grow_temporary,
                                    on_settle=load.settle)
    finally:
        pgs_mod_snapshot.undo()
    one = len(rle([list(row) for row in rows]))
    assert seen[1][1] >= one + 128 and load.floor == load.durable == _expected_pgs(track) and load.temporary == 0


def test_an_invalid_fragment_is_dropped_before_its_debit_is_given_back(monkeypatch) -> None:
    made: list[weakref.ref] = []
    real = pgs_mod._Fragment

    def tracked(*args, **kwargs):
        found = real(*args, **kwargs)
        made.append(weakref.ref(found))
        return found

    monkeypatch.setattr(pgs_mod, "_Fragment", tracked)
    data = rle([[1] * 200 for _ in range(20)])
    broken = [pcs([(0, 0, False, 100, 900)]), wds([(0, 100, 900, 200, 20)]), pds([(1, 235, 128, 128, 255)]),
              *ods_raw(0, 200, 20, data, parts=2, length_delta=5), end()]  # longueur annoncée trop grande
    alive: list[bool] = []

    def held(size: int) -> None:
        if size < 0:
            alive.extend(ref() is not None for ref in made)

    track = track_from_segments(stamped((1.0, broken), (2.0, clear())), on_temporary=held)
    assert made and alive and not any(alive)
    assert any("incohérente" in warning for warning in track.warnings)


def test_a_failed_sup_reading_leaves_its_buffer_to_the_owner(tmp_path) -> None:
    path = tmp_path / "film.sup"
    path.write_bytes(sup(*SETS) + b"PG" + bytes(4))  # fin incohérente
    temporary: list[int] = []
    with pytest.raises(PgsReadError):
        read_pgs(path, on_temporary=temporary.append)
    assert temporary == [path.stat().st_size]  # rendu par le propriétaire après détachement de l'erreur
    store = SubtitleTrackStore(1 << 30)
    with pytest.raises(PgsReadError):
        store.get(TrackRequest("sup", lambda load: read_pgs(path, on_kept=load.grow,
                                                            on_temporary=load.grow_temporary,
                                                            on_settle=load.settle, budget=load.budget)))
    assert store.used == 0


def test_a_compressed_block_is_admitted_before_being_decompressed(tmp_path) -> None:
    unknown = (bytes([0x99]) + (60_000).to_bytes(2, "big") + bytes(60_000)) * 32  # ≈ 2 Mio de zéros
    path = tmp_path / "zlib.mkv"
    pgs_mkv(path, [(1000, None, zlib.compress(unknown + b"".join(show()))), (3000, None, zlib.compress(
        b"".join(clear())))], encoding=pgs_compression(0))

    def read(load):
        return read_pgs(path, on_kept=load.grow, on_temporary=load.grow_temporary, on_settle=load.settle,
                        budget=load.budget)

    tracemalloc.start()
    try:
        with pytest.raises(StoreRefused):  # borne de sortie (16 Mio) au-delà du plafond : rien décompressé
            SubtitleTrackStore(8 * MIB).get(TrackRequest("serré", read))
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < len(unknown) // 2
    store = SubtitleTrackStore(64 * MIB)
    assert len(store.get(TrackRequest("large", read)).states) == 1
    assert store.used == sum(size for size, _pins in store.cached().values())


def _laced(reader):
    """Chaque bloc du lecteur livré en deux frames lacées (même charge)."""
    real = reader.blocks

    def blocks(**kwargs):
        for block in real(**kwargs):
            yield replace(block, lace_index=0, lace_count=2)
            yield replace(block, lace_index=1, lace_count=2)

    return blocks


def test_each_laced_frame_reserves_its_decoding_before_decompression(tmp_path, monkeypatch) -> None:
    from core.matroska import content_encoding

    calls: list[int] = []
    balance: list[int] = []
    real_inflate = content_encoding._inflate

    def inflate(data, what):
        if what == "frame":  # la CodecPrivate n'est pas une frame
            calls.append(sum(balance))  # débit en place au moment de la décompression
        return real_inflate(data, what)

    monkeypatch.setattr(content_encoding, "_inflate", inflate)
    pgs_path = tmp_path / "pgs.mkv"
    pgs_mkv(pgs_path, [(1000, None, zlib.compress(b"".join(show())))], encoding=pgs_compression(0))
    reader = MatroskaReader(pgs_path)
    monkeypatch.setattr(reader, "blocks", _laced(reader))
    pgs_mod.track_from_reader(reader, reader.tracks()[0], on_temporary=balance.append)
    assert len(calls) == 2 and all(value >= 16 * MIB for value in calls) and sum(balance) == 0
    # VobSub : la charge de la première frame est gardée ; la seconde ne tient plus, refusée avant décompression.
    vob_path = tmp_path / "vob.mkv"  # frames seules compressées (CodecPrivate absente)
    pgs_mkv(vob_path, [(1000, 2000, zlib.compress(bytes(6 * MIB)))], codec="S_VOBSUB", encoding=pgs_compression(0))
    calls.clear()
    reader = MatroskaReader(vob_path)
    monkeypatch.setattr(reader, "blocks", _laced(reader))
    store = SubtitleTrackStore(20 * MIB)

    def read(load):
        return vobsub_mod.track_from_reader(reader, reader.tracks()[0], on_kept=load.grow,
                                            on_temporary=load.grow_temporary, on_settle=load.settle)

    with pytest.raises(StoreRefused):
        store.get(TrackRequest("lacé", read))
    assert len(calls) == 1 and store.used == 0


def _streamed_reader(tmp_path: Path, data: bytes):
    return open_stream_reader(io.BytesIO(data), tmp_path / "header.mkv")


def _traced_read(reader, monkeypatch=None) -> tuple[int, int]:
    """(pointe des allocations, plus fort débit temporaire) d'une lecture PGS ; avec ``monkeypatch`` : écart le plus
    grand entre allocations vivantes et débit relevés au même instant, à chaque découpage (rendu en premier, 0)."""
    balance: list[int] = []
    gaps: list[int] = []
    if monkeypatch is not None:
        real_feed = pgs_mod._SegmentStream.feed

        def feed(self, time_ns, duration_ns, payload):
            gaps.append(tracemalloc.get_traced_memory()[0] - sum(balance))
            yield from real_feed(self, time_ns, duration_ns, payload)

        monkeypatch.setattr(pgs_mod._SegmentStream, "feed", feed)
    tracemalloc.start()
    try:
        pgs_mod.track_from_reader(reader, reader.tracks()[0], on_temporary=balance.append)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    if monkeypatch is not None:
        return max(gaps), 0
    return peak, max(itertools.accumulate(balance))


def test_reader_copies_of_a_streamed_block_group_are_covered(tmp_path, monkeypatch) -> None:
    unknown = (bytes([0x99]) + (60_000).to_bytes(2, "big") + bytes(60_000)) * 64  # ≈ 4 Mio, sans compression
    path = tmp_path / "pgs.mkv"
    pgs_mkv(path, [(1000, None, unknown + b"".join(show())), (3000, None, b"".join(clear()))])
    peak, reserved = _traced_read(_streamed_reader(tmp_path, path.read_bytes()))
    assert peak <= reserved + 512 * 1024
    gap, _ = _traced_read(_streamed_reader(tmp_path, path.read_bytes()), monkeypatch)
    assert gap <= 512 * 1024  # au même instant : allocations vivantes couvertes par le débit


def test_reader_copies_of_a_laced_simple_block_are_covered(tmp_path, monkeypatch) -> None:
    frame = (bytes([0x99]) + (60_000).to_bytes(2, "big") + bytes(60_000)) * 32  # ≈ 2 Mio par frame
    block = bytes([0x81, 0, 0, 0x84, 1]) + frame + frame  # piste 1, image clé, laçage fixe, deux frames
    track = _uint(0xD7, 1) + _uint(0x73C5, 1) + _uint(0x83, 0x11) + _el(0x86, b"S_HDMV/PGS")
    cluster = _el(0x1F43B675, _uint(0xE7, 0) + _el(0xA3, block))
    info = _el(0x1549A966, _uint(0x2AD7B1, 1_000_000))
    ebml = _el(0x1A45DFA3, _el(0x4282, b"matroska") + _uint(0x4287, 4) + _uint(0x4285, 2))
    data = ebml + _el(0x18538067, info + _el(0x1654AE6B, _el(0xAE, track)) + cluster)
    peak, reserved = _traced_read(_streamed_reader(tmp_path, data))
    assert peak <= reserved + 512 * 1024
    gap, _ = _traced_read(_streamed_reader(tmp_path, data), monkeypatch)
    assert gap <= 512 * 1024


def test_a_block_group_annex_is_admitted_before_being_read(tmp_path, monkeypatch) -> None:
    path = tmp_path / "annexe.mkv"
    pgs_mkv(path, [(1000, None, b"".join(show()))])
    data = path.read_bytes()
    group = data.index(b"\xa0\x01")  # BlockGroup (taille sur 8 octets)
    size = int.from_bytes(data[group + 1:group + 9], "big") & ((1 << 56) - 1)
    annex = _el(0x75A1, bytes(12 * MIB))  # BlockAdditions volumineux
    segment = data.index(b"\x18\x53\x80\x67")
    cluster = data.index(b"\x1f\x43\xb6\x75")
    grow = len(annex)

    def resized(at: int, raw: bytes) -> bytes:
        return (((int.from_bytes(raw, "big") & ((1 << 56) - 1)) + grow) | (1 << 56)).to_bytes(8, "big")

    end = group + 9 + size
    data = (data[:segment + 4] + resized(segment, data[segment + 4:segment + 12]) + data[segment + 12:cluster + 4]
            + resized(cluster, data[cluster + 4:cluster + 12]) + data[cluster + 12:group + 1]
            + resized(group, data[group + 1:group + 9]) + data[group + 9:end] + annex + data[end:])
    path.write_bytes(data)
    reader = MatroskaReader(path)

    def read(load):
        return pgs_mod.track_from_reader(reader, reader.tracks()[0], on_kept=load.grow,
                                         on_temporary=load.grow_temporary, on_settle=load.settle)

    with pytest.raises(StoreRefused):  # 4 × 12 Mio réservés avant la copie de l'annexe : au-delà de 16 Mio
        SubtitleTrackStore(16 * MIB).get(TrackRequest("annexe", read))
    assert len(SubtitleTrackStore(128 * MIB).get(TrackRequest("annexe", read)).states) == 1



def test_a_compressed_codec_private_is_admitted_before_being_decompressed(tmp_path, monkeypatch) -> None:
    from core.matroska import content_encoding

    calls: list[str] = []
    real_inflate = content_encoding._inflate
    monkeypatch.setattr(content_encoding, "_inflate", lambda data, what: calls.append(what) or real_inflate(data, what))
    path = tmp_path / "vob.mkv"
    vobsub_mkv(path, [(1000, None, shown())], zlib_frames=True)  # CodecPrivate et frames compressées
    reader = MatroskaReader(path)

    def read(load):
        return vobsub_mod.track_from_reader(reader, reader.tracks()[0], on_kept=load.grow,
                                            on_temporary=load.grow_temporary, on_settle=load.settle)

    with pytest.raises(StoreRefused):  # borne de la CodecPrivate (16 Mio) au-delà du plafond : rien décompressé
        SubtitleTrackStore(8 * MIB).get(TrackRequest("serré", read))
    assert calls == []
    track = SubtitleTrackStore(128 * MIB).get(TrackRequest("large", read))  # 16 Mio + 4 copies d'analyse
    assert track.params.palette is not None and len(track.states) == 1


def test_native_read_buffers_are_reserved_for_the_whole_reading(tmp_path) -> None:
    path = tmp_path / "pgs.mkv"
    pgs_mkv(path, [(1000, None, b"".join(show())), (3000, None, b"".join(clear()))])
    data = path.read_bytes()
    segment = data.index(b"\x18\x53\x80\x67")
    filler = _el(0xEC, bytes(9 * MIB))  # Void avant les Clusters : fichier plus grand que la fenêtre
    size = (int.from_bytes(data[segment + 4:segment + 12], "big") & ((1 << 56) - 1)) + len(filler)
    body_start = segment + 12
    path.write_bytes(data[:segment + 4] + (size | (1 << 56)).to_bytes(8, "big") + filler + data[body_start:])

    def read(load):
        return read_pgs(path, on_kept=load.grow, on_temporary=load.grow_temporary, on_settle=load.settle,
                        budget=load.budget)

    with pytest.raises(StoreRefused):  # trois fenêtres de 8 Mio avant tout bloc : au-delà de 16 Mio
        SubtitleTrackStore(16 * MIB).get(TrackRequest("fenêtres", read))
    store = SubtitleTrackStore(64 * MIB)
    assert len(store.get(TrackRequest("fenêtres", read)).states) == 1
    assert store.used == sum(size for size, _pins in store.cached().values())


@pytest.mark.parametrize("windowed", [True, False])
def test_annexes_of_a_block_group_are_not_kept_once_the_next_block_arrives(tmp_path, monkeypatch, windowed) -> None:
    from core.matroska import reader as reader_mod

    path = tmp_path / "annexe.mkv"
    pgs_mkv(path, [(1000, None, b"".join(show()))])
    data = path.read_bytes()
    group = data.index(b"\xa0\x01")
    size = int.from_bytes(data[group + 1:group + 9], "big") & ((1 << 56) - 1)
    annex_len = 3 * MIB
    annex = _el(0x75A1, bytes(annex_len))
    simple = _el(0x1F43B675, _uint(0xE7, 3000) + _el(0xA3, bytes([0x81, 0, 0, 0x80]) + b"".join(clear())))
    segment = data.index(b"\x18\x53\x80\x67")
    cluster = data.index(b"\x1f\x43\xb6\x75")

    def grown(raw: bytes, extra: int) -> bytes:
        return (((int.from_bytes(raw, "big") & ((1 << 56) - 1)) + extra) | (1 << 56)).to_bytes(8, "big")

    end = group + 9 + size
    data = (data[:segment + 4] + grown(data[segment + 4:segment + 12], len(annex) + len(simple))
            + data[segment + 12:cluster + 4] + grown(data[cluster + 4:cluster + 12], len(annex))
            + data[cluster + 12:group + 1] + grown(data[group + 1:group + 9], len(annex)) + data[group + 9:end]
            + annex + data[end:] + simple)
    path.write_bytes(data)
    if not windowed:  # parcours séquentiel de repli
        def refused(*_args, **_kwargs):
            raise OSError("parcours par fenêtres écarté")

        monkeypatch.setattr(reader_mod._WindowedInput, "__init__", refused)
    reader = MatroskaReader(path)
    alive: list[bool] = []
    real_feed = pgs_mod._SegmentStream.feed

    def feed(self, time_ns, duration_ns, payload):
        if time_ns == 3 * S:  # SimpleBlock livré : la copie de l'annexe du groupe précédent ne vit plus
            gc.collect()
            traces = tracemalloc.take_snapshot().traces
            alive.append(any(annex_len <= trace.size <= annex_len + 64 for trace in traces))
        yield from real_feed(self, time_ns, duration_ns, payload)

    monkeypatch.setattr(pgs_mod._SegmentStream, "feed", feed)
    tracemalloc.start()
    try:
        pgs_mod.track_from_reader(reader, reader.tracks()[0])
    finally:
        tracemalloc.stop()
    assert alive == [False]


@pytest.mark.parametrize("windowed", [True, False])
def test_children_of_a_block_group_are_walked_without_being_listed(tmp_path, monkeypatch, windowed) -> None:
    from core.matroska import reader as reader_mod

    voids = b"\xec\x80" * 200_000  # 200 000 éléments Void vides : 400 Ko encodés
    group = _el(0xA0, _el(0xA1, bytes([0x81, 0, 0, 0]) + b"".join(show())) + voids)
    track = _uint(0xD7, 1) + _uint(0x73C5, 1) + _uint(0x83, 0x11) + _el(0x86, b"S_HDMV/PGS")
    clusters = _el(0x1F43B675, _uint(0xE7, 1000) + group) + _el(0x1F43B675, _uint(0xE7, 3000) + _el(
        0xA3, bytes([0x81, 0, 0, 0x80]) + b"".join(clear())))
    info = _el(0x1549A966, _uint(0x2AD7B1, 1_000_000))
    ebml = _el(0x1A45DFA3, _el(0x4282, b"matroska") + _uint(0x4287, 4) + _uint(0x4285, 2))
    path = tmp_path / "vides.mkv"
    path.write_bytes(ebml + _el(0x18538067, info + _el(0x1654AE6B, _el(0xAE, track)) + clusters))
    if not windowed:
        def refused(*_args, **_kwargs):
            raise OSError("parcours par fenêtres écarté")

        monkeypatch.setattr(reader_mod._WindowedInput, "__init__", refused)
    reader = MatroskaReader(path)
    tracemalloc.start()
    try:
        track_read = pgs_mod.track_from_reader(reader, reader.tracks()[0])
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(track_read.states) == 1 and peak < 4 * MIB  # aucune liste des 200 000 enfants



def _pgs_file(path: Path, clusters: bytes, extra_tracks: bytes = b"") -> Path:
    track = _el(0xAE, _uint(0xD7, 1) + _uint(0x73C5, 1) + _uint(0x83, 0x11) + _el(0x86, b"S_HDMV/PGS"))
    info = _el(0x1549A966, _uint(0x2AD7B1, 1_000_000))
    ebml = _el(0x1A45DFA3, _el(0x4282, b"matroska") + _uint(0x4287, 4) + _uint(0x4285, 2))
    path.write_bytes(ebml + _el(0x18538067, info + _el(0x1654AE6B, track + extra_tracks) + clusters))
    return path


def _sequential(monkeypatch) -> None:
    from core.matroska import reader as reader_mod

    def refused(*_args, **_kwargs):
        raise OSError("parcours par fenêtres écarté")

    monkeypatch.setattr(reader_mod._WindowedInput, "__init__", refused)


def test_a_large_simple_block_is_dropped_before_the_next_block_group(tmp_path, monkeypatch) -> None:
    big = (bytes([0x99]) + (60_000).to_bytes(2, "big") + bytes(60_000)) * 50 + b"".join(show())  # ≈ 3 Mio
    clusters = (_el(0x1F43B675, _uint(0xE7, 1000) + _el(0xA3, bytes([0x81, 0, 0, 0x80]) + big))
                + b"".join(_el(0x1F43B675, _uint(0xE7, 3000 + 1000 * rank) + _el(0xA0, _el(
                    0xA1, bytes([0x81, 0, 0, 0]) + b"".join(clear())))) for rank in range(3)))
    reader = MatroskaReader(_pgs_file(tmp_path / "simple.mkv", clusters))
    _sequential(monkeypatch)
    alive: list[bool] = []
    real_feed = pgs_mod._SegmentStream.feed

    def feed(self, time_ns, duration_ns, payload):
        if time_ns >= 3 * S:
            alive.append(any(len(big) <= trace.size <= len(big) + 64 for trace in tracemalloc.take_snapshot().traces))
        yield from real_feed(self, time_ns, duration_ns, payload)

    monkeypatch.setattr(pgs_mod._SegmentStream, "feed", feed)
    tracemalloc.start()
    try:
        pgs_mod.track_from_reader(reader, reader.tracks()[0])
    finally:
        tracemalloc.stop()
    assert alive == [False, False, False]


@pytest.mark.parametrize("route", ["fenêtres", "séquentiel", "flux"])
def test_reference_blocks_are_walked_without_being_kept(tmp_path, monkeypatch, route) -> None:
    references = b"\xfb\x81\x01" * 100_000  # 100 000 ReferenceBlock : 300 Ko encodés
    group = _el(0xA0, _el(0xA1, bytes([0x81, 0, 0, 0]) + b"".join(show())) + references + _uint(0x9B, 2000))
    clusters = _el(0x1F43B675, _uint(0xE7, 1000) + group)
    path = _pgs_file(tmp_path / "references.mkv", clusters)
    if route == "séquentiel":
        _sequential(monkeypatch)
    reader = _streamed_reader(tmp_path, path.read_bytes()) if route == "flux" else MatroskaReader(path)
    data = path.read_bytes() if route == "flux" else b""
    tracemalloc.start()
    try:
        track = pgs_mod.track_from_reader(reader, reader.tracks()[0])
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(track.states) == 1 and track.states[0].end_ns == 3 * S  # durée lue
    assert peak < 3 * MIB + len(data)  # aucune collection de 100 000 références


def test_a_long_codec_private_line_is_parsed_within_its_reservation(tmp_path) -> None:
    from core.matroska.content_encoding import track_encodings

    path = tmp_path / "vob.mkv"
    private = b"   # " + b"x" * (15 * MIB) + b"   \n" + PRIVATE  # une très longue ligne, puis les paramètres
    vobsub_mkv(path, [(1000, None, shown())], private=private, zlib_frames=True)
    track = MatroskaReader(path).tracks()[0]
    encodings = track_encodings(track)
    balance: list[int] = []
    warnings: list[str] = []
    tracemalloc.start()
    try:
        params = vobsub_mod._private_params(encodings, track.codec_private, warnings, balance.append)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert params.palette is not None and sum(balance) == 0
    assert peak <= max(itertools.accumulate(balance))  # réserve tenue pendant toute l'analyse


def test_a_large_codec_private_of_another_track_is_admitted_before_being_read(tmp_path, probe) -> None:
    other = _el(0xAE, _uint(0xD7, 2) + _uint(0x73C5, 2) + _uint(0x83, 0x11) + _el(0x86, b"S_TEXT/UTF8")
                + _el(0x63A2, bytes(4 * MIB)))
    clusters = _el(0x1F43B675, _uint(0xE7, 1000) + _el(0xA0, _el(0xA1, bytes([0x81, 0, 0, 0]) + b"".join(show()))))
    path = _pgs_file(tmp_path / "autre.mkv", clusters, other)
    probe["payload"] = {"format": {"start_time": "0.000000", "format_name": "matroska,webm"},
                        "streams": [{"index": 0, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"},
                                    {"index": 1, "codec_type": "subtitle", "codec_name": "subrip"}]}
    with pytest.raises(StoreRefused, match="métadonnées"):  # 2 × 4 × 4 Mio avant la lecture des pistes
        bitmap_request(path, store=SubtitleTrackStore(16 * MIB))
    store = SubtitleTrackStore(128 * MIB)
    assert len(load_bitmap_track(path, store=store).track.states) == 1 and store.used == sum(
        size for size, _pins in store.cached().values())


@pytest.mark.parametrize("codec", ["hdmv_pgs_subtitle", "dvd_subtitle"])
def test_reader_buffers_are_given_back_before_the_states_are_built(tmp_path, monkeypatch, codec) -> None:
    path = tmp_path / "piste.mkv"
    if codec == "hdmv_pgs_subtitle":
        pgs_mkv(path, [(1000, None, b"".join(show())), (3000, None, b"".join(clear()))])
        module = pgs_mod
    else:
        vobsub_mkv(path, [(1000, None, shown())])
        module = vobsub_mod
    load = TrackLoad(DecodeBudget(1 << 30), 0)
    seen: list[int] = []
    real = module.screen_states

    def spy(*args, **kwargs):
        seen.append(load.temporary)
        return real(*args, **kwargs)

    monkeypatch.setattr(module, "screen_states", spy)
    read = pgs_mod.read_pgs if codec == "hdmv_pgs_subtitle" else vobsub_mod.read_vobsub
    read(path, on_kept=load.grow, on_temporary=load.grow_temporary, on_settle=load.settle)
    metadata = 4 * MatroskaReader(path).tracks_bytes()
    assert seen == [metadata] and load.temporary == 0  # fenêtres rendues, métadonnées encore tenues par le lecteur



def test_a_second_requester_joins_a_reading_in_flight_without_reading_metadata(tmp_path, probe, monkeypatch) -> None:
    path = pgs_mkv_path(tmp_path)
    store = SubtitleTrackStore(1 * MIB)
    started, release = threading.Event(), threading.Event()
    real = sources_mod._read
    calls: list[int] = []

    def slow(*args, **kwargs):
        calls.append(1)
        started.set()
        release.wait(5)
        return real(*args, **kwargs)

    monkeypatch.setattr(sources_mod, "_read", slow)
    results: list[object] = []

    def ask() -> None:
        try:
            results.append(load_bitmap_track(path, store=store))
        except BaseException as exc:
            results.append(exc)

    first = threading.Thread(target=ask)
    first.start()
    assert started.wait(5)
    store.get(TrackRequest("x", lambda load: (load.grow(store.limit - 100), "x")[1]), pin=True)  # 100 octets libres
    second = threading.Thread(target=ask)
    second.start()
    key = source_key(path, 0, "ffmpeg")
    deadline = time.monotonic() + 5
    while not (key in store._loads and store._loads[key].requesters == 2):
        assert time.monotonic() < deadline and not results, results
        time.sleep(0.01)
    store.unpin("x")
    release.set()
    for thread in (first, second):
        thread.join(5)
    assert len(results) == 2 and results[0] is results[1] and calls == [1]


def test_measuring_the_track_metadata_is_cancellable(tmp_path) -> None:
    track = _el(0xAE, _uint(0xD7, 1) + _uint(0x73C5, 1) + _uint(0x83, 0x11) + _el(0x86, b"S_HDMV/PGS"))
    clusters = b"".join(_el(0x1F43B675, _uint(0xE7, 1000 * rank)) for rank in range(1, 4))
    info = _el(0x1549A966, _uint(0x2AD7B1, 1_000_000))
    ebml = _el(0x1A45DFA3, _el(0x4282, b"matroska") + _uint(0x4287, 4) + _uint(0x4285, 2))
    path = tmp_path / "pistes_en_fin.mkv"  # sans SeekHead, Tracks après les Clusters : parcours des Clusters
    path.write_bytes(ebml + _el(0x18538067, info + clusters + _el(0x1654AE6B, track)))
    assert sources_mod._metadata_bytes(path, None) > 0
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(SubtitleSyncError, match="annulée"):
        sources_mod._metadata_bytes(path, cancel)


def test_image_signatures_are_computed_once_and_counted_by_the_store(tmp_path, probe, monkeypatch) -> None:
    """Empreintes (lot B9) : une par clé d'image, gardées par le magasin à côté de la piste, octets comptés ;
    annulation entre deux images ; piste lue hors du magasin : calculées sans lui."""
    from core.subtitles.sources import SIGNATURE_BYTES, bitmap_signatures

    path = tmp_path / "film.sup"
    path.write_bytes(sup(*SETS, (9.0, show()), (11.0, clear())))  # deux fois la même image
    store = SubtitleTrackStore(64 * MIB)
    bitmap = load_bitmap_track(path, store=store)
    computed = []
    original = pgs_mod.state_signature
    monkeypatch.setattr(pgs_mod, "state_signature", lambda state, **kwargs: computed.append(state.key)
                        or original(state, **kwargs))
    signatures = bitmap_signatures(bitmap, store=store)
    keys = {state.key for state in bitmap.track.states if state.key}
    assert set(signatures) == keys and len(computed) == len(keys) == 2
    assert all(signature is not None and signature.lines for signature in signatures.values())
    assert bitmap_signatures(bitmap, store=store) is signatures and len(computed) == 2  # gardées
    assert store.cached()[(bitmap.key, "signatures", sources_mod.SIGNATURES_VERSION)][0] == 2 * SIGNATURE_BYTES
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(SubtitleSyncError, match="annulée"):
        bitmap_signatures(replace(bitmap, key="autre"), store=store, cancel_event=cancelled)
    alone = read_bitmap_track(path)
    assert alone.key is None and set(bitmap_signatures(alone)) == keys
