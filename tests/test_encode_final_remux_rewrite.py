"""Remux finaux FFmpeg de l'encodage hors des constructeurs communs (après NVEncC, après injection HDR) : réécriture de
synchro et conversions OCR par le mécanisme commun, jamais un décalage seul ni une copie de l'image."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from core.workflows.common.sync_rewrite import SyncRewritePreparedInput
from core.workflows.encode import EncodeConfig
from core.workflows.encode.line_aliases import split_duplicate_lines
from core.workflows.encode.models import EncodeError
from core.workflows.encode.workflow import EncodeWorkflow
from core.workflows.remux_models import RemuxError
from tests.test_encode_workflow import _fake_miniature, _make_video_settings, _make_workflow  # noqa: F401

pytestmark = pytest.mark.usefixtures("qt_app")


class _Converter:
    """Service de réécriture simulé : l'artefact texte d'une conversion demandée."""

    def __init__(self, artifact: Path) -> None:
        self.artifact, self.calls = artifact, []

    def maybe_materialize(self, **kwargs):
        self.calls.append(kwargs)
        if not kwargs.get("convert"):
            return None
        return SyncRewritePreparedInput(path=self.artifact, input_idx=kwargs["input_idx"], track_type="subtitle",
                                        codec="subrip", mode_label="Conversion OCR")


def test_nvencc_remux_reads_the_converted_artifact(tmp_path: Path) -> None:
    source, encoded, artifact = tmp_path / "main.mkv", tmp_path / "nvencc.mkv", tmp_path / "ocr.mks"
    for path in (source, encoded, artifact):
        path.touch()
    config = EncodeConfig(source=source, output=tmp_path / "out.mkv", video=_make_video_settings(codec="nvencc_hevc"),
                          copy_subtitles=False, subtitle_tracks=[(source, 3)], subtitle_entry_ids=["pgs"],
                          subtitle_conversions={"pgs": ("srt", "fre", ())}, duration_s=60.0)
    workflow = _make_workflow()
    converter = _Converter(artifact)
    with patch.object(workflow, "_strict_interleave", return_value=False), \
            patch.object(workflow, "_sync_rewrite_service", return_value=converter), \
            patch.object(workflow, "_stream_codec_of", return_value="hdmv_pgs_subtitle"):
        command = workflow._build_runtime_nvencc_remux_cmd(config, encoded)
    inputs = [command[i + 1] for i, token in enumerate(command[:-1]) if token == "-i"]
    assert str(artifact) in inputs and converter.calls[0]["convert"] == "srt"
    maps = [command[i + 1] for i, token in enumerate(command[:-1]) if token == "-map"]
    assert f"{inputs.index(str(artifact))}:0" in maps  # sous-titre lu dans l'artefact texte, jamais dans la source


@pytest.mark.usefixtures("_fake_miniature")
def test_hdr_injection_reconstruction_uses_the_common_rewrite(tmp_path: Path) -> None:
    calls: list[dict] = []
    original = EncodeWorkflow._resolve_track_assembly_and_offset_remap

    def recording(self, **kwargs):
        calls.append(kwargs)
        return original(self, **kwargs)

    from tests import test_encode_workflow as base  # classe importée ici : jamais collectée une seconde fois

    with patch.object(EncodeWorkflow, "_resolve_track_assembly_and_offset_remap", recording):
        commands, _ = base.TestMetadataInjectCopyCodec()._run_inject_copy(tmp_path, copy_dv=False,
                                                                          copy_hdr10plus=True)
    assert any(command[0] == "ffmpeg" and base._targets_output(command, "output.mkv") for command in commands)
    assert calls and all(call["allow_sync_rewrite"] for call in calls)


def test_unseparable_lines_with_different_conversions_are_refused(tmp_path: Path) -> None:
    source = tmp_path / "film.mkv"
    config = EncodeConfig(source=source, output=tmp_path / "out.mkv", video=_make_video_settings(codec="copy"),
                          subtitle_tracks=[(source, 3), (source, 3)], subtitle_entry_ids=["image", "texte"],
                          subtitle_conversions={"texte": ("srt", "fre", ())})
    with pytest.raises(EncodeError, match="conversions OCR différentes"):
        split_duplicate_lines(config, lambda _path, _count: None)
    same = EncodeConfig(source=source, output=tmp_path / "out.mkv", video=_make_video_settings(codec="copy"),
                        subtitle_tracks=[(source, 3), (source, 3)], subtitle_entry_ids=["a", "b"],
                        subtitle_conversions={"a": ("srt", "fre", ()), "b": ("srt", "fre", ())})
    assert split_duplicate_lines(same, lambda _path, _count: None).subtitle_tracks == same.subtitle_tracks


def test_retouches_belong_to_their_line(tmp_path: Path) -> None:
    """Lignes inséparables aux retouches différentes, retouches sans ligne ou non écrites : refus, jamais une copie."""
    from core.subtitles.cue_edits import CueEdits, CueGroup, CueKey, CueOrigin
    from core.workflows.encode.planning.offsets import subtitle_edits_lookup, unmade_subtitle_rewrite

    source, alias = tmp_path / "film.mkv", tmp_path / "alias" / "film.mkv"
    edits = CueEdits((CueGroup((CueOrigin(CueKey("un", (1000.0,))),)),))
    config = EncodeConfig(source=source, output=tmp_path / "out.mkv", video=_make_video_settings(codec="copy"),
                          subtitle_tracks=[(source, 3), (source, 3)], subtitle_entry_ids=["copie", "retouche"],
                          subtitle_edits={"retouche": edits})
    with pytest.raises(EncodeError, match="retouches différentes"):
        split_duplicate_lines(config, lambda _path, _count: None)
    found = subtitle_edits_lookup(split_duplicate_lines(config, lambda _path, _count: alias))
    assert found == {("subtitle", alias, 3): edits}
    assert "non écrites" in unmade_subtitle_rewrite({}, found, {(source, 3)})
    assert not unmade_subtitle_rewrite({}, found, {(alias, 3)})
    config.subtitle_entry_ids = ["copie", ""]
    with pytest.raises(EncodeError, match="absent de la sortie"):
        subtitle_edits_lookup(config)


def test_conversion_guard_reads_pairs_in_the_track_order(tmp_path: Path) -> None:
    from core.workflows.remux_sync_rewrite import require_conversions_done
    from tests.test_subtitle_convert import _config

    config = _config(tmp_path)
    excluded = [item[:2] for item in config.track_order if item[1] != 1]  # couples, PGS converti hors sortie
    require_conversions_done(type(config)(**{**config.__dict__, "track_order": excluded}))
    selected = [item[:2] for item in config.track_order]
    with pytest.raises(RemuxError, match="jamais copié en image"):
        require_conversions_done(type(config)(**{**config.__dict__, "track_order": selected}))


def test_nvencc_remux_leaves_audio_to_its_previous_handling(tmp_path: Path) -> None:
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.encode import AudioTrackSettings
    from core.workflows.sync_calibration import SyncCalibration, SyncSegment

    source, encoded, artifact = tmp_path / "main.mkv", tmp_path / "nvencc.mkv", tmp_path / "ocr.mks"
    for path in (source, encoded, artifact):
        path.touch()
    cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(5_000, 400))).to_dict()
    config = EncodeConfig(source=source, output=tmp_path / "out.mkv", video=_make_video_settings(codec="nvencc_hevc"),
                          audio_tracks=[AudioTrackSettings(stream_index=1, codec="aac")], copy_subtitles=False,
                          subtitle_tracks=[(source, 3)], subtitle_entry_ids=["pgs"],
                          subtitle_conversions={"pgs": ("srt", "fre", ())}, duration_s=60.0,
                          track_time_offsets=[TrackOffset("audio", source, 1, calibration=cuts)])
    workflow = _make_workflow()
    workflow._sync_rewrite_enabled = True
    converter = _Converter(artifact)
    with patch.object(workflow, "_strict_interleave", return_value=False), \
            patch.object(workflow, "_sync_rewrite_service", return_value=converter), \
            patch.object(workflow, "_stream_codec_of", return_value="hdmv_pgs_subtitle"):
        workflow._build_runtime_nvencc_remux_cmd(config, encoded)
    assert [call["track_type"] for call in converter.calls] == ["subtitle"]  # audio : ni pré-roll ni réencodage ici
