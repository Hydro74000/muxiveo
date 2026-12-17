"""Opérations ``subtitle.cues`` et ``sync.subtitle_compare`` (lot A5) : contrat publié vérifié sur les sorties réelles,
mesure libre et couples sous calibration égaux aux fonctions communes, CLI = service."""

from __future__ import annotations

import json
import random
from pathlib import Path
from types import SimpleNamespace

import pytest

import core.subtitles.cues as cues_mod
from core.service.errors import ApiError, ErrorCode
from core.subtitles.cues import read_subtitle_cues
from core.subtitles.match import compare_under_calibration
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from tests._json_schema import result_errors

_WORDS = ("maison", "rivière", "lumière", "silence", "voyage", "matin", "orage", "chemin", "fenêtre", "secret",
          "jardin", "musique", "horizon", "promesse", "colline", "souvenir", "tempête", "village", "étoile", "miroir")


def _film(count: int = 80, seed: int = 3) -> list[tuple[float, float, str]]:
    rng = random.Random(seed)
    seen: set[str] = set()
    start, cues = 5_000.0, []
    while len(cues) < count:
        text = " ".join(rng.sample(_WORDS, 4)).capitalize() + f" {rng.randint(10, 999)}."
        if text in seen:
            continue
        seen.add(text)
        cues.append((start, start + 1_800 + rng.randint(0, 600), text))
        start += 3_500 + rng.randint(0, 2_000)
    return cues


def _stamp(ms: float) -> str:
    ms = int(round(ms))
    return f"{ms // 3_600_000:02d}:{ms // 60_000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def _srt(path: Path, cues) -> Path:
    path.write_text("".join(f"{i}\n{_stamp(a)} --> {_stamp(b)}\n{text}\n\n" for i, (a, b, text) in enumerate(cues, 1)),
                    encoding="utf-8")
    return path


def _shifted(cues, shift_ms: float):
    return [(a + shift_ms, b + shift_ms, text) for a, b, text in cues]


def _call(operation: str, request: dict, *, ffmpeg: str = "ffmpeg"):
    from core.service import ExecutionContext, ListSink
    from core.service.catalog import CATALOG
    from core.service.operations import call

    sink = ListSink()
    config = SimpleNamespace(tool_ffprobe="ffprobe", tool_ffmpeg=ffmpeg, tool_mediainfo="mediainfo",
                             sync_cadence_auto_apply=True, sync_cadence_audio_method="auto")
    return call(CATALOG, operation, request, ExecutionContext.create(config, sink)), sink


def _cli(argv: list[str], capsys) -> dict:
    from cli.logging import Logger
    from cli.parser import build_parser
    from core.config import AppConfig

    args = build_parser().parse_args(argv)
    assert args.func(args, AppConfig(), Logger(fmt="text")) == 0
    return json.loads(capsys.readouterr().out)


@pytest.fixture
def pair(tmp_path):
    """Référence et cible SRT : cible en retard de 1,5 s."""
    film = _film()
    return _srt(tmp_path / "ref.srt", film), _srt(tmp_path / "tgt.srt", _shifted(film, 1_500))


# ── subtitle.cues ───────────────────────────────────────────────────────────────────────────────────────────────

def test_subtitle_cues_lists_the_cues_with_rank_lines_position_and_italic(tmp_path):
    path = tmp_path / "vf.srt"
    path.write_text("1\n00:00:01,000 --> 00:00:02,500\n{\\an8}<i>En haut\nseconde ligne</i>\n\n"
                    "2\n00:00:03,000 --> 00:00:04,000\nEn bas\n\n", encoding="utf-8")
    result, _sink = _call("subtitle.cues", {"input": str(path)})
    assert result_errors("subtitle.cues", result) == []
    data = result.to_dict()
    assert data["reader"] == "file" and data["codec"] == "subrip"
    first, second = data["cues"]
    assert (first["id"], first["start_ms"], first["end_ms"]) == (0, 1000.0, 2500.0)
    assert first["lines"] == ["En haut", "seconde ligne"] and first["position"] == "top" and first["italic"]
    assert (second["id"], second["position"], second["italic"], second["forced"]) == (1, "bottom", False, False)


def test_subtitle_cues_refuses_unsupported_images_and_files_without_subtitles(monkeypatch, tmp_path):
    payload = {"format": {"start_time": "0.000000", "format_name": "matroska,webm"},
               "streams": [{"index": 0, "codec_type": "video", "codec_name": "hevc", "tags": {}},
                           {"index": 1, "codec_type": "subtitle", "codec_name": "dvb_subtitle",
                            "tags": {"language": "fre"}}]}
    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", lambda *_a: payload)
    media = tmp_path / "film.mkv"
    media.write_bytes(b"")
    with pytest.raises(ApiError) as caught:
        _call("subtitle.cues", {"input": str(media)})
    assert caught.value.code is ErrorCode.VALIDATION and "texte, PGS, VobSub" in str(caught.value)
    with pytest.raises(ApiError) as caught:
        _call("subtitle.cues", {"input": str(media), "stream": "0:1"})
    assert caught.value.code is ErrorCode.VALIDATION and "image non pris en charge" in str(caught.value)


def test_subtitle_cues_of_a_pgs_track_lists_its_screen_states(monkeypatch, tmp_path):
    """PGS (lot B9) : une réplique par état d'écran, texte null, clé, lignes et boîte de l'empreinte, plan."""
    from core.subtitles.cues import SubtitleCue, SubtitleCueTrack
    from core.subtitles.signature import ImageSignature
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner

    payload = {"format": {"start_time": "0.000000", "format_name": "matroska,webm"},
               "streams": [{"index": 0, "codec_type": "subtitle", "codec_name": "subrip", "tags": {}},
                           {"index": 1, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle",
                            "tags": {"language": "fre"}}]}
    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", lambda *_a: payload)
    states = (SubtitleCue(1000.0, 2000.0, "", cue_id=("f#1", 0), image="a", position="top", forced=True),
              SubtitleCue(3000.0, 4000.0, "", cue_id=("f#1", 1), image="b"))
    signature = ImageSignature((0.25, 0.5, 0.5, 0.1), ((0.0, 0.4), (0.6, 1.0)), (0.3, 0.2), "top",
                               __import__("numpy").zeros((16, 128), "float32"), (960, 108))
    seen = []

    def bitmap_tracks(self, sides, cache=None):
        seen.append(sides)
        return [SubtitleCueTrack("bitmap", "hdmv_pgs_subtitle", "fre", (1920, 1080), states, "matroska")], \
            {"a": signature, "b": None}

    monkeypatch.setattr(SubtitleSyncScanner, "bitmap_tracks", bitmap_tracks)
    media = tmp_path / "film.mkv"
    media.write_bytes(b"")
    result, _sink = _call("subtitle.cues", {"input": str(media), "stream": "0:1"})
    data = json.loads(json.dumps(result.to_dict()))
    assert result_errors("subtitle.cues", result) == []
    assert seen == [[(media, "0:1")]] and data["plane"] == [1920, 1080] and data["reader"] == "matroska"
    first, second = data["cues"]
    assert (first["text"], first["lines"], first["image_id"], first["line_count"], first["box"]) == (
        None, [], "a", 2, [480, 540, 960, 108])
    assert first["position"] == "top" and first["forced"] and not first["italic"]
    assert second["image_id"] == "b" and "line_count" not in second and "box" not in second


@pytest.fixture
def ass_in_mp4(monkeypatch, tmp_path):
    """Piste ASS d'un conteneur non Matroska : lue par le repli FFmpeg (``-f srt``), sonde simulée."""
    payload = {"format": {"start_time": "0.000000", "format_name": "mov,mp4"},
               "streams": [{"index": 0, "codec_type": "video", "codec_name": "hevc", "tags": {}},
                           {"index": 1, "codec_type": "subtitle", "codec_name": "ass", "tags": {"language": "fre"}}]}
    monkeypatch.setattr(cues_mod, "probe_subtitle_payload", lambda *_a: payload)
    monkeypatch.setattr(cues_mod, "packet_times_s", lambda *_a, **_k: ([1.0], True))
    media = tmp_path / "film.mp4"
    media.write_bytes(b"")
    return media


def test_ffmpeg_fallback_reports_the_track_codec_not_the_intermediate_format(monkeypatch, ass_in_mp4):
    import subprocess

    srt = b"1\n00:00:01,000 --> 00:00:02,000\nBonjour\n\n"
    monkeypatch.setattr(cues_mod, "_default_run", lambda _cancel: lambda command, **_k: subprocess.CompletedProcess(
        command, 0, srt, b""))
    data = _call("subtitle.cues", {"input": str(ass_in_mp4)})[0].to_dict()
    assert (data["reader"], data["codec"], data["language"], data["stream"]) == ("ffmpeg", "ass", "fre", "0:1")
    assert [cue["text"] for cue in data["cues"]] == ["Bonjour"]


def test_missing_ffmpeg_is_tool_missing(ass_in_mp4, pair, tmp_path):
    missing = str(tmp_path / "absent" / "ffmpeg")
    with pytest.raises(ApiError) as caught:
        _call("subtitle.cues", {"input": str(ass_in_mp4)}, ffmpeg=missing)
    assert caught.value.code is ErrorCode.TOOL_MISSING and "ffmpeg" in str(caught.value)
    for extra in ({"cadence": "off"}, {"calibration": {"value": SyncCalibration.linear(0).to_dict()}}):
        with pytest.raises(ApiError) as caught:
            _call("sync.subtitle_compare", {"ref": str(pair[0]), "target": str(ass_in_mp4), **extra}, ffmpeg=missing)
        assert caught.value.code is ErrorCode.TOOL_MISSING


# ── sync.subtitle_compare ───────────────────────────────────────────────────────────────────────────────────────

def test_free_compare_equals_the_scanner_measurement(pair):
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner

    ref, tgt = pair
    result, sink = _call("sync.subtitle_compare", {"ref": str(ref), "target": str(tgt), "cadence": "off"})
    assert result_errors("sync.subtitle_compare", result) == []
    data = result.to_dict()
    from core.subtitles.match import CadenceOptions

    measurement = SubtitleSyncScanner("ffmpeg", "ffprobe").measure(ref, None, tgt, None,
                                                                   cadence=CadenceOptions(refused=True))
    assert data["mode"] == "free" and data["method"] == "text"
    assert SyncCalibration.from_dict(data["calibration"]).segments == measurement.calibration.segments
    assert round(measurement.calibration.segments[0].shift_ms) == -1500
    assert [(p["reference"], p["target"]) for p in data["pairs"]] == [
        ([c[1] for c in p.reference_ids], [c[1] for c in p.target_ids]) for p in measurement.pairs]
    assert [tuple(p["reference"]) for p in data["pairs"]] == [(index,) for index in range(80)]
    assert data["median_delta_ms"] == 0.0 and data["confidence"] > 0.9 and data["cadence_provenance"] == "none"
    assert "removed_target" in data and data["removed_target"] == []
    assert any(event.type.value == "progress" for event in sink.events)


def test_pairs_change_under_another_calibration_and_equal_the_common_function(pair, tmp_path):
    """Sous une calibration donnée, rien n'est mesuré : couples et écarts sous elle (une autre calibration en donne
    d'autres), identiques à :func:`compare_under_calibration` sur les répliques lues."""
    ref, tgt = pair
    free, _sink = _call("sync.subtitle_compare", {"ref": str(ref), "target": str(tgt), "cadence": "off"})
    near = SyncCalibration.linear(-500)  # cible placée 1 s trop tard : mêmes couples, écart +1000 ms
    far = SyncCalibration.linear(-9_000)  # 7,5 s trop tôt : hors de la bande, autres couples
    for calibration in (near, far):
        result, _sink = _call("sync.subtitle_compare", {"ref": str(ref), "target": str(tgt),
                                                        "calibration": {"value": calibration.to_dict()}})
        assert result_errors("sync.subtitle_compare", result) == []
        data = result.to_dict()
        assert data["mode"] == "calibrated" and "confidence" not in data and "cadence_provenance" not in data
        expected = compare_under_calibration(list(read_subtitle_cues(ref).cues), list(read_subtitle_cues(tgt).cues),
                                             calibration)
        assert [(p["reference"], p["target"], p["delta_start_ms"]) for p in data["pairs"]] == [
            ([c[1] for c in p.reference_ids], [c[1] for c in p.target_ids], p.delta_start_ms)
            for p in expected.pairs]
    near_data = _call("sync.subtitle_compare", {"ref": str(ref), "target": str(tgt),
                                                "calibration": {"value": near.to_dict()}})[0].to_dict()
    far_data = _call("sync.subtitle_compare", {"ref": str(ref), "target": str(tgt),
                                               "calibration": {"value": far.to_dict()}})[0].to_dict()
    assert near_data["median_delta_ms"] == 1000.0 and len(near_data["pairs"]) == len(free.to_dict()["pairs"])
    assert {(tuple(p["reference"]), tuple(p["target"])) for p in far_data["pairs"]} != {
        (tuple(p["reference"]), tuple(p["target"])) for p in free.to_dict()["pairs"]}


def test_reference_calibration_places_the_reference_and_cuts_remove_target_cues(pair):
    ref, tgt = pair
    # Mode absolu : référence placée à +700 ms, cible à −1500 + 700 → écarts nuls.
    data = _call("sync.subtitle_compare", {
        "ref": str(ref), "target": str(tgt), "calibration": {"value": SyncCalibration.linear(-800).to_dict()},
        "reference_calibration": {"value": SyncCalibration.linear(700).to_dict()}})[0].to_dict()
    assert data["median_delta_ms"] == 0.0 and len(data["pairs"]) == 80
    # Coupe de la cible : saut négatif de 60 s à 200 s (source), les répliques de la plage retirée ne sont plus jouées.
    cut = SyncCalibration((SyncSegment(0, -1500), SyncSegment(200_000, -61_500)))
    data = _call("sync.subtitle_compare", {"ref": str(ref), "target": str(tgt),
                                           "calibration": {"value": cut.to_dict()}})[0].to_dict()
    target_cues = read_subtitle_cues(tgt).cues
    removed = {cue.cue_id[1] for cue in target_cues if not list(cut.source_intervals(cue.start_ms, cue.end_ms))}
    assert removed and set(data["removed_target"]) == removed
    assert not removed & {index for p in data["pairs"] for index in p["target"]}


@pytest.mark.parametrize("request_extra, message", [
    ({"reference_calibration": {"value": {"segments": [{"start_ms": 0, "shift_ms": 0}]}}}, "reference_calibration"),
    ({"calibration": {"value": SyncCalibration.linear(0).to_dict()}, "cadence": "off"}, "cadence"),
    ({"cadence": "explicit"}, "cadence_reference_fps"),
    ({"cadence_reference_fps": "25"}, "cadence_reference_fps"),
    ({"calibration": {"value": SyncCalibration.linear(0).to_dict()}, "cadence_method": "asetrate"}, "cadence"),
    ({"cadence": "explicit", "cadence_reference_fps": "1e999", "cadence_target_fps": "25"}, "Cadences illisibles"),
])
def test_inconsistent_requests_are_invalid(pair, request_extra, message):
    ref, tgt = pair
    with pytest.raises(ApiError) as caught:
        _call("sync.subtitle_compare", {"ref": str(ref), "target": str(tgt), **request_extra})
    assert caught.value.code is ErrorCode.INVALID_REQUEST and message in str(caught.value)


def test_explicit_cadence_is_imposed(tmp_path):
    film = _film()
    ref = _srt(tmp_path / "ref.srt", film)
    tgt = _srt(tmp_path / "tgt.srt", [(a * 25 / 23.976, b * 25 / 23.976, text) for a, b, text in film])
    data = _call("sync.subtitle_compare", {"ref": str(ref), "target": str(tgt), "cadence": "explicit",
                                           "cadence_reference_fps": "25", "cadence_target_fps": "24000/1001"}
                 )[0].to_dict()
    assert data["cadence_provenance"] == "explicit" and abs(data["median_delta_ms"]) < 50


# ── CLI ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_cli_outputs_equal_the_service(pair, tmp_path, capsys):
    ref, tgt = pair
    assert _cli(["subtitle-cues", "-i", str(ref)], capsys) == _call("subtitle.cues", {"input": str(ref)})[0].to_dict()
    calibration = tmp_path / "calib.json"
    calibration.write_text(json.dumps(SyncCalibration.linear(-500).to_dict()), encoding="utf-8")
    assert _cli(["sync-subtitle-compare", "--ref", str(ref), "--target", str(tgt), "--calibration",
                 str(calibration)], capsys) == _call(
        "sync.subtitle_compare", {"ref": str(ref), "target": str(tgt), "calibration": {"file": str(calibration)}}
    )[0].to_dict()
    assert _cli(["sync-subtitle-compare", "--ref", str(ref), "--target", str(tgt), "--cadence", "off"], capsys) \
        == _call("sync.subtitle_compare", {"ref": str(ref), "target": str(tgt), "cadence": "off"})[0].to_dict()


def test_comparison_under_calibration_honours_cancellation(pair):
    """Fonction commune du studio : annulée avant et pendant les projections, même quand la calibration retire
    toutes les répliques (aucun résultat rendu malgré l'annulation)."""
    from core.subtitles.cues import CANCELLED_MESSAGE, SubtitleSyncError

    ref, tgt = pair
    reference, target = list(read_subtitle_cues(ref).cues), list(read_subtitle_cues(tgt).cues)
    everything_removed = SyncCalibration((SyncSegment(0, 0), SyncSegment(1, -10_000_000)))
    for calibration in (SyncCalibration.linear(-1500), everything_removed):
        with pytest.raises(SubtitleSyncError, match=CANCELLED_MESSAGE):
            compare_under_calibration(reference, target, calibration, cancel=lambda: True)
    calls = iter([False, False] + [True] * 10_000)
    with pytest.raises(SubtitleSyncError, match=CANCELLED_MESSAGE):
        compare_under_calibration(reference, target, everything_removed, cancel=lambda: next(calls))


def test_cli_keeps_an_empty_calibration_path_for_the_service(pair):
    """``--calibration ""`` : jamais une mesure libre à la place, le service refuse le chemin."""
    from cli.parser import build_parser
    from cli.subtitles import build_compare_request

    ref, tgt = pair
    for option, key in (("--calibration", "calibration"), ("--reference-calibration", "reference_calibration")):
        args = build_parser().parse_args(["sync-subtitle-compare", "--ref", str(ref), "--target", str(tgt), option, ""])
        request = build_compare_request(args)
        assert request[key] == {"file": ""}
        with pytest.raises(ApiError) as caught:
            _call("sync.subtitle_compare", request)
        assert caught.value.code is ErrorCode.INVALID_REQUEST


@pytest.mark.parametrize("cadence", [
    {"cadence_type": "custom", "speed_factor": "1e999"},
    {"cadence_type": "custom", "speed_factor": 1.0, "source_fps": "nan"},
    {"cadence_type": "custom", "speed_factor": 0},
    {"cadence_type": "custom", "speed_factor": 1.0, "speed_ratio": "1e999"},
    {"cadence_type": "custom", "speed_factor": 1.0, "speed_ratio": "-24/25"},
    {"cadence_type": "custom", "speed_factor": 1.0, "speed_ratio": "1/0"},
    {"cadence_type": "custom", "speed_factor": 1.0, "speed_ratio": "1/1" + "0" * 400},
    {"cadence_type": "custom", "speed_factor": "1e-320"},
])
@pytest.mark.parametrize("key", ["calibration", "reference_calibration"])
def test_calibrations_with_a_non_finite_cadence_are_refused_at_loading(pair, cadence, key):
    """Cadence d'une calibration fournie : valeurs finies et vitesse positive, sinon refus au chargement (jamais
    un résultat portant « Infinity »)."""
    ref, tgt = pair
    invalid = {**SyncCalibration.linear(0).to_dict(), "cadence_mismatch": cadence}
    request = {"ref": str(ref), "target": str(tgt), "calibration": {"value": SyncCalibration.linear(0).to_dict()},
               key: {"value": invalid}}
    with pytest.raises(ApiError) as caught:
        _call("sync.subtitle_compare", request)
    assert caught.value.code is ErrorCode.INVALID_REQUEST and key in str(caught.value)
    with pytest.raises(ValueError):
        SyncCalibration.from_dict(invalid)


def test_subtitle_cues_publishes_its_progress(pair):
    _result, sink = _call("subtitle.cues", {"input": str(pair[0])})
    assert [event.data["pct"] for event in sink.events if event.type.value == "progress"] == [0.0, 100.0]


def test_a_non_finite_pitch_analysis_is_dropped_like_an_unreadable_one(pair):
    """Analyse de hauteur d'une calibration lue : valeur non finie écartée comme une analyse illisible ; le résultat
    reste du JSON strict."""
    ref, tgt = pair
    cadence = {"cadence_type": "pal_to_film_23976", "speed_factor": 24000 / 25025, "speed_ratio": "24000/25025"}
    payload = {**SyncCalibration.linear(-1500).to_dict(), "cadence_mismatch": cadence,
               "cadence_pitch_analysis": {"selected_method": "asetrate", "confidence": "1e999"}}
    assert SyncCalibration.from_dict(payload).cadence_pitch_analysis is None
    result, _sink = _call("sync.subtitle_compare", {"ref": str(ref), "target": str(tgt),
                                                    "calibration": {"value": payload}})
    json.dumps(result.to_dict(), allow_nan=False)


_UNUSABLE = {
    # Vitesse d'inverse fini dont le produit par les temps déborde.
    "overflowing_speed": {**SyncCalibration.linear(0).to_dict(),
                          "cadence_mismatch": {"cadence_type": "custom", "speed_factor": "1e-306"}},
    # Jonction au-delà des répliques dont la fin projetée du segment précédent est infinie.
    "overflowing_junction": SyncCalibration((SyncSegment(0, 0), SyncSegment(500_000, 1e308),
                                             SyncSegment(1e308, 0))).to_dict(),
    # Seule la fin projetée du segment intermédiaire dépasse la borne, de 1 ms (contrôle de la borne supérieure).
    "intermediate_end_beyond": SyncCalibration((SyncSegment(0, 0), SyncSegment(500_000, 1001),
                                                SyncSegment(1e10 - 1000, 0))).to_dict(),
    # Décalage fini qui rend débuts et fins indiscernables en double précision.
    "precision_loss": SyncCalibration.linear(1e20).to_dict(),
}


@pytest.mark.parametrize("case", sorted(_UNUSABLE))
@pytest.mark.parametrize("key", ["calibration", "reference_calibration"])
def test_a_calibration_placing_cues_beyond_the_representable_range_is_refused(pair, key, case):
    """Calibration lisible mais qui place répliques ou jonctions hors de ±MAX_PLACED_MS : refusée explicitement (jamais
    d'écart infini ni de réplique classée retirée par perte de précision), des deux côtés."""
    from core.subtitles.match import MAX_PLACED_MS

    ref, tgt = pair
    unusable = _UNUSABLE[case]
    SyncCalibration.from_dict(unusable)  # lisible : seule sa projection est inutilisable
    request = {"ref": str(ref), "target": str(tgt), "calibration": {"value": SyncCalibration.linear(-1500).to_dict()},
               key: {"value": unusable}}
    with pytest.raises(ApiError) as caught:
        _call("sync.subtitle_compare", request)
    assert caught.value.code is ErrorCode.INVALID_REQUEST and str(caught.value).startswith(f"{key} :")
    # Juste sous la borne : les mêmes couples qu'à décalage commun nul.
    near = SyncCalibration.linear(MAX_PLACED_MS - 1e6).to_dict()
    data = _call("sync.subtitle_compare", {"ref": str(ref), "target": str(tgt), "calibration": {"value": near},
                                           "reference_calibration": {"value": near}})[0].to_dict()
    assert (len(data["pairs"]), data["removed_reference"], data["removed_target"]) == (80, [], [])


def test_an_overflowing_pitch_analysis_is_dropped_not_the_calibration():
    cadence = {"cadence_type": "pal_to_film_23976", "speed_factor": 24000 / 25025, "speed_ratio": "24000/25025"}
    payload = json.loads(json.dumps({**SyncCalibration.linear(0).to_dict(), "cadence_mismatch": cadence,
                                     "cadence_pitch_analysis": {"confidence": 10 ** 400}}))
    calibration = SyncCalibration.from_dict(payload)
    assert calibration.cadence_pitch_analysis is None and calibration.cadence_mismatch is not None


# ── sync.shift_subtitles : sous-titres image (lot B8) ───────────────────────────────────────────────────────────
def test_shift_subtitles_retimes_a_sup_into_a_sup_and_refuses_other_outputs(tmp_path):
    from core.subtitles.pgs import read_pgs
    from tests.test_subtitles_pgs import clear, show, sup

    source = tmp_path / "in.sup"
    source.write_bytes(sup((10.0, show()), (12.0, clear())))
    calibration = tmp_path / "calib.json"
    calibration.write_text(json.dumps(SyncCalibration((SyncSegment(0, 0), SyncSegment(1_000, 3_000))).to_dict()))
    output = tmp_path / "out.sup"
    result, _sink = _call("sync.shift_subtitles", {"input": str(source), "output": str(output),
                                                   "calibration": str(calibration)})
    assert result.output == str(output)
    # Calibration sur l'axe source (premier PTS du .sup retiré, comme à la mesure), origine rendue à l'écriture :
    # image [0 s ; 2 s) de l'axe coupée par la jonction à 1 s (+3 s).
    states = read_pgs(output).states
    assert [(state.start_ns, state.end_ns) for state in states] == [(10_000_000_000, 11_000_000_000),
                                                                    (14_000_000_000, 15_000_000_000)]
    for wrong in ("out.mks", "out.sub", "out.idx"):
        with pytest.raises(Exception, match="attendue"):
            _call("sync.shift_subtitles", {"input": str(source), "output": str(tmp_path / wrong), "offset_ms": 100})
    with pytest.raises(Exception, match="distincte"):
        _call("sync.shift_subtitles", {"input": str(source), "output": str(source), "offset_ms": 100, "force": True})


def test_shift_subtitles_keeps_the_origin_before_clipping_and_creates_the_output_folder(tmp_path):
    from core.subtitles.pgs import read_pgs
    from tests.test_subtitles_pgs import clear, show, sup

    source = tmp_path / "in.sup"
    source.write_bytes(sup((10.0, show()), (12.0, clear())))
    output = tmp_path / "nouveau" / "dossier" / "out.sup"
    _call("sync.shift_subtitles", {"input": str(source), "output": str(output), "offset_ms": -400})
    assert [(state.start_ns, state.end_ns) for state in read_pgs(output).states] == [(9_600_000_000,
                                                                                      11_600_000_000)]
    _call("sync.shift_subtitles", {"input": str(source), "output": str(tmp_path / "early.sup"), "offset_ms": -3_000})
    assert [(state.start_ns, state.end_ns) for state in read_pgs(tmp_path / "early.sup").states] == [
        (7_000_000_000, 9_000_000_000)]


def test_shift_subtitles_protects_the_files_it_reads_and_keeps_the_text_format(tmp_path):
    text = _srt(tmp_path / "in.srt", _film(5))
    calibration = tmp_path / "calib.srt"
    calibration.write_text(json.dumps(SyncCalibration.linear(100).to_dict()))
    for request, message in (({"output": str(text), "offset_ms": 100, "force": True}, "distincte"),
                             ({"output": str(calibration), "calibration": str(calibration), "force": True},
                              "distincte"),
                             ({"output": str(tmp_path / "out.sup"), "offset_ms": 100}, "attendue"),
                             ({"output": str(tmp_path / "out.idx"), "offset_ms": 100}, "attendue"),
                             ({"output": str(tmp_path / "out.srt"), "offset_ms": 100, "stream": "0:s:0"}, "stream")):
        with pytest.raises(Exception, match=message):
            _call("sync.shift_subtitles", {"input": str(text), **request})
    assert text.read_text(encoding="utf-8") == _srt(tmp_path / "copy.srt", _film(5)).read_text(encoding="utf-8")


# ── subtitle.export_images ──────────────────────────────────────────────────────────────────────────────────────
def _read_png(data: bytes):
    """PNG 8 bits (filtre 0) → tableau H × W × canaux, type de couleur."""
    import struct
    import zlib

    import numpy as np

    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    position, idat, header = 8, b"", None
    while position < len(data):
        (length,) = struct.unpack(">I", data[position:position + 4])
        kind, body = data[position + 4:position + 8], data[position + 8:position + 8 + length]
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            idat += body
        position += 12 + length
    width, height, _depth, color_type = header[:4]
    channels = {2: 3, 6: 4}[color_type]
    rows = np.frombuffer(zlib.decompress(idat), np.uint8).reshape(height, 1 + width * channels)
    assert not rows[:, 0].any()
    return rows[:, 1:].reshape(height, width, channels), color_type


@pytest.fixture
def pgs_source(monkeypatch, tmp_path):
    """Piste PGS en mémoire (deux images, chacune effacée) servie par ``bitmap_cues`` : aucun outil lancé."""
    from core.subtitles.pgs import track_from_segments
    from core.subtitles.sources import BitmapTrack
    from core.workflows.subtitle_sync_scan import SubtitleSyncScanner, bitmap_cue_track
    from tests.test_subtitles_pgs import clear, show, stamped

    track = track_from_segments(stamped((1.0, show([[1, 1, 0, 1]] * 3, x=100, y=900)), (2.0, clear()),
                                        (3.0, show([[1, 0], [0, 1]], x=40, y=60)), (4.0, clear())))
    bitmap = BitmapTrack(track, 0, "sup", "hdmv_pgs_subtitle", 0)
    source = tmp_path / "vf.sup"
    source.write_bytes(b"")
    monkeypatch.setattr(SubtitleSyncScanner, "bitmap_cues", lambda self, path, stream, cache=None, pin=False: (
        bitmap_cue_track(path, bitmap, {"format": {"duration": "10"}}), bitmap))
    return source, bitmap


def test_export_images_writes_one_rgba_png_per_shown_state(pgs_source, tmp_path):
    import os

    from core.subtitles import pgs

    source, bitmap = pgs_source
    result, _sink = _call("subtitle.export_images", {"input": str(source), "output_dir": str(tmp_path / "out")})
    assert result_errors("subtitle.export_images", result) == []
    shown = [state for state in bitmap.track.states if state.key]
    assert [item.id for item in result.images] == [0, 1] and len(shown) == 2
    for item, state in zip(result.images, shown):
        data = Path(item.file).read_bytes()
        pixels, color_type = _read_png(data)
        with pgs.rendered(state) as image:
            assert color_type == 6 and (pixels == image.rgba).all()
            assert (item.x, item.y, item.width, item.height) == (image.x, image.y, *image.rgba.shape[1::-1])
        assert Path(item.file).name == f"{item.id:05d}.png" and os.stat(item.file).st_mode & 0o777 == 0o644
    assert (result.images[0].start_ms, result.images[0].end_ms) == (1000.0, 2000.0)


def test_export_images_refuses_existing_pngs_before_writing_unless_forced(pgs_source, tmp_path):
    source, _bitmap = pgs_source
    out = tmp_path / "out"
    out.mkdir()
    (out / "00001.png").write_bytes(b"autre")
    with pytest.raises(ApiError) as caught:
        _call("subtitle.export_images", {"input": str(source), "output_dir": str(out)})
    assert caught.value.code is ErrorCode.OUTPUT_EXISTS and not (out / "00000.png").exists()
    result, _sink = _call("subtitle.export_images", {"input": str(source), "output_dir": str(out), "force": True})
    assert len(result.images) == 2 and (out / "00001.png").read_bytes()[:4] == b"\x89PNG"


def test_export_images_refuses_a_dangling_link_before_writing(pgs_source, tmp_path):
    """PNG déjà présent sous la forme d'un lien pendant : refus avant toute écriture, lien conservé."""
    import os

    source, _bitmap = pgs_source
    out = tmp_path / "out"
    out.mkdir()
    os.symlink(tmp_path / "absent.png", out / "00001.png")
    with pytest.raises(ApiError) as caught:
        _call("subtitle.export_images", {"input": str(source), "output_dir": str(out)})
    assert caught.value.code is ErrorCode.OUTPUT_EXISTS
    assert (out / "00001.png").is_symlink() and not (out / "00000.png").exists()


def test_export_images_never_replaces_a_png_created_after_the_check(pgs_source, tmp_path, monkeypatch):
    """Destination apparue entre le contrôle et la publication (autre écrivain) : conservée, ``output_exists``."""
    import core.png as png_mod

    source, _bitmap = pgs_source
    out = tmp_path / "out"
    real = png_mod.png_bytes
    calls = []

    def racing(image):
        calls.append(1)
        if len(calls) == 2:
            (out / "00001.png").write_bytes(b"concurrent")
        return real(image)

    monkeypatch.setattr(png_mod, "png_bytes", racing)
    with pytest.raises(ApiError) as caught:
        _call("subtitle.export_images", {"input": str(source), "output_dir": str(out)})
    assert caught.value.code is ErrorCode.OUTPUT_EXISTS
    assert (out / "00001.png").read_bytes() == b"concurrent" and (out / "00000.png").exists()


def test_export_images_cancelled_after_the_first_png_lists_it(pgs_source, tmp_path, monkeypatch):
    from core.service import ExecutionContext, ListSink
    from core.service.catalog import CATALOG
    from core.service.context import CancelToken
    from core.service.operations import call
    import core.output_commit as commit

    source, _bitmap = pgs_source
    cancel = CancelToken()
    real = commit.publish_document

    def publish(*args, **kwargs):
        path = real(*args, **kwargs)
        cancel.cancel()
        return path

    monkeypatch.setattr(commit, "publish_document", publish)
    config = SimpleNamespace(tool_ffprobe="ffprobe", tool_ffmpeg="ffmpeg", tool_mediainfo="mediainfo",
                             sync_cadence_auto_apply=True, sync_cadence_audio_method="auto")
    with pytest.raises(ApiError) as caught:
        call(CATALOG, "subtitle.export_images", {"input": str(source), "output_dir": str(tmp_path / "out")},
             ExecutionContext.create(config, ListSink(), cancel=cancel))
    assert caught.value.code is ErrorCode.CANCELLED
    assert [detail.message for detail in caught.value.details] == [str(tmp_path / "out" / "00000.png")]
    assert not (tmp_path / "out" / "00001.png").exists()


def test_export_images_cli_prints_the_service_result(pgs_source, tmp_path, capsys):
    from cli.logging import Logger
    from cli.parser import build_parser
    from core.config import AppConfig

    source, _bitmap = pgs_source
    service, _sink = _call("subtitle.export_images", {"input": str(source), "output_dir": str(tmp_path / "a")})
    args = build_parser().parse_args(["subtitle-cues", "-i", str(source), "--images", str(tmp_path / "b")])
    assert args.func(args, AppConfig(), Logger(fmt="text")) == 0
    printed = json.loads(capsys.readouterr().out)
    expected = json.loads(json.dumps(service.to_dict()).replace(str(tmp_path / "a"), str(tmp_path / "b")))
    assert printed == expected
