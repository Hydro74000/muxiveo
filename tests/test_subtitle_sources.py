"""Pistes image de tout conteneur : ``.sup`` et Matroska natifs, producteur FFmpeg sinon, magasin du processus."""
from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path

import pytest

from core.matroska.stream_source import open_stream_reader
from core.subtitles import pgs as pgs_mod
from core.subtitles import sources as sources_mod
from core.subtitles import vobsub as vobsub_mod
from core.subtitles.budget import DecodeBudget
from core.subtitles.cues import MissingStreamError, SubtitleSyncError
from core.subtitles.pgs import track_from_segments
from core.subtitles.sources import (
    bitmap_request,
    load_bitmap_pair,
    load_bitmap_track,
    read_bitmap_track,
    source_files,
    source_key,
)
from core.subtitles.store import StoreRefused, SubtitleTrackStore
from core.subtitles.vobsub import track_from_blocks as vobsub_from_blocks
from core.workflows.common import native_stream_inputs
from tests.test_subtitles_pgs import GLYPH, clear, show, stamped, sup
from tests.test_subtitles_pgs import _mkv as pgs_mkv
from tests.test_subtitles_vobsub import PRIVATE, shown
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
    with pytest.raises(SubtitleSyncError, match="ni PGS ni VobSub"):
        read_bitmap_track(path)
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


def test_statistics_give_a_lower_bound_estimate(tmp_path, probe) -> None:
    path = tmp_path / "pgs.mkv"
    pgs_mkv(path, _pgs_blocks())
    probe["payload"] = _payload(tags={"language": "fre", "NUMBER_OF_BYTES-eng": "4096"})
    request = bitmap_request(path)
    assert (request.estimate, request.at_least) == (4096, True)
    probe["payload"] = _payload()
    assert (bitmap_request(path).estimate, bitmap_request(path).at_least) == (0, False)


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
    key = source_key(path, 0)
    assert first.key == key and read_bitmap_track(path).key is None
    size, pins = store.cached()[key]
    assert pins == 1 and store.used == size > 0
    store.unpin(key)
    assert store.cached()[key] == (size, 0)


def test_pair_announced_too_large_is_refused_before_any_reading(tmp_path, probe, monkeypatch) -> None:
    ref, target = tmp_path / "ref.mkv", tmp_path / "target.mkv"
    pgs_mkv(ref, _pgs_blocks())
    pgs_mkv(target, _pgs_blocks())
    probe["payload"] = _payload(tags={"NUMBER_OF_BYTES": str(300 * MIB)})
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
