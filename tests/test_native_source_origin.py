"""Départ d'un Matroska retiré par l'assemblage natif (remux et encodage) : règle de FFmpeg, aucun processus pour un
départ nul."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from core.inspector import ChapterEntry
from core.matroska import reader as matroska_reader
from core.matroska.assembly import _Route
from core.matroska.chapter_tracks import remap_chapter_tracks
from core.matroska.ebml import ascii_element, element, uint_element
from core.matroska.ids import (
    CLUSTER_ID, CODEC_ID_ID, EBML_HEADER_ID, INFO_ID, SEGMENT_ID, SIMPLE_BLOCK_ID, TIMESTAMP_ID, TIMESTAMP_SCALE_ID,
    TRACKS_ID, TRACK_ENTRY_ID, TRACK_NUMBER_ID, TRACK_TYPE_ID, TRACK_UID_ID,
)
from core.matroska.reader import MatroskaBlock, payload_children
from core.workflows import remux_backend
from core.workflows.common import audio_timestamps
from core.workflows.common.audio_timestamps import MatroskaInputOrigin, matroska_input_origin
from core.workflows.encode.models import AudioTrackSettings, EncodeConfig, VideoEncodeSettings
from core.workflows.encode.runtime.native_mux import NativeVideoArtifactRef, build_encode_assembly_plan
from core.workflows.remux_backend import remux_assembly_plan, with_native_lead, with_native_origins
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry

_TRACKS = ((1, 1, "V_MPEGH/ISO/HEVC", 0), (2, 2, "A_AC3", 0))
_UNKNOWN = b"\x01\xff\xff\xff\xff\xff\xff\xff"


def _block(number: int, relative_ms: int) -> bytes:
    return element(SIMPLE_BLOCK_ID, bytes([0x80 | number]) + relative_ms.to_bytes(2, "big", signed=True)
                   + b"\x80" + bytes(8))


def _mkv(path: Path, cluster_ms: int, tracks: tuple[tuple[int, int, str, int], ...] = _TRACKS, *,
         unknown_cluster: bool = False, repeat: int = 1) -> Path:
    """Matroska minimal : un Cluster à ``cluster_ms``, un bloc par piste (instant relatif donné), ``repeat`` fois."""
    entries = b"".join(element(TRACK_ENTRY_ID, uint_element(TRACK_NUMBER_ID, number) + uint_element(TRACK_UID_ID, number)
                               + uint_element(TRACK_TYPE_ID, kind) + ascii_element(CODEC_ID_ID, codec))
                       for number, kind, codec, _relative in tracks)
    blocks = b"".join(_block(number, relative) for number, _kind, _codec, relative in tracks) * repeat
    body = uint_element(TIMESTAMP_ID, cluster_ms) + blocks
    cluster = CLUSTER_ID + _UNKNOWN + body if unknown_cluster else element(CLUSTER_ID, body)
    path.write_bytes(element(EBML_HEADER_ID, b"") + SEGMENT_ID + b"\xff"
                     + element(INFO_ID, uint_element(TIMESTAMP_SCALE_ID, 1_000_000)) + element(TRACKS_ID, entries)
                     + cluster)
    return path


def _probe(start: str, probed: list[Path] | None = None):
    def probe(path: Path, _ffprobe: str, **_kwargs: object) -> dict[str, object]:
        if probed is not None:
            probed.append(path)
        return {"format": {"start_time": start}, "streams": []}
    return probe


def _no_probe(*_args: object, **_kwargs: object) -> dict[str, object]:
    pytest.fail("FFprobe lancé pour un départ nul")


def test_a_matroska_starting_at_zero_needs_no_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _mkv(tmp_path / "zero.mkv", 0)
    monkeypatch.setattr(audio_timestamps, "probe_timestamp_payload", _no_probe)
    assert matroska_input_origin(source, "ffprobe") == MatroskaInputOrigin()


def test_an_unknown_size_cluster_is_never_scanned_to_its_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cluster de taille inconnue de 100 000 blocs : seuls les premiers sont lus, sans chercher sa fin."""
    source = _mkv(tmp_path / "unknown.mkv", 0, unknown_cluster=True, repeat=50_000)
    monkeypatch.setattr(audio_timestamps, "probe_timestamp_payload", _no_probe)
    monkeypatch.setattr(matroska_reader.MatroskaReader, "top_level",
                        lambda *_args: pytest.fail("Clusters parcourus"))
    assert matroska_input_origin(source, "ffprobe").origin_ns == 0


def test_a_subtitle_block_at_zero_does_not_make_a_zero_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Réplique à 0, image à 2 s : FFmpeg ignore la réplique (plus d'une seconde d'avance) et part de 2 s ; elle est
    relevée comme avance à garder."""
    source = _mkv(tmp_path / "early.mkv", 0, ((1, 1, "V_MPEG4/ISO/AVC", 2000), (2, 17, "S_TEXT/UTF8", 0)))
    probed: list[Path] = []
    monkeypatch.setattr(audio_timestamps, "probe_timestamp_payload", _probe("2.000000", probed))
    origin = matroska_input_origin(source, "ffprobe")
    assert probed == [source]
    assert origin == MatroskaInputOrigin(2_000_000_000, {1: 0})
    assert origin.lead_ns([(0, 0), (1, 0)]) == 2_000_000_000
    assert origin.lead_ns([(0, 0)]) == 0
    # Délai de la piste compris : +2,5 s la place après le départ (aucune avance), −300 ms demande 2,3 s.
    assert origin.lead_ns([(1, 2_500_000_000)]) == 0
    assert origin.lead_ns([(1, -300_000_000)]) == 2_300_000_000


def test_a_matroska_starting_late_takes_the_ffmpeg_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Départ tardif : origine exacte de FFmpeg (FFprobe, en ns), pré-roll d'un CodecDelay exclu."""
    source = _mkv(tmp_path / "late.mkv", 1500)
    probed: list[Path] = []
    monkeypatch.setattr(audio_timestamps, "probe_timestamp_payload", _probe("1.480500", probed))
    assert matroska_input_origin(source, "ffprobe") == MatroskaInputOrigin(1_480_500_000)
    assert probed == [source]


def test_the_origin_is_removed_before_quantization() -> None:
    """Départ à 700,5 ms (échelle 100 µs) : le premier bloc tombe à zéro, pas à +1 ms."""
    route = _Route(1, 0, -700_500_000, 1_000_000)
    block = MatroskaBlock(track_number=1, timestamp_ms=701, flags=0x80, payload=b"x", timestamp_ns=700_500_000)
    assert route.packets(0, block)[0].block.timestamp_ns == 0


def _remux_tracks() -> list[TrackEntry]:
    return [TrackEntry(0, "video", "HEVC", "", "und", ""), TrackEntry(1, "audio", "AC3", "", "und", ""),
            TrackEntry(2, "subtitle", "SRT", "", "und", "")]


def test_only_participating_matroska_sources_get_their_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    late = _mkv(tmp_path / "late.mkv", 1500)
    alias = tmp_path / "alias.mkv"
    alias.hardlink_to(late)
    unused = _mkv(tmp_path / "unused.mkv", 1500)
    asked: list[Path] = []
    monkeypatch.setattr(remux_backend, "matroska_input_origin",
                        lambda path, _ffprobe, **_kwargs: asked.append(Path(path)) or MatroskaInputOrigin(1_500_000_000))
    config = RemuxConfig(
        sources=[SourceInput(late, 0, _remux_tracks()), SourceInput(tmp_path / "film.mp4", 1, _remux_tracks()),
                 SourceInput(unused, 2, _remux_tracks()), SourceInput(alias, 3, _remux_tracks())],
        output=tmp_path / "out.mkv", track_order=[(0, 0), (1, 1), (3, 1)], keep_chapters=False,
    )
    sources = with_native_origins(config, "ffprobe")[0].sources
    assert [source.native_origin_ns for source in sources] == [1_500_000_000, 0, 0, 1_500_000_000]
    assert [source.timeline_shift_ms for source in sources] == [0, 0, 0, 0]
    assert asked == [late]  # même fichier sous deux chemins : une sonde


def test_an_early_subtitle_moves_the_whole_remux_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Réplique retenue 1,9 s avant le départ de sa source : toutes les sources et les chapitres personnalisés avancent
    de 1,9 s ; non retenue, rien ne bouge."""
    early = _mkv(tmp_path / "early.mkv", 0)
    other = _mkv(tmp_path / "other.mkv", 0)
    origins = {early: MatroskaInputOrigin(2_000_000_000, {2: 100_000_000}), other: MatroskaInputOrigin()}
    monkeypatch.setattr(remux_backend, "matroska_input_origin", lambda path, _ffprobe, **_kwargs: origins[Path(path)])

    def config(order: list[tuple[int, int]]) -> RemuxConfig:
        return RemuxConfig(sources=[SourceInput(early, 0, _remux_tracks()), SourceInput(other, 1, _remux_tracks())],
                           output=tmp_path / "out.mkv", track_order=order, keep_chapters=False,
                           chapter_overrides=[ChapterEntry(1.0, "A")])

    def lead(order: list[tuple[int, int]]) -> RemuxConfig:
        return with_native_lead(*with_native_origins(config(order), "ffprobe"))

    moved = lead([(0, 0), (0, 2), (1, 1)])
    assert moved.native_lead_ns == 1_900_000_000
    assert [source.timeline_shift_ms for source in moved.sources] == [0, 0]
    assert [source.native_origin_ns for source in moved.sources] == [2_000_000_000, 0]
    assert moved.chapter_overrides == [ChapterEntry(2.9, "A")]
    assert [track.time_shift_ns for track in remux_assembly_plan(moved).ordered_tracks] == [
        -100_000_000, -100_000_000, 1_900_000_000]
    kept = lead([(0, 0), (1, 1)])
    assert kept.native_lead_ns == 0
    assert kept.chapter_overrides == [ChapterEntry(1.0, "A")]


def test_remux_plan_removes_the_origin_from_routes_and_chapters(tmp_path: Path) -> None:
    source = SourceInput(_mkv(tmp_path / "late.mkv", 1500), 0, [*_remux_tracks()[:2]], has_chapters=True,
                         timeline_shift_ms=100, native_origin_ns=1_500_000_000)
    source.tracks[1].time_shift_ms = 50
    plan = remux_assembly_plan(RemuxConfig(sources=[source], output=tmp_path / "out.mkv",
                                           track_order=[(0, 0), (0, 1)], keep_chapters=True))
    assert [(track.time_shift_ms, track.time_shift_ns) for track in plan.ordered_tracks] == [
        (100, -1_500_000_000), (150, -1_500_000_000)]
    assert (plan.chapter_shift_ms, plan.chapter_shift_ns) == (100, -1_500_000_000)


def _shifts(plan) -> list[int]:
    return [track.time_shift_ms * 1_000_000 + track.time_shift_ns for track in plan.ordered_tracks]


def test_encode_plan_removes_the_origin_from_direct_routes_only(tmp_path: Path) -> None:
    """Vidéo et audio copiés lus dans la source : départ retiré ; vidéo réencodée et audio matérialisé (déjà recalés
    par FFmpeg) : inchangés ; copie patchée placée sur la chronologie brute de sa source : départ de la source."""
    source = _mkv(tmp_path / "late.mkv", 1500)
    encoded = _mkv(tmp_path / "encoded.mkv", 0, ((1, 1, "V_MPEGH/ISO/HEVC", 0),))
    patched = _mkv(tmp_path / "patched.mkv", 0, ((1, 1, "V_MPEGH/ISO/HEVC", 0),))
    materialized = _mkv(tmp_path / "audio.mka", 0, ((1, 2, "A_AAC", 0),))
    config = EncodeConfig(
        source, tmp_path / "out.mkv", video=VideoEncodeSettings(codec="copy"),
        audio_tracks=[AudioTrackSettings(1, codec="copy"), AudioTrackSettings(1, codec="aac")],
        copy_subtitles=False, keep_chapters=True,
    )
    plan = build_encode_assembly_plan(
        config,
        video_artifacts=[NativeVideoArtifactRef(source), NativeVideoArtifactRef(encoded, reencoded=True,
                                                                               timeline_source=source),
                         NativeVideoArtifactRef(patched, timeline_source=source)],
        materialized_audio={1: materialized}, resolved_subtitles=[],
        source_origins={source: MatroskaInputOrigin(1_500_000_000), patched: MatroskaInputOrigin(300_000_000)},
    )
    assert _shifts(plan) == [-1_500_000_000, 0, -1_500_000_000, -1_500_000_000, 0]
    assert plan.chapter_shift_ns == -1_500_000_000


def test_encode_plan_keeps_a_p7_artifact_on_its_playlist_timeline(tmp_path: Path) -> None:
    """Artefact P7 (et son alias) : pistes lues telles quelles, vidéo réencodée rendue à son départ."""
    p7 = _mkv(tmp_path / "p7.mkv", 12)
    alias = tmp_path / "alias.mkv"
    alias.hardlink_to(p7)
    encoded = _mkv(tmp_path / "encoded.mkv", 0, ((1, 1, "V_MPEGH/ISO/HEVC", 0),))
    config = EncodeConfig(
        p7, tmp_path / "out.mkv", video=VideoEncodeSettings(codec="libx265"),
        audio_tracks=[AudioTrackSettings(1, codec="copy"), AudioTrackSettings(1, codec="copy", source_path=alias)],
        copy_subtitles=False, keep_chapters=True, line_origins={str(alias): str(p7)},
        playlist_timeline_sources=[str(p7)],
    )
    origin = MatroskaInputOrigin(12_000_000)
    plan = build_encode_assembly_plan(
        config, video_artifacts=[NativeVideoArtifactRef(encoded, reencoded=True, timeline_source=p7)],
        materialized_audio={}, resolved_subtitles=[], source_origins={p7: origin, alias: origin},
    )
    assert _shifts(plan) == [12_000_000, 0, 0]
    assert plan.chapter_shift_ns == 0


def test_an_early_subtitle_moves_the_whole_encode_output(tmp_path: Path) -> None:
    source = _mkv(tmp_path / "early.mkv", 0, ((1, 1, "V_MPEG4/ISO/AVC", 2000), (2, 2, "A_AC3", 2000),
                                              (3, 17, "S_TEXT/UTF8", 0)))
    encoded = _mkv(tmp_path / "encoded.mkv", 0, ((1, 1, "V_MPEGH/ISO/HEVC", 0),))
    config = EncodeConfig(
        source, tmp_path / "out.mkv", video=VideoEncodeSettings(codec="libx265"),
        audio_tracks=[AudioTrackSettings(1, codec="copy")], keep_chapters=True,
    )
    plan = build_encode_assembly_plan(
        config, video_artifacts=[NativeVideoArtifactRef(encoded, reencoded=True, timeline_source=source)],
        materialized_audio={}, resolved_subtitles=[(source, 2)],
        source_origins={source: MatroskaInputOrigin(2_000_000_000, {2: 100_000_000})},
    )
    assert _shifts(plan) == [1_900_000_000, -100_000_000, -100_000_000]
    assert plan.chapter_shift_ns == -100_000_000


def _chapters(*atoms: tuple[int, int | None]) -> bytes:
    def atom(start: int, end: int | None) -> bytes:
        return element(b"\xb6", uint_element(b"\x73\xc4", start) + uint_element(b"\x91", start)
                       + (uint_element(b"\x92", end) if end is not None else b""))
    return element(b"\x45\xb9", b"".join(atom(start, end) for start, end in atoms))


def _times(chapters: bytes) -> list[tuple[int, ...]]:
    (_chapters_id, payload), = payload_children(chapters)
    (_edition_id, edition), = payload_children(payload)
    return [tuple(int.from_bytes(value, "big") for key, value in payload_children(atom) if key in (b"\x91", b"\x92"))
            for key, atom in payload_children(edition) if key == b"\xb6"]


def test_a_chapter_ending_before_the_output_start_is_dropped() -> None:
    """Départ à 700 ms : 100–500 ms retiré (comme FFmpeg), 600–1100 ms ramené à 0–400 ms ; sans fin propre, la fin
    est le début du chapitre suivant."""
    ms = 1_000_000
    rewritten, removed = remap_chapter_tracks(_chapters((100 * ms, 500 * ms), (600 * ms, 1100 * ms)), {}, -700 * ms)
    assert (_times(rewritten), removed) == ([(0, 400 * ms)], 0)
    rewritten, removed = remap_chapter_tracks(_chapters((100 * ms, None), (600 * ms, None), (800 * ms, None)), {},
                                              -700 * ms)
    assert (_times(rewritten), removed) == ([(0,), (100 * ms,)], 0)


def test_early_subtitles_beyond_the_head_budget_are_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """65 répliques d'une piste écartée, puis la réplique retenue à 1,2 s, image et son à 3 s : relevée quand même
    (lecture jusqu'au départ, sans limite de nombre)."""
    tracks = ((1, 1, "V_MPEG4/ISO/AVC", 0), (2, 17, "S_TEXT/UTF8", 0), (3, 17, "S_TEXT/UTF8", 0))
    source = _mkv(tmp_path / "many.mkv", 0, tracks)
    entries = source.read_bytes().split(CLUSTER_ID)[0]
    blocks = (b"".join(_block(2, 10 * rank) for rank in range(65)) + _block(3, 1200) + _block(1, 3000))
    source.write_bytes(entries + element(CLUSTER_ID, uint_element(TIMESTAMP_ID, 0) + blocks))
    monkeypatch.setattr(audio_timestamps, "probe_timestamp_payload", _probe("3.000000"))
    origin = matroska_input_origin(source, "ffprobe")
    assert origin.early_subtitles_ns == {1: 0, 2: 1_200_000_000}
    assert origin.lead_ns([(2, 0)]) == 1_800_000_000


def test_a_sub_millisecond_lead_stays_exact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Avance de 1 900,5 ms appliquée en ns à toutes les routes (entrée non Matroska comprise) et aux chapitres
    personnalisés ; délai final de +2,5 s (décalage d'assemblage de la source compris) : aucune avance."""
    early = _mkv(tmp_path / "early.mkv", 0)
    origins = {early: MatroskaInputOrigin(2_000_500_000, {2: 100_000_000})}
    (tmp_path / "film.mp4").write_bytes(b"mp4")
    monkeypatch.setattr(remux_backend, "matroska_input_origin", lambda path, _ffprobe, **_kwargs: origins[Path(path)])
    tracks = _remux_tracks()
    config = RemuxConfig(sources=[SourceInput(early, 0, tracks), SourceInput(tmp_path / "film.mp4", 1, _remux_tracks())],
                         output=tmp_path / "out.mkv", track_order=[(0, 0), (0, 2), (1, 1)], keep_chapters=False,
                         chapter_overrides=[ChapterEntry(1.0, "A")])
    moved = with_native_lead(*with_native_origins(config, "ffprobe"))
    assert moved.native_lead_ns == 1_900_500_000
    assert _shifts(remux_assembly_plan(moved)) == [-100_000_000, -100_000_000, 1_900_500_000]
    assert moved.chapter_overrides[0].timecode_s == pytest.approx(2.9005, abs=1e-9)
    tracks[2].time_shift_ms = 2000
    late = with_native_origins(replace(config, sources=[replace(config.sources[0], timeline_shift_ms=500),
                                                        config.sources[1]]), "ffprobe")
    assert with_native_lead(*late).native_lead_ns == 0


def test_rewritten_or_prepared_subtitles_never_move_the_output(tmp_path: Path) -> None:
    """Réplique en avance remplacée par une piste réécrite (nouvelle source) : aucune avance ; sous-titre image laissé
    en décalage d'assemblage avec le délai miroir résolu : avance calculée sur ce délai."""
    early = _mkv(tmp_path / "early.mkv", 0)
    origins = {early: MatroskaInputOrigin(2_000_000_000, {2: 100_000_000})}
    tracks = _remux_tracks()
    rewritten = SourceInput(_mkv(tmp_path / "rewritten.mks", 0), 1, [replace(tracks[2], mkv_tid=0)])
    config = RemuxConfig(sources=[SourceInput(early, 0, tracks, native_origin_ns=2_000_000_000), rewritten],
                         output=tmp_path / "out.mkv", track_order=[(0, 0), (1, 0)], keep_chapters=False)
    assert with_native_lead(config, origins).native_lead_ns == 0
    mirrored = replace(config, track_order=[(0, 0), (0, 2)])
    tracks[2].time_shift_ms = 2500
    assert with_native_lead(mirrored, origins).native_lead_ns == 0
    tracks[2].time_shift_ms = -300
    assert with_native_lead(mirrored, origins).native_lead_ns == 2_200_000_000


def test_produced_tracks_of_a_p7_artifact_get_its_origin_back(tmp_path: Path) -> None:
    """Audio matérialisé (FFmpeg, recalé) d'un artefact P7 : départ de l'artefact rendu, comme sa copie."""
    p7 = _mkv(tmp_path / "p7.mkv", 120)
    materialized = _mkv(tmp_path / "audio.mka", 0, ((1, 2, "A_FLAC", 0),))
    config = EncodeConfig(
        p7, tmp_path / "out.mkv", video=VideoEncodeSettings(codec="copy"),
        audio_tracks=[AudioTrackSettings(1, codec="copy"), AudioTrackSettings(1, codec="flac")],
        copy_subtitles=False, keep_chapters=False, playlist_timeline_sources=[str(p7)],
    )
    plan = build_encode_assembly_plan(
        config, video_artifacts=[NativeVideoArtifactRef(p7)], materialized_audio={1: materialized},
        resolved_subtitles=[], source_origins={p7: MatroskaInputOrigin(120_000_000)},
    )
    assert _shifts(plan) == [0, 0, 120_000_000]


def test_a_parent_chapter_is_kept_while_one_of_its_children_is_still_readable() -> None:
    """Parent sans fin (enfants 1–1,5 s et 3–4 s), suivi d'un chapitre 1,8–2,2 s, départ à 2 s : parent gardé avec son
    enfant 3–4 s ramené à 1–2 s ; enfant expiré retiré."""
    ms = 1_000_000

    def atom(start: int, end: int | None, children: bytes = b"") -> bytes:
        return element(b"\xb6", uint_element(b"\x73\xc4", start + 1) + uint_element(b"\x91", start)
                       + (uint_element(b"\x92", end) if end is not None else b"") + children)

    parent = atom(1000 * ms, None, atom(1000 * ms, 1500 * ms) + atom(3000 * ms, 4000 * ms))
    rewritten, removed = remap_chapter_tracks(element(b"\x45\xb9", parent + atom(1800 * ms, 2200 * ms)), {},
                                              -2000 * ms)
    (_chapters_id, payload), = payload_children(rewritten)
    (_edition_id, edition), = payload_children(payload)
    atoms = [value for key, value in payload_children(edition) if key == b"\xb6"]
    children = [value for key, value in payload_children(atoms[0]) if key == b"\xb6"]
    assert removed == 0 and len(atoms) == 2
    assert [_times(element(b"\x10\x43\xa7\x70", element(b"\x45\xb9", element(b"\xb6", child))))
            for child in children] == [[(1000 * ms, 2000 * ms)]]


def test_a_negative_video_block_before_zero_leaves_the_start_to_ffprobe(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Image à −40 ms puis à 0 : départ de FFmpeg (−40 ms), jamais le raccourci nul qui écarterait la première image."""
    source = _mkv(tmp_path / "negative.mkv", 0, ((1, 1, "V_FFV1", 0),))
    entries = source.read_bytes().split(CLUSTER_ID)[0]
    source.write_bytes(entries + element(CLUSTER_ID, uint_element(TIMESTAMP_ID, 40) + _block(1, -80) + _block(1, -40)))
    probed: list[Path] = []
    monkeypatch.setattr(audio_timestamps, "probe_timestamp_payload", _probe("-0.040000", probed))
    assert matroska_input_origin(source, "ffprobe").origin_ns == -40_000_000
    assert probed == [source]


def test_an_early_cue_carried_by_a_later_cluster_is_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cluster horodaté à 2,1 s portant une réplique à 0,1 s (horodatage relatif négatif), image à 2 s."""
    tracks = ((1, 1, "V_MPEG4/ISO/AVC", 0), (2, 17, "S_TEXT/UTF8", 0))
    source = _mkv(tmp_path / "relative.mkv", 0, tracks)
    entries = source.read_bytes().split(CLUSTER_ID)[0]
    source.write_bytes(entries + element(CLUSTER_ID, uint_element(TIMESTAMP_ID, 2000) + _block(1, 0))
                       + element(CLUSTER_ID, uint_element(TIMESTAMP_ID, 2100) + _block(2, -2000) + _block(1, 0)))
    monkeypatch.setattr(audio_timestamps, "probe_timestamp_payload", _probe("2.000000"))
    assert matroska_input_origin(source, "ffprobe").early_subtitles_ns == {1: 100_000_000}


def test_the_second_pass_is_skipped_without_subtitles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _mkv(tmp_path / "late.mkv", 1500)
    monkeypatch.setattr(audio_timestamps, "probe_timestamp_payload", _probe("1.500000"))
    calls: list[int | None] = []
    original = audio_timestamps._matroska_head

    def head(path: Path, until_ns: int | None = None, **kwargs: object):
        calls.append(until_ns)
        return original(path, until_ns, **kwargs)

    monkeypatch.setattr(audio_timestamps, "_matroska_head", head)
    assert matroska_input_origin(source, "ffprobe") == MatroskaInputOrigin(1_500_000_000)
    assert calls == [None, 1_500_000_000]  # second passage arrêté dès Tracks : aucune piste de sous-titres


def test_nested_chapters_without_end_expire_at_the_next_sibling() -> None:
    """Enfants sans fin à 100, 600 et 800 ms, départ à 700 ms : le premier expire (fin implicite 600 ms)."""
    ms = 1_000_000

    def atom(start: int, children: bytes = b"") -> bytes:
        return element(b"\xb6", uint_element(b"\x73\xc4", start + 1) + uint_element(b"\x91", start) + children)

    parent = atom(0, atom(100 * ms) + atom(600 * ms) + atom(800 * ms))
    rewritten, _removed = remap_chapter_tracks(element(b"\x45\xb9", parent), {}, -700 * ms)
    (_chapters_id, payload), = payload_children(rewritten)
    (_edition_id, edition), = payload_children(payload)
    (kept,) = [value for key, value in payload_children(edition) if key == b"\xb6"]
    starts = [int.from_bytes(dict(payload_children(child))[b"\x91"], "big")
              for key, child in payload_children(kept) if key == b"\xb6"]
    assert starts == [0, 100 * ms]


def test_a_p7_rewrite_integrates_the_artifact_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Réécriture d'un audio P7 (départ 120 ms) décalé de −100 ms : la réécriture reçoit +20 ms (rien de coupé à
    tort) ; la piste réécrite n'est plus décalée à l'assemblage."""
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.encode.runtime import native_mux

    p7 = _mkv(tmp_path / "p7.mkv", 120)
    rewritten = _mkv(tmp_path / "rewritten.mka", 0, ((1, 2, "A_AC3", 0),))
    asked: list[int] = []

    class Service:
        def maybe_materialize(self, **kwargs: object):
            asked.append(int(kwargs["offset_ms"]))
            return type("Prepared", (), {"path": rewritten})()

    monkeypatch.setattr(native_mux, "probe_source_streams", lambda *_args: {})
    config = EncodeConfig(
        p7, tmp_path / "out.mkv", video=VideoEncodeSettings(codec="copy"),
        audio_tracks=[AudioTrackSettings(1, codec="copy", source_path=p7)], copy_subtitles=False, keep_chapters=False,
        playlist_timeline_sources=[str(p7)], track_time_offsets=[TrackOffset("audio", p7, 1, -100)],
    )
    origins = {p7: MatroskaInputOrigin(120_000_000)}
    rewrites = native_mux.rewrite_native_sync_tracks(
        config, service=Service(), preparation=native_mux.NativeEncodePreparation(), resolved_subtitles=[],
        work_dir=tmp_path, ffprobe_bin="ffprobe", cleanup_paths=[],
        source_shift_ms=native_mux.playlist_shifts_ms(config, origins))
    assert asked == [20]
    plan = build_encode_assembly_plan(
        config, video_artifacts=[NativeVideoArtifactRef(p7)], materialized_audio=dict(rewrites.audio),
        resolved_subtitles=[], sync_rewrites=rewrites, source_origins=origins)
    assert _shifts(plan)[0] == 0 and plan.ordered_tracks[1].time_shift_ns == 0


@pytest.mark.parametrize(("start_time", "sub_start", "expected"), [
    ("2.000000", "0.100000", (0.1, 2.0)),       # réplique en avance : base sur la réplique, reste 1,9 s au recalage
    ("-0.200000", "0.100000", (-0.2, -0.2)),    # départ négatif : base = origine, rien à recaler (jamais négatif)
    ("36000.000000", "36000.100000", (36000.0, 36000.0)),  # départ à 10 h : instants extraits petits (ASS)
    ("1.000000", None, (1.0, 1.0)),             # départ inconnu de la piste : origine du format
])
def test_subtitle_extraction_base_never_exceeds_the_first_cue(start_time, sub_start, expected) -> None:
    from core.workflows.common.audio_timestamps import subtitle_extraction_base

    stream = {"index": 2, **({"start_time": sub_start} if sub_start else {})}
    payload = {"format": {"start_time": start_time, "format_name": "matroska,webm"}, "streams": [stream]}
    base, origin = subtitle_extraction_base(payload, 2)
    assert (base, origin) == pytest.approx(expected)
    assert origin - base >= 0


def test_negative_ass_times_written_by_ffmpeg_are_read_signed() -> None:
    """FFmpeg écrit un instant ASS négatif composante par composante (même signe), sans décaler la piste."""
    from core.workflows.subtitle_sync import parse_time

    assert parse_time("0:00:-1.-90") == -1900
    assert parse_time("-10:00:00.00") == -36_000_000
    assert parse_time("0:00:01.50") == 1500


def test_an_early_ass_cue_is_placed_by_the_first_segment() -> None:
    """Réplique 1,9 s avant le départ, +2,5 s : 0,6 s ; −300 ms : coupée ; à cheval sur zéro : rognée."""
    from core.workflows.subtitle_sync import shift_text
    from core.workflows.sync_calibration import SyncCalibration

    head = "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    text = head + "Dialogue: 0,0:00:-1.-90,0:00:-1.-40,Default,,0,0,0,,A\nDialogue: 0,0:00:01.00,0:00:01.50,Default,,0,0,0,,B\n"
    assert "Dialogue: 0,0:00:00.60,0:00:01.10,Default,,0,0,0,,A" in shift_text(text, SyncCalibration.linear(2500),
                                                                             suffix=".ass")
    assert ",,A" not in shift_text(text, SyncCalibration.linear(-300), suffix=".ass")
    assert "Dialogue: 0,0:00:00.00,0:00:00.20,Default,,0,0,0,,A" in shift_text(
        text, SyncCalibration.linear(1600), suffix=".ass")


@pytest.mark.parametrize(("delay_ms", "sound_start", "video_ns", "sound_ns"), [
    (250, "1.500000", -1_400_000_000, 0),   # vidéo retardée : entrée à elle, son seul dans l'entrée commune
    (0, "1.600000", -1_400_000_000, 200_000_000),  # vidéo et son dans l'entrée commune (origine 1,4 s)
])
def test_produced_tracks_of_a_transport_stream_follow_the_direct_ffmpeg_command(monkeypatch, tmp_path, delay_ms,
                                                                               sound_start, video_ns,
                                                                               sound_ns) -> None:
    """Copie patchée (HDR10+ généré) déposée à son PTS brut + retard, son réencodé sur son axe propre : décalages qui
    les placent comme la commande FFmpeg directe (vidéo à son retard, ou à son départ dans l'entrée commune)."""
    from core.workflows.encode.runtime import native_mux

    payload = {"format": {"start_time": "1.400000", "format_name": "mpegts"},
               "streams": [{"index": 0, "start_time": "1.400000"}, {"index": 1, "start_time": sound_start}]}
    monkeypatch.setattr(native_mux, "probe_origin_payload", lambda *_args, **_kwargs: payload)
    source = tmp_path / "src.m2ts"
    shifts, lead_ns = native_mux.discontinuous_copy_shifts(
        native_mux.NativeEncodePreparation(), [], ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe",
        produced=[(source, 0, delay_ms, "raw"), (source, 1, 0, "own")], video_sources=[source])
    assert shifts == {(source, 0, "raw"): video_ns, (source, 1, "own"): sound_ns}
    assert lead_ns == 0
