"""Départ d'un Matroska retiré par l'assemblage natif (remux et encodage) : règle de FFmpeg, aucun processus pour un
départ nul."""
from __future__ import annotations

from pathlib import Path

import pytest

from core.matroska.ebml import ascii_element, element, uint_element
from core.matroska.ids import (
    CLUSTER_ID, CODEC_ID_ID, EBML_HEADER_ID, SEGMENT_ID, SIMPLE_BLOCK_ID, TIMESTAMP_ID, TRACKS_ID, TRACK_ENTRY_ID,
    TRACK_NUMBER_ID, TRACK_TYPE_ID, TRACK_UID_ID,
)
from core.workflows import remux_backend
from core.workflows.common import audio_timestamps
from core.workflows.common.audio_timestamps import matroska_input_origin
from core.workflows.encode.models import AudioTrackSettings, EncodeConfig, VideoEncodeSettings
from core.workflows.encode.runtime.native_mux import NativeVideoArtifactRef, build_encode_assembly_plan
from core.workflows.remux_backend import remux_assembly_plan, with_native_origins
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry

_TRACKS = ((1, 1, "V_MPEGH/ISO/HEVC"), (2, 2, "A_AC3"))


def _mkv(path: Path, cluster_ms: int, tracks: tuple[tuple[int, int, str], ...] = _TRACKS) -> Path:
    """Matroska minimal : un Cluster à ``cluster_ms``, un bloc par piste à son début."""
    entries = b"".join(element(TRACK_ENTRY_ID, uint_element(TRACK_NUMBER_ID, number) + uint_element(TRACK_UID_ID, number)
                               + uint_element(TRACK_TYPE_ID, kind) + ascii_element(CODEC_ID_ID, codec))
                       for number, kind, codec in tracks)
    blocks = b"".join(element(SIMPLE_BLOCK_ID, bytes([0x80 | number]) + b"\x00\x00\x80" + bytes(8))
                      for number, _kind, _codec in tracks)
    path.write_bytes(element(EBML_HEADER_ID, b"") + SEGMENT_ID + b"\xff" + element(TRACKS_ID, entries)
                     + element(CLUSTER_ID, uint_element(TIMESTAMP_ID, cluster_ms) + blocks))
    return path


def test_a_matroska_starting_at_zero_needs_no_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _mkv(tmp_path / "zero.mkv", 0)
    monkeypatch.setattr(audio_timestamps, "probe_timestamp_payload",
                        lambda *_args, **_kwargs: pytest.fail("FFprobe lancé pour un départ nul"))
    assert matroska_input_origin(source, "ffprobe") == 0.0


def test_a_matroska_starting_late_takes_the_ffmpeg_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Départ tardif : origine exacte de FFmpeg (FFprobe), pré-roll d'un CodecDelay exclu."""
    source = _mkv(tmp_path / "late.mkv", 1500)
    probed: list[Path] = []

    def probe(path: Path, _ffprobe: str, **_kwargs: object) -> dict[str, object]:
        probed.append(path)
        return {"format": {"start_time": "1.480000"}, "streams": []}

    monkeypatch.setattr(audio_timestamps, "probe_timestamp_payload", probe)
    assert matroska_input_origin(source, "ffprobe") == pytest.approx(1.48)
    assert probed == [source]


def _remux_tracks() -> list[TrackEntry]:
    return [TrackEntry(0, "video", "HEVC", "", "und", ""), TrackEntry(1, "audio", "AC3", "", "und", "")]


def test_only_participating_matroska_sources_get_their_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    late = tmp_path / "late.mkv"
    unused = tmp_path / "unused.mkv"
    asked: list[Path] = []
    monkeypatch.setattr(remux_backend, "matroska_input_origin",
                        lambda path, _ffprobe, **_kwargs: asked.append(Path(path)) or 1.5)
    config = RemuxConfig(
        sources=[SourceInput(late, 0, _remux_tracks()), SourceInput(tmp_path / "film.mp4", 1, _remux_tracks()),
                 SourceInput(unused, 2, _remux_tracks())],
        output=tmp_path / "out.mkv", track_order=[(0, 0), (1, 1)], keep_chapters=False,
    )
    sources = with_native_origins(config, "ffprobe").sources
    assert [source.native_origin_s for source in sources] == [1.5, 0.0, 0.0]
    assert asked == [late]


def test_remux_plan_removes_the_origin_from_routes_and_chapters(tmp_path: Path) -> None:
    source = SourceInput(_mkv(tmp_path / "late.mkv", 1500), 0, [*_remux_tracks()], has_chapters=True,
                         timeline_shift_ms=100, native_origin_s=1.5)
    source.tracks[1].time_shift_ms = 50
    plan = remux_assembly_plan(RemuxConfig(sources=[source], output=tmp_path / "out.mkv",
                                           track_order=[(0, 0), (0, 1)], keep_chapters=True))
    assert [track.time_shift_ms for track in plan.ordered_tracks] == [100 - 1500, 50 + 100 - 1500]
    assert plan.chapter_shift_ms == 100 - 1500


def test_encode_plan_removes_the_origin_from_direct_routes_only(tmp_path: Path) -> None:
    """Vidéo et audio copiés lus dans la source : départ retiré ; vidéo réencodée et audio matérialisé (déjà recalés
    par FFmpeg) : inchangés."""
    source = _mkv(tmp_path / "late.mkv", 1500)
    encoded = _mkv(tmp_path / "encoded.mkv", 0, ((1, 1, "V_MPEGH/ISO/HEVC"),))
    materialized = _mkv(tmp_path / "audio.mka", 0, ((1, 2, "A_AAC"),))
    config = EncodeConfig(
        source, tmp_path / "out.mkv", video=VideoEncodeSettings(codec="copy"),
        audio_tracks=[AudioTrackSettings(1, codec="copy"), AudioTrackSettings(1, codec="aac")],
        copy_subtitles=False, keep_chapters=True,
    )
    plan = build_encode_assembly_plan(
        config,
        video_artifacts=[NativeVideoArtifactRef(source), NativeVideoArtifactRef(encoded, reencoded=True)],
        materialized_audio={1: materialized}, resolved_subtitles=[], source_origins={source: 1.5},
    )
    assert [track.time_shift_ms for track in plan.ordered_tracks] == [-1500, 0, -1500, 0]
    assert plan.chapter_shift_ms == -1500
