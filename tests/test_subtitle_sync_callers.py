"""Appariement des répliques activé partout (lot A4) : ``measure`` et son adaptateur ``scan``, choix des flux de
``sync-scan``, opération ``sync.scan`` (champ ``subtitle_match`` omis), CLI (stdout, ``--output-json``, événements),
paires des jobs, Hybrid, panneau Conteneur (nature du lien, politique des sous-titres image), budget."""
from __future__ import annotations

import json
import random
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.service.errors import ApiError, ErrorCode
from core.subtitles import cues as cues_mod
from core.subtitles.match import CadenceOptions, ReviewJunction, SubtitleSyncMeasurement
from core.workflows.remux_models import SourceInput, TrackEntry
from core.workflows.subtitle_sync_scan import (
    SubtitleSyncError,
    SubtitleSyncReviewRequired,
    SubtitleSyncScanner,
    SubtitleTrackInfo,
    default_sync_streams,
    review_warning,
)
from core.workflows.sync_calibration import SyncCalibration, SyncSegment

_WORDS = ("maison", "rivière", "lumière", "silence", "voyage", "matin", "orage", "chemin", "fenêtre", "secret",
          "jardin", "musique", "horizon", "promesse", "colline", "souvenir", "tempête", "village", "étoile", "miroir")


def _sentences(count: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    seen: set[str] = set()
    out: list[str] = []
    while len(out) < count:
        text = " ".join(rng.sample(_WORDS, 4)).capitalize() + f" {rng.randint(10, 999)}."
        if text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _stamp(ms: float) -> str:
    ms = int(round(ms))
    return f"{ms // 3_600_000:02d}:{ms // 60_000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def _srt(path: Path, cues: list[tuple[float, float, str]]) -> Path:
    path.write_text("".join(f"{i}\n{_stamp(a)} --> {_stamp(b)}\n{text}\n\n" for i, (a, b, text) in enumerate(cues, 1)),
                    encoding="utf-8")
    return path


def _film(count: int = 120, seed: int = 1) -> list[tuple[float, float, str]]:
    rng = random.Random(seed)
    start, cues = 5_000.0, []
    for text in _sentences(count, seed):
        cues.append((start, start + 1_800 + rng.randint(0, 600), text))
        start += 3_500 + rng.randint(0, 2_000)
    return cues


def _shifted(cues, shift_ms: float):
    return [(a + shift_ms, b + shift_ms, text) for a, b, text in cues]


def _scanner() -> SubtitleSyncScanner:
    scanner = SubtitleSyncScanner("ffmpeg", "ffprobe")

    def no_ffmpeg(*_a, **_k):
        raise AssertionError("FFmpeg inattendu : fichiers texte lus nativement")

    scanner._run = no_ffmpeg  # type: ignore[method-assign]
    return scanner


# ── measure / scan ──────────────────────────────────────────────────────────────────────────────────────────────


def test_measure_pairs_text_cues_and_scan_returns_the_same_calibration(tmp_path):
    film = _film()
    ref = _srt(tmp_path / "ref.srt", film)
    tgt = _srt(tmp_path / "tgt.srt", _shifted(film, 1_500))
    measurement = _scanner().measure(ref, 0, tgt, 0, cadence=CadenceOptions(refused=True))
    assert measurement.method == "text" and len(measurement.pairs) >= 100
    assert abs(measurement.calibration.output_time_ms(film[40][0] + 1_500) - film[40][0]) <= 1
    assert 0.5 <= measurement.confidence <= 1 and not measurement.review_junctions
    assert _scanner().scan(ref, 0, tgt, 0) == measurement.calibration  # adaptateur : retour historique


def test_too_few_pairs_fall_back_to_the_historic_correlation_unchanged(tmp_path):
    film = _film(12, seed=3)
    ref = _srt(tmp_path / "ref.srt", film)
    tgt = _srt(tmp_path / "tgt.srt", [(a, b, text) for (a, b, _), text
                                      in zip(_shifted(film, -700), _sentences(12, seed=99))])
    measurement = _scanner().measure(ref, 0, tgt, 0, cadence=CadenceOptions(refused=True))
    assert measurement.method == "correlation" and measurement.correlation_confidence is not None
    assert measurement.calibration == _scanner().historic_scan(ref, 0, tgt, 0)
    assert _scanner().scan(ref, 0, tgt, 0) == _scanner().historic_scan(ref, 0, tgt, 0)


def test_scan_with_a_time_scale_keeps_the_historic_contract(monkeypatch, tmp_path):
    seen: list = []
    monkeypatch.setattr(SubtitleSyncScanner, "historic_scan",
                        lambda self, *a, **k: seen.append(k["target_time_scale"]) or SyncCalibration.linear(9))
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda *a, **k: pytest.fail("mesure inattendue"))
    assert SubtitleSyncScanner().scan(tmp_path / "r.srt", 0, tmp_path / "t.srt", 0,
                                      target_time_scale=25 / 24) == SyncCalibration.linear(9)
    assert seen == [25 / 24]


def _with_junction(measurement: SubtitleSyncMeasurement) -> SubtitleSyncMeasurement:
    return replace(measurement, review_junctions=(ReviewJunction(1, 60_000.0, 1_200.0, 0.0),))


def test_review_junctions_raise_when_refused_and_warning_lists_the_zones(monkeypatch, tmp_path):
    import core.subtitles.match as match

    film = _film(40)
    ref, tgt = _srt(tmp_path / "ref.srt", film), _srt(tmp_path / "tgt.srt", film)
    original = match.measure_subtitle_sync
    monkeypatch.setattr(match, "measure_subtitle_sync", lambda *a, **k: _with_junction(original(*a, **k)))
    with pytest.raises(SubtitleSyncReviewRequired) as caught:
        _scanner().measure(ref, 0, tgt, 0, accept_review=False)
    assert caught.value.kind == "junctions" and caught.value.output_ranges_ms() == ((58_000.0, 62_000.0),)
    accepted = _scanner().measure(ref, 0, tgt, 0)
    message, fields = review_warning(accepted)
    assert fields == {"code": "sync_unverified", "kind": "junctions",
                      "zones": [{"start_ms": 58_000.0, "end_ms": 62_000.0}]}
    assert "1 jonction(s)" in message


def test_acoustic_branch_is_unpaired_and_reads_bitmap_states(monkeypatch, tmp_path):
    from core.subtitles.cues import SubtitleCue, SubtitleCueTrack

    target = _srt(tmp_path / "tgt.srt", _film(10))
    seen = []

    def acoustic(self, _ref, _stream, cues, **_kwargs):
        seen.append([(cue.start_ms, cue.end_ms) for cue in cues])
        return SyncCalibration.linear(250), 0.4

    monkeypatch.setattr(SubtitleSyncScanner, "acoustic_calibration", acoustic)
    measurement = _scanner().measure(tmp_path / "ref.mkv", "0:a:0", target, 0, is_ref_sub=False)
    assert measurement.method == "acoustic" and not measurement.pairs and measurement.confidence == 0.4
    # Piste image : intervalles de ses états d'écran (aucune lecture historique FFmpeg).
    states = (SubtitleCue(1000.0, 2000.0, "", cue_id=("p", 0), image="a"),
              SubtitleCue(3000.0, 4500.0, "", cue_id=("p", 1), image="b"))
    monkeypatch.setattr(SubtitleSyncScanner, "bitmap_cues", lambda self, path, stream, cache=None, pin=False: (
        SubtitleCueTrack("bitmap", "hdmv_pgs_subtitle", "fre", (1920, 1080), states), None))
    monkeypatch.setattr(SubtitleSyncScanner, "historic_cues", lambda *_a, **_k: pytest.fail("lecture historique"))
    measurement = _scanner().measure(tmp_path / "ref.mkv", "0:a:0", tmp_path / "t.mkv", 2, is_ref_sub=False,
                                     target=SubtitleTrackInfo(codec="hdmv_pgs_subtitle"))
    assert measurement.method == "acoustic" and seen[-1] == [(1000.0, 2000.0), (3000.0, 4500.0)]
    with pytest.raises(SubtitleSyncError, match="Sous-titres image"):
        _scanner().measure(tmp_path / "ref.mkv", "0:a:0", tmp_path / "t.mkv", 2, is_ref_sub=False,
                           target=SubtitleTrackInfo(codec="dvb_subtitle"))


def test_budget_indexed_matroska_measure_under_three_seconds(tmp_path, monkeypatch):
    from tests.test_subtitle_cues import _block, _mkv, _payload
    from tests.test_subtitle_cues import _track as _ebml_track

    film = _film(1_500, seed=7)

    def write(path: Path, cues) -> Path:
        clusters, per = [], 5  # Clusters ≤ 30 s : horodatages relatifs sur 16 bits
        for first in range(0, len(cues), per):
            base = int(cues[first][0])
            clusters.append((base, [(_block(1, int(a) - base, 0x80, text.encode()), int(b - a))
                                    for a, b, text in cues[first:first + per]]))
        _mkv(path, [_ebml_track(1, "S_TEXT/UTF8")], clusters)
        return path

    ref, tgt = write(tmp_path / "ref.mkv", film), write(tmp_path / "tgt.mkv", _shifted(film, 2_000))
    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", lambda *_a: _payload(origin="0.000000"))
    from core.matroska.reader import MatroskaReader

    # Film indexé : lecture par les Cues (nombre d'éléments transmis par l'appelant), jamais séquentielle.
    monkeypatch.setattr(MatroskaReader, "blocks", lambda *_a, **_k: pytest.fail("lecture séquentielle"))
    info = SubtitleTrackInfo(codec="subrip", language="fre", element_count=len(film))
    started = time.perf_counter()
    measurement = _scanner().measure(ref, 0, tgt, 0, reference=info, target=info)
    assert time.perf_counter() - started < 3.0
    assert measurement.method == "text" and len(measurement.pairs) >= 1_400


# ── Flux choisis par sync-scan ──────────────────────────────────────────────────────────────────────────────────


def _streams(*items: tuple[int, str, str, str]) -> dict:
    return {"format": {"start_time": "0.000000", "format_name": "matroska,webm"},
            "streams": [{"index": index, "codec_type": kind, "codec_name": codec, "tags": {"language": language}}
                        for index, kind, codec, language in items]}


@pytest.fixture
def probed(monkeypatch):
    payloads: dict[str, dict] = {}
    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", lambda path, *_a: payloads[Path(path).name])
    return payloads


def test_omitted_selectors_choose_eligible_subtitles_of_the_target_language(probed, tmp_path):
    probed["ref.mkv"] = _streams((0, "video", "hevc", "und"), (1, "audio", "eac3", "eng"),
                                 (2, "subtitle", "dvb_subtitle", "fre"), (3, "subtitle", "subrip", "eng"),
                                 (4, "subtitle", "subrip", "fre"))
    probed["tgt.mkv"] = _streams((0, "audio", "ac3", "fre"), (1, "subtitle", "dvb_subtitle", "fre"),
                                 (2, "subtitle", "ass", "fre"))
    ref, tgt = tmp_path / "ref.mkv", tmp_path / "tgt.mkv"
    # PGS placé avant le texte de même langue : jamais choisi d'office.
    assert default_sync_streams("ffprobe", ref, tgt, None, None) == ("0:4", "0:2", "subtitle")
    # Cible explicite : sa langue guide la référence ; référence explicite gardée telle quelle.
    probed["tgt.mkv"]["streams"][2]["tags"]["language"] = "eng"
    assert default_sync_streams("ffprobe", ref, tgt, None, "0:2") == ("0:3", "0:2", "subtitle")
    assert default_sync_streams("ffprobe", ref, tgt, "0:1", None) == ("0:1", "0:2", "audio")  # nature sondée


def test_omitted_reference_follows_the_target_language_read_in_a_playlist_stn_table(probed, tmp_path):
    """Playlist Blu-ray (FFprobe : aucune balise de langue, PID seul) : langues de sa table STN, en référence comme en
    cible ; le premier PGS (anglais) n'est pas choisi pour une cible française."""
    from tests.test_bluray import _make_bluray_tree, _mpls_bytes

    _root, playlist = _make_bluray_tree(tmp_path, playlist_id=4, streams=[
        ("video", 0x1011, "", 0x24), ("subtitle", 0x12A0, "eng", 0x90), ("subtitle", 0x12A1, "fra", 0x90)])
    probed[playlist.name] = {"format": {"start_time": "0"}, "streams": [
        {"index": 0, "id": "0x1011", "codec_type": "video", "codec_name": "hevc"},
        {"index": 1, "id": "0x12a0", "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"},
        {"index": 2, "id": "0x12a1", "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"}]}
    probed["tgt.mkv"] = _streams((0, "subtitle", "hdmv_pgs_subtitle", "eng"), (1, "subtitle", "hdmv_pgs_subtitle", "fre"))
    assert default_sync_streams("ffprobe", playlist, tmp_path / "tgt.mkv", None, "0:1") == ("0:2", "0:1", "subtitle")
    assert default_sync_streams("ffprobe", tmp_path / "tgt.mkv", playlist, None, "0:2") == ("0:1", "0:2", "subtitle")
    # Requête par la copie BACKUP aux langues inversées : la principale, que libbluray ouvre, fait foi.
    backup = playlist.parents[1] / "BACKUP" / "PLAYLIST" / playlist.name
    backup.parent.mkdir(parents=True)
    backup.write_bytes(_mpls_bytes([("00001", 10.0), ("00002", 5.5)], streams=[
        ("video", 0x1011, "", 0x24), ("subtitle", 0x12A0, "fra", 0x90), ("subtitle", 0x12A1, "eng", 0x90)]))
    assert default_sync_streams("ffprobe", backup, tmp_path / "tgt.mkv", None, "0:1") == ("0:2", "0:1", "subtitle")


def test_the_subtitle_probe_reports_the_pid_read_by_the_stn_language(monkeypatch, tmp_path):
    """Sonde des lecteurs : PID (``id``) de chaque flux demandé, d'où la langue STN d'une playlist."""
    seen: list[list[str]] = []
    monkeypatch.setattr(cues_mod, "_probe_json", lambda command, _cancel: seen.append(command) or {"streams": []})
    cues_mod.probe_subtitle_payload(tmp_path / "film.mkv", "ffprobe", None)
    entries = seen[0][seen[0].index("-show_entries") + 1]
    assert "stream=index,id," in entries


def test_language_specifier_target_resolved_by_the_probe(probed, monkeypatch, tmp_path):
    probed["ref.mkv"] = _streams((0, "subtitle", "subrip", "fre"), (1, "subtitle", "subrip", "eng"))
    probed["tgt.mkv"] = _streams((0, "subtitle", "subrip", "fre"), (1, "subtitle", "subrip", "eng"))
    seen: list[str] = []
    monkeypatch.setattr(cues_mod, "select_stream_probe",
                        lambda path, spec, *_a: seen.append(spec) or (True, [{"index": 1, "codec_type": "subtitle",
                                                                               "codec_name": "subrip"}]
                                                                       if spec == "s:m:language:eng" else []))
    assert default_sync_streams("ffprobe", tmp_path / "ref.mkv", tmp_path / "tgt.mkv", None,
                                "0:s:m:language:eng") == ("0:1", "0:s:m:language:eng", "subtitle")
    assert seen == ["s:m:language:eng"]  # forme acceptée par `ffprobe -select_streams` (sans index d'entrée)


def test_reference_without_text_subtitles_falls_back_to_audio_and_target_without_is_refused(probed, tmp_path):
    probed["ref.mkv"] = _streams((0, "audio", "truehd", "eng"), (1, "subtitle", "dvb_subtitle", "eng"))
    probed["tgt.mkv"] = _streams((0, "subtitle", "subrip", "eng"))
    assert default_sync_streams("ffprobe", tmp_path / "ref.mkv", tmp_path / "tgt.mkv", None, None) == (
        "0:0", "0:0", "audio")
    with pytest.raises(SubtitleSyncError, match=r"Aucune piste de sous-titres \(texte, PGS, VobSub\)"):
        default_sync_streams("ffprobe", tmp_path / "tgt.mkv", tmp_path / "ref.mkv", None, None)


# ── Opération sync.scan et CLI ──────────────────────────────────────────────────────────────────────────────────


def _ctx(ports=None):
    from core.service import ExecutionContext, ListSink

    sink = ListSink()
    config = SimpleNamespace(tool_ffprobe="ffprobe", tool_ffmpeg="ffmpeg", tool_mediainfo="mediainfo",
                             sync_cadence_auto_apply=True, sync_cadence_audio_method="auto")
    return ExecutionContext.create(config, sink, ports=ports or {}), sink


def _call(request: dict, ports=None):
    from core.service.catalog import CATALOG
    from core.service.operations import call

    ctx, sink = _ctx(ports)
    return call(CATALOG, "sync.scan", request, ctx), sink


def test_service_text_measure_reports_subtitle_match_and_audio_omits_it(tmp_path):
    film = _film()
    ref, tgt = _srt(tmp_path / "ref.srt", film), _srt(tmp_path / "tgt.srt", _shifted(film, -400))
    result, _sink = _call({"ref": str(ref), "target": str(tgt), "type": "subtitle", "cadence_auto": False})
    payload = result.to_dict()
    match = payload["subtitle_match"]
    assert match["method"] == "text" and match["pairs"] >= 100 and abs(match["median_delta_ms"]) <= 1
    assert match["review_zones"] == [] and match["cadence_provenance"] == "none"
    assert abs(payload["calibration"]["segments"][0]["shift_ms"] - 400) <= 1

    scanner = SimpleNamespace(scan=lambda *a, **k: SyncCalibration.linear(120.0))
    (tmp_path / "a.mkv").touch()
    (tmp_path / "b.mkv").touch()
    audio, _sink = _call({"ref": str(tmp_path / "a.mkv"), "target": str(tmp_path / "b.mkv"), "type": "audio",
                          "cadence_auto": False}, ports={"audio_scanner": lambda: scanner})
    assert "subtitle_match" not in audio.to_dict()  # omis, jamais null


def test_result_schema_never_announces_null_for_subtitle_match():
    from core.service.ops.sync import SyncScanResult

    schema = SyncScanResult.json_schema()
    prop = schema["properties"]["subtitle_match"]
    assert "subtitle_match" not in schema.get("required", [])
    assert prop["type"] == "object" and "anyOf" not in prop and "default" not in prop  # jamais null


def test_service_explicit_bitmap_target_is_a_validation_error(probed, tmp_path):
    from core.service.errors import ApiError, ErrorCode

    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).touch()
        probed[name] = _streams((0, "subtitle", "subrip", "eng"), (1, "subtitle", "dvb_subtitle", "eng"))
    with pytest.raises(ApiError) as caught:
        _call({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": "subtitle",
               "stream_ref": "0:0", "stream_target": "0:1"}, ports={"video_fps": lambda _path: None})
    assert caught.value.code is ErrorCode.VALIDATION and "image non pris en charge" in str(caught.value)


def _cli(argv: list[str], capsys, fmt: str = "text"):
    from cli.hybrid import cmd_sync_scan
    from cli.logging import Logger
    from cli.parser import build_parser
    from core.config import AppConfig

    args = build_parser().parse_args(argv)
    assert cmd_sync_scan(args, AppConfig(), Logger(fmt=fmt)) == 0
    return capsys.readouterr().out.strip()  # stdout : réponse seule (journal et événements sur stderr)


def test_cli_stdout_and_output_json_keep_the_calibration_only(tmp_path, capsys):
    film = _film()
    ref, tgt = _srt(tmp_path / "ref.srt", film), _srt(tmp_path / "tgt.srt", _shifted(film, 300))
    out = tmp_path / "cal.json"
    line = _cli(["sync-scan", "--ref", str(ref), "--target", str(tgt), "--type", "subtitle", "--no-cadence-auto",
                 "--output-json", str(out)], capsys)
    printed = json.loads(line)
    assert printed == json.loads(out.read_text(encoding="utf-8")) and "subtitle_match" not in printed
    assert SyncCalibration.from_dict(printed).segments == (SyncSegment(0, printed["segments"][0]["shift_ms"]),)


def test_cli_events_envelope_carries_subtitle_match_only_when_it_applies(tmp_path, capsys, monkeypatch):
    film = _film(10, seed=5)  # repli historique : champ présent, méthode « correlation »
    ref, tgt = _srt(tmp_path / "ref.srt", film), _srt(tmp_path / "tgt.srt", _shifted(film, 300))
    envelope = json.loads(_cli(["sync-scan", "--ref", str(ref), "--target", str(tgt), "--type", "subtitle",
                                "--no-cadence-auto", "--log-format", "events"], capsys, fmt="events"))
    assert envelope["result"]["subtitle_match"]["method"] == "correlation"
    assert "segments" in envelope["result"]["calibration"]

    scanner = SimpleNamespace(scan=lambda *a, **k: SyncCalibration.linear(80.0))
    monkeypatch.setattr("cli.hybrid.scanner", lambda args, conf: scanner)
    monkeypatch.setattr("cli.hybrid.detect_stream_kind", lambda *a, **k: "audio")
    (tmp_path / "a.mkv").touch()
    (tmp_path / "b.mkv").touch()
    envelope = json.loads(_cli(["sync-scan", "--ref", str(tmp_path / "a.mkv"), "--target", str(tmp_path / "b.mkv"),
                                "--no-cadence-auto", "--log-format", "events"], capsys, fmt="events"))
    assert "subtitle_match" not in envelope["result"]


# ── Jobs : nature de la paire mesurée d'office ──────────────────────────────────────────────────────────────────


def _entry(tid: int, kind: str, codec: str, language: str, file_id: str) -> TrackEntry:
    return TrackEntry(tid, kind, codec.upper(), "", language, "", file_id=file_id, orig_codec=codec)


def test_pair_kind_prefers_audio_then_eligible_subtitles():
    from core.jobs.source_sync import _pair_kind

    audio = _entry(0, "audio", "eac3", "eng", "a")
    srt = _entry(1, "subtitle", "subrip", "eng", "a")
    pgs = _entry(2, "subtitle", "dvb_subtitle", "eng", "a")
    assert _pair_kind([audio, srt], [audio, srt]) == "audio"
    assert _pair_kind([audio, srt], [pgs, srt]) == "subtitle"
    assert _pair_kind([audio, pgs], [srt]) is None  # référence audio : mesure acoustique (règle de pick_track)
    assert _pair_kind([audio, srt], [pgs]) is None


def _resolve_all(tmp_path, master: list[TrackEntry], donor: list[TrackEntry]) -> list:
    from core.jobs import source_sync
    from core.jobs.source_sync import resolve_syncs, sync_specs

    seen: list = []
    sources = [SourceInput(tmp_path / "m.mkv", 0, master), SourceInput(tmp_path / "d.mkv", 1, donor)]
    original = source_sync.measure_pair
    source_sync.measure_pair = lambda ref, ref_track, target, target_track, **k: (
        seen.append((ref_track, target_track, k["kind"])) or SyncCalibration.linear(200))
    try:
        resolve_syncs({"sync_subtitles": "mirror", "sync_mode": "container"}, sources,
                      sync_specs({"sources": [{}, {}]}, auto_sync_all=True), [], config=None, options=None,
                      logger=SimpleNamespace(emit=lambda *a, **k: None), apply=lambda *_a: None)
    finally:
        source_sync.measure_pair = original
    return seen


def test_auto_sync_all_measures_audio_pairs_first_and_subtitle_only_donors_on_subtitles(tmp_path):
    master = [_entry(0, "audio", "eac3", "eng", "m"), _entry(1, "subtitle", "dvb_subtitle", "fre", "m"),
              _entry(2, "subtitle", "subrip", "fre", "m")]
    donor = [_entry(0, "audio", "ac3", "fre", "d"), _entry(1, "subtitle", "subrip", "fre", "d")]
    assert [(r.mkv_tid, t.mkv_tid) for r, t, _k in _resolve_all(tmp_path, master, donor)] == [(0, 0)]
    subtitles_only = [_entry(0, "subtitle", "dvb_subtitle", "fre", "d"), _entry(1, "subtitle", "ass", "fre", "d")]
    ((reference, target, _kind),) = _resolve_all(tmp_path, master, subtitles_only)
    assert (reference.mkv_tid, target.mkv_tid) == (2, 1)  # SRT de la référence, jamais son PGS ni son audio


# ── Hybrid : sous-titre texte choisi avant un PGS de même langue ────────────────────────────────────────────────


def test_hybrid_matrix_measures_text_subtitles_before_bitmaps(tmp_path, monkeypatch):
    from tests.test_hybrid_sync_unavailable import _prepare

    seen: list = []

    def spy(_self, ref_path, ref_tid, donor_path, target_tid, **kwargs):
        seen.append((ref_tid, target_tid, kwargs["is_ref_sub"]))
        excluded.append(kwargs["excluded"])
        return SubtitleSyncMeasurement.unpaired(SyncCalibration.linear(40), method="text", confidence=1.0)

    excluded: list = []
    master = [TrackEntry(0, "video", "HEVC", "", "", "", file_id="src0"),
              _entry(1, "subtitle", "dvb_subtitle", "fre", "src0"), _entry(2, "subtitle", "subrip", "fre", "src0")]
    donor = [_entry(0, "subtitle", "dvb_subtitle", "fre", "src1"), _entry(1, "subtitle", "subrip", "fre", "src1")]
    monkeypatch.setattr("tests.test_hybrid_sync_unavailable.measured", lambda _result, **_k: spy)
    _prepare(tmp_path, monkeypatch, master, [donor])
    assert seen == [(2, 1, True)]
    # Couples ignorés dans le Synchro Studio (options du Hybrid Studio seulement) : transmis à la mesure.
    ignored = frozenset({(("m#2", 4), ("d#1", 4))})
    options = SimpleNamespace(sync_mode="physical", excluded_cue_pairs=ignored)
    _prepare(tmp_path, monkeypatch, master, [donor], options=options)
    assert excluded == [(), ignored]


# ── Panneau Conteneur : mesure sous-titre en miroir, politique des sous-titres image ────────────────────────────


@pytest.fixture
def mirror(qt_app, tmp_path):
    from core.config import AppConfig
    from tests.test_remux import _COLOR_A, _audio, _file_info, _subtitle, _track
    from ui.panels.remux_panel import RemuxPanel, SourceFile

    panel = RemuxPanel(AppConfig())
    tracks: dict[str, list[TrackEntry]] = {}
    for name in ("A", "B", "C"):
        path = tmp_path / f"{name}.mkv"
        path.touch()
        entries = [_track(1, "audio", file_id=name), _track(2, "subtitle", codec="SRT", file_id=name)]
        entries[1].orig_codec = "subrip"
        subs = [_subtitle(index=2)]
        if name == "B":
            pgs = _track(3, "subtitle", codec="DVB", file_id=name)
            pgs.orig_codec = "dvb_subtitle"
            entries.append(pgs)
            subs.append(_subtitle(index=3, codec="dvb_subtitle"))
        info = _file_info(path=path, audios=[_audio(index=1)], subs=subs)
        panel._source_files.append(SourceFile(id=name, path=path, color=_COLOR_A, info=info, tracks=entries))
        panel._source_names[name] = f"{name}.mkv"
        panel._source_colors[name] = _COLOR_A
        panel._track_table.append_tracks(_COLOR_A, entries)
        tracks[name] = entries
    logs: list[tuple[str, str]] = []
    panel.log_message.connect(lambda level, text: logs.append((level, text)))
    finished: list = []
    panel.subtitle_sync_finished.connect(lambda ok, info: finished.append(ok))
    yield panel, tracks, logs, finished
    panel.close()


def _current(panel, entry: TrackEntry) -> TrackEntry:
    return next(track for track in panel._track_table.current_tracks() if track.entry_id == entry.entry_id)


def test_subtitle_measure_in_mirror_moves_the_source_and_forces_bitmaps_offset(mirror):
    panel, tracks, _logs, finished = mirror
    audio, srt, pgs = tracks["B"]
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    assert finished == [True]
    assert panel._sync_links["B"].measured_kind == "subtitle"
    assert audio.time_shift_ms == srt.time_shift_ms == pgs.time_shift_ms == 600
    assert pgs.sync_rewrite_mode == "offset" and not pgs.sync_own


def test_proposal_on_an_own_subtitle_keeps_it_own(mirror):
    panel, tracks, _logs, finished = mirror
    audio, srt, _pgs = tracks["B"]
    # Synchro propre (`user`) en miroir, comme restaurée d'une session ou d'un job exact.
    srt.sync_own, srt.sync_calibration, srt.time_shift_ms = "user", SyncCalibration.linear(100).to_dict(), 100
    panel._own_sync_entry_ids.add(srt.entry_id)
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 450, 0.9, None)
    assert finished == [True] and srt.time_shift_ms == 450 and srt.sync_own == "user"
    assert audio.time_shift_ms == 0 and "B" not in panel._sync_links  # jamais rattachée à sa source


def test_subtitle_link_survives_the_session_and_a_cut_reference_protects_the_bitmap(mirror, tmp_path):
    from ui.panels.remux_panel.functions import workflow

    panel, tracks, logs, _finished = mirror
    _audio, srt, pgs = tracks["B"]
    panel._output_edit.setText(str(tmp_path / "out.mkv"))
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    session = workflow._session_job(panel)
    links = session["_muxiveo_session"]["sync_links"]
    assert links["1"]["measured_kind"] == "subtitle"
    workflow.restore(panel, panel.collect_config(), [source.info for source in panel._source_files],
                     session["_muxiveo_session"])
    assert panel._sync_links[panel._source_files[1].id].measured_kind == "subtitle"
    pgs = _current(panel, pgs)
    # La référence reçoit une coupe : la source B redevient complexe, le PGS garde sa position (protégé).
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(60_000, -1_500)))
    panel._on_audio_sync_done(tracks["A"][0].entry_id, tracks["C"][0].entry_id, 0, 0.95, cuts)
    pgs = _current(panel, pgs)
    assert pgs.sync_own == "protected" and panel._track_calibration(pgs) == SyncCalibration.linear(600)
    assert any(level == "WARN" and "#3" in text for level, text in logs)
    from core.workflows.remux import RemuxWorkflow
    from core.workflows.sync_ownership import output_position, position_config

    config = panel.collect_config()
    remux = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True)
    remux._is_dir_writable = lambda *_a: True  # type: ignore[method-assign]
    plan = remux.compile_plan(config)  # aperçu
    assert remux.validate(config, plan=plan) == []  # lancement : aucun refus (PGS protégé, coupes réécrites)
    index = next(i for i, source in enumerate(config.sources) if any(t.entry_id == pgs.entry_id for t in source.tracks))
    exported = next(t for t in config.sources[index].tracks if t.entry_id == pgs.entry_id)
    assert output_position(position_config(config), exported, index) == SyncCalibration.linear(600)
    assert config.sync_calibrations.get(str(index))  # la source garde ses coupes (audio, SRT réécrits)


def test_old_sessions_without_nature_are_audio_links(mirror):
    from core.workflows.sync_links import SyncLink

    panel, _tracks, _logs, _finished = mirror
    assert SyncLink("A", "x", SyncCalibration.linear(0)).measured_kind == "audio"
    panel._sync_links["B"] = SyncLink("A", "x", SyncCalibration.linear(0))
    assert panel._subtitle_policy_bitmaps("B") == []


# ── Parité : même paire, mêmes options ──────────────────────────────────────────────────────────────────────────


def test_jobs_service_and_direct_measure_agree_on_the_same_pair(tmp_path):
    """Clic droit et Synchro Studio appellent ``measure`` avec ces options : jobs et ``sync.scan`` en rendent la
    même calibration."""
    from core.jobs.source_sync import measure_pair

    film = _film(seed=11)
    ref, tgt = _srt(tmp_path / "ref.srt", film), _srt(tmp_path / "tgt.srt", _shifted(film, -900))
    direct = _scanner().measure(ref, 0, tgt, 0, detect_cuts=False).calibration
    ref_track = _entry(0, "subtitle", "subrip", "fre", "r")
    tgt_track = _entry(0, "subtitle", "subrip", "fre", "t")
    job = measure_pair(SourceInput(ref, 0, [ref_track]), ref_track, SourceInput(tgt, 1, [tgt_track]), tgt_track,
                       kind="subtitle", mode="auto", config=SimpleNamespace(tool_ffmpeg="ffmpeg",
                                                                            tool_ffprobe="ffprobe"),
                       options=None, logger=SimpleNamespace(emit=lambda *a, **k: None))
    service, _sink = _call({"ref": str(ref), "target": str(tgt), "type": "subtitle"})
    assert job == direct == SyncCalibration.from_dict(service.calibration)
    assert abs(direct.segments[0].shift_ms - 900) <= 1


# ── Relecture n° 1 ──────────────────────────────────────────────────────────────────────────────────────────────


def test_acoustic_branch_compares_cues_on_the_explicit_cadence_times(monkeypatch, tmp_path):
    """Référence audio, conversion cochée au Synchro Studio : répliques de la cible converties avant la corrélation
    (ancien ``scan(target_time_scale=…)``), conversion portée par la calibration."""
    from core.workflows.cadence import manual_cadence_choices

    pal = next(choice for choice in manual_cadence_choices() if abs(choice.time_stretch_ratio - 25 / 24) < 1e-3)
    target = _srt(tmp_path / "tgt.srt", [(24_000.0, 25_000.0, "Une réplique assez longue")])
    seen: list[float] = []
    monkeypatch.setattr(SubtitleSyncScanner, "acoustic_calibration",
                        lambda self, ref, idx, cues, **k: (seen.append(cues[0].start_ms) or SyncCalibration.linear(0),
                                                           0.9))
    measurement = _scanner().measure(tmp_path / "ref.mkv", "0:a:0", target, 0, is_ref_sub=False,
                                     cadence=CadenceOptions(explicit=pal))
    assert seen == [pytest.approx(24_000.0 * pal.time_stretch_ratio)]
    assert measurement.calibration.cadence_mismatch == pal
    _scanner().measure(tmp_path / "ref.mkv", "0:a:0", target, 0, is_ref_sub=False, cadence=CadenceOptions())
    assert seen[-1] == 24_000.0  # rapport jamais déduit d'une corrélation acoustique


def test_track_info_carries_the_original_codec():
    from core.workflows.subtitle_sync_scan import SubtitleTrackInfo

    info = SubtitleTrackInfo.of(_entry(2, "subtitle", "hdmv_pgs_subtitle", "eng", "a"), element_count=12)
    assert info == SubtitleTrackInfo("hdmv_pgs_subtitle", "eng", 12)


def test_service_probes_each_file_once_for_streams_and_measure(monkeypatch, tmp_path):
    from tests.test_subtitle_cues import _block, _mkv, _payload
    from tests.test_subtitle_cues import _track as _ebml_track

    film = _film(60, seed=13)
    clusters = []
    for first in range(0, len(film), 5):
        base = int(film[first][0])
        clusters.append((base, [(_block(1, int(a) - base, 0x80, text.encode()), int(b - a))
                                for a, b, text in film[first:first + 5]]))
    ref, tgt = tmp_path / "ref.mkv", tmp_path / "tgt.mkv"
    _mkv(ref, [_ebml_track(1, "S_TEXT/UTF8")], clusters)
    _mkv(tgt, [_ebml_track(1, "S_TEXT/UTF8")], clusters)
    calls: list[Path] = []
    monkeypatch.setattr(cues_mod, "probe_subtitle_payload",
                        lambda p, *_a: calls.append(Path(p)) or _payload(origin="0.000000"))
    result, _sink = _call({"ref": str(ref), "target": str(tgt), "type": "subtitle"},
                          ports={"video_fps": lambda _path: None})
    assert sorted(calls) == [ref, tgt] and result.to_dict()["subtitle_match"]["method"] == "text"


def test_jobs_reference_follows_the_target_language_and_falls_back_to_audio(tmp_path):
    master = [_entry(0, "audio", "eac3", "eng", "m"), _entry(1, "subtitle", "subrip", "fre", "m"),
              _entry(2, "subtitle", "subrip", "eng", "m")]
    donor = [_entry(0, "subtitle", "subrip", "eng", "d")]
    ((reference, target, _kind),) = _resolve_all(tmp_path, master, donor)
    assert (reference.mkv_tid, target.mkv_tid) == (2, 0)
    from core.jobs import source_sync

    audio_only = [_entry(0, "audio", "eac3", "eng", "m")]
    sources = [SourceInput(tmp_path / "m.mkv", 0, audio_only), SourceInput(tmp_path / "d.mkv", 1, donor)]
    seen: list = []
    original = source_sync.measure_pair
    source_sync.measure_pair = lambda ref, ref_track, *a, **k: seen.append(ref_track) or SyncCalibration.linear(0)
    try:
        source_sync.resolve_syncs({"sync_subtitles": "mirror", "sync_mode": "container"}, sources,
                                  {1: {"reference": 0, "type": "subtitle"}}, [], config=None, options=None,
                                  logger=SimpleNamespace(emit=lambda *a, **k: None), apply=lambda *_a: None)
    finally:
        source_sync.measure_pair = original
    assert seen == [audio_only[0]]  # aucun sous-titre texte : mesure acoustique


def test_dynamic_sync_and_hybrid_pairs_share_the_language_rule(tmp_path, monkeypatch):
    from core.jobs import dynamic_sync

    master = [_entry(0, "subtitle", "subrip", "fre", "m"), _entry(1, "subtitle", "subrip", "eng", "m")]
    donor = [_entry(0, "subtitle", "subrip", "eng", "d")]
    seen: list = []
    monkeypatch.setattr(dynamic_sync, "measure_pair",
                        lambda ref, ref_track, *a, **k: seen.append(ref_track) or SyncCalibration.linear(0))
    dynamic_sync.perform_dynamic_sync([SourceInput(tmp_path / "m.mkv", 0, master),
                                       SourceInput(tmp_path / "d.mkv", 1, donor)], [], None, None,
                                      SimpleNamespace(emit=lambda *a, **k: None))
    assert seen == [master[1]]


def test_hybrid_pairs_keep_the_video_ratio_as_a_candidate_without_auto_conversion(tmp_path, monkeypatch):
    from core.jobs.hybrid_pairs import HybridOptions, HybridSteps, prepare_pair
    from core.jobs.options import CommonOptions
    from core.workflows.cadence import detect_cadence_from_metadata
    from core.workflows.hybrid import HybridPair
    from core.workflows.remux_models import RemuxConfig

    master = [TrackEntry(0, "video", "HEVC", "", "und", "", file_id="src0"),
              _entry(1, "subtitle", "subrip", "fre", "src0"), _entry(2, "subtitle", "subrip", "eng", "src0")]
    donor = [TrackEntry(0, "video", "HEVC", "", "und", "", file_id="src1"), _entry(1, "subtitle", "subrip", "eng",
                                                                                   "src1")]
    fps = {"m.mkv": "24/1", "d.mkv": "25/1"}
    monkeypatch.setattr("core.workflows.hybrid_matrix._extract_source_video_fps", lambda source: fps[source.path.name])
    seen: list = []

    def spy(_self, ref_path, ref_tid, donor_path, target_tid, **kwargs):
        seen.append((ref_tid, kwargs["cadence"]))
        return SubtitleSyncMeasurement.unpaired(SyncCalibration.linear(0), method="text", confidence=1.0)

    monkeypatch.setattr(SubtitleSyncScanner, "measure", spy)

    def build(job, config, options, logger, **_k):
        sources = [SourceInput(tmp_path / "m.mkv", 0, master), SourceInput(tmp_path / "d.mkv", 1, donor)]
        return RemuxConfig(sources, tmp_path / "o.mkv", [(0, 0), (0, 1), (0, 2), (1, 1)])

    steps = HybridSteps(build=build, load_profile=None, build_profile=None, audio_scanner=None,  # type: ignore[arg-type]
                        run=None, preview=None)  # type: ignore[arg-type]
    options = HybridOptions(tmp_path, CommonOptions(sync_mode="container", cadence_auto=False))
    prepare_pair(HybridPair(tmp_path / "m.mkv", tmp_path / "d.mkv", 1, 1), options,
                 SimpleNamespace(tool_ffmpeg="ffmpeg", tool_ffprobe="ffprobe"),  # type: ignore[arg-type]
                 SimpleNamespace(emit=lambda *a, **k: None), steps)  # type: ignore[arg-type]
    ((reference, cadence),) = seen
    assert reference == 2  # même langue que la cible
    assert cadence.video == detect_cadence_from_metadata("24/1", "25/1") and not cadence.video_auto


def _studio_validates(panel, monkeypatch, target, reference, result: SyncCalibration):
    from PySide6.QtWidgets import QDialog

    from ui.panels.remux_panel.widgets import sync_studio_dialog as studio_module

    class _Studio:
        def __init__(self, *_a, **kwargs):
            self.kwargs = kwargs

        def exec(self):
            return QDialog.DialogCode.Accepted

        def result_calibration(self):
            return result, round(result.segments[0].shift_ms)

    monkeypatch.setattr(studio_module, "SyncStudioDialog", _Studio)
    monkeypatch.setattr("ui.panels.remux_panel.panel._AudioSyncReferenceDialog",
                        lambda choices, **_k: SimpleNamespace(exec=lambda: QDialog.DialogCode.Accepted,
                                                              selected_entry=lambda: reference))
    panel._on_sync_studio_requested(target)


def test_studio_validation_on_a_mirrored_subtitle_protects_the_bitmaps(mirror, monkeypatch):
    panel, tracks, logs, _finished = mirror
    audio, srt, pgs = tracks["B"]
    cuts = SyncCalibration((SyncSegment(0, 200), SyncSegment(60_000, 400)))
    _studio_validates(panel, monkeypatch, srt, tracks["A"][1], cuts)
    assert panel._sync_links["B"].measured_kind == "subtitle"
    assert pgs.sync_own == "protected" and panel._track_calibration(pgs) == SyncCalibration.linear(0)
    assert panel._track_calibration(audio).segments == cuts.segments
    assert any(level == "WARN" and "#3" in text for level, text in logs)


def test_review_proposal_on_an_own_subtitle_keeps_it_own(mirror, monkeypatch):
    panel, tracks, _logs, finished = mirror
    audio, srt, _pgs = tracks["B"]
    srt.sync_own, srt.sync_calibration, srt.time_shift_ms = "user", SyncCalibration.linear(100).to_dict(), 100
    panel._own_sync_entry_ids.add(srt.entry_id)
    monkeypatch.setattr(panel, "_confirm_coherent_sync", lambda *_a: "apply")
    panel._on_subtitle_sync_review(srt.entry_id, tracks["A"][1].entry_id, SyncCalibration.linear(450),
                                   ((58_000.0, 62_000.0),))
    assert finished == [True] and srt.time_shift_ms == 450 and srt.sync_own == "user"
    assert audio.time_shift_ms == 0 and "B" not in panel._sync_links
    monkeypatch.setattr(panel, "_confirm_coherent_sync", lambda *_a: "cancel")
    panel._on_subtitle_sync_review(srt.entry_id, tracks["A"][1].entry_id, SyncCalibration.linear(900),
                                   ((58_000.0, 62_000.0),))
    assert finished == [True, False] and srt.time_shift_ms == 450


def test_restored_session_remembers_the_forced_bitmap_offset(mirror, tmp_path):
    from ui.panels.remux_panel.functions import workflow

    panel, tracks, _logs, _finished = mirror
    _audio, srt, pgs = tracks["B"]
    panel._output_edit.setText(str(tmp_path / "out.mkv"))
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    session = workflow._session_job(panel)
    workflow.restore(panel, panel.collect_config(), [source.info for source in panel._source_files],
                     session["_muxiveo_session"])
    pgs = _current(panel, pgs)
    assert pgs.sync_rewrite_mode == "offset" and pgs.entry_id in panel._policy_offset_ids
    # Une mesure audio remplace le lien : le décalage forcé par la politique est retiré, comme avant restauration.
    audio = _current(panel, tracks["B"][0])
    panel._on_audio_sync_done(audio.entry_id, _current(panel, tracks["A"][0]).entry_id, 300, 0.95, None)
    assert _current(panel, pgs).sync_rewrite_mode == ""


# ── Relecture n° 2 ──────────────────────────────────────────────────────────────────────────────────────────────


def test_track_sync_reference_is_never_the_target_itself(tmp_path):
    from core.jobs import source_sync

    tracks = [_entry(1, "subtitle", "subrip", "fre", "m"), _entry(2, "subtitle", "subrip", "eng", "m")]
    sources = [SourceInput(tmp_path / "m.mkv", 0, tracks)]
    seen: list = []
    original = source_sync.measure_pair
    source_sync.measure_pair = lambda ref, ref_track, *a, **k: seen.append(ref_track) or SyncCalibration.linear(0)
    try:
        source_sync.resolve_syncs({"sync_subtitles": "mirror", "sync_mode": "container"}, sources, {},
                                  [({"sync": {"reference": 0}}, tracks[1])], config=None, options=None,
                                  logger=SimpleNamespace(emit=lambda *a, **k: None), apply=lambda *_a: None)
    finally:
        source_sync.measure_pair = original
    assert seen == [tracks[0]]


def test_sync_scan_streams_compare_base_languages_and_skip_the_target_in_the_same_file(probed, tmp_path):
    probed["ref.mkv"] = _streams((0, "subtitle", "subrip", "fre"), (1, "subtitle", "subrip", "en-US"))
    probed["tgt.mkv"] = _streams((0, "subtitle", "subrip", "eng"))
    assert default_sync_streams("ffprobe", tmp_path / "ref.mkv", tmp_path / "tgt.mkv", None, None) == (
        "0:1", "0:0", "subtitle")
    probed["one.mkv"] = _streams((0, "subtitle", "subrip", "eng"), (1, "subtitle", "subrip", "eng"))
    one = tmp_path / "one.mkv"
    assert default_sync_streams("ffprobe", one, one, None, None) == ("0:1", "0:0", "subtitle")


def test_language_specifier_is_selected_once_for_streams_and_reading(probed, monkeypatch, tmp_path):
    from core.workflows.preparation_cache import PreparationCache

    probed["tgt.mkv"] = _streams((0, "subtitle", "subrip", "fre"), (1, "subtitle", "subrip", "eng"))
    (tmp_path / "tgt.mkv").write_bytes(b"x")
    calls: list[str] = []
    monkeypatch.setattr(cues_mod, "_select_streams", lambda path, spec, *_a: calls.append(spec) or [1])
    cache = PreparationCache()
    for _ in range(2):
        assert cues_mod.select_subtitle_streams(tmp_path / "tgt.mkv", "s:m:language:eng", "ffprobe", None,
                                                cache) == [1]
    assert calls == ["s:m:language:eng"]


def test_studio_keeps_a_remembered_cadence_refusal(qt_app, tmp_path, monkeypatch):
    from typing import Any, cast

    from PySide6.QtCore import QCoreApplication

    from core.workflows.cadence import detect_cadence_from_metadata
    from ui.panels.remux_panel.widgets import sync_studio_dialog as studio_module

    monkeypatch.setattr(studio_module.SyncStudioDialog, "_load_segment_audio_async", lambda *_a, **_k: None)
    monkeypatch.setattr(studio_module.SyncStudioDialog, "_resolve_cadence_method", lambda *_a, **_k: None)
    options: list = []
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda _self, *_a, cadence=None, **_k: options.append(cadence)
                        or SubtitleSyncMeasurement.unpaired(SyncCalibration.linear(0), method="text", confidence=1.0))
    hint = detect_cadence_from_metadata("24/1", "25/1")
    sub = TrackEntry(3, "subtitle", "SubRip", "", "fre", "VF", file_id="B")
    ref = TrackEntry(2, "subtitle", "SubRip", "", "fre", "VF", file_id="A")
    for declined in (True, False):
        dialog = studio_module.SyncStudioDialog(
            target_entry=sub, target_source_path=tmp_path / "b.mkv", target_stream_index=3,
            reference_entry=ref, reference_source_path=tmp_path / "a.mkv", reference_stream_index=2,
            cadence_hint=hint, apply_cadence_hint=False, cadence_declined=declined,
        )
        assert dialog.cadence_declined is declined
        dialog._executor = cast(Any, SimpleNamespace(submit=lambda callback: callback(), shutdown=lambda **_k: None))
        dialog._run_auto_subtitle_sync()
        QCoreApplication.processEvents()
        dialog.close()
    refused, candidate = options
    assert refused.refused and refused.video is None  # refus mémorisé : aucune conversion essayée
    assert candidate.video == hint and not candidate.video_auto and not candidate.refused


# ── Relecture n° 3 ──────────────────────────────────────────────────────────────────────────────────────────────


def test_right_click_respects_a_remembered_refusal_without_video_ratio(mirror, monkeypatch):
    from PySide6.QtWidgets import QDialog

    panel, tracks, _logs, _finished = mirror
    srt = tracks["B"][1]
    options: list = []
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda _self, *_a, cadence=None, **_k: options.append(cadence)
                        or SubtitleSyncMeasurement.unpaired(SyncCalibration.linear(0), method="text", confidence=1.0))
    monkeypatch.setattr(panel._executor, "submit", lambda callback: callback())
    monkeypatch.setattr("ui.panels.remux_panel.panel._AudioSyncReferenceDialog",
                        lambda choices, **_k: SimpleNamespace(exec=lambda: QDialog.DialogCode.Accepted,
                                                              selected_entry=lambda: tracks["A"][1]))
    panel._cadence_declined_source_ids = {"B"}
    panel._on_subtitle_sync_requested(srt)
    panel._cadence_declined_source_ids = set()
    panel._on_subtitle_sync_requested(srt)
    refused, free = options
    assert refused.refused and not free.refused and free.video is None


def test_explicit_reference_excludes_itself_from_the_target_and_gives_its_nature(probed, monkeypatch, tmp_path):
    probed["one.mkv"] = _streams((0, "audio", "eac3", "fre"), (1, "subtitle", "subrip", "eng"),
                                 (2, "subtitle", "subrip", "eng"))
    one = tmp_path / "one.mkv"
    assert default_sync_streams("ffprobe", one, one, "0:s:0", None) == ("0:s:0", "0:2", "subtitle")
    assert default_sync_streams("ffprobe", one, one, "0:0", "0:2") == ("0:0", "0:2", "audio")
    from core.workflows.preparation_cache import PreparationCache

    calls: list[str] = []
    monkeypatch.setattr(cues_mod, "_select_streams", lambda path, spec, *_a: calls.append(spec) or [0])
    (tmp_path / "one.mkv").write_bytes(b"x")
    cache = PreparationCache()
    assert default_sync_streams("ffprobe", one, one, "0:m:language:fre", "0:2", cache=cache)[2] == "audio"
    assert cues_mod.select_subtitle_streams(one, "m:language:fre", "ffprobe", None, cache) == [0]
    assert calls == ["m:language:fre"]  # nature de la référence puis lecture : une seule sonde


def test_service_reads_video_cadence_from_the_shared_probe(monkeypatch, tmp_path):
    from core.service.ops.sync import _video_fps

    payload = _streams((0, "video", "mjpeg", "und"), (1, "video", "hevc", "und"), (2, "subtitle", "subrip", "eng"))
    payload["streams"][0]["disposition"] = {"attached_pic": 1}
    payload["streams"][1]["avg_frame_rate"] = "24000/1001"
    calls: list = []
    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", lambda p, *_a: calls.append(p) or payload)
    monkeypatch.setattr("core.inspector.FileInspector.inspect", lambda *_a, **_k: pytest.fail("inspection inutile"))
    (tmp_path / "f.mkv").write_bytes(b"x")
    from core.workflows.preparation_cache import PreparationCache

    ctx, _sink = _ctx()
    cache = PreparationCache()
    assert _video_fps(ctx, tmp_path / "f.mkv", lambda *a, **k: None, cache) == "24000/1001"
    assert _video_fps(ctx, tmp_path / "f.mkv", lambda *a, **k: None, cache) == "24000/1001"
    assert len(calls) == 1


def test_studio_drops_a_result_when_the_conversion_is_refused_during_the_analysis(qt_app, tmp_path, monkeypatch):
    from core.workflows.cadence import detect_cadence_from_metadata
    from ui.panels.remux_panel.widgets import sync_studio_dialog as studio_module

    monkeypatch.setattr(studio_module.SyncStudioDialog, "_load_segment_audio_async", lambda *_a, **_k: None)
    monkeypatch.setattr(studio_module.SyncStudioDialog, "_resolve_cadence_method", lambda *_a, **_k: None)
    hint = detect_cadence_from_metadata("24/1", "25/1")
    dialog = studio_module.SyncStudioDialog(
        target_entry=TrackEntry(3, "subtitle", "SubRip", "", "fre", "", file_id="B"),
        target_source_path=tmp_path / "b.mkv", target_stream_index=3,
        reference_entry=TrackEntry(2, "subtitle", "SubRip", "", "fre", "", file_id="A"),
        reference_source_path=tmp_path / "a.mkv", reference_stream_index=2,
        cadence_hint=hint, apply_cadence_hint=False,
    )
    dialog._executor = SimpleNamespace(submit=lambda _callback: None, shutdown=lambda **_k: None)  # type: ignore
    dialog._run_auto_subtitle_sync()
    dialog.cadence_check.setChecked(True)
    dialog.cadence_check.setChecked(False)  # refus exprimé pendant l'analyse
    assert dialog.cadence_declined
    measured = replace(SyncCalibration.linear(600), cadence_mismatch=hint)
    assert dialog._on_auto_sub_sync_ready(measured) is False
    assert dialog.cadence_declined and dialog.current_calibration.active_cadence is None
    dialog.close()


# ── Relecture n° 4 ──────────────────────────────────────────────────────────────────────────────────────────────


def test_text_file_selectors_never_compare_a_stream_with_itself(probed, tmp_path):
    srt = tmp_path / "one.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nBonjour\n", encoding="utf-8")
    with pytest.raises(SubtitleSyncError, match="Aucune autre piste"):
        default_sync_streams("ffprobe", srt, srt, "0:s", None)
    with pytest.raises(SubtitleSyncError, match="Aucune piste de référence"):
        default_sync_streams("ffprobe", srt, srt, None, "0:s:0?")
    with pytest.raises(SubtitleSyncError, match="même flux"):
        default_sync_streams("ffprobe", srt, srt, "0:s", "0:s:0?")
    probed["one.mkv"] = _streams((0, "subtitle", "subrip", "eng"), (1, "subtitle", "subrip", "eng"))
    one = tmp_path / "one.mkv"
    with pytest.raises(SubtitleSyncError, match="même flux"):
        default_sync_streams("ffprobe", one, one, "0:1", "0:s:1?")


def test_reference_probe_failure_leaves_the_reading_decide(monkeypatch, tmp_path):
    import threading

    payloads = {"tgt.mkv": _streams((0, "audio", "ac3", "fre"), (1, "subtitle", "subrip", "fre"))}

    def probe(path, *_a):
        if Path(path).name not in payloads:
            raise cues_mod._ProbeRejected("sonde FFprobe en échec")
        return payloads[Path(path).name]

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", probe)
    ref, tgt = tmp_path / "ref.mkv", tmp_path / "tgt.mkv"
    assert default_sync_streams("ffprobe", ref, tgt, "0:a:0", None) == ("0:a:0", "0:1", "")
    cancel = threading.Event()
    cancel.set()
    monkeypatch.setattr(cues_mod, "probe_subtitle_payload",
                        lambda *_a: (_ for _ in ()).throw(SubtitleSyncError(cues_mod.CANCELLED_MESSAGE)))
    with pytest.raises(SubtitleSyncError):
        default_sync_streams("ffprobe", ref, tgt, "0:a:0", None, cancel_event=cancel)


def test_auto_type_shares_the_selector_probe_with_the_reading(probed, monkeypatch, tmp_path):
    from core.service.ops.sync import detect_stream_kind
    from core.workflows.preparation_cache import PreparationCache

    probed["f.mkv"] = _streams((0, "audio", "ac3", "fre"), (1, "subtitle", "subrip", "fre"))
    path = tmp_path / "f.mkv"
    path.write_bytes(b"x")
    calls: list[str] = []
    monkeypatch.setattr(cues_mod, "_select_streams", lambda _p, spec, *_a: calls.append(spec) or [1])
    cache = PreparationCache()
    assert detect_stream_kind("ffprobe", path, "0:m:language:fra", cache=cache) == "subtitle"
    assert cues_mod.select_subtitle_streams(path, cues_mod.ffprobe_stream_spec("0:m:language:fra"), "ffprobe",
                                            None, cache) == [1]
    assert calls == ["m:language:fra"]


def test_rejected_selector_is_remembered_but_a_launch_failure_is_not(monkeypatch, tmp_path):
    from core.workflows.preparation_cache import PreparationCache

    path = tmp_path / "f.mkv"
    path.write_bytes(b"x")
    calls: list[str] = []

    def rejected(_p, spec, *_a):
        calls.append(spec)
        raise cues_mod._ProbeRejected("sonde FFprobe en échec")

    monkeypatch.setattr(cues_mod, "_select_streams", rejected)
    cache = PreparationCache()
    for _ in range(2):
        assert cues_mod.select_subtitle_streams(path, "s:zbad", "ffprobe", None, cache) == []
    assert calls == ["s:zbad"]

    def failed(_p, spec, *_a):
        calls.append(spec)
        raise cues_mod._NativeUnavailable("sonde FFprobe (délai)")

    monkeypatch.setattr(cues_mod, "_select_streams", failed)
    for _ in range(2):
        with pytest.raises(cues_mod._NativeUnavailable):
            cues_mod.select_subtitle_streams(path, "s:other", "ffprobe", None, cache)
    assert calls == ["s:zbad", "s:other", "s:other"]


def test_cancel_all_syncs_releases_the_forced_bitmap_offset(mirror):
    panel, tracks, _logs, _finished = mirror
    audio, srt, pgs = tracks["B"]
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    assert _current(panel, pgs).sync_rewrite_mode == "offset"
    panel._on_global_sync_cancel_requested()
    pgs = _current(panel, pgs)
    assert pgs.time_shift_ms == 0 and pgs.sync_rewrite_mode == "" and not panel._policy_offset_ids
    # Mesure audio ensuite : même résultat qu'une session neuve (PGS en miroir, mode par défaut).
    panel._on_audio_sync_done(_current(panel, audio).entry_id, _current(panel, tracks["A"][0]).entry_id, 400, 0.95,
                              None)
    pgs = _current(panel, pgs)
    assert pgs.time_shift_ms == 400 and pgs.sync_rewrite_mode == "" and not pgs.sync_own


# ── Relecture n° 5 ──────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_service_refuses_two_explicit_selectors_of_the_same_stream(probed, tmp_path, kind):
    from core.service.errors import ApiError, ErrorCode

    srt = _srt(tmp_path / "one.srt", _film(seed=3))
    probed["one.mkv"] = _streams((0, "subtitle", "subrip", "eng"), (1, "subtitle", "subrip", "eng"))
    (tmp_path / "one.mkv").touch()
    for path, ref, target in ((srt, "0:s", "0:s:0?"), (tmp_path / "one.mkv", "0:1", "0:s:1")):
        with pytest.raises(ApiError) as caught:
            _call({"ref": str(path), "target": str(path), "type": kind, "stream_ref": ref, "stream_target": target},
                  ports={"video_fps": lambda _path: None})
        assert caught.value.code is ErrorCode.VALIDATION and "même flux" in str(caught.value)


def test_kind_detection_falls_back_to_the_selective_probe_when_the_shared_probe_fails(monkeypatch, tmp_path):
    from core.service.ops import sync as sync_ops
    from core.workflows.preparation_cache import PreparationCache

    path = tmp_path / "master.mkv"
    path.write_bytes(b"x")

    def general(*_a):
        raise cues_mod._NativeUnavailable("sonde FFprobe (délai dépassé)")

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", general)
    selected: list[str] = []
    monkeypatch.setattr(cues_mod, "_select_streams", lambda _p, spec, *_a: selected.append(spec) or [
        {"index": 1, "codec_type": "audio", "codec_name": "eac3"}])
    monkeypatch.setattr(sync_ops, "run_probe", lambda *_a, **_k: pytest.fail("sonde sélective hors mémoire"))
    assert sync_ops.detect_stream_kind("ffprobe", path, "0:1", default="subtitle", cache=PreparationCache()) == "audio"
    assert selected == ["1"]


# ── Relecture n° 6 ──────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_same_stream_refused_even_when_the_shared_probe_fails(monkeypatch, tmp_path, kind):
    from core.service.errors import ApiError, ErrorCode
    from core.service.ops import sync as sync_ops

    one = tmp_path / "one.mkv"
    one.write_bytes(b"x")

    def general(*_a):
        raise cues_mod._NativeUnavailable("sonde FFprobe (délai dépassé)")

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", general)
    monkeypatch.setattr(cues_mod, "_select_streams", lambda _p, spec, *_a: [3] if spec in ("3", "s:m:language:eng")
                        else [])
    monkeypatch.setattr(sync_ops, "run_probe", lambda command, **_k: SimpleNamespace(
        returncode=0, stdout='{"streams": [{"codec_type": "subtitle"}]}'))
    with pytest.raises(ApiError) as caught:
        _call({"ref": str(one), "target": str(one), "type": kind, "stream_ref": "0:3",
               "stream_target": "0:s:m:language:eng"}, ports={"video_fps": lambda _path: None})
    assert caught.value.code is ErrorCode.VALIDATION and "même flux" in str(caught.value)


def test_optional_selector_suffix_is_dropped_before_the_selective_probe(monkeypatch, tmp_path):
    from core.service.ops import sync as sync_ops
    from core.workflows.preparation_cache import PreparationCache

    path = tmp_path / "master.mkv"
    path.write_bytes(b"x")
    monkeypatch.setattr(cues_mod, "probe_subtitle_payload",
                        lambda *_a: (_ for _ in ()).throw(cues_mod._NativeUnavailable("délai")))
    commands: list[list[str]] = []
    monkeypatch.setattr(sync_ops, "run_probe", lambda command, **_k: commands.append(command) or SimpleNamespace(
        returncode=0, stdout='{"streams": [{"codec_type": "audio"}]}'))
    assert sync_ops.detect_stream_kind("ffprobe", path, "0:1?", default="subtitle") == "audio"
    assert commands[-1][commands[-1].index("-select_streams") + 1] == "1"
    selected: list[str] = []  # avec mémoire : sonde sélective partagée de cues
    monkeypatch.setattr(cues_mod, "_select_streams", lambda _p, spec, *_a: selected.append(spec) or [
        {"index": 1, "codec_type": "audio", "codec_name": "eac3"}])
    assert sync_ops.detect_stream_kind("ffprobe", path, "0:1?", default="subtitle", cache=PreparationCache()) == "audio"
    assert selected == ["1"]


# ── Relecture n° 7 ──────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_absent_optional_selector_is_refused_instead_of_reading_another_stream(probed, tmp_path, kind):
    from core.service.errors import ApiError, ErrorCode

    probed["one.mkv"] = _streams((0, "video", "hevc", "und"), (1, "subtitle", "subrip", "eng"))
    (tmp_path / "one.mkv").touch()
    one = str(tmp_path / "one.mkv")
    with pytest.raises(ApiError) as caught:
        _call({"ref": one, "target": one, "type": kind, "stream_ref": "0:s:0", "stream_target": "0:s:7?"},
              ports={"video_fps": lambda _path: None})
    assert caught.value.code is ErrorCode.VALIDATION and "0:s:7" in str(caught.value)


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_identical_selectors_are_refused_even_without_any_probe(monkeypatch, tmp_path, kind):
    from core.service.errors import ApiError, ErrorCode
    from core.service.ops import sync as sync_ops

    one = tmp_path / "one.mkv"
    one.write_bytes(b"x")

    def failed(*_a):
        raise cues_mod._NativeUnavailable("sonde FFprobe (délai dépassé)")

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", failed)
    monkeypatch.setattr(cues_mod, "_select_streams", failed)
    monkeypatch.setattr(sync_ops, "run_probe", lambda *_a, **_k: (_ for _ in ()).throw(OSError("délai")))
    with pytest.raises(ApiError) as caught:
        _call({"ref": str(one), "target": str(one), "type": kind, "stream_ref": "0:s:0", "stream_target": "0:s:0?"},
              ports={"video_fps": lambda _path: None})
    assert caught.value.code is ErrorCode.VALIDATION and "même flux" in str(caught.value)


def test_jobs_and_hybrid_pass_the_inspected_element_count(tmp_path, monkeypatch):
    from core.jobs.source_sync import measure_pair
    from core.workflows.remux_models import tracks_from_file_info
    from tests.test_remux import _file_info, _subtitle

    info = _file_info(path=tmp_path / "f.mkv", subs=[_subtitle(index=2, element_count=1_234)])
    (entry,) = tracks_from_file_info(info, "f")
    assert entry.element_count == 1_234 and SubtitleTrackInfo.of(entry).element_count == 1_234
    seen: list = []
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda _self, *_a, reference=None, target=None, **_k:
                        seen.append((reference, target))
                        or SubtitleSyncMeasurement.unpaired(SyncCalibration.linear(0), method="text", confidence=1.0))
    other = replace(entry, entry_id="other", file_id="g")
    measure_pair(SourceInput(tmp_path / "g.mkv", 0, [other]), other, SourceInput(tmp_path / "f.mkv", 1, [entry]),
                 entry, kind="subtitle", mode="auto", config=SimpleNamespace(tool_ffmpeg="ffmpeg",
                                                                             tool_ffprobe="ffprobe"),
                 options=None, logger=SimpleNamespace(emit=lambda *a, **k: None))
    ((reference, target),) = seen
    assert reference.element_count == target.element_count == 1_234


# ── Relecture n° 8 ──────────────────────────────────────────────────────────────────────────────────────────────


def _probe_failure(request: dict, ports=None) -> str:
    """Flux donné que la sonde n'a pas pu établir : arrêt avant lecture, échec d'outil (jamais ``validation``)."""
    from core.service.errors import ApiError, ErrorCode

    with pytest.raises(Exception) as caught:
        _call(request, ports={"video_fps": lambda _path: None, "audio_scanner": lambda: pytest.fail("lecture"),
                              **(ports or {})})
    assert ApiError.from_exception(caught.value).code is not ErrorCode.VALIDATION
    assert "non établi" in str(caught.value)
    return str(caught.value)


def _validation(request: dict) -> str:
    from core.service.errors import ApiError, ErrorCode

    with pytest.raises(ApiError) as caught:
        _call(request, ports={"video_fps": lambda _path: None})
    assert caught.value.code is ErrorCode.VALIDATION
    return str(caught.value)


@pytest.mark.parametrize("selectors", [{}, {"stream_target": "0:s:0"}, {"stream_ref": "0:s"}])
def test_auto_never_compares_a_text_file_with_itself_when_selectors_are_omitted(tmp_path, selectors):
    srt = str(_srt(tmp_path / "one.srt", _film(seed=4)))
    assert "même flux" in _validation({"ref": srt, "target": srt, "type": "auto", **selectors})


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
@pytest.mark.parametrize("selector", ["0:s:m:language:xyz?", "0:s:invalide?", "0:s:3"])
def test_text_file_selector_without_match_is_refused(monkeypatch, tmp_path, kind, selector):
    monkeypatch.setattr(cues_mod, "_select_streams", lambda *_a: [])  # FFprobe : aucun flux ne correspond
    ref, tgt = _srt(tmp_path / "ref.srt", _film(seed=5)), _srt(tmp_path / "tgt.srt", _film(seed=5))
    message = _validation({"ref": str(ref), "target": str(tgt), "type": kind, "stream_target": selector})
    assert selector.removesuffix("?") in message


def test_auto_numeric_selectors_of_the_same_stream_refused_without_probes(monkeypatch, tmp_path):
    from core.service.ops import sync as sync_ops

    one = tmp_path / "one.mkv"
    one.write_bytes(b"x")

    def failed(*_a, **_k):
        raise cues_mod._NativeUnavailable("sonde FFprobe (délai dépassé)")

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", failed)
    monkeypatch.setattr(cues_mod, "_select_streams", failed)
    monkeypatch.setattr(sync_ops, "run_probe", lambda *_a, **_k: (_ for _ in ()).throw(OSError("délai")))
    assert "même flux" in _validation({"ref": str(one), "target": str(one), "type": "auto", "stream_ref": "0:1",
                                       "stream_target": "1?"})


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_explicit_subtitle_outside_the_text_rewrite_codecs_is_diagnosed(probed, tmp_path, kind):
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).touch()
        probed[name] = _streams((0, "subtitle", "text", "eng"))
    message = _validation({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": kind,
                           "stream_ref": "0:s:0", "stream_target": "0:s:0"})
    assert "non pris en charge par la synchro automatique" in message


# ── Relecture n° 9 ──────────────────────────────────────────────────────────────────────────────────────────────


def _probes_fail(monkeypatch, calls: list | None = None) -> None:
    """Sondes FFprobe en échec (délai dépassé) ; ``calls`` : sondes tentées."""
    from core.service.ops import sync as sync_ops

    def failed(*_a, **_k):
        if calls is not None:
            calls.append(_a)
        raise cues_mod._NativeUnavailable("sonde FFprobe (délai dépassé)")

    def run_probe(*_a, **_k):
        if calls is not None:
            calls.append(_a)
        raise OSError("délai")

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", failed)
    monkeypatch.setattr(cues_mod, "_select_streams", failed)
    monkeypatch.setattr(sync_ops, "run_probe", run_probe)


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
@pytest.mark.parametrize("selectors", [{"stream_ref": "0:s", "stream_target": "0:s:u"}, {"stream_target": "0:s:u"}])
def test_same_text_file_is_refused_before_any_probe(monkeypatch, tmp_path, kind, selectors):
    calls: list = []
    _probes_fail(monkeypatch, calls)
    srt = str(_srt(tmp_path / "one.srt", _film(seed=6)))
    assert "même flux" in _validation({"ref": srt, "target": srt, "type": kind, **selectors})
    assert calls == []


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_equal_normalized_selectors_are_refused_before_any_probe(monkeypatch, tmp_path, kind):
    calls: list = []
    _probes_fail(monkeypatch, calls)
    one = tmp_path / "one.mkv"
    one.write_bytes(b"x")
    assert "même flux" in _validation({"ref": str(one), "target": str(one), "type": kind, "stream_ref": "0:1",
                                       "stream_target": "1?"})
    assert calls == []


@pytest.mark.parametrize("selectors", [{"stream_target": "0:a:99?"}, {"stream_ref": "0:a:99?"}])
def test_auto_same_file_with_an_absent_optional_audio_selector_is_refused(probed, tmp_path, selectors):
    probed["one.mkv"] = _streams((0, "video", "hevc", "und"), (1, "audio", "eac3", "fre"))
    (tmp_path / "one.mkv").touch()
    one = str(tmp_path / "one.mkv")
    assert "0:a:99" in _validation({"ref": one, "target": one, "type": "auto", **selectors})


def test_auto_same_file_with_unestablished_streams_is_refused(monkeypatch, tmp_path):
    _probes_fail(monkeypatch)
    one = tmp_path / "one.mkv"
    one.write_bytes(b"x")
    _probe_failure({"ref": str(one), "target": str(one), "type": "auto", "stream_target": "0:a:1"})


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_selective_fallback_keeps_the_codec_check(monkeypatch, tmp_path, kind):
    """Sonde générale en échec : la sonde sélective porte type et codec, le diagnostic reste le même."""
    from core.service.ops import sync as sync_ops

    def failed(*_a, **_k):
        raise cues_mod._NativeUnavailable("sonde FFprobe (délai dépassé)")

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", failed)
    monkeypatch.setattr(cues_mod, "_select_streams",
                        lambda *_a: [{"index": 0, "codec_type": "subtitle", "codec_name": "text"}])
    monkeypatch.setattr(sync_ops, "run_probe", lambda *_a, **_k: (_ for _ in ()).throw(OSError("délai")))
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    message = _validation({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": kind,
                           "stream_ref": "0:s:0", "stream_target": "0:s:0"})
    assert "« text »" in message


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_subtitle_without_codec_name_is_diagnosed(probed, tmp_path, kind):
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).touch()
        probed[name] = _streams((0, "subtitle", "", "eng"))
    message = _validation({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": kind,
                           "stream_ref": "0:s:0", "stream_target": "0:s:0"})
    assert "codec inconnu" in message


@pytest.mark.parametrize("ineligible", ["target", "reference"])
def test_right_click_never_measures_an_ineligible_subtitle(mirror, monkeypatch, ineligible):
    panel, tracks, logs, finished = mirror
    srt, reference = tracks["B"][1], tracks["A"][1]
    (srt if ineligible == "target" else reference).orig_codec = "text"
    for name in ("A", "C"):  # référence unique : la seule éligible écartée
        if name != "A" or ineligible == "reference":
            tracks[name][1].orig_codec = "text"
    measured: list = []
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda *_a, **_k: measured.append(1))
    monkeypatch.setattr(panel._executor, "submit", lambda callback: callback())
    monkeypatch.setattr("ui.panels.remux_panel.panel._AudioSyncReferenceDialog",
                        lambda *_a, **_k: pytest.fail("aucune référence éligible à proposer"))
    panel._on_subtitle_sync_requested(srt)
    assert measured == [] and finished == []
    assert logs and logs[-1][0] in ("WARN", "ERROR")
    if ineligible == "target":  # codec texte non pris en charge : jamais qualifié de bitmap
        assert "text" in logs[-1][1] and "bitmap" not in logs[-1][1].lower()


# ── Relecture n° 10 ─────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_selective_probe_answering_no_stream_is_refused_when_the_shared_probe_fails(monkeypatch, tmp_path, kind):
    from core.service.ops import sync as sync_ops

    def failed(*_a, **_k):
        raise cues_mod._NativeUnavailable("sonde FFprobe (délai dépassé)")

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", failed)
    # FFprobe a lu le fichier : le premier sous-titre existe, aucun flux pour « s:99 ».
    monkeypatch.setattr(cues_mod, "_select_streams", lambda _p, spec, *_a: [
        {"index": 0, "codec_type": "subtitle", "codec_name": "subrip"}] if spec == "s:0" else [])
    monkeypatch.setattr(sync_ops, "run_probe", lambda *_a, **_k: (_ for _ in ()).throw(OSError("délai")))
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    assert "0:s:99" in _validation({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"),
                                     "type": kind, "stream_ref": "0:s:0", "stream_target": "0:s:99?"})


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_hard_links_to_the_same_text_file_are_one_file(monkeypatch, tmp_path, kind):
    calls: list = []
    _probes_fail(monkeypatch, calls)
    srt = _srt(tmp_path / "one.srt", _film(seed=7))
    link = tmp_path / "other.srt"
    link.hardlink_to(srt)
    assert "même flux" in _validation({"ref": str(srt), "target": str(link), "type": kind})
    assert calls == []


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_equal_selectors_are_refused_before_the_playlist_checks(monkeypatch, tmp_path, kind):
    from core.service.ops import sync as sync_ops

    monkeypatch.setattr(sync_ops, "analysis_title", lambda *_a: pytest.fail("playlist sondée avant le refus"))
    playlist = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    playlist.parent.mkdir(parents=True)
    playlist.write_bytes(b"x")
    assert "même flux" in _validation({"ref": str(playlist), "target": str(playlist), "type": kind,
                                       "stream_ref": "0:1", "stream_target": "1?"})


def test_auto_absent_optional_audio_selector_refused_between_distinct_files(probed, tmp_path):
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).touch()
        probed[name] = _streams((0, "video", "hevc", "und"), (1, "audio", "eac3", "fre"))
    assert "0:a:99" in _validation({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"),
                                     "type": "auto", "stream_target": "0:a:99?"})


# ── Relecture n° 11 ─────────────────────────────────────────────────────────────────────────────────────────────


def test_non_canonical_indexes_are_left_to_ffprobe():
    """FFmpeg lit « 010 » en octal et « 0x8 » en hexadécimal : jamais résolus localement en décimal."""
    payload = _streams(*((index, "subtitle", "subrip", "eng") for index in range(12)))
    assert cues_mod.resolve_subtitle_stream(payload, "0:8") == 8
    for selector in ("0:010", "010", "0:s:010", "s:0x8", "0:s:08"):
        assert cues_mod.resolve_subtitle_stream(payload, selector) is None


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_octal_selector_of_the_same_stream_is_refused(probed, monkeypatch, tmp_path, kind):
    one = tmp_path / "one.mkv"
    one.touch()
    probed["one.mkv"] = _streams(*((index, "audio", "eac3", "eng") for index in range(11)),
                                 (11, "subtitle", "subrip", "eng"))
    # FFprobe : « a:010 » = a:8 (octal).
    monkeypatch.setattr(cues_mod, "_select_streams", lambda _p, spec, *_a: [
        {"index": 8, "codec_type": "audio", "codec_name": "eac3"}] if spec == "a:010" else [])
    message = _validation({"ref": str(one), "target": str(one), "type": kind, "stream_ref": "0:a:8",
                           "stream_target": "0:a:010"})
    assert "même flux" in message if kind == "auto" else "attendu pour cette analyse" in message


def test_octal_selector_of_another_file_is_resolved_by_ffprobe(probed, monkeypatch, tmp_path):
    from core.workflows.subtitle_sync_scan import check_explicit_streams

    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).touch()
        probed[name] = _streams(*((index, "audio", "eac3", "eng") for index in range(9)))
    monkeypatch.setattr(cues_mod, "_select_streams", lambda _p, spec, *_a: [
        {"index": 8, "codec_type": "audio", "codec_name": "eac3"}] if spec == "a:010" else [])
    check_explicit_streams("ffprobe", tmp_path / "ref.mkv", tmp_path / "tgt.mkv", "0:a:0", "0:a:010")


def test_backup_copy_of_a_playlist_is_the_same_media(tmp_path):
    from core.workflows.subtitle_sync_scan import same_media_file

    root = tmp_path / "DISC"
    main = root / "BDMV" / "PLAYLIST" / "00800.mpls"
    backup = root / "BDMV" / "BACKUP" / "PLAYLIST" / "00800.mpls"
    other = root / "BDMV" / "BACKUP" / "PLAYLIST" / "00801.mpls"
    for path in (main, backup, other, root / "BDMV" / "index.bdmv"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    assert same_media_file(main, backup) and not same_media_file(main, other)


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_backup_copy_with_equal_selectors_is_refused_before_the_playlist_checks(monkeypatch, tmp_path, kind):
    from core.service.ops import sync as sync_ops

    monkeypatch.setattr(sync_ops, "analysis_title", lambda *_a: pytest.fail("playlist sondée avant le refus"))
    root = tmp_path / "DISC"
    main = root / "BDMV" / "PLAYLIST" / "00800.mpls"
    backup = root / "BDMV" / "BACKUP" / "PLAYLIST" / "00800.mpls"
    for path in (main, backup, root / "BDMV" / "index.bdmv"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    assert "même flux" in _validation({"ref": str(main), "target": str(backup), "type": kind,
                                       "stream_ref": "0:a:0", "stream_target": "a:0"})


@pytest.mark.parametrize("kind", ["subtitle", "auto", "audio"])
@pytest.mark.parametrize("field", ["stream_ref", "stream_target"])
def test_empty_selector_is_refused_instead_of_the_default(tmp_path, kind, field):
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    assert field in _validation({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"),
                                 "type": kind, field: " "})


def test_kind_detection_reuses_the_remembered_selective_answer(monkeypatch, tmp_path):
    from core.service.ops import sync as sync_ops
    from core.service.ops.sync import detect_stream_kind
    from core.workflows.preparation_cache import PreparationCache

    def failed(*_a, **_k):
        raise cues_mod._NativeUnavailable("sonde FFprobe (délai dépassé)")

    calls: list[str] = []
    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", failed)
    monkeypatch.setattr(cues_mod, "_select_streams", lambda _p, spec, *_a: calls.append(spec) or [])
    monkeypatch.setattr(sync_ops, "run_probe", lambda *_a, **_k: pytest.fail("seconde sonde du même sélecteur"))
    one = tmp_path / "one.mkv"
    one.write_bytes(b"x")
    cache = PreparationCache()
    for _ in range(2):
        assert detect_stream_kind("ffprobe", one, "0:m:language:xyz?", default="audio", cache=cache) == "audio"
    assert calls == ["m:language:xyz"]


# ── Relecture n° 12 ─────────────────────────────────────────────────────────────────────────────────────────────


def test_non_ascii_and_overflowing_indexes_are_left_to_ffprobe():
    payload = _streams(*((index, "subtitle", "subrip", "eng") for index in range(13)))
    for selector in ("0:s:1٢", "0:1٢", "0:4294967304", "0:s:4294967304"):
        assert cues_mod.resolve_subtitle_stream(payload, selector) is None


def test_overflowing_audio_rank_is_not_declared_missing(probed, monkeypatch, tmp_path):
    from core.workflows.subtitle_sync_scan import _stream_status

    (tmp_path / "tgt.mkv").touch()
    probed["tgt.mkv"] = _streams(*((index, "audio", "eac3", "eng") for index in range(9)))
    monkeypatch.setattr(cues_mod, "_select_streams", lambda _p, spec, *_a: [
        {"index": 8, "codec_type": "audio", "codec_name": "eac3"}] if spec == "a:4294967304" else [])
    status, item = _stream_status("ffprobe", tmp_path / "tgt.mkv", "0:a:4294967304", None, None)
    assert status == "found" and item["index"] == 8


@pytest.mark.parametrize("selector", ["0x8", "010", "08?", "0x8:a"])
def test_selectors_ffmpeg_reads_as_an_input_number_are_refused(tmp_path, selector):
    from core.workflows.subtitle_sync_scan import unusable_selector

    assert unusable_selector(selector) is not None
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    assert "décimal" in _validation({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"),
                                     "type": "auto", "stream_target": selector})


@pytest.mark.parametrize("selector", ["0:a:0x8", "0:8", "8", "a:1", "m:language:eng", 3])
def test_usual_selectors_are_accepted(selector):
    from core.workflows.subtitle_sync_scan import unusable_selector

    assert unusable_selector(selector) is None


def test_audio_type_refuses_an_absent_optional_selector(probed, tmp_path):
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).touch()
        probed[name] = _streams((0, "video", "hevc", "und"), (1, "audio", "eac3", "fre"))
    assert "0:a:99" in _validation({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"),
                                     "type": "audio", "stream_target": "0:a:99?"})


def test_kind_detection_never_probes_twice_even_after_timeouts(monkeypatch, tmp_path):
    from core.service.ops import sync as sync_ops
    from core.service.ops.sync import detect_stream_kind
    from core.workflows.preparation_cache import PreparationCache

    def failed(*_a, **_k):
        raise cues_mod._NativeUnavailable("sonde FFprobe (délai dépassé)")

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", failed)
    monkeypatch.setattr(cues_mod, "_select_streams", failed)
    monkeypatch.setattr(sync_ops, "run_probe", lambda *_a, **_k: pytest.fail("seconde sonde du même sélecteur"))
    one = tmp_path / "one.mkv"
    one.write_bytes(b"x")
    assert detect_stream_kind("ffprobe", one, "0:m:language:eng", default="audio", cache=PreparationCache()) == "audio"


def test_playlist_kind_detection_shares_the_remembered_selective_probe(monkeypatch, tmp_path):
    from core.service.ops import sync as sync_ops
    from core.service.ops.sync import detect_stream_kind
    from core.workflows.preparation_cache import PreparationCache

    monkeypatch.setattr(sync_ops, "analysis_title", lambda *_a: object())
    monkeypatch.setattr(cues_mod, "probe_subtitle_payload",
                        lambda *_a: (_ for _ in ()).throw(cues_mod._NativeUnavailable("délai")))
    monkeypatch.setattr(cues_mod, "_select_streams", lambda *_a: [
        {"index": 4, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"}])
    monkeypatch.setattr(sync_ops, "run_probe", lambda *_a, **_k: pytest.fail("sonde directe hors mémoire"))
    playlist = tmp_path / "00800.mpls"
    playlist.write_bytes(b"x")
    assert detect_stream_kind("ffprobe", playlist, "0:m:language:eng", cache=PreparationCache()) == "subtitle"


def test_hard_linked_playlists_of_two_discs_are_distinct_media(tmp_path):
    from core.workflows.subtitle_sync_scan import same_media_file

    playlists = []
    for disc in ("DISC1", "DISC2"):
        root = tmp_path / disc
        (root / "BDMV" / "PLAYLIST").mkdir(parents=True)
        (root / "BDMV" / "index.bdmv").write_bytes(b"x")
        playlists.append(root / "BDMV" / "PLAYLIST" / "00800.mpls")
    playlists[0].write_bytes(b"x")
    playlists[1].hardlink_to(playlists[0])
    assert not same_media_file(*playlists)


# ── Relecture n° 13 ─────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("selector", "expected"), [("1?", "0:1"), ("1", "0:1"), (" 0:a:0 ", "0:a:0"),
                                                     ("a:1", "a:1"), ("0:a:1?", "0:a:1"), (None, None)])
def test_selectors_are_written_once_for_ffmpeg_and_ffprobe(selector, expected):
    from core.workflows.subtitle_sync_scan import normalized_selector

    assert normalized_selector(selector) == expected


@pytest.mark.parametrize("kind", ["audio", "auto"])
def test_normalized_selectors_reach_the_audio_reader(probed, monkeypatch, tmp_path, kind):
    """« 1? » et « 0:a:0 » entourés d'espaces : contrôlés et lus sous la même écriture que FFmpeg comprend."""
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).touch()
        probed[name] = _streams((0, "video", "hevc", "und"), (1, "audio", "eac3", "fre"))
    seen: list = []
    scanner = SimpleNamespace(scan=lambda ref, tgt, **_k: seen.append((ref.stream_index, tgt.stream_index))
                              or SyncCalibration.linear(0))
    _call({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": kind,
           "stream_ref": "1?", "stream_target": " 0:a:0 ", "cadence_auto": False},
          ports={"audio_scanner": lambda: scanner, "video_fps": lambda _path: None})
    assert seen == [("0:1", "0:a:0")]


def test_auto_kind_follows_the_stream_established_by_the_check(monkeypatch, tmp_path):
    """Sondes de la cible d'abord en délai dépassé : le type retenu est celui que le contrôle des flux établit."""
    from core.service.ops import sync as sync_ops

    attempts: dict[str, int] = {}

    def general(path, *_a):
        name = Path(path).name
        attempts[name] = attempts.get(name, 0) + 1
        if attempts[name] == 1:
            raise cues_mod._NativeUnavailable("sonde FFprobe (délai dépassé)")
        return _streams((0, "subtitle", "subrip", "eng"))

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", general)
    monkeypatch.setattr(cues_mod, "_select_streams", lambda *_a: [
        {"index": 0, "codec_type": "subtitle", "codec_name": "subrip"}])
    monkeypatch.setattr(sync_ops, "run_probe", lambda *_a, **_k: pytest.fail("sonde directe"))
    measured: list = []
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda *_a, **_k: measured.append(1) or
                        SubtitleSyncMeasurement.unpaired(SyncCalibration.linear(900), method="text", confidence=1.0))
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    _call({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": "auto",
           "stream_ref": "0:m:language:eng", "stream_target": "0:m:language:eng"},
          ports={"video_fps": lambda _path: None,
                 "audio_scanner": lambda: pytest.fail("mesure acoustique malgré un sous-titre établi")})
    assert measured == [1]


def test_symlinked_playlists_of_two_discs_are_distinct_media(tmp_path):
    from core.workflows.subtitle_sync_scan import same_media_file

    playlists = []
    for disc in ("DISC1", "DISC2"):
        root = tmp_path / disc
        (root / "BDMV" / "PLAYLIST").mkdir(parents=True)
        (root / "BDMV" / "index.bdmv").write_bytes(b"x")
        playlists.append(root / "BDMV" / "PLAYLIST" / "00800.mpls")
    playlists[0].write_bytes(b"x")
    playlists[1].symlink_to(playlists[0])
    assert not same_media_file(*playlists)


# ── Relecture n° 14 ─────────────────────────────────────────────────────────────────────────────────────────────


def _first_attempt_times_out(monkeypatch, general_streams: dict, selected) -> None:
    """Premières sondes (générale et sélective) de chaque fichier en délai dépassé, réponses ensuite."""
    from core.service.ops import sync as sync_ops

    attempts: dict[tuple[str, str], int] = {}

    def once(kind: str, name: str) -> bool:
        attempts[(kind, name)] = attempts.get((kind, name), 0) + 1
        return attempts[(kind, name)] == 1

    def general(path, *_a):
        if once("general", Path(path).name):
            raise cues_mod._NativeUnavailable("sonde FFprobe (délai dépassé)")
        return general_streams[Path(path).name]

    def select(path, spec, *_a):
        if once("select", f"{Path(path).name}:{spec}"):
            raise cues_mod._NativeUnavailable("sonde FFprobe (délai dépassé)")
        return selected(Path(path).name, spec)

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", general)
    monkeypatch.setattr(cues_mod, "_select_streams", select)
    monkeypatch.setattr(sync_ops, "run_probe", lambda *_a, **_k: pytest.fail("sonde directe"))


def test_auto_absent_selector_never_falls_back_after_timeouts(monkeypatch, tmp_path):
    audio = _streams((0, "video", "hevc", "und"), (1, "audio", "eac3", "fre"))
    _first_attempt_times_out(monkeypatch, {"ref.mkv": audio, "tgt.mkv": audio}, lambda *_a: [])
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    assert "0:99" in _probe_failure({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"),
                                     "type": "auto", "stream_target": "0:99?"})


def test_auto_kind_of_a_stream_established_by_the_general_probe(monkeypatch, tmp_path):
    from core.service.ops import sync as sync_ops

    payload = _streams((0, "video", "hevc", "und"), (1, "audio", "eac3", "eng"), (2, "audio", "eac3", "fre"),
                       (3, "subtitle", "subrip", "eng"))
    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", lambda *_a: payload)
    monkeypatch.setattr(cues_mod, "_select_streams",
                        lambda *_a: (_ for _ in ()).throw(cues_mod._NativeUnavailable("délai")))
    monkeypatch.setattr(sync_ops, "run_probe",
                        lambda *_a, **_k: (_ for _ in ()).throw(OSError("délai")))
    measured: list = []
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda *_a, **_k: measured.append(1) or
                        SubtitleSyncMeasurement.unpaired(SyncCalibration.linear(900), method="text", confidence=1.0))
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    _call({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": "auto",
           "stream_ref": "3", "stream_target": " 3? "},
          ports={"video_fps": lambda _path: None, "audio_scanner": lambda: pytest.fail("mesure acoustique")})
    assert measured == [1]


@pytest.mark.parametrize("selector", ["0:3??", "3??"])
def test_doubled_optional_suffix_is_refused(tmp_path, selector):
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    assert "?" in _validation({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"),
                               "type": "subtitle", "stream_target": selector})


def test_playlists_of_two_discs_never_share_their_cache_identity(tmp_path):
    from core.workflows.preparation_cache import file_identity

    playlists = []
    for disc in ("DISC1", "DISC2"):
        root = tmp_path / disc
        (root / "BDMV" / "PLAYLIST").mkdir(parents=True)
        (root / "BDMV" / "index.bdmv").write_bytes(b"x")
        playlists.append(root / "BDMV" / "PLAYLIST" / "00800.mpls")
    playlists[0].write_bytes(b"x")
    playlists[1].symlink_to(playlists[0])
    first, second = (file_identity(path) for path in playlists)
    assert first is not None and second is not None and first != second
    assert file_identity(playlists[0]) == first  # identité stable


# ── Relecture n° 15 ─────────────────────────────────────────────────────────────────────────────────────────────


def test_reader_refuses_an_optional_stream_ffprobe_declares_absent(monkeypatch, tmp_path):
    """Sondes du contrôle en délai dépassé puis lecture : l'absence établie par FFprobe est refusée par le lecteur."""
    from core.workflows.preparation_cache import PreparationCache

    mkv = tmp_path / "film.mkv"
    mkv.write_bytes(b"x")
    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", lambda *_a: _streams((0, "subtitle", "subrip", "eng")))
    monkeypatch.setattr(cues_mod, "_select_streams", lambda *_a: [])
    with pytest.raises(cues_mod.SubtitleSyncError, match="Aucun flux"):
        cues_mod.read_subtitle_cues(mkv, "0:s:m:language:ita?", run=lambda *_a, **_k: pytest.fail("FFmpeg lancé"),
                                    cache=PreparationCache())


def test_auto_stops_when_probes_cannot_establish_a_given_selector(monkeypatch, tmp_path):
    """Sondes sans réponse pour un sélecteur donné : arrêt avant toute lecture (ni détection, ni lecture à
    l'aveugle d'un flux dont la nature et le codec sont inconnus)."""
    srt_pair = _streams((0, "video", "hevc", "und"), (1, "audio", "eac3", "eng"), (3, "subtitle", "subrip", "eng"))

    def failing_select(*_a):
        raise cues_mod._NativeUnavailable("délai")

    _first_attempt_times_out(monkeypatch, {"ref.mkv": srt_pair, "tgt.mkv": srt_pair}, lambda *_a: [])
    monkeypatch.setattr(cues_mod, "_select_streams", failing_select)
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda *_a, **_k: pytest.fail("lecture"))
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    _probe_failure({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": "auto",
                    "stream_ref": "3", "stream_target": "3?"})


def test_subtitle_type_takes_the_reference_nature_from_the_check(monkeypatch, tmp_path):
    payload = _streams((0, "video", "hevc", "und"), (1, "audio", "eac3", "eng"), (2, "subtitle", "subrip", "eng"))
    _first_attempt_times_out(monkeypatch, {"ref.mkv": payload, "tgt.mkv": payload}, lambda *_a: [])
    natures: list = []
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda *_a, is_ref_sub=None, **_k: natures.append(is_ref_sub)
                        or SubtitleSyncMeasurement.unpaired(SyncCalibration.linear(0), method="acoustic",
                                                            confidence=1.0))
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    _call({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": "subtitle",
           "stream_ref": "0:1", "stream_target": "0:2"}, ports={"video_fps": lambda _path: None})
    assert natures == [False]  # référence audio : mesure acoustique, jamais lue comme un SRT


def test_two_titles_of_one_disc_and_retained_playlists(tmp_path):
    from core.workflows.preparation_cache import PreparationCache, file_identity

    root = tmp_path / "DISC"
    (root / "BDMV" / "PLAYLIST").mkdir(parents=True)
    (root / "BDMV" / "index.bdmv").write_bytes(b"x")
    first, second = (root / "BDMV" / "PLAYLIST" / name for name in ("00800.mpls", "00801.mpls"))
    first.write_bytes(b"x")
    second.symlink_to(first)
    assert file_identity(first) != file_identity(second)
    cache = PreparationCache()
    identity = file_identity(first)
    assert identity is not None
    cache.store_subtitle_cues(identity, ("select", "s"), (True, ()))
    cache.retain([first])
    assert cache.subtitle_cues(identity, ("select", "s")) == (True, ())


# ── Relecture n° 16 ─────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("selector", ["0:s:99?", "s:99?", "3?"])
def test_ffmpeg_readers_never_receive_the_optional_suffix(selector):
    from core.workflows.audio_sync import AudioSyncTrack
    from core.workflows.audio_sync_scan import _stream_spec

    assert not cues_mod._ffmpeg_map(selector).endswith("?")
    assert not _stream_spec(AudioSyncTrack(Path("x.mkv"), selector)).endswith("?")


def test_historic_reader_turns_an_unmatched_map_into_a_missing_stream(tmp_path):
    mkv = tmp_path / "film.mkv"
    mkv.write_bytes(b"x")
    commands: list = []

    def run(command, **_k):
        commands.append(command)
        import subprocess

        return subprocess.CompletedProcess(command, 1, b"", b"Stream map '0:s:99' matches no streams.\n")

    scanner = SubtitleSyncScanner()
    scanner._run = run
    with pytest.raises(cues_mod.MissingStreamError):
        scanner.historic_cues(mkv, "0:s:99?")
    assert commands[0][commands[0].index("-map") + 1] == "0:s:99"


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_missing_stream_found_while_reading_is_a_validation_error(monkeypatch, tmp_path, kind):
    """Absence établie seulement à la lecture (flux disparu entre le contrôle et la lecture) : même code qu'au
    contrôle."""
    payload = _streams((0, "subtitle", "subrip", "eng"), (1, "subtitle", "subrip", "eng"))
    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", lambda *_a: payload)
    monkeypatch.setattr(SubtitleSyncScanner, "measure",
                        lambda *_a, **_k: (_ for _ in ()).throw(cues_mod.missing_stream("0:s:99?", tmp_path / "t")))
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    assert "Aucun flux" in _validation({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"),
                                        "type": kind, "stream_ref": "0:s:0", "stream_target": "0:s:1"})


def test_backup_request_follows_the_playlist_libbluray_opens(monkeypatch, tmp_path):
    from core import bluray
    from core.workflows.preparation_cache import file_identity

    root = tmp_path / "DISC"
    main = root / "BDMV" / "PLAYLIST" / "00800.mpls"
    backup = root / "BDMV" / "BACKUP" / "PLAYLIST" / "00800.mpls"
    for path in (main, backup, root / "BDMV" / "index.bdmv"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    monkeypatch.setattr(bluray, "effective_playlist", lambda _path: main)  # principale valide : ouverte
    before = file_identity(backup)
    main.write_bytes(b"version modifiee")
    assert file_identity(backup) != before


# ── Relecture indépendante (agent) ───────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("kind", "target", "ref"), [("subtitle", "0:1", "0:2"), ("audio", "0:2", "0:1"),
                                                     ("auto", "0:0", "0:1"), ("auto", "0:1", "0:2")])
def test_stream_of_unexpected_nature_is_refused(probed, monkeypatch, tmp_path, kind, target, ref):
    """Cible audio en type subtitle, sous-titre en type audio, vidéo, référence sous-titre d'une cible audio :
    ``validation`` avant toute lecture (jamais « Encoder not found » de FFmpeg)."""
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).touch()
        probed[name] = _streams((0, "video", "hevc", "und"), (1, "audio", "eac3", "fre"), (2, "subtitle", "subrip", "fre"))
    scanner = SimpleNamespace(scan=lambda *_a, **_k: pytest.fail("aucune lecture attendue"))
    with pytest.raises(ApiError) as exc:
        _call({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": kind,
               "stream_ref": ref, "stream_target": target, "cadence_auto": False},
              ports={"audio_scanner": lambda: scanner, "video_fps": lambda _path: None})
    assert exc.value.code == ErrorCode.VALIDATION
    assert "attendu pour cette analyse" in str(exc.value)


def test_default_stream_probe_failure_is_not_a_validation_error(monkeypatch, tmp_path):
    """Sélecteurs omis, sonde des flux impossible : échec de l'analyse (``workflow_failed``), pas une requête à
    corriger ; aucun flux éligible : ``validation``."""
    from core.workflows import subtitle_sync_scan as scan_mod

    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).touch()

    def failing(*_a, **_k):
        raise SubtitleSyncError("Flux de tgt.mkv illisibles : délai dépassé")

    monkeypatch.setattr(scan_mod, "_probed_streams", failing)
    with pytest.raises(SubtitleSyncError, match="illisibles"):
        _call({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": "subtitle"})
    monkeypatch.setattr(scan_mod, "_probed_streams",
                        lambda *_a, **_k: [{"index": 0, "codec_type": "video", "codec_name": "hevc", "tags": {}}])
    with pytest.raises(ApiError) as exc:
        _call({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": "subtitle"})
    assert exc.value.code == ErrorCode.VALIDATION


# ── Relecture n° 17 ─────────────────────────────────────────────────────────────────────────────────────────────


def _probes_time_out(monkeypatch) -> None:
    def failed(*_a, **_k):
        raise cues_mod._NativeUnavailable("sonde FFprobe (délai dépassé)")

    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", failed)
    monkeypatch.setattr(cues_mod, "_select_streams", failed)


@pytest.mark.parametrize("kind", ["subtitle", "auto"])
def test_text_file_selector_unestablished_by_probes_stops(monkeypatch, tmp_path, kind):
    """Sonde sélective en délai dépassé sur un SRT autonome : ses lecteurs liraient la piste unique quel que soit le
    sélecteur → arrêt avant lecture."""
    monkeypatch.setattr(cues_mod, "_select_streams",
                        lambda *_a: (_ for _ in ()).throw(cues_mod._NativeUnavailable("délai dépassé")))
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda *_a, **_k: pytest.fail("lecture"))
    ref, tgt = _srt(tmp_path / "ref.srt", _film(seed=5)), _srt(tmp_path / "tgt.srt", _film(seed=5))
    _probe_failure({"ref": str(ref), "target": str(tgt), "type": kind, "stream_target": "0:s:m:language:fra?"})


@pytest.mark.parametrize("kind", ["audio", "auto", "subtitle"])
def test_given_selector_unestablished_by_probes_stops_before_reading(monkeypatch, tmp_path, kind):
    _probes_time_out(monkeypatch)
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda *_a, **_k: pytest.fail("lecture"))
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    _probe_failure({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": kind,
                    "stream_ref": "0:s:0" if kind == "subtitle" else "0:a:0", "stream_target": "1:0"})


@pytest.mark.parametrize(("kind", "selector"), [("subtitle", "0:t:0"), ("auto", "0:t:0"), ("audio", "0:d:0")])
def test_attachment_or_data_selector_is_refused(tmp_path, kind, selector):
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    assert "attendu pour cette analyse" in _validation(
        {"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": kind,
         "stream_target": selector})


@pytest.mark.parametrize("selector", ["?", " ? "])
def test_lone_question_mark_is_an_empty_selector(selector):
    from core.workflows.subtitle_sync_scan import unusable_selector

    assert unusable_selector(selector) == "Sélecteur de flux vide."


@pytest.mark.parametrize(("kind", "field", "selector"), [("subtitle", "stream_target", "0:v:0"),
                                                         ("subtitle", "stream_ref", "v:0"),
                                                         ("audio", "stream_target", "0:s:0")])
def test_type_imposed_by_the_selector_is_checked_when_probes_fail(monkeypatch, tmp_path, kind, field, selector):
    _probes_time_out(monkeypatch)
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    other = "stream_ref" if field == "stream_target" else "stream_target"
    request = {"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": kind,
               field: selector, other: "0:s:0" if kind == "subtitle" else "0:a:0"}
    assert "attendu pour cette analyse" in _validation(request)


@pytest.mark.parametrize("kind", ["subtitle", "auto", "audio"])
def test_attachment_established_by_the_probe_is_refused(probed, tmp_path, kind):
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).touch()
        probed[name] = _streams((0, "audio", "eac3", "eng"), (1, "attachment", "ttf", "und"),
                                (2, "subtitle", "subrip", "eng"))
    assert "pièce jointe" in _validation({"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"),
                                          "type": kind, "stream_ref": "0:2" if kind != "audio" else "0:0",
                                          "stream_target": "0:1"})


# ── Relecture n° 19 ─────────────────────────────────────────────────────────────────────────────────────────────


def test_studio_video_cadence_is_preferred_not_imposed_and_warnings_shown(qt_app, tmp_path, monkeypatch):
    """Conversion d'après les vidéos précochée : prioritaire (conflit signalé comme les jobs), jamais imposée ; une
    autre conversion cochée reste imposée ; avertissements de la mesure ajoutés au message du résultat."""
    from typing import Any, cast

    from PySide6.QtCore import QCoreApplication

    from core.workflows.cadence import detect_cadence_from_metadata
    from ui.panels.remux_panel.widgets import sync_studio_dialog as studio_module

    monkeypatch.setattr(studio_module.SyncStudioDialog, "_load_segment_audio_async", lambda *_a, **_k: None)
    monkeypatch.setattr(studio_module.SyncStudioDialog, "_resolve_cadence_method", lambda *_a, **_k: None)
    hint = detect_cadence_from_metadata("24/1", "25/1")
    options: list = []

    def measure(_self, *_a, cadence=None, **_k):
        options.append(cadence)
        measured = replace(SyncCalibration.linear(0), cadence_mismatch=hint)
        return replace(SubtitleSyncMeasurement.unpaired(measured, method="text", confidence=1.0),
                       warnings=("Cadence des répliques en conflit avec celle des vidéos.",))

    monkeypatch.setattr(SubtitleSyncScanner, "measure", measure)
    dialog = studio_module.SyncStudioDialog(
        target_entry=TrackEntry(3, "subtitle", "SubRip", "", "fre", "", file_id="B"),
        target_source_path=tmp_path / "b.mkv", target_stream_index=3,
        reference_entry=TrackEntry(2, "subtitle", "SubRip", "", "fre", "", file_id="A"),
        reference_source_path=tmp_path / "a.mkv", reference_stream_index=2,
        cadence_hint=hint, apply_cadence_hint=True,
    )
    dialog._executor = cast(Any, SimpleNamespace(submit=lambda callback: callback(), shutdown=lambda **_k: None))
    dialog._run_auto_subtitle_sync()
    QCoreApplication.processEvents()
    assert options[0].video == hint and options[0].video_auto and options[0].explicit is None
    assert "conflit" in dialog.listen_status.text()
    dialog.close()


def test_selector_prefix_is_checked_before_opening_a_bluray(monkeypatch, tmp_path):
    from core.service.ops import sync as sync_ops

    monkeypatch.setattr(sync_ops, "require_bluray_opens", lambda *_a, **_k: pytest.fail("ouverture Blu-ray"))
    for name in ("ref.mkv", "tgt.mkv"):
        (tmp_path / name).write_bytes(b"x")
    assert "attendu pour cette analyse" in _validation(
        {"ref": str(tmp_path / "ref.mkv"), "target": str(tmp_path / "tgt.mkv"), "type": "subtitle",
         "stream_target": "0:v:0"})


@pytest.mark.parametrize(("suffix", "codec"), [(".srt", "subrip"), (".vtt", "webvtt"), (".ass", "ass")])
def test_text_file_stream_has_the_codec_of_its_format(tmp_path, suffix, codec):
    from core.workflows.subtitle_sync_scan import check_explicit_streams

    ref, tgt = tmp_path / f"ref{suffix}", tmp_path / f"tgt{suffix}"
    for path in (ref, tgt):
        path.write_text("", encoding="utf-8")
    items = check_explicit_streams("ffprobe", ref, tgt, "0:s:0", "0:0")
    assert items["ref"]["codec_name"] == codec and items["target"]["codec_name"] == codec


# ── Relecture n° 20 ─────────────────────────────────────────────────────────────────────────────────────────────


def _studio(studio_module, tmp_path, hint, *, reference_subtitle: bool = True, calibration=None):
    from typing import Any, cast

    reference = (TrackEntry(2, "subtitle", "SubRip", "", "fre", "", file_id="A") if reference_subtitle
                 else TrackEntry(1, "audio", "AC3", "", "fre", "", file_id="A"))
    dialog = studio_module.SyncStudioDialog(
        target_entry=TrackEntry(3, "subtitle", "SubRip", "", "fre", "", file_id="B"),
        target_source_path=tmp_path / "b.mkv", target_stream_index=3,
        reference_entry=reference, reference_source_path=tmp_path / "a.mkv",
        reference_stream_index=reference.mkv_tid, cadence_hint=hint, apply_cadence_hint=calibration is None,
        calibration=calibration,
    )
    dialog._executor = cast(Any, SimpleNamespace(submit=lambda callback: callback(), shutdown=lambda **_k: None))
    return dialog


@pytest.fixture
def studio_env(qt_app, monkeypatch):
    from core.workflows.cadence import detect_cadence_from_metadata
    from ui.panels.remux_panel.widgets import sync_studio_dialog as studio_module

    monkeypatch.setattr(studio_module.SyncStudioDialog, "_load_segment_audio_async", lambda *_a, **_k: None)
    monkeypatch.setattr(studio_module.SyncStudioDialog, "_resolve_cadence_method", lambda *_a, **_k: None)
    return studio_module, detect_cadence_from_metadata("24/1", "25/1")


def test_studio_audio_reference_keeps_the_checked_video_cadence_imposed(studio_env, tmp_path, monkeypatch):
    """Référence audio : la branche acoustique n'applique que le rapport imposé ; la conversion cochée (celle des
    vidéos) reste donc imposée."""
    studio_module, hint = studio_env
    options: list = []
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda _self, *_a, cadence=None, **_k: options.append(cadence)
                        or SubtitleSyncMeasurement.unpaired(replace(SyncCalibration.linear(0), cadence_mismatch=hint),
                                                            method="acoustic", confidence=1.0))
    dialog = _studio(studio_module, tmp_path, hint, reference_subtitle=False)
    dialog._run_auto_subtitle_sync()
    assert options[0].explicit == hint
    dialog.close()


def test_studio_keeps_the_audio_settings_of_a_restored_conversion_of_the_same_ratio(studio_env, tmp_path,
                                                                                   monkeypatch):
    from PySide6.QtCore import QCoreApplication

    studio_module, hint = studio_env
    restored_cadence = replace(hint, detection_method="acoustic_slope")  # même rapport, autre provenance
    restored = replace(SyncCalibration.linear(200), cadence_mismatch=restored_cadence, cadence_audio_method="asetrate",
                       cadence_method_auto=False)
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda *_a, **_k: SubtitleSyncMeasurement.unpaired(
        replace(SyncCalibration.linear(300), cadence_mismatch=hint, cadence_audio_method="atempo"),
        method="text", confidence=1.0))
    dialog = _studio(studio_module, tmp_path, hint, calibration=restored)
    dialog._run_auto_subtitle_sync()
    QCoreApplication.processEvents()
    result = dialog.current_calibration
    assert result.cadence_audio_method == "asetrate" and result.cadence_mismatch == restored_cadence
    assert round(result.segments[0].shift_ms) == 300
    dialog.close()


def test_studio_warnings_of_a_discarded_result_are_not_shown(studio_env, tmp_path, monkeypatch):
    from PySide6.QtCore import QCoreApplication

    studio_module, hint = studio_env
    dialog = _studio(studio_module, tmp_path, hint)
    dialog._executor = SimpleNamespace(submit=lambda _callback: None, shutdown=lambda **_k: None)  # type: ignore
    dialog._run_auto_subtitle_sync()
    dialog.cadence_check.setChecked(False)  # conversion changée pendant l'analyse
    dialog._on_auto_sub_sync_warnings(["Cadence des répliques en conflit avec celle des vidéos."])
    assert dialog._on_auto_sub_sync_ready(replace(SyncCalibration.linear(0), cadence_mismatch=hint)) is False
    QCoreApplication.processEvents()
    status = dialog.listen_status.text()
    assert ("écarté" in status or "discarded" in status) and "conflit" not in status
    dialog.close()


def test_right_click_review_still_logs_the_other_warnings(mirror, monkeypatch):
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWidgets import QDialog

    panel, tracks, logs, _finished = mirror
    srt = tracks["B"][1]
    measurement = replace(SubtitleSyncMeasurement.unpaired(SyncCalibration.linear(400), method="text",
                                                           confidence=1.0),
                          review_junctions=(ReviewJunction(1, 60_000.0, 1_200.0, 0.0),),
                          warnings=("Cadence des répliques en conflit avec celle des vidéos.",))
    monkeypatch.setattr(SubtitleSyncScanner, "measure",
                        lambda *_a, **_k: (_ for _ in ()).throw(SubtitleSyncReviewRequired(measurement)))
    monkeypatch.setattr(panel._executor, "submit", lambda callback: callback())
    asked = []
    monkeypatch.setattr(panel, "_confirm_coherent_sync", lambda *_a, **_k: asked.append(1))
    monkeypatch.setattr("ui.panels.remux_panel.panel._AudioSyncReferenceDialog",
                        lambda choices, **_k: SimpleNamespace(exec=lambda: QDialog.DialogCode.Accepted,
                                                              selected_entry=lambda: tracks["A"][1]))
    panel._on_subtitle_sync_requested(srt)
    assert any(level == "WARN" and "conflit" in text for level, text in logs)
    QCoreApplication.processEvents()     # demande de relecture traitée ici, pas pendant le test suivant
    assert asked


# ── Relecture n° 21 ─────────────────────────────────────────────────────────────────────────────────────────────


def test_studio_review_keeps_the_result_message_and_warnings(studio_env, tmp_path, monkeypatch):
    from PySide6.QtCore import QCoreApplication

    studio_module, hint = studio_env
    measurement = replace(SubtitleSyncMeasurement.unpaired(replace(SyncCalibration.linear(400), cadence_mismatch=hint),
                                                           method="text", confidence=1.0),
                          review_junctions=(ReviewJunction(1, 60_000.0, 1_200.0, 0.0),),
                          warnings=("Cadence des répliques en conflit avec celle des vidéos.",))
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda *_a, **_k: measurement)
    dialog = _studio(studio_module, tmp_path, hint)
    dialog._run_auto_subtitle_sync()
    QCoreApplication.processEvents()
    assert dialog.review_ranges_ms and "conflit" in dialog.listen_status.text()
    dialog.close()


def test_studio_keeps_the_pitch_factor_of_a_conversion_of_the_same_ratio(studio_env, tmp_path, monkeypatch):
    from PySide6.QtCore import QCoreApplication

    studio_module, hint = studio_env
    restored = replace(SyncCalibration.linear(200), cadence_mismatch=hint, cadence_audio_method="asetrate",
                       cadence_method_auto=False, cadence_pitch_factor=1.02)
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda *_a, **_k: SubtitleSyncMeasurement.unpaired(
        replace(SyncCalibration.linear(300), cadence_mismatch=hint), method="text", confidence=1.0))
    dialog = _studio(studio_module, tmp_path, hint, calibration=restored)
    dialog._run_auto_subtitle_sync()
    QCoreApplication.processEvents()
    assert dialog.current_calibration.cadence_pitch_factor == 1.02
    dialog.close()


def test_studio_discarded_result_keeps_the_loaded_review_zones(studio_env, tmp_path):
    studio_module, hint = studio_env
    dialog = _studio(studio_module, tmp_path, hint)
    dialog._executor = SimpleNamespace(submit=lambda _callback: None, shutdown=lambda **_k: None)  # type: ignore
    dialog._set_review_ranges(((10_000.0, 14_000.0),))
    dialog._run_auto_subtitle_sync()
    dialog.cadence_check.setChecked(False)  # conversion changée pendant l'analyse : résultat écarté
    assert dialog._on_auto_sub_sync_ready(replace(SyncCalibration.linear(0), cadence_mismatch=hint)) is False
    assert dialog.review_ranges_ms
    dialog.close()


# ── Relecture n° 22 ─────────────────────────────────────────────────────────────────────────────────────────────


def test_bitmap_protection_is_lifted_when_the_link_becomes_constant_again(mirror):
    from core.workflows.sync_ownership import SYNC_REWRITE_MODE_OFFSET

    panel, tracks, _logs, _finished = mirror
    _audio, srt, pgs = tracks["B"]
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(60_000, -1_500)))
    panel._on_audio_sync_done(tracks["A"][0].entry_id, tracks["C"][0].entry_id, 0, 0.95, cuts)
    assert _current(panel, pgs).sync_own == "protected"
    panel._on_audio_sync_done(tracks["A"][0].entry_id, tracks["C"][0].entry_id, 300, 0.95, None)
    srt, pgs = _current(panel, srt), _current(panel, pgs)
    assert srt.time_shift_ms == pgs.time_shift_ms == 900
    assert pgs.sync_own == "" and pgs.sync_rewrite_mode == SYNC_REWRITE_MODE_OFFSET


def test_pitch_only_source_calibration_still_shifts_the_bitmaps(mirror):
    from core.workflows.sync_ownership import SYNC_REWRITE_MODE_OFFSET

    panel, tracks, _logs, _finished = mirror
    _audio, srt, pgs = tracks["B"]
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    pitch_only = replace(SyncCalibration.linear(576), cadence_pitch_factor=0.96)
    panel._set_source_calibration("B", pitch_only)
    pgs = _current(panel, pgs)
    assert pgs.sync_own == "" and pgs.time_shift_ms == 576 and pgs.sync_rewrite_mode == SYNC_REWRITE_MODE_OFFSET


# ── Relecture n° 23 ─────────────────────────────────────────────────────────────────────────────────────────────


def _validated(panel, tmp_path) -> list:
    from core.workflows.remux import RemuxWorkflow

    panel._output_edit.setText(str(tmp_path / "out.mkv"))
    config = panel.collect_config()
    remux = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True)
    remux._is_dir_writable = lambda *_a: True  # type: ignore[method-assign]
    return remux.validate(config, plan=remux.compile_plan(config))


def test_cancelling_a_protected_bitmap_keeps_the_remux_valid(mirror, tmp_path):
    panel, tracks, _logs, _finished = mirror
    _audio, srt, pgs = tracks["B"]
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(60_000, -1_500)))
    panel._on_audio_sync_done(tracks["A"][0].entry_id, tracks["C"][0].entry_id, 0, 0.95, cuts)
    panel._on_auto_sync_cancel_requested(_current(panel, pgs))
    pgs = _current(panel, pgs)
    assert pgs.sync_own == "user" and pgs.time_shift_ms == 0
    assert panel._track_calibration(pgs) == SyncCalibration.linear(0)
    assert _validated(panel, tmp_path) == []


def test_bitmap_protected_in_physical_mirror_keeps_its_output_position(mirror):
    """Miroir physique : le tableau garde 0 ms pour le PGS (ni décalage ni mode « offset »), sa sortie suit l'audio
    de la source (+600 ms) ; une mesure sous-titre à coupes le protège à cette position de sortie."""
    panel, tracks, _logs, _finished = mirror
    audio, srt, pgs = tracks["B"]
    panel._workflow_options["sync_mode"] = "physical"
    panel._on_audio_sync_done(audio.entry_id, tracks["A"][0].entry_id, 600, 0.95, None)
    current = _current(panel, pgs)
    current.time_shift_ms, current.sync_calibration, current.sync_rewrite_mode = 0, None, ""
    cuts = SyncCalibration((SyncSegment(0, 600), SyncSegment(60_000, -900)))
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, cuts)
    pgs = _current(panel, pgs)
    assert pgs.sync_own == "protected" and panel._track_calibration(pgs) == SyncCalibration.linear(600)


# ── Relecture n° 24 ─────────────────────────────────────────────────────────────────────────────────────────────


def test_protection_keeps_the_bitmap_own_shift_in_the_table(mirror):
    """PGS placé à +250 ms dans le tableau (sortie : +250 ms) : la protection garde +250 ms, pas le décalage de la
    source."""
    panel, tracks, _logs, _finished = mirror
    _audio, srt, pgs = tracks["B"]
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    panel._track_table.update_time_shift(pgs.entry_id, 250)
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(60_000, -1_500)))
    panel._on_audio_sync_done(tracks["A"][0].entry_id, tracks["C"][0].entry_id, 0, 0.95, cuts)
    pgs = _current(panel, pgs)
    assert pgs.sync_own == "protected" and panel._track_calibration(pgs) == SyncCalibration.linear(250)


def test_second_cut_recomposition_keeps_the_protected_bitmap_offset_in_physical_mode(mirror, tmp_path):
    from core.workflows.sync_ownership import SYNC_REWRITE_MODE_OFFSET

    panel, tracks, _logs, _finished = mirror
    _audio, srt, pgs = tracks["B"]
    panel._workflow_options["sync_mode"] = "physical"
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    for cut in (-1_500, -2_500):
        cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(60_000, cut)))
        panel._on_audio_sync_done(tracks["A"][0].entry_id, tracks["C"][0].entry_id, 0, 0.95, cuts)
        current = _current(panel, pgs)
        assert current.sync_own == "protected" and current.sync_rewrite_mode == SYNC_REWRITE_MODE_OFFSET
        assert panel._track_calibration(current) == SyncCalibration.linear(600)


# ── Relecture n° 25 ─────────────────────────────────────────────────────────────────────────────────────────────


def test_unchecked_audio_does_not_give_the_bitmap_its_mirror_position(mirror):
    """Miroir physique, audio de la source décoché à +600 ms (hors sortie : aucun miroir) : le PGS sort à 0 ms et la
    protection le garde à 0 ms."""
    from PySide6.QtCore import Qt

    panel, tracks, _logs, _finished = mirror
    audio, srt, pgs = tracks["B"]
    panel._workflow_options["sync_mode"] = "physical"
    table = panel._track_table
    row = next(row for row in range(table.rowCount())
               if table.item(row, table.COL_CHECK).data(Qt.ItemDataRole.UserRole).entry_id == audio.entry_id)
    table.item(row, table.COL_CHECK).setCheckState(Qt.CheckState.Unchecked)
    _current(panel, audio).time_shift_ms = 600
    cuts = SyncCalibration((SyncSegment(0, 600), SyncSegment(60_000, -900)))
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, cuts)
    pgs = _current(panel, pgs)
    assert pgs.sync_own == "protected" and panel._track_calibration(pgs) == SyncCalibration.linear(0)


def test_audio_measure_replacing_the_subtitle_link_keeps_the_protected_bitmap_offset(mirror):
    """PGS protégé à +600 ms (lien sous-titre puis coupe de la référence), puis mesure audio constante de la source :
    la protection reste (une mesure audio ne la lève pas), avec son décalage conteneur forcé (jamais préparé)."""
    from core.workflows.sync_ownership import SYNC_REWRITE_MODE_OFFSET

    panel, tracks, _logs, _finished = mirror
    audio, srt, pgs = tracks["B"]
    panel._workflow_options["sync_mode"] = "physical"
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(60_000, -1_500)))
    panel._on_audio_sync_done(tracks["A"][0].entry_id, tracks["C"][0].entry_id, 0, 0.95, cuts)
    assert _current(panel, pgs).sync_own == "protected"
    panel._on_audio_sync_done(audio.entry_id, tracks["C"][0].entry_id, 700, 0.95, None)
    assert panel._sync_links["B"].measured_kind == "audio"
    current = _current(panel, pgs)
    assert current.sync_own == "protected" and current.sync_rewrite_mode == SYNC_REWRITE_MODE_OFFSET
    assert panel._track_calibration(current) == SyncCalibration.linear(600)


# ── Relecture n° 26 ─────────────────────────────────────────────────────────────────────────────────────────────


def test_inherited_pitch_only_calibration_keeps_the_bitmap_mirror_position(mirror):
    """Miroir physique, source à correction de hauteur seule (sans effet sur un sous-titre) héritée par le PGS, audio
    coché à +600 ms : la préparation place le PGS à +600 ms (miroir) ; la protection le garde à +600 ms."""
    from dataclasses import replace

    panel, tracks, _logs, _finished = mirror
    audio, srt, pgs = tracks["B"]
    panel._workflow_options["sync_mode"] = "physical"
    pitch = replace(SyncCalibration.linear(0), cadence_pitch_factor=1.001).to_dict()
    current_audio, current_pgs = _current(panel, audio), _current(panel, pgs)
    current_audio.time_shift_ms, current_audio.sync_calibration = 600, pitch
    current_pgs.time_shift_ms, current_pgs.sync_calibration, current_pgs.sync_rewrite_mode = 0, pitch, ""
    assert panel._output_calibration(current_pgs) == SyncCalibration.linear(600)
    cuts = SyncCalibration((SyncSegment(0, 600), SyncSegment(60_000, -900)))
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, cuts)
    pgs = _current(panel, pgs)
    assert pgs.sync_own == "protected" and panel._track_calibration(pgs) == SyncCalibration.linear(600)


def test_audio_measure_keeps_the_forced_offset_of_a_bitmap_shift_typed_by_the_user(mirror):
    """PGS protégé puis décalé à la main (+450 ms, synchro propre ``user``) : une mesure audio de la source garde son
    décalage et son mode « offset » forcé (jamais préparé)."""
    from core.workflows.sync_ownership import SYNC_REWRITE_MODE_OFFSET

    panel, tracks, _logs, _finished = mirror
    audio, srt, pgs = tracks["B"]
    panel._workflow_options["sync_mode"] = "physical"
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(60_000, -1_500)))
    panel._on_audio_sync_done(tracks["A"][0].entry_id, tracks["C"][0].entry_id, 0, 0.95, cuts)
    panel._track_table.update_time_shift(pgs.entry_id, 450)
    panel._on_track_time_shift_edited(_current(panel, pgs))
    assert _current(panel, pgs).sync_own == "user"
    panel._on_audio_sync_done(audio.entry_id, tracks["C"][0].entry_id, 700, 0.95, None)
    current = _current(panel, pgs)
    assert current.sync_rewrite_mode == SYNC_REWRITE_MODE_OFFSET
    assert panel._track_calibration(current) == SyncCalibration.linear(450)


# ── Relecture n° 27 ─────────────────────────────────────────────────────────────────────────────────────────────


def test_explicit_zero_track_calibration_without_marker_is_not_a_physical_mirror():
    """Ancien job sans marqueur : SRT à calibration individuelle explicite à 0 ms → synchro propre (règle historique),
    jamais placé par le miroir (sinon décalé avec la source par la matrice Hybrid)."""
    from types import SimpleNamespace

    from core.workflows.sync_ownership import follows_physical_mirror

    srt = SimpleNamespace(track_type="subtitle", sync_own="", time_shift_ms=0, sync_rewrite_mode="", codec="SRT",
                          sync_calibration=SyncCalibration.linear(0).to_dict())
    assert not follows_physical_mirror(srt, "physical", "mirror")


def test_subtitle_reference_in_physical_mirror_composes_with_its_output_position(mirror):
    """Référence SRT placée à +600 ms par le miroir physique (0 ms au tableau) : une proposition à coupes relative à
    +400 ms place la cible à +1 000 ms."""
    panel, tracks, _logs, _finished = mirror
    ref_audio, ref_srt = tracks["A"]
    panel._workflow_options["sync_mode"] = "physical"
    panel._on_audio_sync_done(ref_audio.entry_id, tracks["C"][0].entry_id, 600, 0.95, None)
    current = _current(panel, ref_srt)
    current.time_shift_ms, current.sync_calibration, current.sync_rewrite_mode = 0, None, ""
    assert panel._output_calibration(current) == SyncCalibration.linear(600)
    _audio, srt, _pgs = tracks["B"]
    cuts = SyncCalibration((SyncSegment(0, 400), SyncSegment(60_000, -900)))
    panel._on_subtitle_sync_done(srt.entry_id, ref_srt.entry_id, 400, 0.97, cuts)
    assert panel._source_calibration("B").segments[0].shift_ms == 1_000


# ── Relecture n° 28 ─────────────────────────────────────────────────────────────────────────────────────────────


def _reference_in_physical_mirror(panel, tracks):
    """Référence SRT de A placée à +600 ms par le miroir physique (0 ms au tableau)."""
    ref_audio, ref_srt = tracks["A"]
    panel._workflow_options["sync_mode"] = "physical"
    panel._on_audio_sync_done(ref_audio.entry_id, tracks["C"][0].entry_id, 600, 0.95, None)
    current = _current(panel, ref_srt)
    current.time_shift_ms, current.sync_calibration, current.sync_rewrite_mode = 0, None, ""
    return ref_audio, current


def test_proposal_on_an_own_track_composes_with_the_reference_output_position(mirror):
    panel, tracks, _logs, _finished = mirror
    _ref_audio, ref_srt = _reference_in_physical_mirror(panel, tracks)
    _audio, srt, _pgs = tracks["B"]
    srt.sync_own, srt.sync_calibration, srt.time_shift_ms = "user", SyncCalibration.linear(100).to_dict(), 100
    panel._own_sync_entry_ids.add(srt.entry_id)
    cuts = SyncCalibration((SyncSegment(0, 400), SyncSegment(60_000, -900)))
    panel._on_subtitle_sync_done(srt.entry_id, ref_srt.entry_id, 400, 0.97, cuts)
    current = _current(panel, srt)
    assert current.sync_own == "user" and panel._track_calibration(current).segments[0].shift_ms == 1_000


def test_studio_relative_position_uses_the_reference_output_position(mirror):
    """Cible héritière à 0 ms, référence en miroir à +600 ms : le Studio affiche −600 ms (relatif), comme la
    validation le recompose."""
    panel, tracks, _logs, _finished = mirror
    _ref_audio, ref_srt = _reference_in_physical_mirror(panel, tracks)
    _audio, srt, _pgs = tracks["B"]
    assert panel._relative_sync_calibration(_current(panel, srt), ref_srt) == SyncCalibration.linear(-600)


def test_unchecking_the_mirror_audio_recomputes_the_linked_target(mirror):
    from PySide6.QtCore import Qt

    panel, tracks, _logs, _finished = mirror
    ref_audio, ref_srt = _reference_in_physical_mirror(panel, tracks)
    _audio, srt, _pgs = tracks["B"]
    cuts = SyncCalibration((SyncSegment(0, 400), SyncSegment(60_000, -900)))
    panel._on_subtitle_sync_done(srt.entry_id, ref_srt.entry_id, 400, 0.97, cuts)
    assert panel._source_calibration("B").segments[0].shift_ms == 1_000
    table = panel._track_table
    row = next(row for row in range(table.rowCount())
               if table.item(row, table.COL_CHECK).data(Qt.ItemDataRole.UserRole).entry_id == ref_audio.entry_id)
    table.item(row, table.COL_CHECK).setCheckState(Qt.CheckState.Unchecked)
    assert panel._source_calibration("B").segments[0].shift_ms == 400


# ── Relecture n° 29 ─────────────────────────────────────────────────────────────────────────────────────────────


def test_grouped_check_change_recomputes_the_linked_target(mirror):
    """Audio porteur du miroir décoché (cible à +400 ms) puis toutes les pistes recochées par la case d'en-tête : la
    référence repasse à +600 ms, la cible suit à +1 000 ms."""
    from PySide6.QtCore import Qt

    panel, tracks, _logs, _finished = mirror
    ref_audio, ref_srt = _reference_in_physical_mirror(panel, tracks)
    _audio, srt, _pgs = tracks["B"]
    cuts = SyncCalibration((SyncSegment(0, 400), SyncSegment(60_000, -900)))
    panel._on_subtitle_sync_done(srt.entry_id, ref_srt.entry_id, 400, 0.97, cuts)
    table = panel._track_table
    row = next(row for row in range(table.rowCount())
               if table.item(row, table.COL_CHECK).data(Qt.ItemDataRole.UserRole).entry_id == ref_audio.entry_id)
    table.item(row, table.COL_CHECK).setCheckState(Qt.CheckState.Unchecked)
    assert panel._source_calibration("B").segments[0].shift_ms == 400
    panel._set_all_tracks(True)
    assert panel._source_calibration("B").segments[0].shift_ms == 1_000


def test_review_preview_of_an_own_target_judges_the_loop_like_the_application(mirror):
    """Référence SRT de A en miroir à +600 ms, A synchronisée sur l'audio de B ; SRT de B à synchro propre : aucune
    boucle pour la piste elle-même → aperçu « Synchro à valider » = application (+1 000 ms)."""
    panel, tracks, _logs, _finished = mirror
    ref_audio, ref_srt = tracks["A"]
    b_audio, srt, _pgs = tracks["B"]
    panel._workflow_options["sync_mode"] = "physical"
    panel._on_audio_sync_done(ref_audio.entry_id, b_audio.entry_id, 600, 0.95, None)
    current = _current(panel, ref_srt)
    current.time_shift_ms, current.sync_calibration, current.sync_rewrite_mode = 0, None, ""
    srt.sync_own, srt.sync_calibration, srt.time_shift_ms = "user", SyncCalibration.linear(100).to_dict(), 100
    panel._own_sync_entry_ids.add(srt.entry_id)
    cuts = SyncCalibration((SyncSegment(0, 400), SyncSegment(60_000, -900)))
    proposed = panel._proposed_sync(_current(panel, srt), current, cuts)
    panel._on_subtitle_sync_done(srt.entry_id, ref_srt.entry_id, 400, 0.97, cuts)
    applied = panel._track_calibration(_current(panel, srt))
    assert proposed.segments[0].shift_ms == applied.segments[0].shift_ms == 1_000


def test_studio_describes_subtitle_junctions_as_such(studio_env, tmp_path):
    studio_module, hint = studio_env
    dialog = _studio(studio_module, tmp_path, hint)
    dialog._set_review_ranges(((58_000.0, 62_000.0),), kind="junctions")
    assert "jonction" in dialog.listen_status.text() or "junction" in dialog.listen_status.text()
    dialog._set_review_ranges(((58_000.0, 62_000.0),))
    assert "acousti" in dialog.listen_status.text()


# ── Relecture n° 30 ─────────────────────────────────────────────────────────────────────────────────────────────


def test_reference_and_target_mirrors_changed_together_still_follow(mirror):
    """Audios de la référence et de la cible décochés puis recochés ensemble (case d'en-tête) : la cible suit sa
    référence à chaque fois (+400 ms, puis +1 000 ms)."""
    panel, tracks, _logs, _finished = mirror
    _ref_audio, ref_srt = _reference_in_physical_mirror(panel, tracks)
    _audio, srt, _pgs = tracks["B"]
    cuts = SyncCalibration((SyncSegment(0, 400), SyncSegment(60_000, -900)))
    panel._on_subtitle_sync_done(srt.entry_id, ref_srt.entry_id, 400, 0.97, cuts)
    assert panel._source_calibration("B").segments[0].shift_ms == 1_000
    panel._set_all_tracks(False)
    assert panel._source_calibration("B").segments[0].shift_ms == 400
    panel._set_all_tracks(True)
    assert panel._source_calibration("B").segments[0].shift_ms == 1_000


def test_review_preview_of_an_own_audio_target_judges_the_loop_on_its_source(mirror):
    """Audio de B à synchro propre (il rejoint sa source à l'application), référence A synchronisée sur le SRT de B :
    boucle entre sources dans les deux parcours → aperçu = application."""
    panel, tracks, _logs, _finished = mirror
    ref_audio, ref_srt = tracks["A"]
    b_audio, b_srt, _pgs = tracks["B"]
    panel._on_subtitle_sync_done(ref_srt.entry_id, b_srt.entry_id, 600, 0.97, None)
    assert panel._source_calibration("A").segments[0].shift_ms == 600
    b_audio.sync_own, b_audio.sync_calibration, b_audio.time_shift_ms = "user", SyncCalibration.linear(100).to_dict(), 100
    panel._own_sync_entry_ids.add(b_audio.entry_id)
    proposed = panel._proposed_sync(_current(panel, b_audio), _current(panel, ref_audio), SyncCalibration.linear(400))
    panel._on_audio_sync_done(b_audio.entry_id, ref_audio.entry_id, 400, 0.95, None)
    assert proposed.segments[0].shift_ms == panel._source_calibration("B").segments[0].shift_ms


def test_studio_keeps_the_junction_message_after_the_jump_and_with_a_measurement(studio_env, tmp_path, monkeypatch):
    studio_module, hint = studio_env
    dialog = _studio(studio_module, tmp_path, hint)
    junction = ("jonction", "junction")
    dialog._set_review_ranges(((58_000.0, 62_000.0),), kind="junctions")
    dialog._goto_review_range(0)
    assert any(word in dialog.listen_status.text() for word in junction)

    def ready(_cal):
        dialog.listen_status.setText("Résultat de la mesure")
        return True

    monkeypatch.setattr(dialog, "_on_auto_sub_sync_ready", ready)
    dialog._on_auto_sync_review(SyncCalibration.linear(0), ((58_000.0, 62_000.0),), "junctions")
    text = dialog.listen_status.text()
    assert any(word in text for word in junction) and "Résultat de la mesure" in text


# ── Relecture n° 31 ─────────────────────────────────────────────────────────────────────────────────────────────


def _mirror_follow_order(panel, offsets: dict[str, int | None], moved_tracks: set[str]) -> list[str]:
    """Ordre du suivi d'un changement de miroir (décalages d'origine : 1 pour chaque source)."""
    from dataclasses import replace

    from core.workflows.sync_panel_state import SyncMachine

    order: list[str] = []
    machine = SyncMachine(replace(panel._capture_sync_state(), followed_mirrors={"A": 1, "B": 1, "C": 1}))
    machine.mirror_offsets = lambda: offsets
    machine.follow_track_links = lambda **_k: order.append("pistes") or moved_tracks
    machine.propagate_sync = lambda changed, *_a, **_k: order.extend(sorted(filter(None, changed))) or False
    machine.follow_mirror_changes()
    return order


def test_mirror_changes_are_followed_references_first(mirror):
    """Chaîne C → A → B : sources au miroir changé recalculées des références vers les dépendantes (B n'est
    recalculée qu'une fois, sur l'état final)."""
    panel, _tracks, _logs, _finished = mirror
    from core.workflows.sync_links import SyncLink

    panel._sync_links["A"] = SyncLink("C", "c", SyncCalibration.linear(0), "audio")
    panel._sync_links["B"] = SyncLink("A", "a", SyncCalibration.linear(0), "subtitle")
    assert _mirror_follow_order(panel, {"A": None, "B": None, "C": None}, set()) == ["C", "A", "B"]


def test_review_preview_of_an_own_audio_directly_referenced_sees_the_loop(mirror):
    """Référence A calée sur l'audio propre de B lui-même : il rejoint sa source à l'application (boucle, synchro de A
    retirée) → aperçu = application."""
    panel, tracks, _logs, _finished = mirror
    ref_audio, _ref_srt = tracks["A"]
    b_audio, _b_srt, _pgs = tracks["B"]
    b_audio.sync_own, b_audio.sync_calibration, b_audio.time_shift_ms = "user", SyncCalibration.linear(100).to_dict(), 100
    panel._own_sync_entry_ids.add(b_audio.entry_id)
    panel._on_audio_sync_done(ref_audio.entry_id, b_audio.entry_id, 600, 0.95, None)
    proposed = panel._proposed_sync(_current(panel, b_audio), _current(panel, ref_audio), SyncCalibration.linear(400))
    panel._on_audio_sync_done(b_audio.entry_id, ref_audio.entry_id, 400, 0.95, None)
    assert proposed.segments[0].shift_ms == panel._source_calibration("B").segments[0].shift_ms


def test_studio_review_jump_shows_the_review_message_not_a_stale_state(studio_env, tmp_path):
    studio_module, hint = studio_env
    dialog = _studio(studio_module, tmp_path, hint)
    dialog._set_review_ranges(((58_000.0, 62_000.0), (90_000.0, 95_000.0)), kind="junctions")
    message = dialog.listen_status.text()
    dialog.listen_status.setText("Lecture de la référence…")
    dialog._goto_review_range(1)
    assert dialog.listen_status.text() == message
    dialog.listen_status.setText("")
    dialog._goto_review_range(0)
    assert dialog.listen_status.text() == message


def test_measure_probes_each_file_once_without_a_given_cache(monkeypatch, tmp_path):
    """Sans cache fourni (adaptateur ``scan``) : la référence et la cible sont lues avec un même cache (une sonde
    par fichier, deux pistes d'un même MKV comprises)."""
    import core.workflows.subtitle_sync_scan as scan_module

    caches: list = []
    original = scan_module.read_subtitle_cues

    def recording(*args, cache=None, **kwargs):
        caches.append(cache)
        return original(*args, cache=cache, **kwargs)

    monkeypatch.setattr(scan_module, "read_subtitle_cues", recording)
    film = _film(40)
    ref, tgt = _srt(tmp_path / "ref.srt", film), _srt(tmp_path / "tgt.srt", film)
    _scanner().measure(ref, 0, tgt, 0)
    assert len(caches) == 2 and caches[0] is not None and caches[0] is caches[1]


# ── Relecture n° 32 ─────────────────────────────────────────────────────────────────────────────────────────────


def test_mirror_follow_settles_track_links_before_source_links(mirror):
    """Piste de C recalée dans son fichier (référence du lien de A) : suivie d'abord, puis sources propagées des
    références vers les dépendantes (C, puis A)."""
    from core.workflows.sync_links import SyncLink

    panel, tracks, _logs, _finished = mirror
    c_srt = tracks["C"][1]
    panel._sync_links["A"] = SyncLink("C", c_srt.entry_id, SyncCalibration.linear(0), "subtitle")
    panel._sync_links["B"] = SyncLink("A", "a", SyncCalibration.linear(0), "subtitle")
    panel._track_sync_links[c_srt.entry_id] = SyncLink("C", tracks["C"][0].entry_id, SyncCalibration.linear(0))
    assert _mirror_follow_order(panel, {"A": None, "B": 1, "C": 1}, {c_srt.entry_id}) == ["pistes", "C", "A"]


def test_studio_validated_proposal_is_applied_even_unchanged(mirror, monkeypatch):
    """Source calée par une mesure audio, proposition sous-titre à relire qui retrouve les mêmes segments, validée au
    Studio : appliquée (lien de nature « subtitle », sous-titre image en décalage forcé)."""
    from PySide6.QtWidgets import QDialog

    from core.workflows.sync_ownership import SYNC_REWRITE_MODE_OFFSET
    from ui.panels.remux_panel.widgets import sync_studio_dialog as studio_module

    panel, tracks, logs, _finished = mirror
    ref_audio, ref_srt = tracks["A"]
    b_audio, srt, pgs = tracks["B"]
    panel._on_audio_sync_done(b_audio.entry_id, ref_audio.entry_id, 600, 0.95, None)
    assert panel._sync_links["B"].measured_kind == "audio"

    class _Studio:
        def __init__(self, *_a, calibration=None, **_k):
            self.calibration = calibration
            self.review_ranges_ms = ((58_000.0, 62_000.0),)

        def exec(self):
            return QDialog.DialogCode.Accepted

        def result_calibration(self):
            return self.calibration, round(self.calibration.segments[0].shift_ms)

    monkeypatch.setattr(studio_module, "SyncStudioDialog", _Studio)
    monkeypatch.setattr("ui.panels.remux_panel.panel._AudioSyncReferenceDialog",
                        lambda choices, **_k: SimpleNamespace(exec=lambda: QDialog.DialogCode.Accepted,
                                                              selected_entry=lambda: _current(panel, ref_srt)))
    panel._on_sync_studio_requested(_current(panel, srt))
    assert panel._sync_links["B"].measured_kind == "subtitle"
    assert _current(panel, pgs).sync_rewrite_mode == SYNC_REWRITE_MODE_OFFSET
    assert not any("aucune modification" in text for _level, text in logs[-3:])


def test_studio_shows_the_measured_confidence_of_the_fallback(studio_env, tmp_path, monkeypatch):
    studio_module, hint = studio_env
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda _self, *_a, **_k: SubtitleSyncMeasurement.unpaired(
        SyncCalibration.linear(300), method="correlation", confidence=0.918))
    dialog = _studio(studio_module, tmp_path, None)
    dialog._run_auto_subtitle_sync()
    from PySide6.QtCore import QCoreApplication

    QCoreApplication.processEvents()
    assert "92" in dialog.listen_status.text() and "100" not in dialog.listen_status.text()
    dialog.close()


def test_right_click_review_passes_the_measurement_summary_to_the_studio(studio_env, tmp_path):
    studio_module, hint = studio_env
    dialog = studio_module.SyncStudioDialog(
        target_entry=TrackEntry(3, "subtitle", "SubRip", "", "fre", "", file_id="B"),
        target_source_path=tmp_path / "b.mkv", target_stream_index=3,
        reference_entry=TrackEntry(2, "subtitle", "SubRip", "", "fre", "", file_id="A"),
        reference_source_path=tmp_path / "a.mkv", reference_stream_index=2, cadence_hint=None,
        calibration=SyncCalibration.linear(0), review_ranges_ms=((58_000.0, 62_000.0),), review_kind="junctions",
        review_details="Appariement (texte) : +300.0 ms, confiance 92 %.\nAvertissement")
    dialog._goto_review_range(0)
    text = dialog.listen_status.text()
    assert "Appariement (texte)" in text and "Avertissement" in text
    dialog.close()


# ── Relecture n° 33 ─────────────────────────────────────────────────────────────────────────────────────────────


def test_chain_through_a_track_relinked_in_the_intermediate_source_recomputes_once(mirror, monkeypatch):
    """C → A → B, le lien de B porte sur une piste de A recalée dans son fichier : un déplacement de C recalcule B
    une seule fois, sur la position à jour de cette piste (aucun état provisoire, chapitres édités intacts)."""
    panel, tracks, _logs, _finished = mirror
    a_audio, a_srt = tracks["A"]
    _b_audio, b_srt, _pgs = tracks["B"]
    c_audio = tracks["C"][0]
    panel._on_audio_sync_done(a_audio.entry_id, c_audio.entry_id, 200, 0.95, None)
    panel._link_track_sync(_current(panel, a_srt), _current(panel, a_audio), SyncCalibration.linear(100))
    panel._apply_track_only_sync(_current(panel, a_srt), _current(panel, a_audio), SyncCalibration.linear(100),
                                 "Synchro Studio", manual=True)
    assert panel._track_calibration(_current(panel, a_srt)) == SyncCalibration.linear(300)
    panel._on_subtitle_sync_done(b_srt.entry_id, a_srt.entry_id, 50, 0.97, None)
    assert panel._source_calibration("B").segments[0].shift_ms == 350
    from core.workflows.sync_panel_state import SyncMachine

    # Écart avec la position périmée de la piste : un recalcul provisoire se verrait.
    panel._set_source_calibration("B", SyncCalibration.linear(0))
    panel._set_source_calibration("C", SyncCalibration.linear(1_000))
    applied: list[float] = []
    original = SyncMachine.set_source_calibration

    def spy(machine, file_id, calibration, **kwargs):
        if file_id == "B":
            applied.append(calibration.segments[0].shift_ms)
        return original(machine, file_id, calibration, **kwargs)

    monkeypatch.setattr(SyncMachine, "set_source_calibration", spy)
    panel._propagate_sync({"C"})
    assert applied == [1_350]


def test_studio_validated_subtitle_proposal_signals_its_end(mirror, monkeypatch):
    test_studio_validated_proposal_is_applied_even_unchanged(mirror, monkeypatch)
    _panel, _tracks, _logs, finished = mirror
    assert finished and finished[-1] is True


def test_right_click_review_details_are_translated(mirror, monkeypatch):
    import core.subtitles.match as match
    from core.i18n import current_language, set_current_language
    from core.workflows.subtitle_sync_scan import SubtitleSyncReviewRequired

    panel, tracks, _logs, _finished = mirror
    _audio, srt, _pgs = tracks["B"]
    ref_srt = tracks["A"][1]
    measurement = replace(match.SubtitleSyncMeasurement.unpaired(SyncCalibration.linear(300), method="text",
                                                                 confidence=0.92),
                          warnings=("Synchronisation automatique terminée (+1.0 ms, confiance 50%).",))
    captured: dict = {}
    monkeypatch.setattr(panel, "_confirm_coherent_sync", lambda *_a, **_k: "review")
    monkeypatch.setattr(panel, "_review_sync_proposal", lambda *_a, **kwargs: captured.update(kwargs))
    previous = current_language()
    set_current_language("eng")
    try:
        panel._on_subtitle_sync_review(srt.entry_id, ref_srt.entry_id, SyncCalibration.linear(300),
                                       ((58_000.0, 62_000.0),), SubtitleSyncReviewRequired(measurement))
    finally:
        set_current_language(previous)
    assert "Automatic synchronization completed" in captured["review_details"]
    assert "terminée" not in captured["review_details"]


def test_absolute_studio_keeps_the_measured_confidence(studio_env, tmp_path, monkeypatch):
    from core.workflows.sync_calibration import compose_calibrations

    studio_module, hint = studio_env
    monkeypatch.setattr(SubtitleSyncScanner, "measure", lambda _self, *_a, **_k: SubtitleSyncMeasurement.unpaired(
        SyncCalibration.linear(300), method="correlation", confidence=0.918))
    dialog = _studio(studio_module, tmp_path, None)
    position = replace(SyncCalibration.linear(500), confidence=0.75)
    dialog._measurement_transform = lambda measured: compose_calibrations(measured, position)
    dialog._run_auto_subtitle_sync()
    from PySide6.QtCore import QCoreApplication

    QCoreApplication.processEvents()
    assert "92" in dialog.listen_status.text() and "75" not in dialog.listen_status.text()
    dialog.close()


# ── Relecture n° 34 ─────────────────────────────────────────────────────────────────────────────────────────────


def _add_source(panel, tmp_path, name: str) -> list[TrackEntry]:
    from tests.test_remux import _COLOR_A, _audio, _file_info, _subtitle, _track
    from ui.panels.remux_panel import SourceFile

    path = tmp_path / f"{name}.mkv"
    path.touch()
    entries = [_track(1, "audio", file_id=name), _track(2, "subtitle", codec="SRT", file_id=name)]
    entries[1].orig_codec = "subrip"
    info = _file_info(path=path, audios=[_audio(index=1)], subs=[_subtitle(index=2)])
    panel._source_files.append(SourceFile(id=name, path=path, color=_COLOR_A, info=info, tracks=entries))
    panel._source_names[name] = f"{name}.mkv"
    panel._source_colors[name] = _COLOR_A
    panel._track_table.append_tracks(_COLOR_A, entries)
    return entries


def test_tracks_moved_while_reading_a_reference_are_followed_by_their_dependents(mirror, tmp_path):
    """Deux branches : B suit le SRT de A ; D suit le SRT de C recalé dans son fichier. Pendant la propagation de A,
    la lecture de la référence de B suit les pistes recalées (le SRT de C bouge) : D le suit aussi."""
    panel, tracks, _logs, _finished = mirror
    a_srt = tracks["A"][1]
    _b_audio, b_srt, _pgs = tracks["B"]
    c_audio, c_srt = tracks["C"]
    _d_audio, d_srt = _add_source(panel, tmp_path, "D")
    panel._link_track_sync(_current(panel, c_srt), _current(panel, c_audio), SyncCalibration.linear(50))
    panel._apply_track_only_sync(_current(panel, c_srt), _current(panel, c_audio), SyncCalibration.linear(50),
                                 "Synchro Studio", manual=True)
    panel._on_subtitle_sync_done(d_srt.entry_id, c_srt.entry_id, 400, 0.97, None)
    assert panel._source_calibration("D").segments[0].shift_ms == 450
    panel._on_subtitle_sync_done(b_srt.entry_id, a_srt.entry_id, 100, 0.97, None)
    panel._track_table.update_time_shift(c_audio.entry_id, 600)  # C déplacée hors propagation : SRT de C périmé
    panel._propagate_sync({"A"})
    assert panel._track_calibration(_current(panel, c_srt)) == SyncCalibration.linear(650)
    assert panel._source_calibration("D").segments[0].shift_ms == 1_050


def test_review_applied_logs_the_measured_confidence(mirror, monkeypatch):
    import core.subtitles.match as match
    from core.workflows.subtitle_sync_scan import SubtitleSyncReviewRequired

    panel, tracks, logs, _finished = mirror
    _audio, srt, _pgs = tracks["B"]
    ref_srt = tracks["A"][1]
    measurement = match.SubtitleSyncMeasurement.unpaired(SyncCalibration.linear(300), method="correlation",
                                                         confidence=0.73)
    monkeypatch.setattr(panel, "_confirm_coherent_sync", lambda *_a, **_k: "apply")
    confidences: list[float] = []
    original = panel._on_subtitle_sync_done
    monkeypatch.setattr(panel, "_on_subtitle_sync_done",
                        lambda *args, **kwargs: confidences.append(args[3]) or original(*args, **kwargs))
    panel._on_subtitle_sync_review(srt.entry_id, ref_srt.entry_id, SyncCalibration.linear(300),
                                   ((58_000.0, 62_000.0),), SubtitleSyncReviewRequired(measurement))
    assert confidences == [0.73]


# ── Relecture complémentaire du lot ─────────────────────────────────────────────────────────────────────────────


def test_cancelling_a_cut_source_releases_its_policy_protected_bitmap(mirror):
    """B mesurée sur son SRT (+600 ms, PGS en décalage conteneur forcé), puis rendue à coupes par sa référence (PGS
    protégé à +600) : annuler la synchro de B rend le PGS à sa source, à 0 avec ses voisines, sans décalage forcé."""
    panel, tracks, _logs, _finished = mirror
    audio, srt, pgs = tracks["B"]
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(60_000, -1_500)))
    panel._on_audio_sync_done(tracks["A"][0].entry_id, tracks["C"][0].entry_id, 0, 0.95, cuts)
    assert _current(panel, pgs).sync_own == "protected"
    panel._on_auto_sync_cancel_requested(_current(panel, srt))
    released = _current(panel, pgs)
    assert not released.sync_own and released.entry_id not in panel._own_sync_entry_ids
    assert not released.sync_rewrite_mode and released.entry_id not in panel._policy_offset_ids
    assert panel._output_calibration(released) == panel._output_calibration(_current(panel, srt)) \
        == panel._output_calibration(_current(panel, audio)) == SyncCalibration.linear(0)


def test_refused_junctions_fail_every_caller_and_the_refusal_lists_the_zones(monkeypatch, tmp_path):
    """``--reject-coherent-sync`` : jonction de sous-titres refusée par ``sync.scan`` et par les jobs (message avec
    les zones) ; acceptée, un seul avertissement de jonction, structuré."""
    import core.subtitles.match as match
    from core.jobs.source_sync import measure_pair

    film = _film(40)
    ref, tgt = _srt(tmp_path / "ref.srt", film), _srt(tmp_path / "tgt.srt", film)
    original = match.measure_subtitle_sync
    monkeypatch.setattr(match, "measure_subtitle_sync", lambda *a, **k: _with_junction(original(*a, **k)))
    request = {"ref": str(ref), "target": str(tgt), "type": "subtitle", "cadence_auto": False}
    _result, sink = _call(request)
    warnings = [event.data for event in sink.events if event.type.value == "warning"]
    junctions = [data for data in warnings if "jonction" in str(data.get("message", "")).lower()]
    assert len(junctions) == 1 and junctions[0].get("code") == "sync_unverified"
    with pytest.raises(Exception, match=r"58,0 s|58\.0|0:58|58 s") as caught:
        _call({**request, "reject_coherent_sync": True})
    assert "jonction" in str(caught.value)
    ref_track = _entry(0, "subtitle", "subrip", "fre", "r")
    tgt_track = _entry(0, "subtitle", "subrip", "fre", "t")
    emitted: list[tuple] = []
    with pytest.raises(Exception, match="jonction"):
        measure_pair(SourceInput(ref, 0, [ref_track]), ref_track, SourceInput(tgt, 1, [tgt_track]), tgt_track,
                     kind="subtitle", mode="auto", config=SimpleNamespace(tool_ffmpeg="ffmpeg", tool_ffprobe="ffprobe"),
                     options=SimpleNamespace(reject_coherent_sync=True),
                     logger=SimpleNamespace(emit=lambda *a, **k: emitted.append(a)))


def test_review_of_an_own_track_does_not_decline_the_source_cadence(mirror, monkeypatch):
    """Relecture d'une proposition sur une piste propre, conversion décochée : le refus ne vaut pas pour sa source."""
    from PySide6.QtWidgets import QDialog

    panel, tracks, _logs, _finished = mirror
    _audio, srt, _pgs = tracks["B"]
    panel._own_sync_entry_ids.add(srt.entry_id)
    panel._apply_track_only_sync(_current(panel, srt), None, SyncCalibration.linear(200), "Synchro Studio",
                                 manual=True)
    assert not panel._track_inherits_source_sync(_current(panel, srt))
    dialog = SimpleNamespace(exec=lambda: QDialog.DialogCode.Accepted, cadence_declined=True,
                             result_calibration=lambda: (SyncCalibration.linear(300), 300))
    monkeypatch.setattr(panel, "_sync_studio_dialog", lambda *a, **k: dialog)
    panel._review_sync_proposal(_current(panel, srt), _current(panel, tracks["A"][1]), SyncCalibration.linear(300),
                                ((58_000.0, 62_000.0),), subtitle=True)
    assert "B" not in panel._cadence_declined_source_ids


# ── Relecture n° 35 ──────────────────────────────────────────────────────────────────────────────────────────────


def test_bitmap_rejoining_a_subtitle_measured_source_gets_the_forced_offset(mirror):
    """Mode physique : PGS propre à 0 ms, source mesurée sur son SRT (+600) ; annuler la synchro propre du PGS le rend
    à sa source avec le décalage conteneur forcé (sinon préparation physique d'un sous-titre image, refusée)."""
    panel, tracks, _logs, _finished = mirror
    panel._workflow_options["sync_mode"] = "physical"
    _audio, srt, pgs = tracks["B"]
    panel._own_sync_entry_ids.add(pgs.entry_id)
    panel._apply_track_only_sync(_current(panel, pgs), None, SyncCalibration.linear(0), "Synchro Studio",
                                 manual=True)
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    assert _current(panel, pgs).sync_own == "user"
    panel._on_auto_sync_cancel_requested(_current(panel, pgs))
    rejoined = _current(panel, pgs)
    assert not rejoined.sync_own and rejoined.time_shift_ms == 600
    assert rejoined.sync_rewrite_mode == "offset" and rejoined.entry_id in panel._policy_offset_ids


def test_loop_release_of_a_source_releases_its_policy_protected_bitmap(mirror):
    """B mesurée sur son SRT (+600), PGS protégé par des coupes de sa référence A ; A synchronisée ensuite sur B
    (boucle) : la synchro de B est retirée, son PGS revient à sa source avec ses voisines, sans décalage forcé."""
    panel, tracks, _logs, _finished = mirror
    audio, srt, pgs = tracks["B"]
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(60_000, -1_500)))
    panel._on_audio_sync_done(tracks["A"][0].entry_id, tracks["C"][0].entry_id, 0, 0.95, cuts)
    assert _current(panel, pgs).sync_own == "protected"
    panel._on_audio_sync_done(tracks["A"][0].entry_id, audio.entry_id, 300, 0.95, None)
    assert "B" not in panel._sync_links
    released = _current(panel, pgs)
    assert not released.sync_own and released.entry_id not in panel._own_sync_entry_ids
    assert not released.sync_rewrite_mode and released.entry_id not in panel._policy_offset_ids
    assert panel._output_calibration(released) == panel._output_calibration(_current(panel, srt)) \
        == panel._output_calibration(_current(panel, audio)) == SyncCalibration.linear(0)


# ── Relecture n° 36 ──────────────────────────────────────────────────────────────────────────────────────────────


def _own_pgs_then_subtitle_link(panel, tracks):
    """Mode physique : PGS de B propre à 0 ms, puis B mesurée sur le SRT de A (+600)."""
    panel._workflow_options["sync_mode"] = "physical"
    _audio, srt, pgs = tracks["B"]
    panel._own_sync_entry_ids.add(pgs.entry_id)
    panel._apply_track_only_sync(_current(panel, pgs), None, SyncCalibration.linear(0), "Synchro Studio",
                                 manual=True)
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)


def _rejoins_with_forced_offset(panel, pgs, shift_ms):
    panel._on_auto_sync_cancel_requested(_current(panel, pgs))
    rejoined = _current(panel, pgs)
    assert not rejoined.sync_own and rejoined.time_shift_ms == shift_ms
    assert rejoined.sync_rewrite_mode == "offset" and rejoined.entry_id in panel._policy_offset_ids


def test_removed_reference_keeps_the_subtitle_nature_of_the_kept_sync(mirror, tmp_path):
    """Référence A retirée : B garde +600 sans lien, la nature sous-titre de sa mesure reste connue (aussi après la
    session) ; le PGS propre qui rejoint sa source reçoit le décalage conteneur forcé."""
    from ui.panels.remux_panel.functions import inspection as inspection_functions
    from ui.panels.remux_panel.functions import workflow

    panel, tracks, _logs, _finished = mirror
    audio, _srt, pgs = tracks["B"]
    _own_pgs_then_subtitle_link(panel, tracks)
    inspection_functions.on_remove_file(panel, "A")
    assert "B" not in panel._sync_links and _current(panel, audio).time_shift_ms == 600
    panel._output_edit.setText(str(tmp_path / "out.mkv"))
    session = workflow._session_job(panel)
    workflow.restore(panel, panel.collect_config(), [source.info for source in panel._source_files],
                     session["_muxiveo_session"])
    assert panel._subtitle_sync_sources == {panel._source_files[0].id}  # B, seule source restante
    _rejoins_with_forced_offset(panel, pgs, 600)


def test_entered_offset_keeps_the_subtitle_nature_of_the_kept_sync(mirror):
    """Saisie de +700 sur l'audio de B : le lien disparaît, ses autres pistes gardent +600 ; le PGS propre qui rejoint
    sa source reçoit le décalage conteneur forcé."""
    panel, tracks, _logs, _finished = mirror
    audio, srt, pgs = tracks["B"]
    _own_pgs_then_subtitle_link(panel, tracks)
    edited = _current(panel, audio)
    edited.time_shift_ms = 700
    panel._track_table.time_shift_edited.emit(edited)
    assert "B" not in panel._sync_links and _current(panel, srt).time_shift_ms == 600
    _rejoins_with_forced_offset(panel, pgs, 600)


def test_cancelling_every_track_of_the_source_releases_the_forced_offset(mirror):
    """B mesurée sur son SRT (+600, PGS en décalage forcé) ; audio, SRT puis PGS annulés un par un : plus de synchro de
    source, le PGS perd son décalage forcé et suit de nouveau le miroir."""
    panel, tracks, _logs, _finished = mirror
    audio, srt, pgs = tracks["B"]
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    for track in (audio, srt, pgs):
        panel._on_auto_sync_cancel_requested(_current(panel, track))
    released = _current(panel, pgs)
    assert "B" not in panel._sync_links and "B" not in panel._subtitle_sync_sources
    assert released.time_shift_ms == 0 and not released.sync_rewrite_mode
    assert released.entry_id not in panel._policy_offset_ids


# ── Relecture n° 37 ──────────────────────────────────────────────────────────────────────────────────────────────


def test_bitmap_rejoining_a_cancelled_source_loses_the_old_forced_offset(mirror):
    """PGS protégé puis saisi (+300, propre) ; synchro de B annulée, puis synchro propre du PGS annulée : il rejoint une
    source qui n'est plus mesurée sur un sous-titre, son décalage forcé disparaît et il suit le miroir (+700)."""
    panel, tracks, _logs, _finished = mirror
    panel._workflow_options["sync_mode"] = "physical"
    audio, srt, pgs = tracks["B"]
    panel._on_subtitle_sync_done(srt.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(60_000, -1_500)))
    panel._on_audio_sync_done(tracks["A"][0].entry_id, tracks["C"][0].entry_id, 0, 0.95, cuts)
    edited = _current(panel, pgs)
    edited.time_shift_ms = 300
    panel._track_table.time_shift_edited.emit(edited)
    assert _current(panel, pgs).sync_own == "user"
    panel._on_auto_sync_cancel_requested(_current(panel, srt))
    panel._on_auto_sync_cancel_requested(_current(panel, pgs))
    rejoined = _current(panel, pgs)
    assert not rejoined.sync_own and not rejoined.sync_rewrite_mode
    assert rejoined.entry_id not in panel._policy_offset_ids
    typed = _current(panel, audio)
    typed.time_shift_ms = 700
    panel._track_table.time_shift_edited.emit(typed)
    assert panel._output_calibration(_current(panel, pgs)) == panel._output_calibration(_current(panel, srt))
