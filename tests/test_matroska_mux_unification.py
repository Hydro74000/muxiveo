"""
tests/test_matroska_mux_unification.py — Cahier de test du lot 2 (muxage unifié).

Couverture :
- lecture, migration et sauvegarde du setting unique [matroska] mux_backend ;
- défaut FFmpeg sans configuration, valeur invalide avec avertissement ;
- priorité job > setting global > FFmpeg ;
- propagation remux → encode (merge_remux_into_encode_config) ;
- distinction encodeur vidéo (NVEncC/FFmpeg) et muxeur Matroska ;
- routage auto/native/ffmpeg pour chaque pipeline (diagnostics inclus) ;
- assemblage final natif encode via le contrat partagé (parity métadonnées) ;
- post-patchs prévus uniquement sur FFmpeg (preview) ;
- backend natif strict signalé avant l'encodage lourd (validate).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, Mock, patch

import pytest

from core.workflows.common.track_types import TrackMetaPatch, TrackOffset
from core.matroska.ebml import ascii_element, element, string_element, uint_element
from core.matroska import reader as reader_module
from core.workflows.encode.models import (
    AudioTrackSettings,
    EncodeConfig,
    EncodeError,
    QualityMode,
    VideoEncodeSettings,
)
from core.workflows.encode.mux_backend import (
    PIPELINE_FFMPEG_DIRECT,
    PIPELINE_METADATA_INJECT,
    PIPELINE_MULTI_VIDEO,
    PIPELINE_NVENCC_DIRECT,
    encode_native_mux_blockers,
    select_encode_mux_backend,
)
from core.workflows.encode.remux_bridge import merge_remux_into_encode_config
from core.workflows.encode.runtime.native_mux import (
    NativeVideoArtifactRef,
    ProbedStream,
    assemble_encode_output_native,
    prepare_native_encode_inputs,
)
from core.runner import TaskCancelledError, TaskSignals
from core.workflows.common.matroska_finalize import MatroskaOutputTransaction
from core.matroska.contract import (
    ExpectedMatroskaAttachment,
    ExpectedMatroskaTrack,
    MatroskaOutputContract,
)
from core.matroska.assembly import (
    MatroskaAssemblyPlan,
    MatroskaAssemblyTrack,
    assembly_output_contract,
)
from core.matroska.ids import (
    CHAPTERS_ID, CLUSTER_ID, CODEC_ID_ID, EBML_HEADER_ID, SEGMENT_ID,
    SIMPLE_BLOCK_ID, SIMPLE_TAG_ID, TAG_ID, TAG_NAME_ID, TAG_STRING_ID, TAG_TRACK_UID_ID,
    TAGS_ID, TARGETS_ID, TIMESTAMP_ID, TRACKS_ID, TRACK_ENTRY_ID,
    TRACK_NUMBER_ID, TRACK_TYPE_ID, TRACK_UID_ID,
)
from core.matroska.reader import MatroskaAttachment, MatroskaReader
from core.matroska.validation import validate_matroska_output
from core.matroska.writer import build_attachments_element
from core.workflows.common.attachments import mime_for_path
from core.workflows.encode.output_contract import build_encode_output_contract
from core.workflows.remux_models import RemuxConfig, SourceInput, TrackEntry, normalize_mux_backend
from core.workflows.remux_plan import plan_remux


@pytest.fixture(autouse=True)
def _qt_application(qt_app):
    """Partage la QApplication de session avec les autres tests Qt."""
    return qt_app


@pytest.fixture(autouse=True)
def _isolate_ini_path(tmp_path, monkeypatch):
    """Évite toute pollution par un config.ini utilisateur réel."""
    import core.config as cfg_mod

    monkeypatch.setattr(cfg_mod, "_INI_PATH", tmp_path / "config.ini")


# =============================================================================
# Helpers
# =============================================================================

def _app_config(tmp_path: Path, *, ini_text: str = "", settings_values: dict[str, str] | None = None):
    """AppConfig isolé : config.ini contrôlé + QSettings simulé."""
    import core.config as cfg_mod

    ini_path = tmp_path / "config.ini"
    if ini_text:
        ini_path.write_text(ini_text, encoding="utf-8")
    values = settings_values if settings_values is not None else {}
    with patch("core.config.QSettings") as mock_qs:
        inst = MagicMock()
        inst.value.side_effect = lambda key, default=None: values.get(key, default)
        # QSettings à état : une migration écrite au chargement est relue au suivant.
        inst.setValue.side_effect = values.__setitem__
        mock_qs.return_value = inst
        with patch.object(cfg_mod, "_INI_PATH", ini_path), \
             patch("core.config._app_data_dir", return_value=tmp_path), \
             patch.dict(os.environ, {}, clear=False):
            config = cfg_mod.AppConfig()
    return config, inst


def _entry_bytes(number: int, track_type: int, codec_id: str) -> bytes:
    return element(TRACK_ENTRY_ID, b"".join((
        uint_element(TRACK_NUMBER_ID, number),
        uint_element(TRACK_UID_ID, number),
        uint_element(TRACK_TYPE_ID, track_type),
        ascii_element(CODEC_ID_ID, codec_id),
    )))


def _simple_cluster(track_number: int = 1, payload: bytes = b"\x00" * 16) -> bytes:
    block = bytes([0x80 | track_number]) + b"\x00\x00\x80" + payload
    return element(CLUSTER_ID, uint_element(TIMESTAMP_ID, 0) + element(SIMPLE_BLOCK_ID, block))


def _write_mkv(path: Path, entries: list[bytes], *, clusters: bytes = b"", extra_top_level: bytes = b"") -> Path:
    path.write_bytes(
        element(EBML_HEADER_ID, b"") + SEGMENT_ID + b"\xff"
        + element(TRACKS_ID, b"".join(entries)) + extra_top_level + clusters
    )
    return path


def _transaction_contract() -> MatroskaOutputContract:
    return MatroskaOutputContract(
        track_types=("video",),
        expected_tracks=(ExpectedMatroskaTrack("video", require_packets=True),),
        duration_coherent=False,
    )


class TestMatroskaOutputTransaction:

    def _transaction(self, tmp_path: Path, *, run_command, post_actions=(), write_nfo=None, warnings=None):
        return MatroskaOutputTransaction(
            output=tmp_path / "out.mkv",
            contract=_transaction_contract(),
            ffprobe_bin="ffprobe",
            run_command=run_command,
            post_actions=tuple(post_actions),
            write_nfo=write_nfo,
            warn=(warnings.append if warnings is not None else None),
        )

    @staticmethod
    def _valid_candidate(path: Path) -> None:
        _write_mkv(
            path,
            [_entry_bytes(1, 1, "V_MPEG4/ISO/AVC")],
            clusters=_simple_cluster(1),
        )

    @pytest.mark.parametrize("failure_stage", ["ffmpeg", "post", "validation", "ffprobe"])
    def test_failure_preserves_old_output_and_removes_candidate(
        self, tmp_path: Path, failure_stage: str,
    ) -> None:
        output = tmp_path / "out.mkv"
        output.write_bytes(b"OLD")

        def run(command, _cwd, label, _progress, _signals):
            if label == "ffmpeg-final":
                if failure_stage == "ffmpeg":
                    raise RuntimeError("ffmpeg KO")
                if failure_stage == "validation":
                    Path(command[-1]).write_bytes(b"corrupt")
                else:
                    self._valid_candidate(Path(command[-1]))
            if label == "ffprobe-validation" and failure_stage == "ffprobe":
                raise RuntimeError("ffprobe KO")
            return "ok"

        def post(_candidate: Path) -> None:
            if failure_stage == "post":
                raise RuntimeError("post KO")

        transaction = self._transaction(tmp_path, run_command=run, post_actions=(post,))
        with pytest.raises(RuntimeError):
            transaction.execute(
                ["ffmpeg", "-y", str(output)],
                cwd=tmp_path,
                label="ffmpeg-final",
                signals=TaskSignals(),
            )
        assert output.read_bytes() == b"OLD"
        assert not list(tmp_path.glob("*.partial"))

    def test_success_orders_actions_commits_then_warns_on_nfo(self, tmp_path: Path) -> None:
        output = tmp_path / "out.mkv"
        output.write_bytes(b"OLD")
        order: list[str] = []
        warnings: list[str] = []

        def run(command, _cwd, label, _progress, _signals):
            if label == "ffmpeg-final":
                assert command[-3:-1] == ["-f", "matroska"]
                self._valid_candidate(Path(command[-1]))
                order.append("ffmpeg")
            elif label == "ffprobe-validation":
                order.append("ffprobe")
            return "ok"

        def action(name: str):
            def apply(candidate):
                order.append(name)
                return candidate
            return apply

        def fail_nfo(path: Path) -> None:
            assert path == output and path.is_file()
            order.append("nfo")
            raise RuntimeError("nfo KO")

        transaction = self._transaction(
            tmp_path,
            run_command=run,
            post_actions=(action("muxing"), action("language")),
            write_nfo=fail_nfo,
            warnings=warnings,
        )
        result = transaction.execute(
            ["ffmpeg", "-y", str(output)],
            cwd=tmp_path,
            label="ffmpeg-final",
            signals=TaskSignals(),
            extra_post_actions=(action("dovi"),),
        )
        assert result == "ok"
        assert order == ["ffmpeg", "muxing", "language", "dovi", "ffprobe", "nfo"]
        assert output.read_bytes() != b"OLD"
        assert not list(tmp_path.glob("*.partial"))
        assert warnings and "NFO" in warnings[0]

    def test_cancellation_before_commit_preserves_old_output(self, tmp_path: Path) -> None:
        output = tmp_path / "out.mkv"
        output.write_bytes(b"OLD")
        signals = TaskSignals()

        def run(command, _cwd, label, _progress, _signals):
            if label == "ffmpeg-final":
                self._valid_candidate(Path(command[-1]))
            return "ok"

        def cancel(_candidate: Path) -> None:
            signals.cancel()

        transaction = self._transaction(tmp_path, run_command=run, post_actions=(cancel,))
        with pytest.raises(TaskCancelledError):
            transaction.execute(
                ["ffmpeg", "-y", str(output)],
                cwd=tmp_path,
                label="ffmpeg-final",
                signals=signals,
            )
        assert output.read_bytes() == b"OLD"
        assert not list(tmp_path.glob("*.partial"))


def _video_settings(**kw: Any) -> VideoEncodeSettings:
    defaults: dict[str, Any] = dict(codec="libx265", quality_mode=QualityMode.CRF, crf=18)
    defaults.update(kw)
    return VideoEncodeSettings(**cast(Any, defaults))


def _encode_config(tmp_path: Path, **kw: Any) -> EncodeConfig:
    source = kw.pop("source", None)
    if source is None:
        source = tmp_path / "src.mkv"
        if not source.exists():
            source.write_bytes(b"src")
    defaults: dict[str, Any] = dict(
        source=source,
        output=tmp_path / "out.mkv",
        video=_video_settings(),
        audio_tracks=[],
        copy_subtitles=False,
        keep_chapters=False,
        duration_s=60.0,
    )
    defaults.update(kw)
    return EncodeConfig(**cast(Any, defaults))


# =============================================================================
# 2.1 — Setting global [matroska] mux_backend
# =============================================================================

class TestMatroskaMuxSetting:

    def test_default_is_auto_without_configuration(self, tmp_path: Path) -> None:
        config, _settings = _app_config(tmp_path)
        assert config.matroska_mux_backend == "auto"
        assert config.load_warnings == []
        assert config.load_notices == []

    def test_saved_ffmpeg_from_the_old_default_migrates_to_auto_once(self, tmp_path: Path) -> None:
        values: dict[str, object] = {"matroska/mux_backend": "ffmpeg"}
        config, _settings = _app_config(tmp_path, settings_values=values)
        assert config.matroska_mux_backend == "auto"
        # Lecture seule : rien n'est écrit avant le démarrage qui journalise.
        assert values == {"matroska/mux_backend": "ffmpeg"}
        notices = config.persist_load_migrations()
        assert len(notices) == 1 and "Auto" in notices[0]
        assert values["matroska/mux_backend"] == "auto"
        assert values["matroska/mux_backend_default_auto"] is True
        assert config.persist_load_migrations() == []
        # Choix FFmpeg fait après la migration (Paramètres) : respecté, plus jamais migré.
        values["matroska/mux_backend"] = "ffmpeg"
        again, _settings = _app_config(tmp_path, settings_values=values)
        assert again.matroska_mux_backend == "ffmpeg"
        assert again.persist_load_migrations() == []

    def test_reading_the_configuration_never_writes(self, tmp_path: Path) -> None:
        """Aide du CLI, instantanés : une lecture n'écrit ni la migration ni son marqueur."""
        values: dict[str, object] = {"matroska/mux_backend": "ffmpeg"}
        for _ in range(2):
            config, settings = _app_config(tmp_path, settings_values=values)
            assert config.matroska_mux_backend == "auto"
            assert not settings.setValue.called
        assert values == {"matroska/mux_backend": "ffmpeg"}
        assert len(config.persist_load_migrations()) == 1  # migration toujours disponible au démarrage

    @pytest.mark.parametrize("override", ["native", "auto", ""])
    def test_ini_override_still_migrates_the_saved_old_default(self, tmp_path: Path, override: str) -> None:
        values: dict[str, object] = {"matroska/mux_backend": "ffmpeg"}
        config, _settings = _app_config(
            tmp_path, ini_text=f"[matroska]\nmux_backend = {override}\n", settings_values=values,
        )
        assert config.matroska_mux_backend == (override or "auto")
        config.persist_load_migrations()
        assert values["matroska/mux_backend"] == "auto"
        # Surcharge retirée : la valeur enregistrée est déjà migrée, FFmpeg ne revient pas.
        (tmp_path / "config.ini").unlink()
        again, _settings = _app_config(tmp_path, settings_values=values)
        assert again.matroska_mux_backend == "auto"

    def test_explicit_ffmpeg_in_config_ini_is_respected(self, tmp_path: Path) -> None:
        values: dict[str, object] = {"matroska/mux_backend": "ffmpeg"}
        config, _settings = _app_config(tmp_path, ini_text="[matroska]\nmux_backend = ffmpeg\n", settings_values=values)
        assert config.matroska_mux_backend == "ffmpeg"
        assert config.persist_load_migrations() == []  # rien d'effectif à annoncer

    def test_empty_matroska_key_means_auto_never_the_legacy_key(self, tmp_path: Path) -> None:
        config, _settings = _app_config(
            tmp_path, ini_text="[matroska]\nmux_backend =\n\n[remux]\nmux_backend = native\n",
            settings_values={"remux/mux_backend": "native"},
        )
        assert config.matroska_mux_backend == "auto"

    def test_legacy_saved_old_default_migrates_too(self, tmp_path: Path) -> None:
        values: dict[str, object] = {"remux/mux_backend": "ffmpeg"}
        config, _settings = _app_config(tmp_path, settings_values=values)
        assert config.matroska_mux_backend == "auto"
        assert len(config.persist_load_migrations()) == 1
        assert values["remux/mux_backend"] == "auto"
        assert "matroska/mux_backend" not in values

    @pytest.mark.parametrize("legacy_ini", ["native", "ffmpeg"])
    def test_legacy_ini_override_survives_the_legacy_migration(self, tmp_path: Path, legacy_ini: str) -> None:
        """Ancienne clé QSettings migrée en place : la surcharge [remux] de config.ini reste prioritaire."""
        values: dict[str, object] = {"remux/mux_backend": "ffmpeg"}
        ini = f"[remux]\nmux_backend = {legacy_ini}\n"
        config, _settings = _app_config(tmp_path, ini_text=ini, settings_values=values)
        assert config.matroska_mux_backend == legacy_ini
        assert config.persist_load_migrations() == []  # rien d'effectif à annoncer
        again, _settings = _app_config(tmp_path, ini_text=ini, settings_values=values)
        assert again.matroska_mux_backend == legacy_ini

    def test_fresh_profile_sets_the_marker_so_a_later_ffmpeg_choice_holds(self, tmp_path: Path) -> None:
        values: dict[str, object] = {}
        config, _settings = _app_config(tmp_path, settings_values=values)
        assert config.matroska_mux_backend == "auto"
        assert config.persist_load_migrations() == []
        assert values["matroska/mux_backend_default_auto"] is True
        values["matroska/mux_backend"] = "ffmpeg"
        again, _settings = _app_config(tmp_path, settings_values=values)
        assert again.matroska_mux_backend == "ffmpeg"

    def test_save_supersedes_a_pending_migration(self, tmp_path: Path) -> None:
        import core.config as cfg_mod

        values: dict[str, object] = {"matroska/mux_backend": "ffmpeg"}
        config, _settings = _app_config(tmp_path, settings_values=values)
        config.matroska_mux_backend = "ffmpeg"  # choix explicite dans les Paramètres
        with patch.object(cfg_mod, "_INI_PATH", tmp_path / "config.ini"):
            config.save()
        assert config.persist_load_migrations() == []
        assert values["matroska/mux_backend"] == "ffmpeg"
        assert values["matroska/mux_backend_default_auto"] is True

    def test_reads_new_ini_section(self, tmp_path: Path) -> None:
        config, _settings = _app_config(tmp_path, ini_text="[matroska]\nmux_backend = native\n")
        assert config.matroska_mux_backend == "native"

    def test_migrates_explicit_legacy_ini_key(self, tmp_path: Path) -> None:
        config, _settings = _app_config(tmp_path, ini_text="[remux]\nmux_backend = auto\n")
        assert config.matroska_mux_backend == "auto"

    def test_migrates_explicit_legacy_qsettings_key(self, tmp_path: Path) -> None:
        config, _settings = _app_config(
            tmp_path, settings_values={"remux/mux_backend": "native"},
        )
        assert config.matroska_mux_backend == "native"

    def test_new_key_wins_over_legacy(self, tmp_path: Path) -> None:
        config, _settings = _app_config(
            tmp_path,
            ini_text="[matroska]\nmux_backend = ffmpeg\n\n[remux]\nmux_backend = auto\n",
        )
        assert config.matroska_mux_backend == "ffmpeg"

    def test_invalid_value_falls_back_to_auto_with_warning(self, tmp_path: Path) -> None:
        config, _settings = _app_config(tmp_path, ini_text="[matroska]\nmux_backend = turbo\n")
        assert config.matroska_mux_backend == "auto"
        assert any("mux_backend invalide" in warning for warning in config.load_warnings)

    def test_save_writes_new_key_only(self, tmp_path: Path) -> None:
        config, settings = _app_config(tmp_path, ini_text="[matroska]\nmux_backend = auto\n")
        config.save()
        saved_keys = [call.args[0] for call in settings.setValue.call_args_list]
        assert "matroska/mux_backend" in saved_keys
        assert "remux/mux_backend" not in saved_keys

    def test_to_dict_exposes_matroska_section(self, tmp_path: Path) -> None:
        config, _settings = _app_config(tmp_path)
        assert config.to_dict()["matroska"] == {
            "mux_backend": "auto",
            "regenerate_statistics": True,
        }

    def test_ini_field_groups_expose_muxage_matroska_section(self) -> None:
        from core.config import INI_FIELD_GROUPS

        group = next(group for group in INI_FIELD_GROUPS if group["section"] == "matroska")
        assert group["title"] == "Muxage Matroska"
        field = group["fields"][0]
        assert field["attr"] == "matroska_mux_backend"
        assert field["options"][0][0] == "auto"


# =============================================================================
# 2.1 — Priorité job > setting global > FFmpeg
# =============================================================================

class TestJobPriority:

    def test_normalize_defaults_to_auto(self) -> None:
        assert normalize_mux_backend(None) == "auto"
        assert normalize_mux_backend("") == "auto"

    def test_dataclass_defaults_are_ffmpeg(self, tmp_path: Path) -> None:
        source = tmp_path / "in.mkv"
        source.touch()
        remux = RemuxConfig(
            sources=[SourceInput(source, 0, [])],
            output=tmp_path / "out.mkv",
            track_order=[],
        )
        assert remux.mux_backend == "ffmpeg"
        assert _encode_config(tmp_path).mux_backend == "ffmpeg"

    def test_job_template_without_choice_writes_no_backend(self) -> None:
        from cli.remux_config import config_to_template

        template = config_to_template({})
        assert "mux_backend" not in template  # réglage global appliqué au chargement
        explicit = config_to_template({"mux_backend": "native"})
        assert explicit["mux_backend"] == "native"


# =============================================================================
# 2.1 — Propagation remux → encode
# =============================================================================

class TestBridgePropagation:

    def _remux_config(self, tmp_path: Path, *, backend: str, keep_chapters: bool = True) -> RemuxConfig:
        source = tmp_path / "in.mkv"
        source.touch()
        track = TrackEntry(0, "video", "COPY", "", "und", "", file_id="s")
        return RemuxConfig(
            sources=[SourceInput(source, 0, [track])],
            output=tmp_path / "out.mkv",
            track_order=[(0, 0)],
            keep_chapters=keep_chapters,
            mux_backend=backend,
        )

    def test_propagates_on_passthrough_path(self, tmp_path: Path) -> None:
        encode = _encode_config(tmp_path, keep_chapters=True)
        merged = merge_remux_into_encode_config(encode, self._remux_config(tmp_path, backend="native"))
        assert merged.mux_backend == "native"

    def test_propagates_on_full_rebuild_path(self, tmp_path: Path) -> None:
        encode = _encode_config(tmp_path, keep_chapters=False)
        merged = merge_remux_into_encode_config(
            encode, self._remux_config(tmp_path, backend="auto", keep_chapters=True),
        )
        assert merged.mux_backend == "auto"


# =============================================================================
# 2.3 — Routage auto/native/ffmpeg par pipeline
# =============================================================================

class TestEncodeMuxSelector:

    def test_requested_ffmpeg_short_circuits(self, tmp_path: Path) -> None:
        config = _encode_config(tmp_path, mux_backend="ffmpeg")
        decision = select_encode_mux_backend(config, pipeline=PIPELINE_NVENCC_DIRECT)
        assert decision.selected == "ffmpeg"
        assert decision.diagnostics == ()

    def test_inject_pipeline_native_eligible_in_auto(self, tmp_path: Path) -> None:
        # Lot 3 : l'artefact réécrit porte timestamps et signalisation DoVi —
        # les chemins d'injection deviennent éligibles au natif en auto.
        config = _encode_config(tmp_path, mux_backend="auto")
        decision = select_encode_mux_backend(config, pipeline=PIPELINE_METADATA_INJECT)
        assert decision.selected == "native"
        assert not decision.uses_fallback

    def test_auto_selects_native_for_eligible_nvencc(self, tmp_path: Path) -> None:
        config = _encode_config(
            tmp_path, mux_backend="auto",
            audio_tracks=[AudioTrackSettings(stream_index=1, codec="aac")],
            copy_subtitles=True,
        )
        decision = select_encode_mux_backend(config, pipeline=PIPELINE_NVENCC_DIRECT)
        assert decision.selected == "native"

    def test_auto_selects_native_for_direct_single_pass(self, tmp_path: Path) -> None:
        config = _encode_config(tmp_path, mux_backend="auto")
        decision = select_encode_mux_backend(config, pipeline=PIPELINE_FFMPEG_DIRECT)
        assert decision.selected == "native"
        assert not decision.uses_fallback

    def test_auto_keeps_ffmpeg_only_when_blocked(self, tmp_path: Path) -> None:
        config = _encode_config(tmp_path, mux_backend="auto", output=tmp_path / "out.mp4")
        decision = select_encode_mux_backend(config, pipeline=PIPELINE_FFMPEG_DIRECT)
        assert decision.selected == "ffmpeg"
        assert decision.uses_fallback and ".mkv" in decision.reason

    def test_auto_selects_native_for_dovi_copy_from_non_matroska(self, tmp_path: Path) -> None:
        # Vidéo COPY depuis MP4 : lue en flux par l'assemblage natif, sans remballage.
        mp4 = tmp_path / "src.mp4"
        mp4.write_bytes(b"mp4")
        video = _video_settings(codec="copy", copy_dv=True)
        config = _encode_config(tmp_path, source=mp4, mux_backend="auto", video=video)
        decision = select_encode_mux_backend(config, pipeline=PIPELINE_FFMPEG_DIRECT)
        assert decision.selected == "native"
        assert not decision.uses_fallback
        mkv = tmp_path / "src.mkv"
        mkv.write_bytes(b"mkv")
        config = _encode_config(tmp_path, source=mkv, mux_backend="auto", video=video)
        assert select_encode_mux_backend(config, pipeline=PIPELINE_FFMPEG_DIRECT).selected == "native"
        config = _encode_config(tmp_path, source=mp4, mux_backend="native", video=video)
        assert select_encode_mux_backend(config, pipeline=PIPELINE_FFMPEG_DIRECT).selected == "native"

    def test_requested_native_uses_native_for_direct_pipeline(self, tmp_path: Path) -> None:
        config = _encode_config(tmp_path, mux_backend="native")
        decision = select_encode_mux_backend(config, pipeline=PIPELINE_FFMPEG_DIRECT)
        assert decision.selected == "native"
        assert not decision.diagnostics

    def test_dynamic_hdr_nvencc_and_multi_video_eligible_for_native(self, tmp_path: Path) -> None:
        video = _video_settings()
        video.copy_dv = True
        config = _encode_config(tmp_path, mux_backend="auto", video=video, video_tracks=[video])
        nvencc = select_encode_mux_backend(config, pipeline=PIPELINE_NVENCC_DIRECT)
        assert nvencc.selected == "native"
        assert not nvencc.diagnostics
        # Multi-vidéo : le rewriter embarque la signalisation DoVi.
        multi = select_encode_mux_backend(config, pipeline=PIPELINE_MULTI_VIDEO)
        assert multi.selected == "native"

    def test_native_encode_supports_offsets_flags_tags_and_materialized_inputs(self, tmp_path: Path) -> None:
        mp4 = tmp_path / "in.mp4"
        mp4.touch()
        config = _encode_config(
            tmp_path, mux_backend="auto",
            audio_tracks=[AudioTrackSettings(stream_index=1, codec="copy", source_path=mp4)],
            track_time_offsets=[TrackOffset("audio", mp4, 1, offset_ms=40)],
            track_meta_edits=[TrackMetaPatch(track_order=1, flag_default=True)],
            attachment_streams=[(mp4, 3)],
            tag_sources=[mp4],
            output=tmp_path / "out.mp4",
        )
        blockers = encode_native_mux_blockers(config, pipeline=PIPELINE_NVENCC_DIRECT)
        text = " | ".join(blockers)
        assert "sorties .mkv" in text
        assert "décalages temporels" not in text
        assert "non Matroska" not in text
        assert "flags de piste" not in text
        assert "attachments par stream" not in text
        assert "tags sources" not in text

    def test_strict_native_accepts_track_offsets_without_fallback(self, tmp_path: Path) -> None:
        source = tmp_path / "src.mkv"
        config = _encode_config(
            tmp_path, mux_backend="native",
            track_time_offsets=[TrackOffset("audio", source, 1, offset_ms=40)],
        )
        decision = select_encode_mux_backend(config, pipeline=PIPELINE_NVENCC_DIRECT)
        assert decision.selected == "native"
        assert not decision.diagnostics
        assert not decision.uses_fallback


# =============================================================================
# 2.4 — Préflight remux : cache de reader et chemin FFmpeg
# =============================================================================

class TestRemuxPreviewPlanningCost:

    @staticmethod
    def _config(tmp_path: Path, *, backend: str) -> RemuxConfig:
        source = _write_mkv(
            tmp_path / "source.mkv",
            [_entry_bytes(1, 1, "V_MPEG4/ISO/AVC")],
            clusters=_simple_cluster(1),
        )
        track = TrackEntry(
            mkv_tid=0,
            track_type="video",
            codec="H264",
            display_info="",
            language="und",
            title="",
            file_id="source-0",
        )
        return RemuxConfig(
            sources=[SourceInput(path=source, file_index=0, tracks=[track])],
            output=tmp_path / "out.mkv",
            track_order=[(0, 0, track.entry_id)],
            keep_chapters=False,
            mux_backend=backend,
        )

    def test_native_plan_scans_track_headers_once_per_source(self, tmp_path: Path, monkeypatch) -> None:
        """Le préflight et le contrat partagent les en-têtes, sans parcourir les Clusters."""
        calls = 0
        original = reader_module.read_element

        def _counted_read_element(*args, **kwargs):
            nonlocal calls
            item = original(*args, **kwargs)
            if item is not None and item.element_id == TRACKS_ID:
                calls += 1
            return item

        def _unexpected_walk(_reader):
            raise AssertionError("le préflight ne doit pas parcourir les Clusters")

        monkeypatch.setattr(reader_module, "read_element", _counted_read_element)
        monkeypatch.setattr(MatroskaReader, "top_level", _unexpected_walk)

        plan = plan_remux(self._config(tmp_path, backend="native"))

        assert plan.selected_backend == "native"
        assert calls == 1

    def test_forced_ffmpeg_skips_native_capability_preflight(self, tmp_path: Path, monkeypatch) -> None:
        def _unexpected_preflight(*_args, **_kwargs):
            raise AssertionError("le préflight de capacité natif ne doit pas être exécuté")

        monkeypatch.setattr(
            "core.workflows.remux_plan.native_capability_reasons",
            _unexpected_preflight,
        )

        plan = plan_remux(self._config(tmp_path, backend="ffmpeg"))

        assert plan.selected_backend == "ffmpeg"


# =============================================================================
# 2.5 — Assemblage final natif encode (contrat partagé)
# =============================================================================

class TestNativeEncodeAssembly:

    @pytest.mark.parametrize("codec_id", ["A_AAC", "A_AC3", "A_EAC3", "A_TRUEHD", "A_FLAC"])
    def test_simple_copy_never_extracts_audio(self, tmp_path, monkeypatch, codec_id):
        source = _write_mkv(
            tmp_path / "source.mkv",
            [_entry_bytes(1, 1, "V_MPEGH/ISO/HEVC"), _entry_bytes(2, 2, codec_id)],
            clusters=_simple_cluster(1) + _simple_cluster(2, payload=b"audio"),
        )
        remux = RemuxConfig(
            sources=[SourceInput(source, 0, [
                TrackEntry(0, "video", "HEVC", "", "und", ""),
                TrackEntry(1, "audio", codec_id.removeprefix("A_"), "", "und", ""),
            ])],
            output=tmp_path / "remux.mkv", track_order=[(0, 0), (0, 1)],
            keep_chapters=False, mux_backend="native",
        )
        execution = plan_remux(remux)
        assert execution.selected_backend == "native"
        assert not execution.audio_variants
        assert not any(action.command for action in execution.preparation_actions)
        config = _encode_config(
            tmp_path, source=source,
            audio_tracks=[AudioTrackSettings(stream_index=1, codec="copy")],
            copy_subtitles=False, keep_chapters=False,
        )
        commands = []
        identity_paths = []
        monkeypatch.setattr(
            "core.workflows.encode.runtime.native_mux.deterministic_source_identity",
            lambda path: identity_paths.append(path) or "stable-identity",
        )
        output = assemble_encode_output_native(
            config, video_artifacts=[NativeVideoArtifactRef(source)],
            work_dir=tmp_path, signals=None,
            run_cmd=self._fake_run_cmd(commands), log=lambda *_args: None,
        )
        assert [command[0] for command in commands] == ["ffprobe"]
        assert MatroskaReader(output).tracks()[1].codec_id == codec_id
        assert [block.payload for block in MatroskaReader(output).blocks(track_numbers={2})] == [b"audio"]
        assert not list(tmp_path.glob("native_audio_*"))
        assert identity_paths == [source]

    def test_truehd_core_is_materialized_only_when_explicitly_requested(self, tmp_path):
        from core.workflows.encode.runtime.native_mux import materialize_audio_artifacts

        source, _artifact = self._sources(tmp_path)
        config = _encode_config(tmp_path, source=source, audio_tracks=[AudioTrackSettings(
            stream_index=0, codec="copy", extract_truehd_core=True,
        )])
        commands = []
        materialize_audio_artifacts(
            config, work_dir=tmp_path, ffmpeg_bin="ffmpeg",
            run_cmd=self._fake_run_cmd(commands),
        )
        assert len(commands) == 1
        assert "truehd_core" in commands[0]

    def test_extra_cover_contract_uses_writer_canonical_name(self, tmp_path: Path) -> None:
        """Le contrat natif doit attendre le nom réellement écrit."""
        artifact = _write_mkv(
            tmp_path / "video_artifact.mkv",
            [_entry_bytes(1, 1, "V_MPEGH/ISO/HEVC")],
            clusters=_simple_cluster(1),
        )
        cover = tmp_path / "COVER.JPG"
        cover.write_bytes(b"jpeg")
        plan = MatroskaAssemblyPlan(
            output=tmp_path / "out.mkv",
            ordered_tracks=(MatroskaAssemblyTrack(
                artifact=artifact,
                artifact_track_index=0,
                source_identity="video-source",
            ),),
            extra_attachment_files=(cover,),
        )

        contract = assembly_output_contract(plan)

        assert contract.attachment_names == ("cover.jpg",)
        assert contract.expected_attachments[0].name == "cover.jpg"

    def _fake_run_cmd(self, recorded: list[list[str]]):
        def _run(cmd: list[str], label: str) -> str:
            recorded.append(list(cmd))
            if label.startswith("ffmpeg-native-audio"):
                _write_mkv(
                    Path(cmd[-1]),
                    [_entry_bytes(1, 2, "A_AAC")],
                    clusters=_simple_cluster(1),
                )
            return "ok"
        return _run

    def _sources(self, tmp_path: Path) -> tuple[Path, Path]:
        source = _write_mkv(
            tmp_path / "src.mkv",
            [_entry_bytes(1, 2, "A_EAC3"), _entry_bytes(2, 17, "S_TEXT/UTF8")],
            clusters=_simple_cluster(1) + _simple_cluster(2, payload=b"Bonjour"),
            # Un chapitre réel (Chapters exige une édition) : copié tel quel, sans ChapterTrack.
            extra_top_level=element(CHAPTERS_ID, element(bytes.fromhex("45b9"), element(bytes.fromhex("b6"), (
                bytes.fromhex("73c4") + b"\x81\x01" + bytes.fromhex("91") + b"\x81\x00")))),
        )
        artifact = _write_mkv(
            tmp_path / "video_artifact.mkv",
            [_entry_bytes(1, 1, "V_MPEGH/ISO/HEVC")],
            clusters=_simple_cluster(1),
        )
        return source, artifact

    def test_assembles_copy_tracks_with_metadata_parity(self, tmp_path: Path) -> None:
        source, artifact = self._sources(tmp_path)
        config = _encode_config(
            tmp_path,
            source=source,
            audio_tracks=[AudioTrackSettings(stream_index=0, codec="copy")],
            copy_subtitles=True,
            keep_chapters=True,
            tag_overrides={"title": "Tag titre"},
            file_title="Mon titre",
            track_meta_edits=[TrackMetaPatch(track_order=2, language="fra", title="Audio FR")],
            work_dir=tmp_path,
        )
        recorded: list[list[str]] = []
        output = assemble_encode_output_native(
            config,
            video_artifacts=[NativeVideoArtifactRef(artifact, 0, 0)],
            work_dir=tmp_path,
            signals=None,
            run_cmd=self._fake_run_cmd(recorded),
            log=lambda _level, _message: None,
            ffmpeg_bin="ffmpeg",
            ffprobe_bin="ffprobe",
        )
        assert output.is_file()
        assert not list(tmp_path.rglob("*.partial"))
        reader = MatroskaReader(output)
        tracks = reader.tracks()
        assert [track.track_type for track in tracks] == [1, 2, 17]
        audio = tracks[1]
        assert audio.name == "Audio FR"
        assert audio.language not in ("", "und")
        # Chapitres copiés, tags écrits, titre de segment appliqué.
        assert reader.raw_top_level(CHAPTERS_ID)
        assert reader.raw_top_level(TAGS_ID)
        assert reader.segment_title() == "Mon titre"
        muxing_app, _writing_app = reader.segment_info_apps()
        assert muxing_app.startswith("Muxiveo")
        # Second validateur ffprobe passé par le run_cmd injecté.
        assert any(cmd[0] == "ffprobe" for cmd in recorded)

    def test_native_assembly_writes_all_track_flags(self, tmp_path: Path) -> None:
        source, artifact = self._sources(tmp_path)
        config = _encode_config(
            tmp_path,
            source=source,
            audio_tracks=[AudioTrackSettings(stream_index=0, codec="copy")],
            copy_subtitles=False,
            keep_chapters=False,
            track_meta_edits=[TrackMetaPatch(
                track_order=2,
                flag_default=False,
                flag_forced=True,
                flag_hearing_impaired=True,
                flag_visual_impaired=True,
                flag_original=True,
                flag_commentary=True,
            )],
            work_dir=tmp_path,
        )
        output = assemble_encode_output_native(
            config,
            video_artifacts=[NativeVideoArtifactRef(artifact)],
            work_dir=tmp_path,
            signals=None,
            run_cmd=self._fake_run_cmd([]),
            log=lambda _level, _message: None,
        )
        audio = MatroskaReader(output).tracks()[1]
        assert not audio.flag_default
        assert audio.flag_forced
        assert audio.flag_hearing_impaired
        assert audio.flag_visual_impaired
        assert audio.flag_original
        assert audio.flag_commentary

    def test_native_assembly_materializes_non_matroska_copied_audio(self, tmp_path: Path, monkeypatch) -> None:
        # Chemin fichier (canonicalisation), conservé pour les conteneurs non lus en flux.
        monkeypatch.setattr("core.workflows.encode.runtime.native_mux.is_streamable_source", lambda _path: False)
        foreign = tmp_path / "audio.mp4"
        foreign.write_bytes(b"mp4")
        artifact = _write_mkv(
            tmp_path / "video_artifact.mkv",
            [_entry_bytes(1, 1, "V_MPEGH/ISO/HEVC")],
            clusters=_simple_cluster(1),
        )
        config = _encode_config(
            tmp_path,
            source=foreign,
            audio_tracks=[AudioTrackSettings(stream_index=0, codec="copy", source_path=foreign)],
            copy_subtitles=False,
            keep_chapters=False,
            work_dir=tmp_path,
        )
        recorded: list[list[str]] = []

        def _run(cmd: list[str], label: str) -> str:
            recorded.append(cmd)
            if label.startswith("ffmpeg-native-canonical-source"):
                _write_mkv(Path(cmd[-1]), [_entry_bytes(1, 2, "A_AAC")], clusters=_simple_cluster(1))
            return "ok"

        output = assemble_encode_output_native(
            config,
            video_artifacts=[NativeVideoArtifactRef(artifact)],
            work_dir=tmp_path,
            signals=None,
            run_cmd=_run,
            log=lambda _level, _message: None,
        )
        assert [track.track_type for track in MatroskaReader(output).tracks()] == [1, 2]
        canonical = next(cmd for cmd in recorded if "native_source_0.mkv" in str(cmd[-1]))
        assert "-c" in canonical and "copy" in canonical
        assert not (tmp_path / "native_source_0.mkv").exists()

    def test_native_input_preparation_cleans_partial_artifacts_on_failure(self, tmp_path: Path) -> None:
        first = tmp_path / "first.mp4"
        second = tmp_path / "second.mp4"
        first.write_bytes(b"mp4")
        second.write_bytes(b"mp4")
        config = _encode_config(
            tmp_path,
            source=first,
            tag_sources=[first, second],
            tag_overrides=None,
        )

        def _run(command: list[str], _label: str) -> str:
            target = Path(command[-1])
            if "native_source_0" in target.name:
                target.write_bytes(b"partial")
                return "ok"
            target.write_bytes(b"partial")
            raise RuntimeError("ffmpeg failed")

        with pytest.raises(RuntimeError, match="ffmpeg failed"):
            prepare_native_encode_inputs(
                config,
                work_dir=tmp_path,
                ffmpeg_bin="ffmpeg",
                run_cmd=_run,
            )

        assert not list(tmp_path.glob("native_source_*.mkv"))

    def test_native_input_preparation_converts_mov_text_to_srt(self, tmp_path: Path) -> None:
        """mov_text (MP4) est refusé par Matroska en copie : conversion SRT."""
        source = tmp_path / "source.mp4"
        source.write_bytes(b"mp4")
        config = _encode_config(tmp_path, source=source, keep_chapters=True, chapter_overrides=None)
        commands: list[list[str]] = []

        def _run(command: list[str], _label: str) -> str:
            commands.append(command)
            Path(command[-1]).write_bytes(b"mkv")
            return "ok"

        with patch(
            "core.workflows.encode.runtime.native_mux.probe_source_streams",
            return_value={
                2: ProbedStream("subtitle", "subrip"),
                3: ProbedStream("subtitle", "mov_text"),
            },
        ):
            preparation = prepare_native_encode_inputs(
                config,
                work_dir=tmp_path,
                ffmpeg_bin="ffmpeg",
                run_cmd=_run,
                resolved_subtitles=[(source, 3)],
            )

        container = next(c for c in commands if "native_source_0" in c[-1])
        assert container[container.index("-c") + 2:container.index("-map_metadata")] == ["-c:s:0", "srt"]
        assert preparation.artifact_for_track(source, 3) == (tmp_path / "native_source_0.mkv", 0)

    def test_native_preparation_canonicalizes_copied_video_source_once(self, tmp_path: Path) -> None:
        """Vidéo copiée depuis un MP4 : un seul artefact par source, limité aux
        flux utilisés (régression « VINT EBML invalide » : le MP4 était lu
        comme du Matroska)."""
        source = tmp_path / "source.mp4"
        source.write_bytes(b"mp4")
        config = _encode_config(
            tmp_path,
            source=source,
            audio_tracks=[AudioTrackSettings(stream_index=1, codec="copy", source_path=source)],
            copy_subtitles=True,
            keep_chapters=True,
            chapter_overrides=None,
        )
        commands: list[list[str]] = []

        def _run(command: list[str], _label: str) -> str:
            commands.append(command)
            Path(command[-1]).write_bytes(b"mkv")
            return "ok"

        streams = {
            0: ProbedStream("video", "hevc"),
            1: ProbedStream("audio", "eac3"),
            2: ProbedStream("audio", "eac3"),
            3: ProbedStream("subtitle", "mov_text"),
            4: ProbedStream("subtitle", "mov_text"),
            5: ProbedStream("video", "mjpeg", attached_pic=True),
        }
        with patch(
            "core.workflows.encode.runtime.native_mux.probe_source_streams",
            return_value=streams,
        ):
            preparation = prepare_native_encode_inputs(
                config,
                work_dir=tmp_path,
                ffmpeg_bin="ffmpeg",
                run_cmd=_run,
                video_refs=[(source, 0)],
            )

        assert len(commands) == 1
        command = commands[0]
        maps = [command[i + 1] for i, arg in enumerate(command) if arg == "-map"]
        assert maps == ["0:0", "0:1", "0:3", "0:4"]
        assert command[command.index("-progress") + 1] == "pipe:1"
        assert command[command.index("-tag:v:0") + 1] == "hvc1"
        assert command[command.index("-c:s:0") + 1] == "srt"
        assert command[command.index("-c:s:1") + 1] == "srt"
        assert command[command.index("-map_chapters") + 1] == "0"
        artifact = tmp_path / "native_source_0.mkv"
        assert preparation.artifact_for_track(source, 0) == (artifact, 0)
        assert preparation.artifact_for_track(source, 1) == (artifact, 1)
        assert preparation.artifact_for_track(source, 4) == (artifact, 3)
        assert preparation.artifact_for_container(source) == artifact
        assert preparation.resolved_subtitles == ((source, 3), (source, 4))

    def test_native_preparation_uses_light_metadata_carrier(self, tmp_path: Path) -> None:
        """Chapitres seuls depuis un MP4 : le porteur est un sous-titre, jamais la vidéo."""
        source = tmp_path / "source.mp4"
        source.write_bytes(b"mp4")
        config = _encode_config(tmp_path, source=source, keep_chapters=True, chapter_overrides=None)
        commands: list[list[str]] = []

        def _run(command: list[str], _label: str) -> str:
            commands.append(command)
            Path(command[-1]).write_bytes(b"mkv")
            return "ok"

        with patch(
            "core.workflows.encode.runtime.native_mux.probe_source_streams",
            return_value={
                0: ProbedStream("video", "hevc"),
                1: ProbedStream("audio", "eac3"),
                2: ProbedStream("subtitle", "mov_text"),
            },
        ):
            prepare_native_encode_inputs(config, work_dir=tmp_path, ffmpeg_bin="ffmpeg", run_cmd=_run)

        assert [commands[0][i + 1] for i, arg in enumerate(commands[0]) if arg == "-map"] == ["0:2"]

    def test_native_assembly_copied_mp4_video_without_context(self, tmp_path: Path, monkeypatch) -> None:
        # Chemin fichier (canonicalisation), conservé pour les conteneurs non lus en flux.
        monkeypatch.setattr("core.workflows.encode.runtime.native_mux.is_streamable_source", lambda _path: False)
        """Vidéo MP4 copiée sans chapitres ni tags : les infos de segment
        viennent de l'artefact canonique, jamais du MP4 (« VINT EBML invalide »)."""
        source = tmp_path / "source.mp4"
        source.write_bytes(b"\x00\x00\x00\x20ftypisom" + b"\x00" * 64)
        config = _encode_config(
            tmp_path, source=source, keep_chapters=False, copy_subtitles=False, work_dir=tmp_path,
        )

        def _run(command: list[str], label: str) -> str:
            if label.startswith("ffmpeg-native-canonical-source"):
                _write_mkv(Path(command[-1]), [_entry_bytes(1, 1, "V_MPEGH/ISO/HEVC")], clusters=_simple_cluster(1))
            return "ok"

        with patch(
            "core.workflows.encode.runtime.native_mux.probe_source_streams",
            return_value={0: ProbedStream("video", "hevc")},
        ):
            output = assemble_encode_output_native(
                config,
                video_artifacts=[NativeVideoArtifactRef(source, 0, 0)],
                work_dir=tmp_path,
                signals=None,
                run_cmd=_run,
                log=lambda _level, _message: None,
            )
        assert [track.track_type for track in MatroskaReader(output).tracks()] == [1]
        assert not (tmp_path / "native_source_0.mkv").exists()

    @pytest.mark.parametrize(
        "probe_result",
        [
            subprocess.TimeoutExpired("ffprobe", 20),
            subprocess.CompletedProcess([], 1, stdout="", stderr="boom"),
            subprocess.CompletedProcess([], 0, stdout="{}", stderr=""),
        ],
        ids=["timeout", "returncode", "sans-streams"],
    )
    def test_native_preparation_fails_loudly_when_subtitle_probe_fails(
        self, tmp_path: Path, probe_result: object,
    ) -> None:
        """Sonde en échec ≠ aucun sous-titre : la copie implicite ne doit pas
        perdre les pistes en silence."""
        source = tmp_path / "source.mp4"
        source.write_bytes(b"mp4")
        config = _encode_config(tmp_path, source=source, copy_subtitles=True)
        run_cmd = MagicMock(return_value="ok")
        mock_kwargs: dict[str, Any] = (
            {"side_effect": probe_result}
            if isinstance(probe_result, BaseException)
            else {"return_value": probe_result}
        )
        with patch("core.workflows.encode.runtime.native_mux.subprocess.run", **mock_kwargs):
            with pytest.raises(EncodeError, match="sonde ffprobe en échec"):
                prepare_native_encode_inputs(
                    config, work_dir=tmp_path, ffmpeg_bin="ffmpeg", run_cmd=run_cmd,
                )
        run_cmd.assert_not_called()

    def test_native_preparation_without_subtitles_is_not_a_probe_failure(self, tmp_path: Path) -> None:
        """Sonde réussie sans sous-titre : aucune erreur, aucune piste."""
        source = tmp_path / "source.mp4"
        source.write_bytes(b"mp4")
        config = _encode_config(tmp_path, source=source, copy_subtitles=True)
        with patch(
            "core.workflows.encode.runtime.native_mux.probe_source_streams",
            return_value={0: ProbedStream("video", "hevc")},
        ):
            preparation = prepare_native_encode_inputs(
                config, work_dir=tmp_path, ffmpeg_bin="ffmpeg", run_cmd=MagicMock(return_value="ok"),
            )
        assert preparation.resolved_subtitles == ()

    def test_keep_chapters_on_chapterless_source_succeeds(self, tmp_path: Path) -> None:
        """keep_chapters=True sur une source SANS chapitres : le contrat ne
        doit pas exiger de chapitres (sinon toute source sans chapitres rend
        l'assemblage natif inatteignable — cas corpus réel)."""
        source = _write_mkv(
            tmp_path / "src_no_chapters.mkv",
            [_entry_bytes(1, 2, "A_EAC3")],
            clusters=_simple_cluster(1),
        )
        artifact = _write_mkv(
            tmp_path / "video_artifact.mkv",
            [_entry_bytes(1, 1, "V_MPEGH/ISO/HEVC")],
            clusters=_simple_cluster(1),
        )
        config = _encode_config(
            tmp_path,
            source=source,
            audio_tracks=[AudioTrackSettings(stream_index=0, codec="copy")],
            copy_subtitles=False,
            keep_chapters=True,
            work_dir=tmp_path,
        )
        output = assemble_encode_output_native(
            config,
            video_artifacts=[NativeVideoArtifactRef(artifact, 0, 0)],
            work_dir=tmp_path,
            signals=None,
            run_cmd=self._fake_run_cmd([]),
            log=lambda _level, _message: None,
            ffmpeg_bin="ffmpeg",
            ffprobe_bin="ffprobe",
        )
        assert output.is_file()
        assert not MatroskaReader(output).raw_top_level(CHAPTERS_ID)

    def test_materializes_encoded_audio_artifacts(self, tmp_path: Path) -> None:
        source, artifact = self._sources(tmp_path)
        config = _encode_config(
            tmp_path,
            source=source,
            audio_tracks=[AudioTrackSettings(
                stream_index=0, codec="aac", bitrate_kbps=128, input_channels=6,
            )],
            copy_subtitles=False,
            keep_chapters=False,
            work_dir=tmp_path,
        )
        recorded: list[list[str]] = []
        output = assemble_encode_output_native(
            config,
            video_artifacts=[NativeVideoArtifactRef(artifact, 0, 0)],
            work_dir=tmp_path,
            signals=None,
            run_cmd=self._fake_run_cmd(recorded),
            log=lambda _level, _message: None,
            ffmpeg_bin="ffmpeg",
            ffprobe_bin="ffprobe",
        )
        audio_cmd = next(cmd for cmd in recorded if "native_audio_0.mkv" in str(cmd[-1]))
        assert "-c:a:0" in audio_cmd and "aac" in audio_cmd
        assert any(arg.startswith("-b:a") for arg in audio_cmd)
        assert not (tmp_path / "native_audio_0.mkv").exists()
        tracks = MatroskaReader(output).tracks()
        assert [track.track_type for track in tracks] == [1, 2]

    def test_cleans_partial_audio_artifact_when_materialization_fails(self, tmp_path: Path) -> None:
        source, artifact = self._sources(tmp_path)
        config = _encode_config(
            tmp_path,
            source=source,
            audio_tracks=[AudioTrackSettings(stream_index=0, codec="aac")],
            copy_subtitles=False,
            keep_chapters=False,
            work_dir=None,
        )

        def _failing_run(cmd: list[str], label: str) -> str:
            if label.startswith("ffmpeg-native-audio"):
                Path(cmd[-1]).write_bytes(b"partial")
                raise EncodeError("audio failed")
            return "ok"

        with pytest.raises(EncodeError, match="audio failed"):
            assemble_encode_output_native(
                config,
                video_artifacts=[NativeVideoArtifactRef(artifact, 0, 0)],
                work_dir=tmp_path,
                signals=None,
                run_cmd=_failing_run,
                log=lambda _level, _message: None,
            )

        assert not (tmp_path / "native_audio_0.mkv").exists()


# =============================================================================
# 2.5 — Preview : encodeur vidéo vs muxeur Matroska, post-patchs FFmpeg only
# =============================================================================

class TestExecutionPreviewAndValidate:

    def _workflow(self):
        from core.workflows.encode.workflow import EncodeWorkflow

        return EncodeWorkflow(
            ffmpeg_bin="ffmpeg", dovi_tool_bin="dovi_tool",
            hdr10plus_bin="hdr10plus_tool",
        )

    def test_direct_preview_separates_encoder_and_muxer(self, tmp_path: Path) -> None:
        wf = self._workflow()
        config = _encode_config(tmp_path, mux_backend="auto")
        report = wf.execution_preview(config)
        assert report["video_encode_backend"] == "ffmpeg"
        assert report["requested_mux_backend"] == "auto"
        assert report["selected_mux_backend"] == "native"
        assert report["pipeline"] == PIPELINE_FFMPEG_DIRECT
        assert report["post_patches"] == []
        ffmpeg = wf.execution_preview(_encode_config(tmp_path, mux_backend="ffmpeg"))
        assert ffmpeg["selected_mux_backend"] == "ffmpeg"
        assert ffmpeg["post_patches"] == ["muxing_app", "language"]

    def test_multi_video_native_preview_has_no_post_patches(self, tmp_path: Path) -> None:
        wf = self._workflow()
        source = _write_mkv(
            tmp_path / "src.mkv",
            [_entry_bytes(1, 1, "V_MPEGH/ISO/HEVC"), _entry_bytes(2, 1, "V_MPEGH/ISO/HEVC")],
        )
        video_a = _video_settings(stream_index=0)
        video_b = _video_settings(stream_index=1)
        config = _encode_config(
            tmp_path, source=source, mux_backend="auto",
            video=video_a, video_tracks=[video_a, video_b],
        )
        report = wf.execution_preview(config)
        assert report["pipeline"] == PIPELINE_MULTI_VIDEO
        assert report["selected_mux_backend"] == "native"
        assert report["post_patches"] == []
        assert any("video_0.mkv" in artifact for artifact in cast(list, report["temporary_artifacts"]))
        command_preview = wf.preview_command(config)
        comment = "REM" if os.name == "nt" else "#"
        assert f"{comment} Muxage final Matroska : native (demandé : auto)" in command_preview
        assert "Assemblage final interne" in command_preview

    def test_ffmpeg_attachment_contract_uses_command_mime(self, tmp_path: Path) -> None:
        wf = self._workflow()
        font = tmp_path / "subtitle.ttf"
        font.write_bytes(b"font-data")
        config = _encode_config(tmp_path, extra_attachments=[font])

        contract = build_encode_output_contract(
            config,
            wf._build_encode_plan(config),
        )

        assert contract.expected_attachments[0].media_type == mime_for_path(font)

    def test_webm_source_track_is_inspected_strictly(self, tmp_path: Path) -> None:
        from core.workflows.encode.output_contract import _source_track

        source = _write_mkv(
            tmp_path / "source.webm",
            [_entry_bytes(1, 1, "V_VP9")],
            clusters=_simple_cluster(1),
        )

        assert _source_track(source, 0) is not None

    def test_duplicate_attachment_names_match_distinct_headers(self, tmp_path: Path) -> None:
        attachments = build_attachments_element([
            MatroskaAttachment(1, "cover.jpg", "image/jpeg", "", b"a"),
            MatroskaAttachment(2, "cover.jpg", "image/jpeg", "", b"bb"),
        ])
        output = _write_mkv(
            tmp_path / "duplicates.mkv",
            [_entry_bytes(1, 1, "V_MPEG4/ISO/AVC")],
            clusters=_simple_cluster(1),
            extra_top_level=attachments,
        )
        contract = MatroskaOutputContract(
            track_types=("video",),
            expected_tracks=(ExpectedMatroskaTrack("video", require_packets=True),),
            attachment_names=("cover.jpg", "cover.jpg"),
            expected_attachments=(
                ExpectedMatroskaAttachment("cover.jpg", "image/jpeg", size=1),
                ExpectedMatroskaAttachment("cover.jpg", "image/jpeg", size=2),
            ),
            strict_attachment_names=True,
            duration_coherent=False,
        )

        assert validate_matroska_output(output, contract) == []

    def test_validate_accepts_strict_native_track_offsets(self, tmp_path: Path) -> None:
        wf = self._workflow()
        source = tmp_path / "src.mkv"
        source.write_bytes(b"src")
        config = _encode_config(
            tmp_path, source=source, mux_backend="native",
            track_time_offsets=[TrackOffset("audio", source, 1, offset_ms=80)],
        )
        errors = wf.validate(config)
        assert not any("Backend natif indisponible" in error for error in errors)


# =============================================================================
# 2.7 — Correctifs audit externe : multi-source, annulation, gating audio
# =============================================================================

class TestExternalAuditFixes:
    """Non-régression des 4 défauts relevés par l'audit externe.

    - sous-titres copiés depuis TOUTES les sources du layout (plan transmis
      aux adaptateurs natifs + résolution native équivalente) ;
    - annulation de l'assemblage natif convertie en TaskCancelledError ;
    - audio réencodé depuis un conteneur non-Matroska sans blocage natif ;
    - copie implicite de sous-titres : toutes les sources du layout gardées.
    """

    def _run_assembly(self, config: EncodeConfig, artifact: Path, tmp_path: Path, **kw: Any) -> Path:
        return assemble_encode_output_native(
            config,
            video_artifacts=[NativeVideoArtifactRef(artifact, 0, 0)],
            work_dir=tmp_path,
            signals=kw.pop("signals", None),
            run_cmd=lambda cmd, label: "ok",
            log=lambda _level, _message: None,
            ffmpeg_bin="ffmpeg",
            ffprobe_bin="ffprobe",
            **kw,
        )

    def _dual_sources(self, tmp_path: Path) -> tuple[Path, Path, Path]:
        primary = _write_mkv(
            tmp_path / "primary.mkv",
            [_entry_bytes(1, 2, "A_EAC3"), _entry_bytes(2, 17, "S_TEXT/UTF8")],
            clusters=_simple_cluster(1) + _simple_cluster(2, payload=b"Sub A"),
        )
        secondary = _write_mkv(
            tmp_path / "secondary.mkv",
            [_entry_bytes(1, 2, "A_AAC"), _entry_bytes(2, 17, "S_TEXT/ASS")],
            clusters=_simple_cluster(1) + _simple_cluster(2, payload=b"Sub B"),
        )
        artifact = _write_mkv(
            tmp_path / "video_artifact.mkv",
            [_entry_bytes(1, 1, "V_MPEGH/ISO/HEVC")],
            clusters=_simple_cluster(1),
        )
        return primary, secondary, artifact

    def test_native_assembly_copies_subtitles_from_all_sources(self, tmp_path: Path) -> None:
        """copy_subtitles multi-source : les sous-titres de CHAQUE source sont copiés."""
        primary, secondary, artifact = self._dual_sources(tmp_path)
        config = _encode_config(
            tmp_path,
            source=primary,
            audio_tracks=[
                AudioTrackSettings(stream_index=0, codec="copy"),
                AudioTrackSettings(stream_index=0, codec="copy", source_path=secondary),
            ],
            copy_subtitles=True,
            work_dir=tmp_path,
        )
        output = self._run_assembly(config, artifact, tmp_path)
        reader = MatroskaReader(output)
        subtitle_codecs = sorted(
            track.codec_id for track in reader.tracks() if track.track_type == 17
        )
        assert subtitle_codecs == ["S_TEXT/ASS", "S_TEXT/UTF8"]

    def test_plan_resolution_wins_over_native_fallback(self, tmp_path: Path) -> None:
        """Les sous-titres résolus du plan (toutes sources) priment sur le fallback."""
        primary, secondary, artifact = self._dual_sources(tmp_path)
        config = _encode_config(
            tmp_path,
            source=primary,
            audio_tracks=[AudioTrackSettings(stream_index=0, codec="copy")],
            copy_subtitles=True,
            work_dir=tmp_path,
        )
        output = self._run_assembly(
            config, artifact, tmp_path,
            resolved_subtitles=[(secondary, 1)],
        )
        subtitle_codecs = [
            track.codec_id for track in MatroskaReader(output).tracks()
            if track.track_type == 17
        ]
        assert subtitle_codecs == ["S_TEXT/ASS"]

    def test_native_subtitle_resolution_rejects_non_matroska_source(self, tmp_path: Path) -> None:
        """Fallback natif : une source non-Matroska du layout lève (pas de perte muette)."""
        from core.workflows.encode.runtime.native_mux import resolve_native_subtitle_tracks

        primary = _write_mkv(
            tmp_path / "primary.mkv",
            [_entry_bytes(1, 2, "A_EAC3")],
            clusters=_simple_cluster(1),
        )
        foreign = tmp_path / "second.mp4"
        foreign.write_bytes(b"mp4")
        config = _encode_config(
            tmp_path,
            source=primary,
            audio_tracks=[AudioTrackSettings(stream_index=0, codec="copy", source_path=foreign)],
            copy_subtitles=True,
        )
        with pytest.raises(EncodeError, match="non\\s+Matroska"):
            resolve_native_subtitle_tracks(config)

    def test_cancelled_native_assembly_raises_task_cancelled(self, tmp_path: Path) -> None:
        """Annulation pendant l'écriture native : TaskCancelledError, pas un échec."""
        primary, _secondary, artifact = self._dual_sources(tmp_path)
        config = _encode_config(
            tmp_path,
            source=primary,
            audio_tracks=[AudioTrackSettings(stream_index=0, codec="copy")],
            copy_subtitles=False,
            work_dir=tmp_path,
        )
        signals = TaskSignals()
        signals._cancel_event.set()
        with pytest.raises(TaskCancelledError):
            self._run_assembly(config, artifact, tmp_path, signals=signals)
        assert not list(tmp_path.rglob("*.partial"))

    def test_cancellation_while_reading_the_video_raises_task_cancelled(self, tmp_path: Path, monkeypatch) -> None:
        """Annulation dès la lecture de la première image (HDR10 statique du plan) : jamais un échec."""
        from core.matroska.hevc.access_units import HevcStreamCancelled
        from core.workflows.encode.runtime import native_mux

        primary, _secondary, artifact = self._dual_sources(tmp_path)
        config = _encode_config(tmp_path, source=primary, copy_subtitles=False, work_dir=tmp_path)
        monkeypatch.setattr(native_mux, "build_encode_assembly_plan", Mock(side_effect=HevcStreamCancelled()))
        with pytest.raises(TaskCancelledError):
            self._run_assembly(config, artifact, tmp_path, signals=TaskSignals())

    def test_reencoded_audio_from_non_mkv_does_not_block_native(self, tmp_path: Path) -> None:
        """Audio réencodé depuis un conteneur non-MKV : matérialisé, aucun blocage."""
        foreign = tmp_path / "audio.mp4"
        foreign.write_bytes(b"mp4")
        config = _encode_config(
            tmp_path,
            audio_tracks=[AudioTrackSettings(stream_index=0, codec="aac", source_path=foreign)],
            copy_subtitles=False,
            keep_chapters=False,
        )
        reasons = encode_native_mux_blockers(config, pipeline=PIPELINE_FFMPEG_DIRECT)
        assert not any("audio.mp4" in reason for reason in reasons)

    def test_copied_audio_from_non_mkv_is_materialized_for_native(self, tmp_path: Path) -> None:
        """Audio copié depuis un conteneur non-MKV : artefact MKV préparé."""
        foreign = tmp_path / "audio.mp4"
        foreign.write_bytes(b"mp4")
        config = _encode_config(
            tmp_path,
            audio_tracks=[AudioTrackSettings(stream_index=0, codec="copy", source_path=foreign)],
            copy_subtitles=False,
            keep_chapters=False,
        )
        reasons = encode_native_mux_blockers(config, pipeline=PIPELINE_FFMPEG_DIRECT)
        assert not any("audio.mp4" in reason for reason in reasons)

    def test_implicit_subtitle_copy_uses_preparation_for_layout_sources(self, tmp_path: Path) -> None:
        """Les sources secondaires non-MKV sont préparées avant le mux natif."""
        foreign = tmp_path / "second.mp4"
        foreign.write_bytes(b"mp4")
        config = _encode_config(
            tmp_path,
            audio_tracks=[AudioTrackSettings(stream_index=0, codec="aac", source_path=foreign)],
            copy_subtitles=True,
            keep_chapters=False,
        )
        reasons = encode_native_mux_blockers(config, pipeline=PIPELINE_FFMPEG_DIRECT)
        assert not any("second.mp4" in reason for reason in reasons)


# =============================================================================
# 2.8 — Sync réelle dans l'assemblage natif encode
# =============================================================================

class TestNativeSyncRewrite:
    """La sync réelle (réécriture audio/sous-titres) s'applique aussi au natif."""

    @pytest.fixture(autouse=True)
    def _probe(self, monkeypatch):
        monkeypatch.setattr(
            "core.workflows.encode.runtime.native_mux.probe_source_streams",
            lambda _path, _ffprobe: {
                0: ProbedStream("audio", "eac3"),
                1: ProbedStream("subtitle", "subrip"),
            },
        )

    def _sources(self, tmp_path: Path) -> tuple[Path, Path]:
        source = _write_mkv(
            tmp_path / "src.mkv",
            [_entry_bytes(1, 2, "A_EAC3"), _entry_bytes(2, 17, "S_TEXT/UTF8")],
            clusters=_simple_cluster(1) + _simple_cluster(2, payload=b"Original"),
        )
        artifact = _write_mkv(
            tmp_path / "video_artifact.mkv",
            [_entry_bytes(1, 1, "V_MPEGH/ISO/HEVC")],
            clusters=_simple_cluster(1),
        )
        return source, artifact

    @staticmethod
    def _service(calls: list[dict]) -> MagicMock:
        from core.workflows.common.sync_rewrite import SyncRewritePreparedInput

        def _materialize(**kwargs):
            calls.append(kwargs)
            subtitle = kwargs["track_type"] == "subtitle"
            out = _write_mkv(
                Path(kwargs["tmp_dir"]) / f"sync_rewrite_{kwargs['token']}.mk{'s' if subtitle else 'a'}",
                [_entry_bytes(1, 17 if subtitle else 2, "S_TEXT/UTF8" if subtitle else "A_EAC3")],
                clusters=_simple_cluster(1, payload=b"Rewritten"),
            )
            return SyncRewritePreparedInput(
                path=out, input_idx=0, track_type=kwargs["track_type"], codec="", mode_label="Sync réelle",
            )

        service = MagicMock()
        service.maybe_materialize.side_effect = _materialize
        return service

    def _assemble(self, config: EncodeConfig, artifact: Path, tmp_path: Path, service, commands=None) -> Path:
        recorded = commands if commands is not None else []
        return assemble_encode_output_native(
            config,
            video_artifacts=[NativeVideoArtifactRef(artifact)],
            work_dir=tmp_path,
            signals=None,
            run_cmd=lambda cmd, _label: recorded.append(list(cmd)) or "ok",
            log=lambda *_args: None,
            sync_rewrite=service,
        )

    def test_subtitle_offset_is_rewritten(self, tmp_path: Path) -> None:
        source, artifact = self._sources(tmp_path)
        config = _encode_config(
            tmp_path, source=source, subtitle_tracks=[(source, 1)],
            track_time_offsets=[TrackOffset("subtitle", source, 1, offset_ms=-5340)],
        )
        calls: list[dict] = []
        output = self._assemble(config, artifact, tmp_path, self._service(calls))
        assert [(call["track_type"], call["offset_ms"], call["codec"]) for call in calls] == [
            ("subtitle", -5340, "subrip"),
        ]
        reader = MatroskaReader(output)
        subtitle = next(track for track in reader.tracks() if track.track_type == 17)
        assert [block.payload for block in reader.blocks(track_numbers={subtitle.number})] == [b"Rewritten"]
        assert not list(tmp_path.glob("sync_rewrite_*"))

    def test_copied_audio_rewrite_replaces_source_without_extra_encode(self, tmp_path: Path) -> None:
        source, artifact = self._sources(tmp_path)
        config = _encode_config(
            tmp_path, source=source,
            audio_tracks=[AudioTrackSettings(stream_index=0, codec="copy")],
            track_time_offsets=[TrackOffset("audio", source, 0, offset_ms=250)],
        )
        calls: list[dict] = []
        commands: list[list[str]] = []
        output = self._assemble(config, artifact, tmp_path, self._service(calls), commands)
        assert calls[0]["preserve_source_audio_params"] is True
        assert not any("native_audio_0.mkv" in str(cmd[-1]) for cmd in commands)
        reader = MatroskaReader(output)
        audio = next(track for track in reader.tracks() if track.track_type == 2)
        assert [block.payload for block in reader.blocks(track_numbers={audio.number})] == [b"Rewritten"]

    def test_offset_mode_keeps_time_shift(self, tmp_path: Path) -> None:
        source, artifact = self._sources(tmp_path)
        config = _encode_config(
            tmp_path, source=source, subtitle_tracks=[(source, 1)],
            track_time_offsets=[TrackOffset("subtitle", source, 1, offset_ms=500, sync_rewrite_mode="offset")],
        )
        service = self._service([])
        self._assemble(config, artifact, tmp_path, service)
        service.maybe_materialize.assert_not_called()

    def test_disabled_rewrite_refuses_calibration(self, tmp_path: Path) -> None:
        source, artifact = self._sources(tmp_path)
        config = _encode_config(
            tmp_path, source=source, subtitle_tracks=[(source, 1)],
            track_time_offsets=[TrackOffset("subtitle", source, 1, offset_ms=500, calibration={"segments": [
                {"start_ms": 0, "shift_ms": 500}, {"start_ms": 1000, "shift_ms": 1000},
            ]})],
        )
        with pytest.raises(EncodeError, match="réécriture sync réelle est requise"):
            self._assemble(config, artifact, tmp_path, None)

    def test_reencoded_audio_keeps_offset_without_rewrite(self, tmp_path: Path) -> None:
        from core.workflows.encode.runtime.native_mux import build_encode_assembly_plan

        source, artifact = self._sources(tmp_path)
        config = _encode_config(
            tmp_path, source=source,
            audio_tracks=[AudioTrackSettings(stream_index=0, codec="aac")],
            track_time_offsets=[TrackOffset("audio", source, 0, offset_ms=120)],
        )
        plan = build_encode_assembly_plan(
            config,
            video_artifacts=[NativeVideoArtifactRef(artifact)],
            materialized_audio={0: tmp_path / "native_audio_0.mkv"},
            resolved_subtitles=[],
            track_metadata=(),
        )
        assert plan.ordered_tracks[1].time_shift_ms == 120

    def test_rewritten_mp4_subtitle_keeps_canonical_metadata(self, tmp_path: Path, monkeypatch) -> None:
        # Chemin fichier (canonicalisation), conservé pour les conteneurs non lus en flux.
        monkeypatch.setattr("core.workflows.encode.runtime.native_mux.is_streamable_source", lambda _path: False)
        # Sonde du faux MP4 (format sans discontinuités : axe de la copie inchangé).
        monkeypatch.setattr("core.workflows.encode.runtime.native_mux.probe_origin_payload",
                            lambda *_args, **_kwargs: {"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2",
                                                                  "start_time": "0.000000"}})
        """Sous-titre MP4 réécrit : langue, nom et flags repris de l'artefact canonique."""
        from core.matroska.ids import FLAG_DEFAULT_ID, FLAG_FORCED_ID, LANGUAGE_ID, NAME_ID

        mp4 = tmp_path / "subs.mp4"
        mp4.write_bytes(b"mp4")
        _source, artifact = self._sources(tmp_path)
        canonical_entry = element(TRACK_ENTRY_ID, b"".join((
            uint_element(TRACK_NUMBER_ID, 1), uint_element(TRACK_UID_ID, 1),
            uint_element(TRACK_TYPE_ID, 17), ascii_element(CODEC_ID_ID, "S_TEXT/UTF8"),
            ascii_element(LANGUAGE_ID, "fre"), string_element(NAME_ID, "French forced"),
            uint_element(FLAG_DEFAULT_ID, 1), uint_element(FLAG_FORCED_ID, 1),
        )))

        def _run(cmd: list[str], label: str) -> str:
            if label.startswith("ffmpeg-native-canonical-source"):
                _write_mkv(Path(cmd[-1]), [canonical_entry], clusters=_simple_cluster(1, payload=b"Original"))
            return "ok"

        config = _encode_config(
            tmp_path, source=artifact, subtitle_tracks=[(mp4, 1)],
            track_time_offsets=[TrackOffset("subtitle", mp4, 1, offset_ms=-5340)],
        )
        calls: list[dict] = []
        output = assemble_encode_output_native(
            config, video_artifacts=[NativeVideoArtifactRef(artifact)], work_dir=tmp_path,
            signals=None, run_cmd=_run, log=lambda *_args: None, sync_rewrite=self._service(calls),
            resolved_subtitles=[(mp4, 1)],
        )
        # Réécriture lue depuis l'artefact canonique, pas depuis le MP4.
        assert calls[0]["source_path"].name == "native_source_0.mkv"
        subtitle = next(track for track in MatroskaReader(output).tracks() if track.track_type == 17)
        assert subtitle.language == "fre"
        assert subtitle.name == "French forced"
        assert subtitle.flag_default and subtitle.flag_forced

    def test_rewritten_audio_keeps_source_track_tags(self, tmp_path: Path) -> None:
        simple = element(
            SIMPLE_TAG_ID, string_element(TAG_NAME_ID, "COMMENT") + string_element(TAG_STRING_ID, "VO"),
        )
        tags = element(TAGS_ID, element(TAG_ID, element(TARGETS_ID, uint_element(TAG_TRACK_UID_ID, 1)) + simple))
        source = _write_mkv(
            tmp_path / "src.mkv",
            [_entry_bytes(1, 2, "A_EAC3")],
            clusters=_simple_cluster(1),
            extra_top_level=tags,
        )
        artifact = _write_mkv(
            tmp_path / "video_artifact.mkv",
            [_entry_bytes(1, 1, "V_MPEGH/ISO/HEVC")],
            clusters=_simple_cluster(1),
        )
        config = _encode_config(
            tmp_path, source=source,
            audio_tracks=[AudioTrackSettings(stream_index=0, codec="copy")],
            track_time_offsets=[TrackOffset("audio", source, 0, offset_ms=250)],
            tag_sources=[source], tag_overrides=None,
        )
        output = self._assemble(config, artifact, tmp_path, self._service([]))
        reader = MatroskaReader(output)
        audio = next(track for track in reader.tracks() if track.track_type == 2)
        raw_tags = b"".join(reader.raw_top_level(TAGS_ID))
        assert b"COMMENT" in raw_tags
        assert uint_element(TAG_TRACK_UID_ID, audio.uid) in raw_tags

    def test_reencoded_audio_rewrite_uses_normalized_bitrate(self, tmp_path: Path) -> None:
        from core.workflows.encode.models import normalize_audio_bitrate_kbps

        source, artifact = self._sources(tmp_path)
        audio = AudioTrackSettings(stream_index=0, codec="eac3", bitrate_kbps=4096, input_channels=2)
        config = _encode_config(
            tmp_path, source=source, audio_tracks=[audio],
            track_time_offsets=[TrackOffset("audio", source, 0, offset_ms=250)],
        )
        calls: list[dict] = []
        commands: list[list[str]] = []
        self._assemble(config, artifact, tmp_path, self._service(calls), commands)
        expected = normalize_audio_bitrate_kbps("eac3", 4096, 2, None, None)
        assert expected < 4096
        assert calls[0]["preserve_source_audio_params"] is False
        assert calls[0]["audio_target_bitrate_kbps"] == expected
        assert not any("native_audio_0.mkv" in str(cmd[-1]) for cmd in commands)

    def test_non_rewritable_target_is_encoded_after_rewrite(self, tmp_path: Path) -> None:
        """Cible hors codecs réécrivables (FLAC) : intermédiaire sans perte puis encodage habituel."""
        source, artifact = self._sources(tmp_path)
        config = _encode_config(
            tmp_path, source=source, audio_tracks=[AudioTrackSettings(stream_index=0, codec="flac")],
            track_time_offsets=[TrackOffset("audio", source, 0, offset_ms=250)],
        )
        calls: list[dict] = []
        commands: list[list[str]] = []

        def _run(cmd: list[str], label: str) -> str:
            commands.append(list(cmd))
            if label.startswith("ffmpeg-native-audio"):
                _write_mkv(Path(cmd[-1]), [_entry_bytes(1, 2, "A_FLAC")], clusters=_simple_cluster(1))
            return "ok"

        assemble_encode_output_native(
            config, video_artifacts=[NativeVideoArtifactRef(artifact)], work_dir=tmp_path,
            signals=None, run_cmd=_run, log=lambda *_args: None, sync_rewrite=self._service(calls),
        )
        assert calls[0]["lossless_intermediate"] is True and "audio_target_codec" not in calls[0]
        encode = next(cmd for cmd in commands if "native_audio_0.mkv" in str(cmd[-1]))
        assert "sync_rewrite_" in encode[encode.index("-i") + 1]
        assert "flac" in encode

    def test_calibration_no_longer_blocks_native(self, tmp_path: Path) -> None:
        source = tmp_path / "src.mkv"
        config = _encode_config(
            tmp_path, mux_backend="native",
            track_time_offsets=[TrackOffset("audio", source, 1, offset_ms=40, calibration={"segments": []})],
        )
        assert not encode_native_mux_blockers(config, pipeline=PIPELINE_FFMPEG_DIRECT)


class TestBlurayNativeInputs:
    """Source = playlist Blu-ray : FFmpeg n'ouvre pas un ``.mpls`` brut,
    seule la forme libbluray (« -playlist N -i bluray:racine ») est lisible
    (régression : assemblage natif en échec, code 183, après l'encodage)."""

    @staticmethod
    def _playlist(tmp_path: Path) -> tuple[Path, Path]:
        root = tmp_path / "disc"
        playlist = root / "BDMV" / "PLAYLIST" / "00800.mpls"
        playlist.parent.mkdir(parents=True)
        playlist.write_bytes(b"MPLS")
        return root, playlist

    @staticmethod
    def _title(root: Path):
        from types import SimpleNamespace
        return lambda _path: SimpleNamespace(playlist_id=800, disc_root=root)

    def test_canonical_source_uses_libbluray_input(self, tmp_path: Path) -> None:
        root, playlist = self._playlist(tmp_path)
        work = tmp_path / "work"
        work.mkdir()
        config = _encode_config(
            tmp_path,
            source=playlist,
            audio_tracks=[AudioTrackSettings(stream_index=1, codec="copy", source_path=playlist)],
            keep_chapters=True,
            chapter_overrides=None,
        )
        commands: list[list[str]] = []

        def _run(command: list[str], _label: str) -> str:
            commands.append(command)
            Path(command[-1]).write_bytes(b"mkv")
            return "ok"

        with patch("core.bluray.title_for_playlist", self._title(root)), patch(
            "core.workflows.encode.runtime.native_mux.probe_source_streams",
            return_value={0: ProbedStream("video", "hevc"), 1: ProbedStream("audio", "truehd")},
        ):
            prepare_native_encode_inputs(config, work_dir=work, ffmpeg_bin="ffmpeg", run_cmd=_run)

        container = next(c for c in commands if "native_source_0" in c[-1])
        position = container.index("-i")
        assert container[position - 2:position + 2] == ["-playlist", "800", "-i", f"bluray:{root}"]
        assert str(playlist) not in container

    def test_encoded_audio_reads_libbluray_input(self, tmp_path: Path) -> None:
        from core.workflows.encode.runtime.native_mux import materialize_audio_artifacts

        root, playlist = self._playlist(tmp_path)
        config = _encode_config(
            tmp_path,
            source=playlist,
            audio_tracks=[AudioTrackSettings(
                stream_index=1, codec="aac", bitrate_kbps=128, input_channels=6, source_path=playlist,
            )],
        )
        commands: list[list[str]] = []

        def _run(command: list[str], _label: str) -> str:
            commands.append(command)
            return "ok"

        with patch("core.bluray.title_for_playlist", self._title(root)):
            materialize_audio_artifacts(config, work_dir=tmp_path, ffmpeg_bin="ffmpeg", run_cmd=_run)

        audio = next(c for c in commands if "native_audio_0" in c[-1])
        position = audio.index("-i")
        assert audio[position - 2:position + 3] == ["-playlist", "800", "-i", f"bluray:{root}", "-map"]
        assert audio[position + 3] == "0:1"
