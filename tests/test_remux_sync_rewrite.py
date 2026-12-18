"""Réécriture de synchro du Remux : règles partagées par les backends FFmpeg et natif (sans FFmpeg)."""
from __future__ import annotations

from pathlib import Path

import pytest

from core.workflows.common.sync_rewrite import SyncRewritePreparedInput
from core.workflows.remux_mapping import resolve_mapped_tracks
from core.workflows.remux_models import RemuxConfig, RemuxError, SourceInput, TrackEntry
from core.workflows.remux_plan import native_capability_reasons
from core.workflows.remux_sync_rewrite import (
    MaterializedRewrite,
    NativeRewrite,
    SyncRewriteIntent,
    SyncRewriteSettings,
    ffmpeg_input_origin,
    finalize_native_rewrite_shifts,
    materialize_sync_rewrites,
    plan_sync_rewrites,
    rewrite_input_offsets,
)
from core.workflows.sync_calibration import SyncCalibration


def _config(tmp_path: Path, *, offset: int = 700, calibration: dict | None = None) -> RemuxConfig:
    video = tmp_path / "video.mkv"
    foreign = tmp_path / "foreign.mkv"
    video.write_bytes(b"")
    foreign.write_bytes(b"")
    v = TrackEntry(0, "video", "HEVC", "", "und", "")
    a = TrackEntry(0, "audio", "EAC3", "5.1 · 640 kb/s", "fre", "", time_shift_ms=offset)
    s = TrackEntry(1, "subtitle", "SubRip", "", "fre", "", time_shift_ms=offset)
    return RemuxConfig(
        sources=[SourceInput(video, 0, [v]), SourceInput(foreign, 1, [a, s])],
        output=tmp_path / "out.mkv",
        track_order=[(0, 0, v.entry_id), (1, 0, a.entry_id), (1, 1, s.entry_id)],
        sync_calibrations={"1": calibration} if calibration else {},
    )


def test_intents_cover_shifted_audio_and_subtitles(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _tracks, intents = plan_sync_rewrites(config, resolve_mapped_tracks(config), SyncRewriteSettings(enabled=True))
    assert [(intent.mapped_track.track.track_type, intent.offset_ms) for intent in intents] == [
        ("audio", 700), ("subtitle", 700),
    ]


def test_calibration_without_rewrite_is_refused_for_both_backends(tmp_path: Path) -> None:
    calibration = SyncCalibration.from_dict({"segments": [
        {"start_ms": 0, "shift_ms": 100}, {"start_ms": 10_000, "shift_ms": 900},
    ]}).to_dict()
    config = _config(tmp_path, offset=0, calibration=calibration)
    with pytest.raises(RemuxError, match="réécriture sync réelle est requise"):
        plan_sync_rewrites(config, resolve_mapped_tracks(config), SyncRewriteSettings(enabled=False))
    _tracks, intents = plan_sync_rewrites(config, resolve_mapped_tracks(config), SyncRewriteSettings(enabled=True))
    assert intents and all(intent.required for intent in intents if intent.mapped_track.track.is_audio)


def test_required_rewrite_refused_by_the_probe_is_an_error(tmp_path: Path) -> None:
    config = _config(tmp_path)
    mapped = resolve_mapped_tracks(config)[1]
    calibration = SyncCalibration.linear(0)

    class Refusing:
        def maybe_materialize(self, **_kwargs):
            return None

    optional = SyncRewriteIntent(1, mapped, 700, None)
    assert materialize_sync_rewrites(config, [optional], service=Refusing(), tmp_dir=tmp_path,  # type: ignore[arg-type]
                                     first_input_idx=2) == []
    required = SyncRewriteIntent(1, mapped, 0, calibration)
    with pytest.raises(RemuxError, match="non applicable"):
        materialize_sync_rewrites(config, [required], service=Refusing(), tmp_dir=tmp_path,  # type: ignore[arg-type]
                                  first_input_idx=2)


def test_native_blockers_for_rewrites_are_gone(tmp_path: Path) -> None:
    config = _config(tmp_path)
    tracks = [
        source if source.file_index == 0 else SourceInput(
            source.path, source.file_index,
            [track.__class__(**{**track.__dict__, "sync_rewrite_label": "Sync réelle · audio réencodé"})
             for track in source.tracks],
        )
        for source in config.sources
    ]
    reasons = native_capability_reasons(RemuxConfig(
        sources=tracks, output=config.output, track_order=config.track_order,
    ))
    assert not any("synchronisation" in reason for reason in reasons)


@pytest.mark.parametrize("format_name,retained,expected", [
    ("matroska,webm", [1], 5.0),
    ("mpegts", [1], 606.39),
    ("mpegts", [], 601.39),
    ("mpeg", [0, 1], 601.39),
])
def test_ffmpeg_input_origin_follows_correct_input_start_times(format_name, retained, expected) -> None:
    payload = {
        "format": {"start_time": "601.39" if "mpeg" in format_name else "5.0", "format_name": format_name},
        "streams": [{"index": 0, "start_time": "601.39"}, {"index": 1, "start_time": "606.39"}],
    }
    assert ffmpeg_input_origin(payload, retained) == pytest.approx(expected)


def test_ffmpeg_input_origin_before_the_format_start_follows_the_ffmpeg_version(monkeypatch) -> None:
    """Sous-titre antérieur de plus d'une seconde (écarté du départ du format par libavformat) : FFmpeg corrigé garde
    l'origine du format (sous-titre lu seul en négatif), 6.0 → 6.1.6 / 7.1.5 retire le départ du sous-titre ; départ
    du format inconnu : aucune origine."""
    from core.tool_versions import ToolVersionReport
    from core.workflows.common import ffmpeg_runtime

    versions = {"ffmpeg-8": "8.1.2", "ffmpeg-6": "6.1.1-3ubuntu5"}
    monkeypatch.setattr(ffmpeg_runtime, "ffmpeg_version_report",
                        lambda binary: ToolVersionReport(name="ffmpeg", path=str(binary), version=versions[binary]))
    payload = {"format": {"start_time": "604.389089", "format_name": "mpegts"},
               "streams": [{"index": 0, "start_time": "604.389089"}, {"index": 1, "start_time": "601.4"}]}
    assert ffmpeg_input_origin(payload, [1]) == pytest.approx(604.389089)  # sans binaire : FFmpeg actuel
    assert ffmpeg_input_origin(payload, [1], ffmpeg="ffmpeg-8") == pytest.approx(604.389089)
    assert ffmpeg_input_origin(payload, [0, 1], ffmpeg="ffmpeg-6") == pytest.approx(601.4)
    assert ffmpeg_input_origin(payload, [0], ffmpeg="ffmpeg-6") == pytest.approx(604.389089)  # aucun flux en avance
    payload["format"]["start_time"] = "N/A"
    assert ffmpeg_input_origin(payload, [1], ffmpeg="ffmpeg-6") == 0.0


@pytest.mark.parametrize("streams,format_name,start,ffmpeg,expected", [
    ([("video", 0, "5.0"), ("subtitle", 0, "6.0")], "matroska,webm", "5.0", None, 0.0),  # origine du format
    ([("video", 0, "1.4"), ("subtitle", 0, "2.4")], "mpegts", "1.4", None, 1.0),  # piste en retard sur la vidéo
    ([("audio", 0, "601.39"), ("subtitle", 0, "606.39")], "mpegts", "601.39", None, 5.0),
    ([("video", 0, "4.4"), ("subtitle", 0, "2.4")], "mpegts", "4.4", "ffmpeg-8", 0.0),  # en avance, lue en négatif
    ([("video", 0, "4.4"), ("subtitle", 0, "2.4")], "mpegts", "4.4", "ffmpeg-6", -2.0),  # en avance, origine reculée
    ([("subtitle", 0, "1.0")], "sup", "1.0", None, 1.0),  # sous-titres seuls : instants du fichier
    ([("video", 1, "1.0"), ("subtitle", 0, "1.0")], "matroska,webm", "1.0", None, 1.0),  # couverture ≠ média
])
def test_standalone_subtitle_shift_is_relative_to_the_media_start(monkeypatch, streams, format_name, start, ffmpeg,
                                                                  expected) -> None:
    from core.tool_versions import ToolVersionReport
    from core.workflows.common import ffmpeg_runtime
    from core.workflows.common.audio_timestamps import standalone_subtitle_shift

    versions = {"ffmpeg-8": "8.1.2", "ffmpeg-6": "6.1.1-3ubuntu5"}
    monkeypatch.setattr(ffmpeg_runtime, "ffmpeg_version_report",
                        lambda binary: ToolVersionReport(name="ffmpeg", path=str(binary), version=versions[binary]))
    payload = {"format": {"start_time": start, "format_name": format_name},
               "streams": [{"index": index, "codec_type": kind, "start_time": value,
                            "disposition": {"attached_pic": cover}}
                           for index, (kind, cover, value) in enumerate(streams)]}
    subtitle = len(streams) - 1
    assert standalone_subtitle_shift(payload, subtitle, ffmpeg=ffmpeg) == pytest.approx(expected)


@pytest.mark.parametrize("version,libavformat,follows", [
    ("6.1.1-3ubuntu5", None, True), ("n6.1.6", None, True), ("6.1.7", None, False), ("6.0", None, True),
    ("7.0.2", None, True), ("n7.1", None, True), ("7.1.5-1+b1", None, True), ("7.1.6", None, False),
    ("8.0", None, False), ("5.1.6", None, False), ("4.4.5", None, False),
    ("N-118166-g3778b1f6f1-20241225", "61.9.101", True), ("N-118167-gaa20294b31-20241226", "61.9.101", False),
    ("N-108916-g93faba449c", "59.34.101", False), ("N-108917-g5ccd4d3060", "59.34.101", True),
    ("N-121000-g123-20251214", "62.3.100", False), ("N-1-g0", None, False),
    ("N-gabcdef", "61.5.100", True), ("N-gabcdef", "61.9.101", False), ("N-gabcdef", "59.34.101", False),
    (None, None, False), ("tests", None, False),
])
def test_origin_rule_of_each_ffmpeg_version(version, libavformat, follows) -> None:
    from core.workflows.common.ffmpeg_runtime import origin_follows_retained_streams

    libraries = {"libavformat": libavformat} if libavformat else {}
    assert origin_follows_retained_streams(version, libraries) is follows


def _materialized(path: Path, track_type: str, source: Path) -> MaterializedRewrite:
    mapped = type("Mapped", (), {"source_path": source, "track": TrackEntry(0, track_type, "EAC3", "", "fre", "")})()
    return MaterializedRewrite(
        SyncRewriteIntent(0, mapped, 700, None),  # type: ignore[arg-type]
        SyncRewritePreparedInput(path, 2, track_type, "eac3", "Sync réelle", ffmpeg_timestamp_offset_s=0.005,
                                 source_timestamp_offset_s=-0.011),
    )


def test_input_offsets_follow_the_historical_ffmpeg_rule(tmp_path: Path) -> None:
    source, other = tmp_path / "foreign.mkv", tmp_path / "video.mkv"
    artifact = tmp_path / "rewrite.mka"
    probed: list[Path] = []
    offsets = rewrite_input_offsets(
        {}, [_materialized(artifact, "audio", source)], [other, source],
        lambda path: probed.append(path) or 0.021,
    )
    assert offsets == {artifact: 0.005, source: -0.011, other: 0.021}
    assert probed == [other]
    # Sous-titres seuls : aucun pré-roll sondé.
    assert rewrite_input_offsets({}, [_materialized(artifact, "subtitle", source)], [other], lambda _p: 1.0) == {
        artifact: 0.005,
    }


def test_final_shift_is_relative_minus_native_origin(tmp_path: Path) -> None:
    config = RemuxConfig(
        sources=[SourceInput(tmp_path / "a.mka", 5, [TrackEntry(0, "audio", "EAC3", "", "fre", "")])],
        output=tmp_path / "out.mkv", track_order=[(5, 0)],
    )
    rewrite = NativeRewrite(5, 1, tmp_path / "foreign.ts", relative_s=0.016, ffmpeg_origin_s=600.0)
    assert finalize_native_rewrite_shifts(config, [rewrite], lambda _r: 0.0).sources[0].tracks[0].time_shift_ms == 16
    measured = finalize_native_rewrite_shifts(config, [rewrite], lambda _r: -0.004)
    assert measured.sources[0].tracks[0].time_shift_ms == 20
    # Source d'origine sans route native : placée comme FFmpeg place sa source.
    orphan = finalize_native_rewrite_shifts(config, [rewrite], lambda _r: None)
    assert orphan.sources[0].tracks[0].time_shift_ms == round((0.016 - 600.0) * 1000)


@pytest.mark.parametrize("source,target,preserve,advanced,offset,expected", [
    ("E-AC-3", "AC3", False, False, 700, "ac3"),       # simple : directement la variante
    ("E-AC-3", "E-AC-3", True, False, 700, "eac3"),    # sans variante : codec de la source
    ("AC3", "FLAC", False, False, 700, None),          # cible hors réécriture simple : non réécrite
    ("FLAC", "AC3", False, True, 700, "flac"),         # sans perte : FLAC, variante ensuite
    ("Vorbis", "FLAC", False, True, 700, "flac"),      # avec perte → FLAC demandé : produit directement
    ("MP3", "AAC", False, True, 700, "aac"),           # avec perte → AAC : un seul encodage avec perte
    ("MP3", "Opus", False, True, 700, "flac"),         # cible hors contrat : intermédiaire FLAC
    ("MP3", "AAC", False, False, 700, None),           # audio avancé désactivé
    ("DTS", "DTS", True, True, -300, "dts"),           # copie / coupe
    ("DTS", "DTS", True, True, 300, None),             # copie / coupe : retard positif refusé
])
def test_planned_rewrite_codec_matches_the_service_rule(source, target, preserve, advanced, offset, expected) -> None:
    from core.workflows.common.sync_rewrite import planned_rewrite_codec

    assert planned_rewrite_codec(
        source, target, preserve_source=preserve, advanced_audio=advanced, offset_ms=offset,
    ) == expected


def test_a_negative_native_route_of_a_bitmap_rewrite_is_folded_into_a_new_retime(tmp_path) -> None:
    """Route native finale négative (origine de la source au-delà du départ de l'artefact) : l'image recalée à zéro
    serait écartée par l'assemblage ; l'artefact est recalé de nouveau avec ce décalage, la route n'en porte plus."""
    from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry
    from core.workflows.remux_sync_rewrite import NativeRewrite, finalize_native_rewrite_shifts

    calls: list[int] = []

    def regenerate(shift_ms: int) -> Path:
        calls.append(shift_ms)
        return tmp_path / "placed.mks"

    track = TrackEntry(0, "subtitle", "dvd_subtitle", "", "fra", "")
    config = RemuxConfig([SourceInput(tmp_path / "artifact.mks", 1, [track])], tmp_path / "out.mkv",
                         [(1, 0, track.entry_id)])
    negative = NativeRewrite(1, 0, tmp_path / "in.mkv", -0.007, 0.0, regenerate)
    result = finalize_native_rewrite_shifts(config, [negative], lambda _rewrite: 0.0)
    assert calls == [-7]
    assert result.sources[0].path == tmp_path / "placed.mks" and result.sources[0].tracks[0].time_shift_ms == 0
    positive = NativeRewrite(1, 0, tmp_path / "in.mkv", 0.25, 0.0, regenerate)
    result = finalize_native_rewrite_shifts(config, [positive], lambda _rewrite: 0.0)
    assert calls == [-7] and result.sources[0].tracks[0].time_shift_ms == 250
