"""Conversion d'un sous-titre image à la sortie (lot B14, étape 3) : intention de réécriture toujours posée, job exact,
contrat, pont vers l'encodage, aperçu."""
from __future__ import annotations

from pathlib import Path

import pytest

from core.jobs.contract import validate_job_contract
from core.profiles.selectors import remux_config_to_exact_job
from core.workflows.common.sync_rewrite import REWRITE_OCR, SyncRewriteService, converted
from core.workflows.remux_mapping import resolve_mapped_tracks
from core.workflows.remux_models import RemuxConfig, RemuxError, SourceInput, TrackEntry
from core.workflows.remux_sync_rewrite import SyncRewriteSettings, plan_sync_rewrites


def _config(tmp_path: Path, *, convert: str = "srt", offset: int = 0, mode: str = "") -> RemuxConfig:
    source = tmp_path / "film.mkv"
    source.write_bytes(b"")
    video = TrackEntry(0, "video", "HEVC", "", "und", "")
    pgs = TrackEntry(1, "subtitle", "hdmv_pgs_subtitle", "", "fre", "", time_shift_ms=offset, orig_codec="hdmv_pgs_subtitle",
                     subtitle_convert=convert, sync_rewrite_mode=mode)
    text = TrackEntry(2, "subtitle", "subrip", "", "fre", "", subtitle_convert=convert)
    return RemuxConfig(sources=[SourceInput(source, 0, [video, pgs, text])], output=tmp_path / "out.mkv",
                       track_order=[(0, 0, video.entry_id), (0, 1, pgs.entry_id), (0, 2, text.entry_id)])


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("mode", ["", "offset"])
def test_conversion_is_always_an_intent(tmp_path: Path, enabled: bool, mode: str) -> None:
    config = _config(tmp_path, offset=400 if mode else 0, mode=mode)
    _tracks, intents = plan_sync_rewrites(config, resolve_mapped_tracks(config), SyncRewriteSettings(enabled=enabled))
    assert [(intent.mapped_track.stream_index, intent.convert, intent.required) for intent in intents] == [
        (1, "srt", True)]  # piste texte : « srt » sans effet (déjà texte)


def test_only_image_subtitles_are_converted(tmp_path: Path) -> None:
    tracks = _config(tmp_path).sources[0].tracks
    assert [converted(track) for track in tracks] == [False, True, False]
    assert not converted(_config(tmp_path, convert="").sources[0].tracks[1])


def test_decision_converts_even_without_sync_and_refuses_text(tmp_path: Path) -> None:
    service = SyncRewriteService(ffmpeg_bin="ffmpeg")
    decision = service.decide(source_path=tmp_path / "f.mkv", stream_index=1, track_type="subtitle",
                              codec="hdmv_pgs_subtitle", offset_ms=0, convert="srt")
    assert decision is not None and decision.strategy == REWRITE_OCR
    assert service.decide(source_path=tmp_path / "f.mkv", stream_index=1, track_type="subtitle",
                          codec="hdmv_pgs_subtitle", offset_ms=0) is None
    with pytest.raises(RemuxError, match="réservée aux sous-titres image"):
        service.decide(source_path=tmp_path / "f.mkv", stream_index=2, track_type="subtitle", codec="subrip",
                       offset_ms=0, convert="srt")


def test_exact_job_keeps_the_conversion_and_the_contract_checks_it(tmp_path: Path) -> None:
    from core.jobs.contract import ContractError
    from core.profiles.selectors import apply_track_spec

    job = remux_config_to_exact_job(_config(tmp_path))
    specs = [track for track in job["tracks"] if track.get("subtitle_convert")]
    assert len(specs) == 2  # la piste texte garde son choix (sans effet), comme dans le tableau
    validate_job_contract(job)
    track = TrackEntry(1, "subtitle", "hdmv_pgs_subtitle", "", "fre", "")
    apply_track_spec(track, {"subtitle_convert": "srt"})
    assert track.subtitle_convert == "srt"
    specs[0]["subtitle_convert"] = "vtt"
    with pytest.raises(ContractError, match="subtitle_convert"):
        validate_job_contract(job)


def test_encode_bridge_passes_the_conversions(tmp_path: Path) -> None:
    from core.workflows.encode import EncodeConfig, VideoEncodeSettings
    from core.workflows.encode.remux_bridge import merge_remux_into_encode_config

    remux = _config(tmp_path)
    encode = EncodeConfig(source=remux.sources[0].path, output=tmp_path / "enc.mkv",
                          video=VideoEncodeSettings(codec="copy"))
    merged = merge_remux_into_encode_config(encode, remux)
    pgs = remux.sources[0].tracks[1]
    assert merged.subtitle_conversions == {pgs.entry_id: ("srt", "fre", ())}


def test_encode_conversions_follow_their_line_not_their_stream(tmp_path: Path) -> None:
    from core.workflows.encode import EncodeConfig, VideoEncodeSettings
    from core.workflows.encode.models import EncodeError
    from core.workflows.encode.planning.offsets import subtitle_conversion_lookup

    source, alias = tmp_path / "film.mkv", tmp_path / "work" / "film.alias.mkv"
    config = EncodeConfig(source=source, output=tmp_path / "out.mkv", video=VideoEncodeSettings(codec="copy"),
                          subtitle_tracks=[(source, 3), (alias, 3)], subtitle_entry_ids=["image", "texte"],
                          subtitle_conversions={"texte": ("srt", "fre", ())})
    assert subtitle_conversion_lookup(config) == {("subtitle", alias, 3): ("srt", "fre", ())}  # seconde occurrence
    orphan = EncodeConfig(source=source, output=tmp_path / "out.mkv", video=VideoEncodeSettings(codec="copy"),
                          subtitle_tracks=[(source, 3)], subtitle_entry_ids=["image"],
                          subtitle_conversions={"ailleurs": ("srt", "fre", ())})
    with pytest.raises(EncodeError, match="introuvable"):
        subtitle_conversion_lookup(orphan)


def test_other_calibrated_tracks_stay_refused_with_rewrite_disabled(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.sync_calibrations = {"0": {"segments": [{"start_ms": 0, "shift_ms": 0},
                                                   {"start_ms": 10_000, "shift_ms": 900}]}}
    config.sources[0].tracks.append(TrackEntry(3, "audio", "EAC3", "", "fre", ""))
    config.track_order.append((0, 3, config.sources[0].tracks[-1].entry_id))
    with pytest.raises(RemuxError, match="réécriture sync réelle est requise"):
        plan_sync_rewrites(config, resolve_mapped_tracks(config), SyncRewriteSettings(enabled=False))


def test_an_unmade_conversion_is_refused(tmp_path: Path) -> None:
    from core.workflows.remux_sync_rewrite import require_conversions_done

    with pytest.raises(RemuxError, match="jamais copié en image"):
        require_conversions_done(_config(tmp_path))
    require_conversions_done(_config(tmp_path, convert=""))


def test_reviewed_texts_follow_the_track_to_the_job_and_the_encode(tmp_path: Path) -> None:
    """Relecture OCR (étape 4) : corrections de la piste gardées par le job exact (aller-retour), contrôlées par le
    contrat, transmises à l'Encodage par le pont."""
    from core.jobs.contract import ContractError
    from core.profiles.selectors import apply_track_spec
    from core.workflows.encode import EncodeConfig, VideoEncodeSettings
    from core.workflows.encode.remux_bridge import merge_remux_into_encode_config

    remux = _config(tmp_path)
    pgs = remux.sources[0].tracks[1]
    pgs.subtitle_corrections = {"k2": "Deux", "k1": ""}
    job = remux_config_to_exact_job(remux)
    spec = next(track for track in job["tracks"] if track.get("subtitle_corrections"))
    assert spec["subtitle_corrections"] == {"k1": "", "k2": "Deux"}
    validate_job_contract(job)
    track = TrackEntry(1, "subtitle", "hdmv_pgs_subtitle", "", "fre", "")
    apply_track_spec(track, spec)
    assert track.subtitle_corrections == {"k1": "", "k2": "Deux"}
    spec["subtitle_corrections"] = {"k1": 3}
    with pytest.raises(ContractError, match="subtitle_corrections"):
        validate_job_contract(job)
    encode = EncodeConfig(source=remux.sources[0].path, output=tmp_path / "enc.mkv",
                          video=VideoEncodeSettings(codec="copy"))
    merged = merge_remux_into_encode_config(encode, remux)
    assert merged.subtitle_conversions == {pgs.entry_id: ("srt", "fre", (("k1", ""), ("k2", "Deux")))}


def test_ocr_warnings_reach_the_warning_channel(tmp_path: Path, monkeypatch) -> None:
    """Répliques douteuses, images sans texte, corrections orphelines : avertissements (WARN), jamais le journal
    ordinaire, sur les routes de remux conteneur et d'encodage (le journal sert de rapport de relecture)."""
    from core.ocr import engine as ocr_engine
    from core.subtitles import ocr_text
    from core.subtitles.ocr_text import OcrCue, OcrTrackText, TextArtifact
    from core.workflows.common.sync_rewrite import SyncRewriteService
    from core.workflows.sync_calibration import SyncCalibration

    text = OcrTrackText((OcrCue(1000.0, 2000.0, ("?",), False, 0.1, "k"),), (), ("OCR : 1 image(s) sans texte",))
    monkeypatch.setattr(ocr_engine, "installed_engine_factory", lambda: lambda: None)
    monkeypatch.setattr(ocr_text, "write_ocr_text",
                        lambda *_a, **kwargs: TextArtifact(tmp_path / "o.mks", text, text.warnings))
    infos: list[str] = []
    warnings: list[str] = []
    service = SyncRewriteService(ffmpeg_bin="ffmpeg", log_cb=infos.append, warn_cb=warnings.append)
    service.convert_bitmap(source=tmp_path / "in.mkv", stream_index=1, tmp_dir=tmp_path, token="t", cancel_cb=None,
                           calibration=SyncCalibration.linear(0), language="fre")
    assert not infos and any("sans texte" in item for item in warnings)
    assert any("douteuse" in item and "00:00:01" in item for item in warnings)


def _edited(tmp_path: Path, rank: int, **kwargs) -> RemuxConfig:
    from core.subtitles.cue_edits import CueEdits, CueGroup, CueKey, CueOrigin

    config = _config(tmp_path, convert="", **kwargs)
    config.sources[0].tracks[rank].subtitle_edits = CueEdits((CueGroup((CueOrigin(CueKey("un", (1_000,))),), ()),))
    return config


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("rank", [1, 2])
def test_retouched_track_is_always_an_intent(tmp_path: Path, enabled: bool, rank: int) -> None:
    config = _edited(tmp_path, rank, offset=400, mode="offset")
    _tracks, intents = plan_sync_rewrites(config, resolve_mapped_tracks(config), SyncRewriteSettings(enabled=enabled))
    (intent,) = intents
    assert (intent.mapped_track.stream_index, intent.convert, intent.required) == (rank, "", True)
    assert intent.offset_ms == (400 if rank == 1 else 0)


@pytest.mark.parametrize("backend", ["ffmpeg", "native"])
def test_the_preview_announces_the_retouches_without_ocr(tmp_path: Path, backend: str) -> None:
    from core.workflows.remux_plan import plan_remux

    for mode in ("container", "physical"):
        config = _edited(tmp_path, 1, offset=400)
        config.mux_backend, config.sync_mode = backend, mode
        plan = plan_remux(config, sync_rewrite=SyncRewriteSettings(enabled=False))
        (action,) = [item for item in plan.preparation_actions if item.kind in {"sync_rewrite", "physical_sync"}]
        assert "retouchées" in action.description and "OCR" not in action.description


def test_decision_writes_the_retouches_of_every_editable_codec(tmp_path: Path) -> None:
    from core.workflows.common.sync_rewrite import REWRITE_BITMAP, REWRITE_SUBTITLE

    service = SyncRewriteService(ffmpeg_bin="ffmpeg")
    edits = _edited(tmp_path, 1).sources[0].tracks[1].subtitle_edits

    def decide(codec: str, **kwargs):
        return service.decide(source_path=tmp_path / "f.mkv", stream_index=1, track_type="subtitle", codec=codec,
                              offset_ms=0, edits=edits, native=True, **kwargs)

    assert [decide(codec).strategy for codec in ("hdmv_pgs_subtitle", "dvd_subtitle", "ass", "webvtt", "mov_text")] == [
        REWRITE_BITMAP, REWRITE_BITMAP, REWRITE_SUBTITLE, REWRITE_SUBTITLE, REWRITE_SUBTITLE]
    assert decide("hdmv_pgs_subtitle", convert="srt").strategy == REWRITE_OCR
    with pytest.raises(RemuxError, match="non prises en charge"):
        decide("dvb_subtitle")


def test_unwritten_retouches_are_refused(tmp_path: Path) -> None:
    from core.workflows.remux_sync_rewrite import require_conversions_done

    with pytest.raises(RemuxError, match="jamais copié sans elles"):
        require_conversions_done(_edited(tmp_path, 2))


def test_edits_follow_each_track_to_the_job_the_api_contract_and_never_to_a_decision_profile(tmp_path: Path) -> None:
    """Retouches de deux pistes : chacune les siennes après aller-retour ; job sans retouche inchangé ; contrat fermé."""
    import json

    from core.jobs.contract import ContractError
    from core.jobs.schema import subtitle_edits_schema, unknown_job_keys
    from core.profiles.decision import remux_config_to_decision_profile
    from core.profiles.selectors import apply_track_spec
    from core.service.schema_check import schema_errors
    from core.service.schemas.documents import job_schema_errors
    from core.subtitles.cue_edits import CueEdits, CueGroup, CueKey, CueOrigin, CueResult

    remux = _config(tmp_path)
    before = json.dumps(remux_config_to_exact_job(remux))
    profile = json.dumps(remux_config_to_decision_profile(remux))
    assert "subtitle_edits" not in before
    _video, image, text = remux.sources[0].tracks
    image.subtitle_edits = CueEdits((CueGroup((CueOrigin(CueKey("image:k", (1000.0,)), 900.0),), ()),))
    text.subtitle_edits = CueEdits((CueGroup((CueOrigin(CueKey("un", (1000.0,))), CueOrigin(CueKey("deux", (3000.0,)))),
                                             (CueResult(0, 1, end_ms=5000.5, text="Un\ndeux", top=True),)),))
    job = json.loads(json.dumps(remux_config_to_exact_job(remux)))
    validate_job_contract(job)
    assert not job_schema_errors(job)
    assert json.dumps(remux_config_to_decision_profile(remux)) == profile
    specs = [track for track in job["tracks"] if "subtitle_edits" in track]
    restored = []
    for spec in specs:
        track = TrackEntry(1, "subtitle", "subrip", "", "fre", "")
        apply_track_spec(track, spec)
        restored.append(track.subtitle_edits)
        schema = subtitle_edits_schema()
        assert not list(schema_errors(spec["subtitle_edits"], schema, schema))
    assert restored == [image.subtitle_edits, text.subtitle_edits]
    apply_track_spec(track, {"subtitle_edits": None})
    assert track.subtitle_edits is None
    apply_track_spec(track, {"subtitle_edits": CueEdits().to_dict()})
    assert track.subtitle_edits is None
    result = specs[1]["subtitle_edits"]["groups"][0]["results"][0]
    result["text"] = " \n"  # vide pour le contrat : le schéma le refuse aussi
    assert job_schema_errors(job)
    result.update(text="Un", fin=3)
    assert unknown_job_keys(job)
    del specs[1]["subtitle_edits"]["version"]
    assert job_schema_errors(job)
    specs[1]["subtitle_edits"]["version"] = 1
    with pytest.raises(ContractError, match="subtitle_edits.*fin"):
        validate_job_contract(job)


def test_the_documented_edits_are_a_valid_document() -> None:
    import json
    import re

    from core.subtitles.cue_edits import CueEdits, text_sign

    guide = (Path(__file__).parents[1] / "docs/cli/api.md").read_text(encoding="utf-8")
    example = re.search(r"## Retouches des répliques.*?```json\n(.*?)```", guide, re.DOTALL)
    assert example is not None
    edits = CueEdits.from_dict(json.loads(example.group(1)))
    assert [group.origins[0].key.sign for group in edits.groups] == [text_sign("Bonjour."), text_sign("Deux")]
